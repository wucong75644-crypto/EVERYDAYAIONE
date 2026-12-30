"""A bounded index of the original file_search rows. Never resolve by display text."""

from collections import Counter
import json
from pathlib import Path

# Leave room for the request, call identities and host facts. Never trim a signed value.
_MAX_CHARS = 800
_MISSING = "未保留的条目请用户重新选择，不按名称或新列表序号代选。"


def listing_index(rows, total, *, scope, truncated):
    """Rows are (original ordinal, relative path, signed reference), excluding directories."""
    counts = Counter(Path(path).name for _, path, _ in rows)
    # Keep disambiguation pairs ahead of unrelated rows. Display in original order.
    candidates = sorted(rows, key=lambda row: counts[Path(row[1]).name] == 1)
    header = f"[已归档] file_search 范围 {scope}，原列表 {total} 项。"
    if truncated:
        header += "原结果已截断，仍有未返回项。"
    room = _MAX_CHARS - len(header) - len(_MISSING) - 2
    selected = []
    for position, path, ref in candidates:
        label = json.dumps(path, ensure_ascii=False)
        line = f"第{position}项 {label}\nresource_ref: {ref}"
        if len(line) + 1 <= room:
            selected.append((position, line))
            room -= len(line) + 1
    lines = [header, *(line for _, line in sorted(selected))]
    if len(selected) < total:
        lines.append(_MISSING)
    return "\n".join(lines)


def archive_field(name, raw):
    """Only file_search can supply the private archive projection."""
    if name == "file_search":
        metadata = getattr(raw, "metadata", None)
        summary = metadata.get("file_listing_archive") if isinstance(metadata, dict) else None
        if isinstance(summary, str) and len(summary) <= _MAX_CHARS and summary.startswith("[已归档] file_search "):
            return {"_file_listing_archive": summary}
    return {}
