"""A bounded index of the original file_search rows. Never resolve by display text."""

from collections import Counter
import json
import re
from pathlib import Path

from services.agent.file_id import FID_PATTERN, compute_fid, is_valid_fid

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
        from schemas.multimodal import FileReadResult
        if isinstance(raw, FileReadResult):
            summary = raw._file_listing_archive
        else:
            metadata = getattr(raw, "metadata", None)
            summary = metadata.get("file_listing_archive") if isinstance(metadata, dict) else None
        if isinstance(summary, str) and len(summary) <= _MAX_CHARS and summary.startswith("[已归档] file_search "):
            return {"_file_listing_archive": summary}
    return {}


# Keep only signed locators. The assistant's prose, row order, filenames and
# preview text never supply authorization or a mapping from numbers to files.
def retain_listing(message, blocks):
    from services.tools.resource_access import listing_references

    references = {}
    for block in reversed(blocks):
        facts = block.get('business_facts') if isinstance(block, dict) else None
        if (not isinstance(block, dict) or block.get('type') != 'tool_step'
                or block.get('tool_name') != 'file_search' or block.get('status') != 'completed'
                or not block.get('tool_call_id') or (isinstance(facts, dict) and facts.get('restricted'))):
            continue
        output = block.get('output')
        if not isinstance(output, str):
            continue
        for ref in listing_references(output):
            references[ref] = None
            if len(references) >= 200:
                break
        if len(references) >= 200:
            break
    if references:
        sources = {'list': list(references)}
        # Preserve only exact identifiers in displayed table cells. Row numbers
        # are presentation facts; they never select a file or grant authority.
        tables = []
        for table in blocks:
            if not isinstance(table, dict) or table.get('type') != 'table':
                continue
            rows, columns = table.get('rows'), table.get('columns')
            if not isinstance(rows, list) or not isinstance(columns, list):
                continue
            positions = {}
            for number, row in enumerate(rows[:200], 1):
                if not isinstance(row, dict):
                    continue
                ids = {row[c] for c in columns if isinstance(c, str)
                       and isinstance(row.get(c), str) and is_valid_fid(row[c])}
                if len(ids) == 1:
                    positions[number] = ids.pop()
            tables.append(positions)
        if any(tables):
            sources['tables'] = tables
        message['_workspace_sources'] = sources


# Fixed host contract, kept separate from untrusted filenames and older replies.
HISTORY_USAGE = (
    '文件索引仅用于定位，既不是文件内容，也不是本轮执行回执。'
    '用户按序号选文件时，依据可见清单中该行的 file_id。display_table_row 表示[表序号,行位置]。'
    '若没有该行或对应关系不唯一，请先询问用户，不要把批号、文件名或搜索位置当作展示序号。'
    '按 file_id 在索引中查同一行的完整相对路径 path 和表格参数 read_call。'
    '沙盒读取指定表格时，可将 read_call 原样传给 file_analyze，再用 code_execute 读取回执中的数据路径。'
    '若本轮获准直接读取原件，code_execute 可原样使用该行 path，无需再查目录。'
    '用批号或缩写拼路径、用通配符取首个匹配项都可能读错文件。'
    'emit_table 仅在沙盒代码内使用。需要实际读取时先调用工具，收到读取结果后才能报告数据。'
)

# Match only the existing locator protocol. Never infer names or user intent.
_FILE_LABEL = re.compile(r'(?<![a-zA-Z0-9_])' + FID_PATTERN.strip('^$') + r'(?![a-zA-Z0-9_])')


def _display_labels(text):
    """Read explicit cells in the advertised number | label | file_id format.

    Never inspect a user request, infer an ordinal from prose, or resolve a
    file by name. Duplicate or incomplete rows cannot supply a unique key.
    """
    result = {}
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.strip().strip('|').split('|')]
        if len(cells) < 2 or not re.fullmatch(r'[1-9][0-9]{0,5}', cells[0]):
            continue
        label = cells[0]
        valid = (len(cells) >= 3 and is_valid_fid(cells[-1])
                 and not any(is_valid_fid(cell) for cell in cells[1:-1]))
        result[label] = cells[-1] if valid and label not in result else None
    return result


def project_listing(message, context, display_calls):
    """Produce an attempt-local index; do not replay the previous tool content."""
    from services.file_resources import _visible_sources
    from services.tools.resource_access import public_receipt

    public = public_receipt(message)
    content = public.get('content')
    if context is None or not isinstance(content, str):
        return public
    if (message.get('_workspace_requires_boundary')
            and (getattr(context, 'resource_access', None) or {}).get('source') == 'interactive_workspace'):
        return public
    sources = message.get('_workspace_sources')
    if not isinstance(sources, dict) or not isinstance(sources.get('list'), list):
        return public
    visible, complete = _visible_sources(context, {'list': sources['list'][:200]})
    if not visible:
        return public
    # Only expose the compact selector. Full signed versions stay in the
    # original checkpoint for the runtime, never in an assistant's reply.
    rows = []
    included_calls = {}
    remaining = 12000
    positions = {}
    for table, cells in enumerate(sources.get('tables', ()), 1):
        for number, fid in cells.items():
            positions.setdefault(fid, []).append((table, int(number)))
    # Intersect *already verified* IDs with the labels the assistant chose
    # to display. This only limits context, never selects or authorizes a file.
    candidates = [(compute_fid(context.org_id, path), path) for _, path, _ in visible]
    # Keep the order of the model's explicit labels, never the filesystem
    # order. No display number is inferred from an index or a filename.
    labels = dict.fromkeys(_FILE_LABEL.findall(content))
    labels.update(positions)
    by_label = {}
    for fid, path in candidates:
        by_label.setdefault(fid, []).append(path)
    shown = [(fid, path) for fid in labels for path in by_label.get(fid, ())]
    from config.file_call_contract import file_analyze_arguments
    from services.agent.file_tool_mixin import FileToolMixin
    for fid, path in (shown if labels else candidates):
        item = dict(file_id=fid, path=path)
        if Path(path).suffix.lower() in FileToolMixin._ANALYZE_EXTENSIONS:
            item['read_call'] = file_analyze_arguments(file_id=fid)
        if fid in positions:
            item['display_table_row'] = positions[fid]
        row = json.dumps(item, ensure_ascii=False, separators=(',', ':'))
        if len(row) + 1 > remaining:
            complete = False
            continue
        rows.append(row)
        if 'read_call' in item and len(by_label[fid]) == 1:
            included_calls[fid] = item['read_call']
        remaining -= len(row) + 1
    if rows:
        # Only validated short IDs and explicit numeric cells can reach the
        # host contract. No arbitrary filenames or model prose are promoted.
        for label, fid in _display_labels(content).items():
            if fid in included_calls:
                display_calls[label] = included_calls[fid]
        note = f'工作区文件索引（数据）：展示的可核验文件编号共 {len(rows)} 个。'
        if not complete or len(rows) < len(candidates):
            note += '目录仅含部分可核验条目。'
        public['content'] = content + '\n\n' + note + '\n' + '\n'.join(rows)
    return public
