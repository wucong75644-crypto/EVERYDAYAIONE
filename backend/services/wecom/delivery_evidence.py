"""One durable reservation per delivery item; only a proven non-send can retry."""

from core.database_guard import require_database_ready
import hashlib
import json
from uuid import UUID

from psycopg.types.json import Jsonb


class EvidenceStopped(Exception):
    """No authority for another attempt, including an uncertain RPC result."""


class RetryableSend(Exception):
    """The transport explicitly reported that the item was not sent."""

    def __init__(self, item):
        super().__init__()
        self.kind = item.kind


def _version(*values):
    data = json.dumps(values, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def scheduled_version(run_id, kind, payload):
    return _version(str(run_id), kind, payload)


def conversation_version(task, kind, message):
    source = message or {}
    return _version(
        str(task["id"]), kind, str(task.get("org_id")), str(task.get("user_id")),
        str(task.get("conversation_id")), str(task.get("turn_id")),
        str(source.get("id")), source.get("content"), source.get("context_revision"),
        task.get("error_message") if not message else None,
    )


async def _record(rpc, params, state, token=None):
    try:
        return await rpc("delivery_item_evidence", {
            **params, "p_state": state, "p_reservation_token": token,
        })
    except Exception as exc:
        raise EvidenceStopped from exc


async def deliver_items(rpc, stream, claim, version, items, authorize, send, accepted):
    keys = [item.key for item in items]
    if (not keys or any(not isinstance(k, str) or not k.strip() for k in keys)
            or len(set(keys)) != len(keys)):
        raise ValueError("INVALID_DELIVERY_ITEMS")
    params = {
        "p_stream": stream, "p_delivery_id": claim.delivery_id,
        "p_lease_token": claim.lease_token, "p_source_version": version,
        "p_target_context": Jsonb(dict(claim.target_context)), "p_items": Jsonb(keys),
    }
    for item in items:
        require_database_ready()
        await authorize()
        params["p_item_key"] = item.key
        result = await _record(rpc, params, "reserved")
        if result.get("outcome") == "accepted":
            accepted.add(item.key)
            continue
        token = result.get("reservation_token")
        if result.get("outcome") != "reserved" or not isinstance(token, str):
            raise EvidenceStopped
        try:
            UUID(token)
        except ValueError as exc:
            raise EvidenceStopped from exc
        try:
            require_database_ready()
            state = await send(item)
        except Exception:
            state = "unknown"
        if not isinstance(state, str) or state not in ("accepted", "retryable", "rejected"):
            state = "unknown"
        receipt = await _record(rpc, params, state, token)
        if receipt.get("outcome") != state or state in ("unknown", "rejected"):
            raise EvidenceStopped
        if state == "retryable":
            raise RetryableSend(item)
        accepted.add(item.key)
