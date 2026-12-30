"""Resolve existing turns before creating or resetting any messages."""

from typing import Any

from fastapi import HTTPException
from pydantic import TypeAdapter, ValidationError

from schemas.message import ContentPart, GenerateRequest, MessageOperation, serialize_content_parts
from services.message_utils import parse_content

_MISSING = "无法唯一核对原消息，请重新选择原始输入后发送"
_PENDING = "原任务尚未核实，请先查看原任务进度"


def _source(db: Any, conversation_id: str, assistant_message_id: str):
    result = (db.table("messages")
              .select("id,conversation_id,role,status,turn_id,reply_to_message_id,created_at,"
                      "generation_params,content,task_id,context_revision")
              .eq("id", assistant_message_id).eq("conversation_id", conversation_id)
              .maybe_single().execute())
    reply = result.data if result else None
    if not reply or reply["conversation_id"] != conversation_id or reply["role"] != "assistant":
        raise HTTPException(409, _MISSING)

    source_id = reply.get("reply_to_message_id")
    turn = reply.get("turn_id")
    # Missing anchors are possible on old clients. A conflicting durable
    # task binding also invalidates a seemingly complete reply.
    tasks = (db.table("tasks").select("input_message_id,turn_id,status")
             .eq("conversation_id", conversation_id)
             .eq("assistant_message_id", assistant_message_id).execute().data)
    for task in tasks:
        candidate = task.get("input_message_id")
        candidate_turn = task.get("turn_id")
        if ((source_id and candidate and source_id != candidate)
                or (turn and candidate_turn and turn != candidate_turn)):
            raise HTTPException(409, _MISSING)
        source_id = source_id or candidate
        turn = turn or candidate_turn

    query = (db.table("messages").select("id,turn_id,content,knowledge_refs,context_revision")
             .eq("conversation_id", conversation_id).eq("role", "user"))
    if source_id:
        query = query.eq("id", source_id)
    elif turn:
        query = query.eq("turn_id", turn)
    elif reply.get("created_at"):
        query = query.lt("created_at", reply["created_at"])
    else:
        raise HTTPException(409, _MISSING)
    # Two rows already disprove uniqueness. Never pick the closest one.
    rows = query.limit(2).execute().data
    if len(rows) != 1:
        raise HTTPException(409, _MISSING)
    source = rows[0]
    if (not source.get("turn_id") or (turn and source["turn_id"] != turn)
            or (source_id and source["id"] != source_id)):
        raise HTTPException(409, _MISSING)
    return reply, source, tasks


def resolve_existing_turn_anchor(db: Any, conversation_id: str, assistant_message_id: str) -> tuple[str, str]:
    _, source, _ = _source(db, conversation_id, assistant_message_id)
    return source["id"], source["turn_id"]


def validate_replay(db: Any, conversation_id: str, body: GenerateRequest):
    """Check the persisted source, not the client's rendering or a nearby turn."""
    if not body.original_message_id:
        raise HTTPException(409, _MISSING)
    reply, source, tasks = _source(db, conversation_id, body.original_message_id)
    binding = (body.params or {}).pop("_reply_source", None)
    if binding is not None:
        actual = {"id": source["id"], "turn": source["turn_id"],
                  "revision": source.get("context_revision"), "reply_revision": reply.get("context_revision")}
        if (not isinstance(binding, dict) or not binding.get("id")
                or any(actual.get(k) != v for k, v in binding.items())):
            raise HTTPException(409, _MISSING)
    try:
        original = TypeAdapter(list[ContentPart]).validate_python(parse_content(source.get("content")))
    except ValidationError:
        raise HTTPException(409, _MISSING) from None
    if not body.content or serialize_content_parts(original) != serialize_content_parts(body.content):
        raise HTTPException(409, _MISSING)

    params = reply.get("generation_params") or {}
    if params.get("origin") == "chat_image" or params.get("can_replay") is False:
        raise HTTPException(409, "请通过原图片任务核对重放资格")
    if (reply.get("status") not in {"completed", "failed"}
            or any(t.get("status") not in {"completed", "failed", "cancelled"} for t in tasks)):
        raise HTTPException(409, _PENDING)

    from services.agent.stop_policy import NOT_SENT
    if params.get("submission_state") in {"uncertain", "acceptance_unknown", "outcome_unknown", "unknown"}:
        raise HTTPException(409, _PENDING)
    for part in parse_content(reply.get("content")):
        if part.get("type") != "tool_step":
            continue
        facts = part.get("business_facts") or {}
        if (part.get("execution_status") == "uncertain" or
                facts.get("submission_state") in {"uncertain", "acceptance_unknown", "outcome_unknown"}):
            raise HTTPException(409, _PENDING)
    if body.operation == MessageOperation.RETRY:
        # A failed end state alone does not imply that dispatch never happened.
        if (tasks or reply.get("status") != "failed" or params.get("submission_state") not in NOT_SENT
                or reply.get("task_id") or params.get("task_id")
                or params.get("model") != body.model or params.get("type") != body.generation_type
                or any(params.get(key) != value for key, value in (body.params or {}).items()
                       if key not in {"_task_slot_id", "_user_location"})):
            raise HTTPException(409, "未能确认原请求未派发，请核对后明确选择重新生成")
    return source
