"""Host-only scheduled evidence. Never infer coverage from prompt text or invocation counts."""
from __future__ import annotations

import hashlib


def source_key(value: str) -> str:
    """Match exact identifiers without publishing workspace paths or search queries."""
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _source(value, *, kind="source", revision=None):
    key = source_key(value)
    item = dict(kind=kind, source=key, identity=key, fresh=True)
    if revision:
        item["revision"] = revision
    return item


def hosted_evidence(row, attempt):
    # builtin_outcome has already checked that the consumed offer had this
    # hosted capability, sanitized URLs, and dropped prior attempts.
    if (row.get("attempt_id") and row["attempt_id"] == getattr(attempt, "attempt_id", None)
            and row.get("tool_call_id") and row["status"] == "completed"
            and row["business_status"] == "success" and row["sources"]):
        row.update(attempt_verified=True, evidence=[_source(url) for url in row["sources"]])


def remember(pending, row, result):
    """Save only private host references until the final read, never model arguments."""
    from services.tools.result import ToolResult
    if (not isinstance(result, ToolResult) or row.get("dispatch") != "started"
            or row.get("business_status") != "success" or row.get("coverage") == "partial"
            or row.get("truncated") or row.get("has_more")
            or result.audit.get("tool_call_id") != row["tool_call_id"]):
        return
    meta = result.metadata
    if result.audit.get("source") == "web_search" and not meta.get("sources_truncated"):
        from services.adapters.dashscope.responses import public_sources
        sources = meta.get("sources")
        if isinstance(sources, list):
            urls = public_sources({"action": {"sources": sources}})
            if urls:
                row["evidence"] = [_source(item["url"]) for item in urls]
    refs = result.workspace_sources
    files = meta.get("generated_output_digests")
    if refs or files:
        pending.append((row, refs, files))


def _workspace_evidence(context, files, refs):
    from services.file_resources import _visible_sources, file_version
    visible, complete = _visible_sources(context, refs)
    if not complete:
        return []
    items = []
    for action, path, _ in visible:
        if action in {"list", "read"}:
            version = file_version(files.resolve_safe_path(path))
            items.append(_source(path, kind="read" if action == "read" else "source",
                                 revision=source_key(str(version))))
    return items


def _resolve(context, files, pending, outputs, output_files=None):
    from services.sandbox.output_receipts import validate_output
    for row, refs, stamps in pending:
        try:
            items = _workspace_evidence(context, files, refs) if refs else []
            if stamps:
                for payload in outputs:
                    item = validate_output(output_files or files, payload, stamps)
                    if item:
                        items.append(item)
            if items:
                row["evidence"] = items
        except (OSError, ValueError, TypeError):
            # Revoked, stale or malformed evidence cannot prove delivery.
            continue


async def verify_workspace(runtime, pending, outputs):
    if not pending:
        return
    from core.config import get_settings
    from services.file_executor import FileExecutor
    from services.workspace_coordination import finish_file_io, workspace_lock

    context = runtime.context()
    files = FileExecutor(get_settings().file_workspace_root, context.workspace_owner_id,
                         context.org_id, create_root=False)
    async with workspace_lock(files.workspace_root):
        view = getattr(getattr(runtime, "executor", None), "scheduled_workspace", None)
        output_files = None
        if view is not None:
            view.check()
            if view.preflight:
                output_files = FileExecutor(str(view.root), create_root=False)
        await finish_file_io(_resolve, context, files, pending, outputs, output_files)
