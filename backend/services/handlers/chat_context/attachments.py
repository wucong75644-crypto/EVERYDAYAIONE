"""Project current attachment facts without selecting a tool or granting access."""

import html
import json
from typing import Any, Dict, List, Optional

from loguru import logger


_DATA_EXTS = {".xlsx", ".xls", ".csv", ".tsv"}
_IMG_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
_PDF_EXTS = {".pdf"}
_WORD_EXTS = {".docx", ".doc"}
_PPT_EXTS = {".pptx", ".ppt"}
_TEXT_EXTS = {
    ".txt", ".md", ".json", ".yaml", ".yml", ".xml", ".log",
    ".py", ".js", ".ts", ".html", ".css", ".sql",
}

def _fmt_size(size: Any) -> str:
    if not size:
        return ""
    size = int(size)
    if size < 1024:
        return f"{size}B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f}KB"
    return f"{size / (1024 * 1024):.1f}MB"


def _esc(s: Any) -> str:
    return html.escape(str(s or ""), quote=False)


def _ext_of(name: str) -> str:
    return ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""


def attachment_status(name: str) -> str:
    ext = _ext_of(name)
    if ext in _IMG_EXTS:
        return "image"
    if ext in _DATA_EXTS:
        return "raw"
    if ext == ".parquet":
        return "parquet"
    if ext in _PDF_EXTS or ext in _WORD_EXTS or ext in _PPT_EXTS:
        return "doc"
    return "text" if ext in _TEXT_EXTS else "binary"


def current_derivatives(files, conversation_id):
    if not conversation_id or not files:
        return {}
    from services.agent.file_path_cache import get_file_cache

    try:
        cache = get_file_cache(conversation_id)
        return {path: derivative for item in files
                if (path := item.get("workspace_path"))
                and attachment_status(path) == "raw"
                and (derivative := cache.attachment_parquet(path))}
    except (OSError, ValueError):
        logger.warning("Attachment derivative unavailable")
        return {}


def format_current_attachment_refs(
    workspace_files: List[Dict[str, Any]],
    org_id: Optional[str] = None,
) -> str:
    """Bind this user's attachments to their message; tool rules stay in system.

    Only the current input supplies these paths. This projection neither searches
    historical files nor grants access; Runtime still validates every selector.
    """
    from services.agent.file_id import compute_fid

    refs = [
        {"file_id": compute_fid(org_id, f["workspace_path"]),
         "name": f.get("name") or f["workspace_path"],
         "path": f["workspace_path"]}
        for f in workspace_files if f.get("workspace_path")
    ]
    return "本条消息附件：\n" + json.dumps(refs, ensure_ascii=False) if refs else ""


def format_attachments(
    workspace_files: List[Dict[str, Any]],
    conversation_id: Optional[str] = None,
    org_id: Optional[str] = None,
    *,
    visible_image_ids: set[str] | None = None,
    derivatives: dict[str, tuple[str, str]] | None = None,
) -> str:
    """Describe references, verified derivatives and actual visual delivery."""
    if not workspace_files:
        return ""
    if derivatives is None:
        derivatives = current_derivatives(workspace_files, conversation_id)

    lines: list[str] = ["", "", f"<attachments count=\"{len(workspace_files)}\">"]

    for f in workspace_files:
        raw_name = f.get("name") or f.get("workspace_path", "")
        name = _esc(raw_name)
        wp = f.get("workspace_path") or ""
        size_str = _fmt_size(f.get("size"))
        ext = _ext_of(raw_name)

        status = attachment_status(raw_name)
        parquet_rel = derivatives[wp][0] if status == "raw" and wp in derivatives else None
        if parquet_rel:
            status = "analyzed"

        lines.append("  <file>")
        file_id = None
        if wp:
            from services.agent.file_id import compute_fid
            file_id = compute_fid(org_id, wp)
            lines.append(f"    <id>{file_id}</id>")
        lines.append(f"    <name>{name}</name>")
        if wp:
            lines.append(f"    <path>{_esc(wp)}</path>")
        if size_str:
            lines.append(f"    <size>{size_str}</size>")
        if ext in _IMG_EXTS:
            w, h = f.get("width"), f.get("height")
            if w and h:
                lines.append(f"    <dimensions>{int(w)}×{int(h)}</dimensions>")
        if parquet_rel:
            lines.append(f"    <parquet>{_esc(parquet_rel)}</parquet>")
        lines.append(f"    <status>{status}</status>")
        if status == "image" and visible_image_ids is not None:
            visible = "true" if file_id in visible_image_ids else "false"
            lines.append(f"    <visually_present>{visible}</visually_present>")
        lines.append("  </file>")

    lines.append("</attachments>")
    lines.append("id 是本条附件的 file_id，path 是工作区相对路径。附件记录不代表已读取内容或取得操作权限。")
    return "\n".join(lines)


def _fmt_size_long(size: Any) -> str:
    if not size:
        return ""
    size = int(size)
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def build_workspace_prompt(
    workspace_files: List[Dict[str, Any]],
    conversation_id: Optional[str] = None,
    org_id: Optional[str] = None,
    *, derivatives: dict[str, tuple[str, str]] | None = None,
) -> str:
    """Summarize the same current attachments without prescribing operations."""
    if not workspace_files:
        return ""
    if derivatives is None:
        derivatives = current_derivatives(workspace_files, conversation_id)

    from services.agent.file_id import compute_fid

    lines: list[str] = [f"用户当前消息附加了 {len(workspace_files)} 个文件："]
    for f in workspace_files:
        raw_name = f.get("name") or f.get("workspace_path", "")
        wp = f.get("workspace_path") or ""
        size_str = _fmt_size_long(f.get("size"))
        ext = _ext_of(raw_name)
        fid_prefix = f"[{compute_fid(org_id, wp)}] " if wp else ""

        if ext in _IMG_EXTS:
            kind = "图片"
        elif ext in _DATA_EXTS:
            kind = "数据文件（已分析，存在同版派生文件）" if wp in derivatives else "数据文件"
        elif ext == ".parquet":
            kind = "Parquet 数据"
        elif ext in _PDF_EXTS or ext in _WORD_EXTS or ext in _PPT_EXTS:
            kind = "文档"
        elif ext in _TEXT_EXTS:
            kind = "文本文件"
        else:
            kind = "未知类型"

        size_suffix = f" ({size_str})" if size_str else ""
        lines.append(f"  - {fid_prefix}{raw_name}{size_suffix} — {kind}")

    return "\n".join(lines)

def bind_derivatives(message, xml, derivatives):
    """Keep only version proof and the generated suffix boundary in the checkpoint."""
    from services.task_execution.reducer import digest
    message['_attachment_versions'] = {
        'length': len(xml), 'digest': digest(xml),
        'files': {path: version for path, (_, version) in derivatives.items()},
    }


def project_derivatives(messages, context, conversation_id):
    """Enrich only the authenticated suffix of a wire copy. The base contains no derived paths."""
    from services.task_execution.reducer import digest
    from services.tools.resource_access import ResourceAccessBoundary
    from services.agent.file_path_cache import get_file_cache

    for index, original in enumerate(messages):
        if '_attachment_versions' not in original:
            continue
        message = messages[index] = dict(original)
        proof = message.pop('_attachment_versions')
        if not context or not context.resource_access or not isinstance(proof, dict):
            continue
        content = message['content']
        text = content[0].get('text') if isinstance(content, list) and content else content
        length = proof.get('length')
        if not isinstance(text, str) or type(length) is not int or not 0 < length <= len(text):
            continue
        suffix = text[-length:]
        if digest(suffix) != proof.get('digest') or not isinstance(proof.get('files'), dict):
            continue
        boundary = ResourceAccessBoundary.from_dict(context.resource_access)
        # A file grant does not make the conversation's shared staging readable.
        if not boundary.can_read_workspace:
            continue
        cache = get_file_cache(conversation_id)
        parts = suffix.split('  <file>')
        for i, block in enumerate(parts[1:], 1):
            if '<status>raw</status>' not in block:
                continue
            path = html.unescape(block.partition('<path>')[2].partition('</path>')[0])
            if not path or path not in proof['files'] or not boundary.permits('read', path):
                continue
            current = cache.attachment_parquet(path)
            if current and current[1] == proof['files'][path]:
                parts[i] = block.replace('<status>raw</status>',
                    f'<parquet>{_esc(current[0])}</parquet>\n    <status>analyzed</status>')
        projected = text[:-length] + '  <file>'.join(parts)
        message['content'] = ([dict(content[0], text=projected), *content[1:]]
                              if isinstance(content, list) else projected)


def refresh_legacy_attachments(messages, original_text, files, org_id):
    """Rebuild only a legacy replay block tied to this input and its ordered references."""
    from services.agent.file_id import compute_fid
    from services.handlers.chat_context.content_extractors import strip_attachments_xml

    if not files or not isinstance(original_text, str):
        return
    for index in reversed(range(len(messages))):
        message = messages[index]
        role = message.get('role')
        if role not in ('user', 'system'):
            continue
        content = message.get('content')
        text = content[0].get('text') if isinstance(content, list) and content and isinstance(content[0], dict) else content
        prefix = original_text + '\n\n' if role == 'user' else ''
        if not isinstance(text, str) or not text.startswith(prefix + f'<attachments count="{len(files)}">\n'):
            continue
        suffix = text[len(prefix):]
        xml, footer, _ = suffix.partition('</attachments>\n\n【附件使用规则】\n- 调工具(')
        blocks = xml.split('  <file>\n')[1:]
        if not footer or len(blocks) != len(files) or not suffix.endswith('不要重复 file_analyze'):
            continue
        for item, block in zip(files, blocks):
            path = item.get('workspace_path')
            if (not path or f'<id>{compute_fid(org_id, path)}</id>' not in block
                    or f'<path>{_esc(path)}</path>' not in block or '<action>' not in block):
                break
        else:
            fresh = format_attachments(files, org_id=org_id, derivatives={}).strip()
            projected = strip_attachments_xml(text, generated_suffix=suffix) + fresh
            message['content'] = ([dict(content[0], text=projected), *content[1:]]
                                  if isinstance(content, list) else projected)
            # The host renders the workspace before history. Only replace the
            # exact ordered list for the same proven XML, never a user's copy.
            neutral = build_workspace_prompt(files, org_id=org_id, derivatives={})
            for earlier in messages[:index]:
                if earlier.get('role') != 'system':
                    break
                old = earlier.get('content')
                if not isinstance(old, str):
                    continue
                normalized = old.replace(' — 数据文件（已分析）', ' — 数据文件').replace(
                    ' — 数据文件（待治理）', ' — 数据文件')
                if normalized == neutral:
                    earlier['content'] = neutral
                    break
            return
