"""Completed-turn outcomes projected from existing blocks, independently of text.

This is a model-history view, not a new persisted format or a source of resource
authorization. Never replay old tool arguments/code or infer mutable form state.
"""
from __future__ import annotations

import json
import hashlib
from collections import Counter
from typing import Any

from .content_extractors import extract_text_from_content
from ..tool_digest import STATE_LABELS, observed_state, step_state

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


def project_completed_assistant(content: Any, digest=None) -> str:
    # Only refinements from a matched host receipt can qualify a visible step.
    receipts = {}
    if isinstance(digest, dict) and digest.get('version') == 2:
        for item in digest['tools'] if isinstance(digest.get('tools'), list) else ():
            if (isinstance(item, dict) and isinstance(item.get('call_id'), str)
                    and isinstance(item.get('name'), str) and isinstance(item.get('state'), str)
                    and item['state'] in STATE_LABELS):
                key = item['name'], item['call_id']
                receipts[key] = item.get('state') if key not in receipts else None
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
                state = step_state(block)
                receipt = receipts.get((block.get("tool_name"), block.get("tool_call_id")))
                label = STATE_LABELS[observed_state(state, receipt)]
                facts = _fields(block, "tool_name")
                if block.get("tool_call_id"):
                    facts["call_id"] = block["tool_call_id"]
                business = block.get("business_facts")
                if isinstance(business, dict) and not business.get("restricted"):
                    import re
                    for name in ("source_ref", "artifact_ref"):
                        ref = business.get(name)
                        if isinstance(ref, str) and re.fullmatch("[0-9a-f]{32}", ref):
                            facts[name] = ref
                    if business.get("coverage") in ("complete", "partial", "unknown"):
                        facts["coverage"] = business["coverage"]
                    if business.get("truncated") is True:
                        facts["truncated"] = True
                add(kind, label, facts, block)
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
    lines.extend(f"- {label}: {json.dumps(facts, ensure_ascii=False)}" for label, facts in outcomes.values())
    return "\n".join(lines)
