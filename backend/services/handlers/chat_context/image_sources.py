"""Image discovery metadata, using existing file/message identities only.

This module performs no resource grants, paid IO or implicit reference selection.
Legacy rows are read exclusively from the claim's immutable private catalog.
"""
from copy import deepcopy
import json

from services.agent.file_id import compute_fid

SOURCE_KEY = "_image_sources_v1"
MAX_SOURCE_BYTES = 128000


def content_parts(content):
    if isinstance(content, str):
        try:
            parsed = json.loads(content)
        except (ValueError, TypeError):
            parsed = None
        # Older closed messages can contain raw text, including JSON-looking
        # prose. Keep it as text; never turn an object into an image locator.
        return parsed if isinstance(parsed, list) else [{'type': 'text', 'text': content}]
    return content if isinstance(content, list) else []


def image_sources(row, org_id=None, visible_indices=()):
    result = []
    for index, part in enumerate(content_parts(row.get("content"))):
        if not isinstance(part, dict) or part.get("type") != "image":
            continue
        path = part.get("workspace_path")
        available = bool(path) and not part.get("failed")
        from services.image_provenance import kind
        provenance = kind(part, row.get('role'))
        source = {'generated_result': 'generated', 'user_upload': 'uploaded'}.get(provenance, provenance)
        # Client origin hints are not assertions about another message/asset.
        if row.get("role") == "user" and part.get("source_message_id"):
            source = "quoted_pending_verification"
        item = {"name": str(part.get("name") or "图片"), "source": source,
                'provenance': provenance,
                "image_index": len(result) + 1,
                "available": available, "visually_present": index in visible_indices}
        if part.get('source_message_id') is not None and row.get('role') == 'assistant':
            item['original_reference'] = {'message_id': part['source_message_id'],
                                          'content_index': part.get('source_content_index')}
        if row.get("id"):
            item.update(message_id=str(row["id"]), content_index=index)
        if available:
            item["file_id"] = compute_fid(org_id, path)
            if row.get("id"):
                item["reference"] = {"message_id": str(row["id"]), "content_index": index}
            else:
                item["reference"] = {"file_id": item["file_id"]}
        else:
            item["unavailable_reason"] = "IMAGE_FAILED" if part.get("failed") else "IMAGE_ORIGINAL_UNAVAILABLE"
        if row.get("role") == "assistant":
            generation = row.get("generation_params") or {}
            if isinstance(generation, dict) and generation.get("origin") == "chat_image":
                if generation.get("task_id"):
                    item["task_id"] = str(generation["task_id"])
                # Submission metadata is frozen at acceptance; a completed
                # message with a real output is no longer queued for generation.
                if row.get("status") == "completed" and available:
                    item["submission_state"] = "published"
                elif generation.get("submission_state"):
                    item["submission_state"] = generation["submission_state"]
            for key in ("task_id", "asset_id"):
                if part.get(key):
                    item[key] = part[key]
        result.append(item)
    return result


def model_image_sources(sources):
    # Quoted provenance may point outside this conversation. Only the verified
    # current message reference is selectable.
    return [{key: value for key, value in source.items()
             if key not in {'quoted_message_id', 'quoted_content_index', 'quoted_task_id'}}
            for source in sources]


def format_image_sources(sources, *, include_size_guidance=True):
    if not sources:
        return ""
    from services.handlers.image_size_requirements import SIZE_GUIDANCE
    return ("对话图片定位（不是自动选定的生图参考）。只写文字时，后台会记录本轮原图。"
            "image_index是所属消息中的图片序号，content_index是执行引用位置。实际用图时复制reference；"
            "visually_present=false 仅为来源元数据。canvas 是原图画布，输出规格在执行时确定。"
            + (SIZE_GUIDANCE if include_size_guidance else "") + "\n"
            + json.dumps(model_image_sources(sources), ensure_ascii=False))


def legacy_catalog(parent):
    catalog = (parent.get("request_params") or {}).get(SOURCE_KEY)
    if catalog is None:
        return []  # Pre-migration tasks retain their former strict boundary.
    expected = {"task_id": str(parent["id"]), "conversation_id": str(parent["conversation_id"]),
                "input_message_id": str(parent["input_message_id"]), "org_id": parent.get("org_id"),
                "user_id": str(parent["user_id"]), "base_revision": parent["base_context_revision"]}
    if (not isinstance(catalog, dict) or catalog.get("version") != 1
            or any(catalog.get(key) != value for key, value in expected.items())
            or not isinstance(catalog.get("messages"), list)
            or len(json.dumps(catalog, ensure_ascii=False).encode()) > MAX_SOURCE_BYTES):
        raise ValueError("IMAGE_SOURCE_CATALOG_INVALID")
    return deepcopy(catalog["messages"])


def same_legacy_message(row, frozen):
    # Whole original content is frozen, including exact prompts and origin hints.
    return all(row.get(key) == frozen.get(key) for key in
               ("id", "conversation_id", "org_id", "role", "status", "message_kind")) and (
               row.get("context_revision") is None and
               content_parts(row.get("content")) == content_parts(frozen.get("content")))


def legacy_source_notice(db, rows, conversation_id, org_id, owner_id=None):
    sources = []
    for frozen in rows:
        row = db.table("messages").select(
            "id,conversation_id,org_id,role,status,message_kind,context_revision,content"
        ).eq("id", frozen["id"]).maybe_single().execute().data
        if (not row or row.get("conversation_id") != conversation_id or row.get("org_id") != org_id
                or not same_legacy_message(row, frozen)):
            sources.append({"message_id": frozen["id"], "available": False,
                            "unavailable_reason": "IMAGE_SOURCE_MESSAGE_CHANGED"})
        else:
            sources.extend(discovered_image_sources(row, db, org_id=org_id, owner_id=owner_id) if owner_id else image_sources(row, org_id))
    # Only the model display is bounded. The exact reader retains the entire
    # immutable claim catalog; never silently truncate the authoritative set.
    shown = sources[-20:]
    text = format_image_sources(shown)
    if len(shown) != len(sources):
        text += "\n旧图片来源较多，本轮只展示最后20个来源。"
    return text


def registered_original(db, part, *, org_id, owner_id, scope="user"):
    """Resolve URL-only images through existing canonical assets, never download."""
    if part.get("workspace_path"):
        return part["workspace_path"], None
    url = part.get("original_url") or part.get("download_url") or part.get("url")
    if not url:
        return None, None
    from services.assets.asset_identity import resolve_asset_identity, AssetIdentityError
    try:
        identity = resolve_asset_identity(original_url=url, workspace_path=None,
            org_id=org_id, storage_scope=scope, storage_owner_key=owner_id)
    except AssetIdentityError:
        return None, None
    rows = db.table("user_assets").select("*").eq("org_id", org_id).eq(
        "storage_owner_key", owner_id).eq("storage_scope", scope).eq("status", "ready").eq(
        "media_type", "image").eq("storage_provider", identity.storage_provider).eq(
        "storage_key", identity.storage_key).limit(2).execute().data or []
    if len(rows) != 1 or not rows[0].get("workspace_path"):
        return None, None
    asset = rows[0]
    # Recheck scopes independently of the query implementation and RLS.
    if (asset.get("org_id") != org_id or asset.get("storage_owner_key") != owner_id
            or asset.get("storage_scope") != scope or asset.get("status") != "ready"
            or asset.get("media_type") != "image"):
        return None, None
    return asset["workspace_path"], asset


def discovered_image_sources(row, db, *, org_id, owner_id, scope="user", visible_indices=(), include_dimensions=True):
    """Shared display of registered originals; no untrusted upstream assertions."""
    sources = image_sources(row, org_id, visible_indices)
    if not sources:
        return sources
    parts = content_parts(row.get("content"))
    indices = [index for index, part in enumerate(parts) if isinstance(part, dict) and part.get("type") == "image"]
    paths = {}
    for index, item in zip(indices, sources):
        part = parts[index]
        path, asset = registered_original(db, part, org_id=org_id, owner_id=owner_id, scope=scope)
        if path and not part.get("failed"):
            file_id = compute_fid(org_id, path)
            item.update(available=True, file_id=file_id,
                        reference={"message_id": str(row["id"]), "content_index": index} if row.get("id") else {"file_id": file_id})
            paths[index] = path
            item.pop("unavailable_reason", None)
        if asset:
            item["asset_id"] = str(asset["id"])
        if row.get("role") == "user" and (part.get("source_message_id") or part.get("asset_id")):
            origin = {}
            try:
                validate_quoted_source(db, part, origin, org_id=org_id, owner_id=owner_id,
                    scope=scope, conversation_id=row.get("conversation_id"))
            except (ValueError, PermissionError):
                item.update(available=False, unavailable_reason="IMAGE_QUOTED_SOURCE_DENIED")
                item.pop("file_id", None)
                item.pop("reference", None)
            else:
                item.update({key: value for key, value in origin.items() if key != "source_content_sha256"})
    if not include_dimensions or not paths:
        return sources
    from services.handlers.image_dimensions import read_image_dimensions
    from services.file_executor import FileExecutor
    from core.config import get_settings
    files = FileExecutor(get_settings().file_workspace_root, owner_id, org_id, create_root=False)
    for index, item in zip(indices, sources):
        if not item.get("available") or index not in paths:
            continue
        path = paths[index]
        try:
            facts = read_image_dimensions(files.resolve_safe_path(path))
            item["canvas"] = facts
        except (OSError, ValueError, PermissionError):
            item["canvas_unavailable_reason"] = "IMAGE_DIMENSIONS_UNAVAILABLE"
    return sources


def validate_quoted_source(db, part, source, *, org_id, owner_id, scope, conversation_id, files=None):
    """Verify client origin hints against real same-scope source rows."""
    selected_path, _ = registered_original(db, part, org_id=org_id, owner_id=owner_id, scope=scope)
    if part.get("source_message_id"):
        origin = db.table("messages").select(
            "id,conversation_id,org_id,content,status,role,message_kind"
        ).eq("id", part["source_message_id"]).maybe_single().execute().data
        if origin is None:
            # A selected attachment is a workspace resource; its old message
            # is optional provenance, never a grant to another workspace.
            if scope != "user" or not owner_id or not selected_path:
                raise PermissionError("IMAGE_QUOTED_SOURCE_DENIED")
            if files is None:
                from services.file_executor import FileExecutor
                from core.config import get_settings
                files = FileExecutor(get_settings().file_workspace_root, owner_id, org_id, create_root=False)
            path = files.guarded(selected_path) if hasattr(files, "guarded") else files.resolve_safe_path(selected_path)
            from PIL import Image
            try:
                with Image.open(path) as image:
                    image.verify()
            except (OSError, ValueError) as error:
                raise ValueError("IMAGE_ORIGINAL_UNAVAILABLE") from error
        else:
            index = part.get("source_content_index")
            parts = content_parts(origin.get("content")) if isinstance(origin, dict) else []
            if (not origin or not origin.get("conversation_id")
                    or origin.get("org_id") != org_id
                    or origin.get("status") not in {"completed", "interrupted"}
                    or origin.get("message_kind", "conversation") != "conversation"
                    or type(index) is not int or not 0 <= index < len(parts)):
                raise PermissionError("IMAGE_QUOTED_SOURCE_DENIED")
            if origin["conversation_id"] != conversation_id:
                # Existing quote attachments select the current message's file;
                # their origin can be another private chat in this same workspace.
                # Match the ordinary conversation owner's scope, never widen a
                # model selector to arbitrary messages in that other chat.
                origin_conversation = db.table("conversations").select(
                    "id,user_id,org_id,scope_type"
                ).eq("id", origin["conversation_id"]).eq("user_id", owner_id).maybe_single().execute().data
                if (scope != "user" or not origin_conversation
                        or origin_conversation.get("user_id") != owner_id
                        or origin_conversation.get("org_id") != org_id
                        or origin_conversation.get("scope_type") != "user"):
                    raise PermissionError("IMAGE_QUOTED_SOURCE_DENIED")
            original = parts[index]
            if not isinstance(original, dict) or original.get("type") != "image" or original.get("failed"):
                raise ValueError("IMAGE_QUOTED_SOURCE_CHANGED")
            original_path, _ = registered_original(db, original, org_id=org_id, owner_id=owner_id, scope=scope)
            if (not selected_path or original_path != selected_path
                    or (original.get("asset_id") and part.get("asset_id")
                        and original["asset_id"] != part["asset_id"])):
                raise ValueError("IMAGE_QUOTED_SOURCE_CHANGED")
            source.update(source="quoted", quoted_message_id=str(origin["id"]), quoted_content_index=index)
            if part.get("source_task_id"):
                task = db.table("tasks").select("id,user_id,org_id,conversation_id,type,status,assistant_message_id").eq("id", part["source_task_id"]).maybe_single().execute().data
                if (not task or task.get("user_id") != owner_id or task.get("org_id") != org_id
                        or task.get("conversation_id") != origin["conversation_id"] or task.get("type") != "image"
                        or task.get("status") != "completed" or str(task.get("assistant_message_id")) != str(origin["id"])):
                    raise ValueError("IMAGE_QUOTED_SOURCE_CHANGED")
                source["quoted_task_id"] = str(task["id"])
    if part.get("asset_id"):
        asset = db.table("user_assets").select("*").eq("id", part["asset_id"]).maybe_single().execute().data
        if (not asset or asset.get("org_id") != org_id
                or asset.get("storage_owner_key") != owner_id
                or asset.get("storage_scope") != scope
                or not selected_path or asset.get("workspace_path") != selected_path
                or asset.get("status") != "ready" or asset.get("media_type") != "image"):
            raise PermissionError("IMAGE_ASSET_DENIED")
        source["source_asset_id"] = str(asset["id"])
        source["source_content_sha256"] = asset.get("content_sha256")


