"""Completed-turn outcomes projected from existing blocks, independently of text.

This is a model-history view, not a new persisted format or a source of resource
authorization. Never replay old tool arguments/code or infer mutable form state.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from datetime import datetime
from typing import Any, get_args

from schemas.tool_facts import BusinessStatus
from services.public_tool_steps import public_blocks
from utils.time_context import CN_TZ

from .content_extractors import extract_text_from_content
from ..tool_digest import STATE_LABELS, observed_state, step_state

TOOL_HISTORY_SCOPE = ('序号只在所属消息内有效。跨轮同名工具按已给的回执分开核对，不混用失败记录；'
                      '指代冲突时分轮说明或澄清。')

_OUTCOMES_MARKER = "[历史交付与工具状态：仅记录已发生的事实]"


def archived_outcome_content(content: Any) -> str | None:
    """Retain deterministic delivery facts when the prose is budgeted away."""
    if not isinstance(content, str):
        return None
    if content.startswith(_OUTCOMES_MARKER + "\n"):
        facts = content
    elif "\n" + _OUTCOMES_MARKER + "\n" in content:
        facts = _OUTCOMES_MARKER + content.rsplit(_OUTCOMES_MARKER, 1)[1]
    else:
        return None
    return "[已归档]\n" + facts


def content_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except (ValueError, TypeError):
            return []
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _fields(block: dict, *names: str) -> dict:
    return {name: block[name] for name in names
            if isinstance(block.get(name), str) and block[name]}


def completed_steps(content: Any):
    return Counter((b.get("tool_name"), b.get("tool_call_id")) for b in content_blocks(content)
                   if b.get("type") == "tool_step" and b.get("status") in {"completed", "error", "cancelled"})


def _receipts(digest):
    # Only refinements from a matched host receipt can qualify a visible step.
    receipts = {}
    if isinstance(digest, dict) and digest.get('version') == 2:
        for item in digest['tools'] if isinstance(digest.get('tools'), list) else ():
            if (isinstance(item, dict) and isinstance(item.get('call_id'), str)
                    and isinstance(item.get('name'), str) and isinstance(item.get('state'), str)
                    and item['state'] in STATE_LABELS):
                key = item['name'], item['call_id']
                receipts[key] = item.get('state') if key not in receipts else None
    return receipts


def _locator(row):
    locator = {}
    if row.get('id'):
        locator['message_id'] = str(row['id'])
    if type(row.get('context_revision')) is int:
        locator['context_revision'] = row['context_revision']
    created = row.get('created_at')
    if created:
        try:
            parsed = datetime.fromisoformat(str(created))
            if parsed.tzinfo is not None:
                locator['created_at'] = parsed.astimezone(CN_TZ).isoformat()
        except (OverflowError, ValueError):
            pass
    return locator


def _steps(content, digest):
    """Ordered terminal, visible attempts. Neither transport IDs nor names alone identify a step."""
    blocks = public_blocks([b for b in content_blocks(content) if b.get('type') == 'tool_step'])
    counts = Counter(b.get('tool_call_id') for b in blocks)
    unresolved = {}
    receipts = _receipts(digest)
    index = 0
    for block in blocks:
        if block.get('status') not in ('completed', 'error', 'cancelled'):
            continue
        index += 1
        key = block.get('tool_name'), block.get('tool_call_id')
        unique = counts[key[1]] == 1
        receipt = receipts.get(key) if unique else None
        state = observed_state(step_state(block), receipt)
        facts = {'step_index': index, 'state': state, 'business_status': 'unknown'}
        for field, value in zip(('tool_name', 'call_id'), key):
            if isinstance(value, str) and 0 < len(value) <= 300:
                facts[field] = value
        business = block.get('business_facts') or {}
        if business.get('restricted'):
            facts['state'] = 'unknown'
        else:
            elapsed = block.get('elapsed_ms')
            if type(elapsed) is int and elapsed >= 0:
                facts['elapsed_ms'] = elapsed
            if unique and 'call_id' in facts and 'tool_name' in facts:
                if block['status'] == 'error':
                    unresolved[key] = block
                elif state in ('returned', 'accepted'):
                    links = [previous for previous in block.get('resolves_tool_call_ids', ())
                             if (key[0], previous) in unresolved]
                    if block.get('resolution_kind') == 'arguments':
                        from services.public_tool_steps import is_argument_rejection
                        if (state == 'returned' and len(links) == 1
                                and is_argument_rejection(unresolved[key[0], links[0]])):
                            facts['resolution_kind'] = 'arguments'
                        else:
                            links = []
                    if links:
                        facts['resolves_tool_call_ids'] = links
                        for previous in links:
                            del unresolved[key[0], previous]
            status = business.get('business_status')
            if status in get_args(BusinessStatus) and (status != 'success' or state == 'returned'):
                facts['business_status'] = status
            for name in ('source_ref', 'artifact_ref'):
                ref = business.get(name)
                if isinstance(ref, str) and re.fullmatch('[0-9a-f]{32}', ref):
                    facts[name] = ref
            if business.get('coverage') in ('complete', 'partial', 'unknown'):
                facts['coverage'] = business['coverage']
            if business.get('has_more') is True or business.get('truncated') is True:
                facts['coverage'] = 'partial'
            if business.get('truncated') is True:
                facts['truncated'] = True
            if block.get('error_category'):
                facts['error_category'] = block['error_category']
                facts['diagnostic_scope'] = '仅有错误分类，无可查询的原始报错。不能据此确定具体原因。'
        yield facts


def _label(step):
    if step.get('resolution_kind') == 'arguments':
        return ('参数已纠正，覆盖范围未知' if step.get('coverage') != 'complete'
                else '参数已纠正，非最终交付证明')
    if step['business_status'] == 'success':
        return {'complete': '业务成功', 'partial': '业务成功，仅部分覆盖'}.get(
            step.get('coverage'), '业务成功，覆盖范围未知')
    return STATE_LABELS[step['state']]


def _overview(steps):
    counts = Counter(_label(step) for step in steps)
    return {'total': sum(counts.values()), 'counts': dict(counts)}


def tool_history_page(rows, *, selected, offset):
    limit = 20 if selected else 4
    groups = []
    for row in rows:
        if row.get('role') != 'assistant':
            continue
        params = row.get('generation_params')
        digest = params.get('tool_digest') if isinstance(params, dict) else None
        steps = list(_steps(row.get('content'), digest))
        group = dict(_locator(row), overview=_overview(steps), steps=steps[offset:offset + limit],
                     has_more=len(steps) > offset + limit)
        if not selected:
            group['recency_rank'] = len(groups) + 1
        if group['has_more']:
            group['next_step_offset'] = offset + limit
        groups.append(group)
    order = ('仅查询指定助手消息。与已有记录按 context_revision 比较，数值越大越新。' if selected else
             '按 context_revision 从大到小排列。recency_rank=1 是本次范围内最近的助手消息，后续组更早。'
             '最近不代表用户所指。每条消息的 step_index 都从1重新计数。')
    return {'scope': 'selected_message' if selected else 'recent_closed_messages',
            'tool_history': groups,
            'notice': order + TOOL_HISTORY_SCOPE + '仅列已结束步骤。created_at 为北京时间的消息时间，非调用时刻，缺失时不可推断日期。'
                      'overview 统计该消息所有可见已结束步骤，steps 仅本页明细。returned 仅说明调用已返回，业务结果看 business_status，不能推断当前轮或最终交付。'
                      '仅 resolves_tool_call_ids 能证明纠正关联，后续成功不等于重试或修复。resolution_kind=arguments 只证明参数修正。'
                      '这是执行状态的核对依据。业务文件、工具目录和正文不是执行日志。错误分类不提供原始诊断。'
                      '仅查成败时可直接按 overview 分轮答复。未列出不代表未执行。需要未列步骤时用同一 message_id 和 next_step_offset 翻页。'}


def project_completed_assistant(content: Any, digest=None, *, row=None) -> str:
    steps = iter(_steps(content, digest))
    text = extract_text_from_content(content)
    outcomes: dict[tuple, tuple[str, dict]] = {}

    def add(kind: str, label: str, facts: dict, source: dict | None = None) -> None:
        # Calls represent attempts, even when a legacy tool ID is reused.
        if kind == 'tool_step':
            outcomes[kind, len(outcomes)] = (label, facts)
            return
        identity = next((facts[k] for k in ("form_id", "workspace_path", "url") if facts.get(k)), None)
        # Distinct files with the same display name remain distinct.
        fingerprint = hashlib.sha256(json.dumps(source or facts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        key = (kind, label, identity or fingerprint)
        if key in outcomes:
            previous = outcomes[key][1]
            facts = {**facts, **previous}
        outcomes[key] = (label, facts)

    blocks = content_blocks(content)
    incomplete = any(b.get('type') == 'text' and b.get('content_incomplete') is True for b in blocks)
    for block in blocks:
        kind = block.get("type")
        if (kind == 'skill_step' and incomplete and block.get('step_id') == 'manual-skill'
                and block.get('status') == 'completed'):
            # Public facts only. A prior turn's selection never activates a method here.
            facts = _fields(block, 'name', 'revision')
            if 'name' in facts:
                add(kind, '该轮用户手选并启用的 Skill，仅为历史记录，不代表当前启用或授权', facts)
        elif kind == "text" and block.get('content_incomplete') is True:
            add('content_delivery', '正文未完整交付，不能据说明认定已保存或执行', {})
            # A preview or question alone does not establish a failed save.
            delivery = block.get('content_delivery_id')
            if (isinstance(delivery, str) and delivery.startswith('content-delivery:')
                    and ':save-status:' in delivery and not block.get('content_artifact_id')):
                from services.task_execution.reducer import digest
                if delivery.endswith(':save-status:' + digest(block.get('text', ''))[:20]):
                    add('content_delivery', '本次正文保存失败，该稿未完成交付', {})
        elif kind == "text" and block.get('content_artifact_id'):
            add('content_delivery', '已登记并展示正文', _fields(block, 'content_artifact_id'))
        elif kind == "form":
            # status/result_message/next_form mutate after turn closure without a
            # context revision. Only the original delivery is snapshot-stable.
            add(kind, "已提供表单", _fields(block, "form_id", "form_type", "title"))
        elif kind == "file":
            add(kind, "已提供文件", _fields(block, "name", "workspace_path", "url", "mime_type"))
        elif kind == "table":
            facts = _fields(block, "title")
            rows = block.get("rows")
            if isinstance(rows, list):
                facts["displayed_rows"] = len(rows)
            facts["truncated"] = block.get("truncated") is True
            add(kind, "已展示表格", facts, block)
        elif kind in {"chart", "diagram", "ecom_plan"}:
            label = {"chart": "已提供图表", "diagram": "已提供图示", "ecom_plan": "已提供图片方案"}[kind]
            add(kind, label, _fields(block, "title", "chart_type", "format"), block)
        elif kind in {"image", "video", "audio"}:
            facts = _fields(block, "name", "alt", "workspace_path", "url", "task_id", "source_task_id", "asset_id")
            noun = {"image": "图片", "video": "视频", "audio": "音频"}[kind]
            if block.get("failed") is True:
                label = f"{noun}生成失败"
                facts.update(_fields(block, "error"))
            elif not block.get("url") and not block.get("workspace_path"):
                label = f"{noun}尚无可用结果"
            else:
                existing_image = (block.get('image_presentation') == 'existing_image' or (
                    isinstance(block.get('source_message_id'), str) and type(block.get('source_content_index')) is int))
                label = (('已展示已有图片' if existing_image else
                          '已生成图片' if block.get('task_id') else '📊 [已生成图表]')
                         if kind == 'image' else f'已提供{noun}')
            add(kind, label, facts, block)
        elif kind == "tool_step":
            if block.get("status") in ("completed", "error", "cancelled"):
                facts = next(steps)
                add(kind, _label(facts), facts, block)
        elif kind == "tool_result":
            # This is a visible agent conclusion, unlike raw tool_step.output.
            conclusion = block.get("text")
            if isinstance(conclusion, str) and conclusion and conclusion not in text:
                text = "\n".join(filter(None, (text, conclusion)))
            add(kind, "已提供工具结论", _fields(block, "tool_name"))
            for file in block.get("files") or []:
                if isinstance(file, dict):
                    add("file", "已提供文件", _fields(file, "name", "workspace_path", "url", "mime_type"))

    if not outcomes:
        return text
    lines = [text] if text else []
    lines.append(_OUTCOMES_MARKER)
    overview = _overview(facts for key, (_, facts) in outcomes.items() if key[0] == 'tool_step')
    if row and overview['total']:
        lines.append("以下仅属此历史消息 " + json.dumps(dict(_locator(row), 可见已结束步骤=overview), ensure_ascii=False)
                     + "（context_revision 越大越新，step_index 每条消息从1重新计数。北京时间，非调用时刻；缺失不推断日期。returned 仅表示收到回执，业务结果以 business_status 为准。）" + TOOL_HISTORY_SCOPE)
    lines.extend(f"- {label}: {json.dumps(facts, ensure_ascii=False)}" for label, facts in outcomes.values())
    return "\n".join(lines)
