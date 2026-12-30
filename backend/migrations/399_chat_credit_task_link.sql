-- Return an insertion receipt without accepting caller-supplied task IDs.
SET LOCAL ROLE everydayai;

CREATE OR REPLACE FUNCTION public.deduct_credits_atomic(p_user_id uuid, p_amount integer, p_reason text, p_change_type text, p_org_id uuid DEFAULT NULL::uuid)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO pg_catalog, pg_temp
AS $function$
DECLARE
    v_new_balance INTEGER;
    v_history_id UUID;
BEGIN
    UPDATE public.users
    SET credits = credits - p_amount,
        updated_at = NOW()
    WHERE id = p_user_id
      AND credits >= p_amount
    RETURNING credits INTO v_new_balance;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('success', false, 'message', 'Insufficient credits');
    END IF;

    INSERT INTO public.credits_history (user_id, change_type, change_amount, balance_after, description, org_id)
    VALUES (p_user_id, p_change_type::public.credits_change_type, -p_amount, v_new_balance, p_reason, p_org_id)
    RETURNING id INTO v_history_id;

    RETURN jsonb_build_object('success', true, 'new_balance', v_new_balance, 'history_id', v_history_id);
END;
$function$;

CREATE OR REPLACE FUNCTION public.commit_generation_turn(p_task_id uuid, p_execution_token uuid, p_output_message_id uuid, p_result_content jsonb, p_usage jsonb DEFAULT '{}'::jsonb, p_credits_cost integer DEFAULT 0, p_tool_digest jsonb DEFAULT NULL::jsonb)
 RETURNS jsonb
 LANGUAGE plpgsql
 SET search_path TO pg_catalog, public, pg_temp
AS $function$
DECLARE
    v_conversation conversations%ROWTYPE;
    v_task tasks%ROWTYPE;
    v_output messages%ROWTYPE;
    v_credit_result JSONB;
    v_close_result JSONB;
    v_conversation_id UUID;
BEGIN
    IF p_execution_token IS NULL
       OR p_output_message_id IS NULL
       OR p_result_content IS NULL
       OR jsonb_typeof(p_result_content) <> 'array'
       OR p_usage IS NULL
       OR jsonb_typeof(p_usage) <> 'object'
       OR p_credits_cost < 0
       OR (p_tool_digest IS NOT NULL AND jsonb_typeof(p_tool_digest) <> 'object') THEN
        RAISE EXCEPTION 'ACTOR_COMMIT_ARGUMENT_INVALID' USING ERRCODE = '22023';
    END IF;

    SELECT conversation_id INTO v_conversation_id FROM tasks WHERE id = p_task_id;
    IF v_conversation_id IS NULL THEN
        RAISE EXCEPTION 'ACTOR_TASK_NOT_FOUND' USING ERRCODE = 'P0002';
    END IF;
    SELECT * INTO v_conversation FROM conversations
     WHERE id = v_conversation_id FOR UPDATE;
    SELECT * INTO v_task FROM tasks WHERE id = p_task_id FOR UPDATE;

    IF v_task.id IS NULL OR v_task.type <> 'chat'
       OR NOT (v_task.delivery_context @> '{"actor": true}'::JSONB)
       OR v_task.conversation_id IS DISTINCT FROM v_conversation.id
       OR v_task.org_id IS DISTINCT FROM v_conversation.org_id
       OR v_task.assistant_message_id IS DISTINCT FROM p_output_message_id
       OR v_task.input_message_id IS NULL
       OR v_task.turn_id IS NULL THEN
        RAISE EXCEPTION 'ACTOR_COMMIT_SCOPE_MISMATCH' USING ERRCODE = '42501';
    END IF;
    IF v_task.status = 'completed' THEN
        IF v_task.execution_token IS DISTINCT FROM p_execution_token THEN
            RETURN jsonb_build_object('outcome', 'ownership_lost');
        END IF;
        SELECT * INTO v_output FROM messages WHERE id = p_output_message_id;
        RETURN jsonb_build_object(
            'outcome', 'already_committed', 'task_id', v_task.id,
            'closed_revision', v_output.context_revision, 'credits_cost', v_task.credits_used
        );
    END IF;
    IF v_task.status <> 'running' THEN
        RETURN jsonb_build_object('outcome', 'terminal', 'status', v_task.status);
    END IF;
    IF v_task.execution_token IS DISTINCT FROM p_execution_token THEN
        RETURN jsonb_build_object('outcome', 'ownership_lost');
    END IF;
    IF v_task.lease_expires_at IS NULL OR v_task.lease_expires_at <= NOW() THEN
        RETURN jsonb_build_object('outcome', 'lease_expired');
    END IF;

    SELECT * INTO v_output FROM messages WHERE id = p_output_message_id FOR UPDATE;
    IF NOT FOUND
       OR v_output.conversation_id IS DISTINCT FROM v_conversation.id
       OR v_output.org_id IS DISTINCT FROM v_task.org_id
       OR v_output.role::TEXT <> 'assistant'
       OR v_output.reply_to_message_id IS DISTINCT FROM v_task.input_message_id
       OR v_output.turn_id IS DISTINCT FROM v_task.turn_id THEN
        RAISE EXCEPTION 'ACTOR_COMMIT_OUTPUT_MISMATCH' USING ERRCODE = '42501';
    END IF;

    IF p_credits_cost > 0 THEN
        SELECT public.deduct_credits_atomic(
            v_task.user_id, p_credits_cost,
            'Chat: ' || COALESCE(v_task.model_id, 'unknown'), 'conversation_cost', v_task.org_id
        ) INTO v_credit_result;
        IF COALESCE((v_credit_result->>'success')::BOOLEAN, FALSE) IS NOT TRUE THEN
            RAISE EXCEPTION 'ACTOR_COMMIT_INSUFFICIENT_CREDITS' USING ERRCODE = 'P0001';
        END IF;

        -- Bind only the row just inserted by this transaction. A missed link
        -- must roll back the charge and the turn together.
        UPDATE public.credits_history
           SET related_id = v_task.id
         WHERE id = (v_credit_result->>'history_id')::UUID
           AND user_id = v_task.user_id
           AND org_id IS NOT DISTINCT FROM v_task.org_id
           AND change_type = 'conversation_cost'
           AND change_amount = -p_credits_cost
           AND related_id IS NULL;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'ACTOR_COMMIT_CREDIT_LINK_MISMATCH' USING ERRCODE = 'P0001';
        END IF;
    END IF;

    UPDATE messages
       SET content = p_result_content,
           status = 'completed',
           credits_cost = p_credits_cost,
           is_error = FALSE,
           generation_params = COALESCE(generation_params, '{}'::JSONB)
               || jsonb_build_object(
                    'type', 'chat', 'model', COALESCE(v_task.model_id, 'unknown'),
                    'usage', p_usage, 'tool_digest', p_tool_digest
               )
     WHERE id = p_output_message_id;

    SELECT close_generation_turn(v_conversation.id, v_task.id, p_output_message_id)
      INTO v_close_result;

    UPDATE tasks
       SET credits_used = p_credits_cost,
           total_credits = p_credits_cost,
           result = jsonb_build_object('usage', p_usage, 'tool_digest', p_tool_digest),
           lease_expires_at = NULL,
           terminal_reason = NULL
     WHERE id = p_task_id;
    UPDATE conversations
       SET active_serial_task_id = NULL,
           actor_updated_at = NOW()
     WHERE id = v_conversation.id
       AND active_serial_task_id = p_task_id;

    RETURN jsonb_build_object(
        'outcome', 'committed', 'task_id', p_task_id,
        'closed_revision', v_close_result->'closed_revision',
        'credits_cost', p_credits_cost
    );
END;
$function$;

RESET ROLE;
