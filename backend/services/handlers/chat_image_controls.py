"""Owner controls for existing frozen images; no prompt preparation or provider IO."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace

from core.config import get_settings
from core.exceptions import NotFoundError, PermissionDeniedError, ValidationError
from services.handlers.chat_image_request import (
    REQUEST_KEY, LIFECYCLE_KEY, ChatImageInputResolver, canonical_hash,
    validate_single_image_request, verify_frozen_request,
    chat_image_acceptance_allowed,
)


class ChatImageControls:
    def __init__(self, db, user_id, org_id):
        self.db, self.user_id, self.org_id = db, user_id, org_id

    async def task(self, task_id):
        row = await asyncio.to_thread(lambda: self.db.table("tasks").select("*")
            .eq("id", task_id).eq("user_id", self.user_id).single().execute().data)
        if (not isinstance(row, dict) or row.get("org_id") != self.org_id
                or row.get("type") != "image" or not isinstance(row.get("request_params"), dict)
                or not isinstance(row["request_params"].get(REQUEST_KEY), dict)
                or not isinstance(row["request_params"][REQUEST_KEY].get("origin"), dict)
                or row["request_params"][REQUEST_KEY]["origin"].get("destination") == "skill_trial"):
            raise NotFoundError("聊天图片任务", task_id)
        return row

    async def automatic_failure_recovery(self, row):
        origin=row['request_params'][REQUEST_KEY]['origin']
        if origin.get('destination')!='detail_project' or row['status']!='failed':
            return False
        plan=await asyncio.to_thread(lambda:self.db.table('ecom_image_plans').select('model_settings').eq(
            'id',origin['plan_source']['plan_id']).single().execute().data)
        project=await asyncio.to_thread(lambda:self.db.table('detail_projects').select('run_state').eq(
            'id',origin['project_id']).single().execute().data)
        from services.detail_page_recovery import delivery_enabled
        return delivery_enabled(plan,project)

    async def details(self, task_id):
        row = await self.task(task_id)
        row, message = await asyncio.to_thread(self._checked_version, row)
        params = row["request_params"]
        snapshot = params[REQUEST_KEY]
        phase = params[LIFECYCLE_KEY]["phase"]
        previews=[]
        if snapshot["references"]:
            origin=snapshot["origin"]
            owner=SimpleNamespace(db=self.db,user_id=self.user_id,workspace_user_id=origin["workspace_owner_id"],
                org_id=self.org_id,context_scope=origin["context_scope"],conversation_id=row["conversation_id"],resource_manifest=None)
            from services.detail_page_generation import image_resolver
            resolver=image_resolver(owner,origin)
            for index,reference in enumerate(snapshot["references"]):
                try: url=await asyncio.to_thread(resolver.preview,reference)
                except (ValueError,PermissionError,OSError): url=None
                previews.append({"index":index,"url":url,"available":bool(url)})
        from services.adapters.kie.configs import IMAGE_MODEL_CONFIGS
        transparent_supported = (get_settings().chat_image_transparent_enabled and
            "transparent" in IMAGE_MODEL_CONFIGS.get(snapshot["model"], {}).get("supported_backgrounds", ()))
        current = not message or (message.get("generation_params") or {}).get("task_id") == str(row["id"])
        return {"task_id": row["id"], "message_id": row["assistant_message_id"],
            "current_attempt": current, "context_revision": (message or {}).get("context_revision"),
            "status": row["status"], "submission_state": phase,
            "input": deepcopy(snapshot), "reference_previews":previews, "result": [row["result_data"]] if row.get("result_data") else [],
            "credits_used": row.get("credits_used") or 0,
            "platform_cost": params.get("_media_platform_cost_v1"),
            "feedback": params.get("_media_feedback_v1"),
            "can_stop": phase == "queued",
            "can_replay": phase == "published" and not await self.automatic_failure_recovery(row)
                and chat_image_acceptance_allowed(get_settings(), self.user_id),
            "cancel_explanation": "排队时可停止；任务一经领取或提交便无法撤回，将继续核实与结算",
            "capabilities": {"reference_weights": False, "transparent_background": transparent_supported,
                "mask_edit": False, "quality_check": False}}

    async def replay(self, task_id, request_id, *, delivery_token=None):
        row = await self.task(task_id)
        original = row["request_params"][REQUEST_KEY]
        verify_frozen_request(original)
        if row["request_params"][LIFECYCLE_KEY]["phase"] != "published":
            raise ValidationError("原任务尚未完成核实与结算，请等待结果")
        origin = original["origin"]
        snapshot = deepcopy(original)
        snapshot.pop("request_hash")
        snapshot["origin"].pop("tool_call_id", None)
        snapshot['origin'].pop('delivery_retry_token',None)
        if delivery_token is not None:
            snapshot['origin']['delivery_retry_token']=delivery_token
        snapshot["origin"].update(retry_of_task_id=task_id, retry_request_id=request_id)
        snapshot["source_task_id"] = task_id
        snapshot["request_hash"] = canonical_hash(snapshot)
        receipt = await self._replay_rpc(task_id, request_id, snapshot, allow_new=False)
        if receipt.get("outcome") == "replay":
            return self._receipt(row, original, receipt)
        if delivery_token is None and await self.automatic_failure_recovery(row):
            raise ValidationError('任务正在自动恢复，无需手动重复生成；可先停止自动重试')
        if not chat_image_acceptance_allowed(get_settings(), self.user_id):
            raise PermissionDeniedError("新的图片请求尚未开放")
        if original.get("background")=="transparent" and not get_settings().chat_image_transparent_enabled:
            raise PermissionDeniedError("透明背景接受尚未开放")
        owner = SimpleNamespace(db=self.db, user_id=self.user_id, workspace_user_id=self.user_id,
            org_id=self.org_id, conversation_id=row["conversation_id"], context_scope="user",
            execution_mode="interactive", resource_manifest=None)
        from services.detail_page_generation import image_resolver
        resolver = image_resolver(owner,origin)
        try:
            await asyncio.to_thread(resolver.verify, original["references"])
            args={key:original[key] for key in ("mode", "prompt", "model", "aspect_ratio", "resolution", "output_format")}
            if "background" in original: args["background"]=original["background"]
            current = validate_single_image_request(args, len(original["references"]))
            # A retry must not silently adopt a new charge. A changed price
            # requires a new explicit request with the current preview.
            if current["estimated_credits"] != original["estimated_credits"]:
                raise ValueError("模型价格已变化，请查看成本预览后重新发起生成")
        except (ValueError, PermissionError, FileNotFoundError) as error:
            raise ValidationError(str(error)) from error
        snapshot.pop("request_hash")
        snapshot["estimated_provider_credits"] = current["estimated_provider_credits"]
        snapshot["budget"] = {"max_requests": get_settings().chat_image_max_requests,
            "max_credits": get_settings().chat_image_max_credits}
        snapshot["request_hash"] = canonical_hash(snapshot)
        result = await self._replay_rpc(task_id, request_id, snapshot, allow_new=True)
        if not isinstance(result, dict) or result.get("outcome") not in {"accepted", "replay"}:
            raise RuntimeError("CHAT_IMAGE_ACCEPTANCE_NOT_CONFIRMED")
        return self._receipt(row, snapshot, result)

    async def _replay_rpc(self, task_id, request_id, snapshot, *, allow_new):
        return await asyncio.to_thread(lambda: self.db.rpc("replay_chat_image_snapshot", {
            "p_source_task_id": task_id, "p_request_id": request_id,
            "p_snapshot": snapshot, "p_org_id": self.org_id, "p_allow_new": allow_new,
        }).execute().data)

    @staticmethod
    def _receipt(row, snapshot, result):
        return {"status": "submitted", **result, "conversation_id": row["conversation_id"],
            "estimated_credits": snapshot["estimated_credits"]}

    async def stop(self, task_id):
        await self.task(task_id)
        return await asyncio.to_thread(lambda: self.db.rpc("stop_queued_chat_image", {
            "p_task_id": task_id, "p_org_id": self.org_id,
        }).execute().data)

    async def feedback(self, task_id, rating, *, message_id=None, conversation_id=None):
        if rating not in ("helpful", "not_helpful") or (message_id is None) != (conversation_id is None):
            raise ValidationError("图片反馈参数不完整")
        row = await self.task(task_id)
        if message_id is not None and (row.get("assistant_message_id") != message_id
                                      or row.get("conversation_id") != conversation_id):
            raise NotFoundError("聊天图片任务", task_id)
        return await asyncio.to_thread(self._checked_version, row, rating, message_id is not None)

    def _checked_version(self, row, rating=None, require_current=False):
        """Check the frozen source and live owner before reading or updating the rating."""
        from services.websocket_manager import active_task_identity

        snapshot = row["request_params"][REQUEST_KEY]
        denied = NotFoundError("聊天图片任务", row["id"])
        try:
            verify_frozen_request(snapshot)
        except ValueError:
            raise denied from None
        origin = snapshot["origin"]
        if (origin.get("actor_user_id") != self.user_id or origin.get("workspace_owner_id") != self.user_id
                or origin.get("org_id") != self.org_id or origin.get("context_scope") != "user"):
            raise denied
        # Match image publication/replay order. The initial lookup locates the
        # rows only; bind the locked version again before invoking F209.
        with self.db.transaction() as tx:
            cur = tx._cursor
            conversation = row.get("conversation_id")
            target = row.get("assistant_message_id")
            if origin.get("destination") == "detail_project":
                if conversation or target or require_current:
                    raise denied
                cur.execute("""SELECT id FROM detail_projects WHERE id=%s AND user_id=%s
                    AND org_id IS NOT DISTINCT FROM %s::uuid FOR SHARE""",
                    (origin.get("project_id"), self.user_id, self.org_id))
            else:
                if (origin.get("destination", "chat") != "chat" or not target
                        or not conversation or origin.get("conversation_id") != conversation):
                    raise denied
                cur.execute("""SELECT id FROM conversations WHERE id=%s AND user_id=%s
                    AND scope_type='user' AND org_id IS NOT DISTINCT FROM %s::uuid FOR SHARE""",
                    (conversation, self.user_id, self.org_id))
                if not cur.fetchone():
                    raise denied
                cur.execute("""SELECT id FROM tasks WHERE id=%s AND user_id=%s AND type='chat'
                    AND org_id IS NOT DISTINCT FROM %s::uuid AND conversation_id=%s
                    AND turn_id=%s AND input_message_id=%s FOR SHARE""",
                    (origin.get("parent_task_id"), self.user_id, self.org_id, conversation,
                     origin.get("turn_id"), origin.get("input_message_id")))
            if not cur.fetchone():
                raise denied
            lock = "FOR UPDATE" if rating is not None else "FOR SHARE"
            cur.execute("""SELECT request_params, status, credits_used, result_data FROM tasks WHERE id=%s AND user_id=%s
                AND org_id IS NOT DISTINCT FROM %s::uuid AND type='image'
                AND conversation_id IS NOT DISTINCT FROM %s::uuid
                AND assistant_message_id IS NOT DISTINCT FROM %s::uuid """ + lock,
                (row["id"], self.user_id, self.org_id, conversation, target))
            locked = cur.fetchone()
            if not locked or locked["request_params"].get(REQUEST_KEY) != snapshot:
                raise denied
            message = None
            if target:
                cur.execute("""SELECT generation_params, context_revision FROM messages
                    WHERE id=%s AND conversation_id=%s AND role='assistant'
                    AND org_id IS NOT DISTINCT FROM %s::uuid AND generation_params->>'origin'='chat_image'
                    FOR SHARE""", (target, conversation, self.org_id))
                message = cur.fetchone()
                if not message:
                    raise denied
                current = message["generation_params"].get("task_id")
                if current != str(row["id"]) and (require_current or not self._is_previous(cur, row, current)):
                    raise denied
            if not active_task_identity(tx, self.user_id, self.org_id):
                raise PermissionDeniedError()
            if rating is None:
                return {**row, **locked}, message
            params = locked["request_params"]
            if (locked["status"] not in ("completed", "failed", "cancelled")
                    or params.get(LIFECYCLE_KEY, {}).get("phase") != "published"):
                raise denied
            if (params.get("_media_feedback_v1") or {}).get("rating") == rating:
                return {"rating": rating}
            return tx.rpc("feedback_chat_image", {
                "p_task_id": row["id"], "p_rating": rating, "p_org_id": self.org_id,
            }).execute().data

    def _is_previous(self, cur, row, current):
        """Failed retries can reuse the message. Only the linked lineage is readable."""
        if not current:
            return False
        cur.execute("""WITH RECURSIVE lineage(id, prior) AS (
            SELECT id, request_params #>> '{_media_request_v1,origin,retry_of_task_id}'
            FROM tasks WHERE id::text=%(current)s AND type='image' AND user_id=%(user)s
            AND org_id IS NOT DISTINCT FROM %(org)s::uuid AND conversation_id=%(conversation)s
            AND assistant_message_id=%(message)s
            UNION
            SELECT t.id, t.request_params #>> '{_media_request_v1,origin,retry_of_task_id}'
            FROM tasks t JOIN lineage l ON t.id::text=l.prior WHERE t.type='image' AND t.user_id=%(user)s
            AND t.org_id IS NOT DISTINCT FROM %(org)s::uuid AND t.conversation_id=%(conversation)s
            AND t.assistant_message_id=%(message)s
        ) SELECT 1 FROM lineage WHERE id=%(source)s""",
            dict(current=current, user=self.user_id, org=self.org_id, conversation=row["conversation_id"],
                 message=row["assistant_message_id"], source=row["id"]))
        return cur.fetchone() is not None
