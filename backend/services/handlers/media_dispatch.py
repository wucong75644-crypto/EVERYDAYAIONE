"""Fence one legacy KIE attempt against its saved task and credit reservation."""

import asyncio
from datetime import datetime, timedelta, timezone

from loguru import logger

from core.database_guard import require_database_ready
from services.adapters.types import ModelProvider


KEY = "_legacy_dispatch_v1"


def valid_new_order(task, order, params):
    marker = params.get(KEY, {})
    history = marker.get("prior_orders", []) if isinstance(marker, dict) else None
    return (isinstance(order, str) and 0 < len(order) <= 256 and order == order.strip()
            and order not in ("unknown", str(task.get("id")), str(task.get("client_task_id")))
            and isinstance(history, list) and order not in history)


def _task(db, local_id):
    return db.table("tasks").select("*").eq("id", local_id).single().execute().data


def _update(db, task, **fields):
    version = task["version"]
    rows = (db.table("tasks").update(dict(fields, version=version + 1))
            .eq("id", task["id"]).eq("version", version)
            .eq("credit_transaction_id", task["credit_transaction_id"])
            .eq("model_id", task["model_id"]).eq("status", "pending")
            .is_("external_task_id", "null").execute().data)
    if len(rows) != 1:
        raise RuntimeError("Media dispatch ownership changed")
    return rows[0]


def _protect_debit(tx, task, tx_id):
    local_id = task["id"]
    # Exclude this exact pending debit from the generic expiration sweep.
    # Do not resurrect an expired (or nearly expired) transaction.
    debit = (tx.table("credit_transactions").select("*").eq("id", tx_id)
             .eq("task_id", local_id).eq("user_id", task["user_id"])
             .eq("amount", task["credits_locked"]).eq("type", "lock")
             .eq("status", "pending").single().execute().data)
    if debit["org_id"] != task["org_id"] or debit["user_id"] != task["user_id"]:
        raise RuntimeError("Credit owner mismatch")
    hold = (tx.table("credit_transactions").update({"expires_at": None})
            .eq("id", tx_id).eq("task_id", local_id).eq("status", "pending")
            .eq("type", "lock").eq("amount", task["credits_locked"])
            .eq("user_id", task["user_id"]))
    hold = (hold.eq("org_id", task["org_id"]) if task["org_id"] is not None
            else hold.is_("org_id", "null"))
    if debit["expires_at"] is None:
        hold = hold.is_("expires_at", "null")
    else:
        deadline = datetime.now(timezone.utc) + timedelta(seconds=30)
        hold = hold.eq("expires_at", debit["expires_at"]).gt("expires_at", deadline)
    if len(hold.execute().data) != 1:
        raise RuntimeError("Credit reservation unavailable")


def supports_video_duration(model, seconds):
    from services.adapters.factory import get_video_model_config
    from services.adapters.kie.configs import VIDEO_MODEL_CONFIGS

    config = get_video_model_config(model) or {}
    provider_config = VIDEO_MODEL_CONFIGS.get(config.get("provider_model"), {})
    return (type(seconds) is int and seconds in (10, 15)
            and config.get("provider") == ModelProvider.KIE
            and str(seconds) in provider_config.get("supported_frames", ()))


def bound_video_duration(params):
    marker = params.get(KEY)
    seconds = marker.get("duration_seconds") if isinstance(marker, dict) else None
    return seconds if type(seconds) is int and seconds in (10, 15) else None


def _reserve(db, local_id, model, tx_id, retry, duration=None):
    with db.transaction() as tx:
        task = _task(tx, local_id)
        params = dict(task["request_params"])
        if not task["client_task_id"] or task["type"] not in ("image", "video"):
            raise RuntimeError("Invalid media subscription")
        previous = params.get(KEY)
        old_tx = task["credit_transaction_id"]
        if retry:
            # A Smart retry must not overtake an in-flight attempt or refund.
            if not previous or previous["phase"] != "rejected" or previous["tx"] != old_tx:
                raise RuntimeError("Previous attempt not rejected")
            paid_back = (tx.table("credit_transactions").select("status")
                         .eq("id", old_tx).eq("task_id", local_id).single().execute().data)
            if paid_back["status"] != "refunded" or tx_id == old_tx:
                raise RuntimeError("Previous reservation not settled")
            params.update(_retried=True, _retry_from_model=task["model_id"], model=model)
        elif previous or tx_id != old_tx or model != task["model_id"]:
            raise RuntimeError("Initial reservation mismatch")

        marker = {"phase": "submitting", "tx": tx_id, "model": model}
        if task["type"] == "video":
            if not supports_video_duration(model, duration) or (
                retry and bound_video_duration(params) != duration
            ):
                raise ValueError("Invalid video dispatch duration")
            marker["duration_seconds"] = duration
        _protect_debit(tx, task, tx_id)
        params[KEY] = marker
        return _update(tx, task, request_params=params, model_id=model,
                       credit_transaction_id=tx_id, error_message=None,
                       started_at=datetime.now(timezone.utc).isoformat())


def _finish(db, task, phase, external=None):
    params = dict(task["request_params"])
    params[KEY] = dict(params[KEY], phase=phase)
    if external:
        params[KEY]["receipt"] = external
    return _update(db, task, request_params=params,
                   external_task_id=external if phase == "accepted" else None,
                   error_message="供应商受理待核对，禁止重发" if phase == "uncertain" else None)


def _hold(db, task, external=None):
    """Never overwrite a concurrent winner or turn a lost ACK into a new POST."""
    local_id = task["id"]
    try:
        current = _task(db, local_id)
        if (current["credit_transaction_id"] == task["credit_transaction_id"]
                and current["model_id"] == task["model_id"]):
            if external and current["external_task_id"] == external:
                return external
            if current["version"] == task["version"] and not current["external_task_id"]:
                _finish(db, task, "uncertain", external)
    except Exception as error:
        # The persisted submitting marker is itself a hold, including after restart.
        logger.critical("Media receipt persistence unavailable | id={} error={}",
                        local_id, type(error).__name__)
    logger.warning("Media acceptance requires reconciliation | id={} receipt_known={}",
                   local_id, bool(external))
    return task["client_task_id"]


def fail_unsubmitted(db, local_id, error):
    """Never let a late rejection overwrite in-flight or accepted media."""
    current = _task(db, local_id)
    marker = current["request_params"].get(KEY)
    if (current["status"] != "pending" or current["external_task_id"]
            or (marker and (marker["phase"] != "rejected"
                            or marker["tx"] != current["credit_transaction_id"]))):
        logger.warning("Unconfirmed dispatch preserved | id={}", local_id)
        return
    _update(db, current, status="failed", error_message=str(error),
            completed_at=datetime.now(timezone.utc).isoformat())


async def submit_once(db, adapter, kwargs, local_id, model, tx_id, *, retry=False):
    """Return a subscription handle; only definite pre-send/rejection errors escape."""
    from services.adapters.kie.client import KieSubmissionUncertainError

    if adapter.provider != ModelProvider.KIE or kwargs.get("wait_for_result") is not False:
        raise ValueError("Unsupported legacy dispatch")
    try:
        task = _reserve(db, local_id, model, tx_id, retry, kwargs.get("duration_seconds"))
    except Exception:
        # A stale owner must not refund the debit of a competing dispatch.
        if not retry:
            current = _task(db, local_id)
            if (current["credit_transaction_id"] != tx_id or current["external_task_id"]
                    or current["request_params"].get(KEY)):
                logger.warning("Dispatch already claimed | id={}", local_id)
                return current["client_task_id"]
        raise
    try:
        require_database_ready()
        result = await adapter.generate(**kwargs, _legacy_single_submit=True)
    except asyncio.CancelledError:
        _hold(db, task)
        raise
    except (KieSubmissionUncertainError, TimeoutError, ConnectionError):
        return _hold(db, task)
    except Exception:
        # Single-submit adapters report post-send ambiguity separately.
        try:
            _finish(db, task, "rejected")
        except Exception:
            return _hold(db, task)
        raise

    try:
        order = result.task_id
        if not valid_new_order(task, order, task["request_params"]):
            return _hold(db, task)
    except Exception:
        return _hold(db, task)
    try:
        _finish(db, task, "accepted", order)
    except Exception:
        return _hold(db, task, order)
    return order


async def close_adapter(adapter):
    # Closing a transport cannot change an already recorded provider outcome.
    try:
        await adapter.close()
    except Exception as error:
        logger.warning("Media transport close failed | error={}", type(error).__name__)


def _reserve_async_retry(db, original, model, params, count, duration=None):
    # process_result has already claimed version + 1 under the completion lock.
    version = original["version"] + 1
    order = original["external_task_id"]
    tx_id = original["credit_transaction_id"]
    with db.transaction() as tx:
        current = _task(tx, original["id"])
        keys = ("id", "user_id", "org_id", "type", "model_id", "external_task_id",
                "credit_transaction_id", "credits_locked", "status", "client_task_id")
        if (not order or not tx_id or not current["org_id"] or current["version"] != version
                or current["status"] not in ("pending", "running")
                or any(current[k] != original[k] for k in keys)
                or current["request_params"] != params):
            raise RuntimeError("Async retry binding changed")
        previous = params.get(KEY)
        if previous is not None and (
            previous["phase"] != "accepted" or previous["tx"] != tx_id
            or previous["receipt"] != order or previous["model"] != current["model_id"]
        ):
            raise RuntimeError("Original acceptance unconfirmed")
        history = [*(previous or {}).get("prior_orders", []), order]
        updated = dict(params, model=model, _retry_count=count + 1,
                       _failed_models=[*params.get("_failed_models", []), current["model_id"]])
        updated[KEY] = dict(phase="submitting", tx=tx_id, model=model, prior_orders=history)
        if current["type"] == "video":
            if not supports_video_duration(model, duration) or bound_video_duration(params) != duration:
                raise ValueError("Async video duration mismatch")
            updated[KEY]["duration_seconds"] = duration
        _protect_debit(tx, current, tx_id)
        rows = (tx.table("tasks").update({
            "version": version + 1, "status": "pending", "model_id": model,
            "request_params": updated, "external_task_id": None,
            "error_message": None, "started_at": datetime.now(timezone.utc).isoformat(),
        }).eq("id", current["id"]).eq("version", version)
              .eq("org_id", current["org_id"]).eq("user_id", current["user_id"])
              .eq("status", current["status"]).eq("type", current["type"])
              .eq("model_id", current["model_id"]).eq("external_task_id", order)
              .eq("credit_transaction_id", tx_id).eq("credits_locked", current["credits_locked"])
              .execute().data)
        if len(rows) != 1:
            raise RuntimeError("Async retry lost ownership")
        return rows[0]


async def retry_bound_order(db, original, model, params, count, adapter, kwargs):
    """True consumes this event, including ambiguous delivery or ownership loss."""
    from services.adapters.kie.client import KieAPIError, KieSubmissionUncertainError

    task = _reserve_async_retry(db, original, model, params, count, kwargs.get("duration_seconds"))
    try:
        require_database_ready()
        result = await adapter.generate(**kwargs, _legacy_single_submit=True)
    except asyncio.CancelledError:
        _hold(db, task)
        raise
    except Exception as error:
        if (not isinstance(error, KieAPIError) or isinstance(error, KieSubmissionUncertainError)
                or not error.definitive_rejection):
            _hold(db, task)
            return True
        # Only a proven rejection may hand the OLD failure back to settlement.
        # CAS ambiguity propagates to the caller, which stops processing.
        updated = dict(task["request_params"], model=original["model_id"])
        updated[KEY] = dict(updated[KEY], phase="retry_rejected")
        _update(db, task, external_task_id=original["external_task_id"],
                model_id=original["model_id"], request_params=updated,
                status=original["status"], started_at=original.get("started_at") or task["started_at"])
        return False

    order = getattr(result, "task_id", None)
    if not valid_new_order(task, order, task["request_params"]):
        _hold(db, task)
        return True
    try:
        _finish(db, task, "accepted", order)
    except Exception:
        _hold(db, task, order)
    return True
