"""Deterministic checks of published Skill requirements on the authored Markdown.

Rules belong to the selected revision, not to a renderer or a model response.
No instruction/template inference or model call happens during validation.
"""
import re

from services.skills.contracts import Contract, SkillOutputContract, SkillKey, RevisionKey
from .contracts import TaskError


class OutputBinding(Contract):
    skill_key: SkillKey
    revision: RevisionKey
    contract: SkillOutputContract


class SkillOutputError(TaskError):
    def __init__(self, issues, bindings):
        self.issues = issues
        self.format_contract = {'skill_output': [b.model_dump(mode='json') for b in bindings]}
        super().__init__('CONTENT_SKILL_OUTPUT_INCOMPLETE')


def active_bindings(runtime, *, include_legacy=True):
    skills = getattr(runtime, 'skill_runtime', None)
    if skills is None:
        return ()
    result = []
    for key, active in skills.active.items():
        metadata = skills.directory[key].catalog_metadata
        contract = getattr(metadata, 'output_contract', None)
        # Preserve previously published protocols without copying their business
        # headings into this validator. New Skills declare output_contract data.
        if contract is None and include_legacy and getattr(metadata, 'task_stage', None) is not None:
            from .methods import content_format_contract
            try:
                legacy = content_format_contract(metadata.task_stage.output_profile)
            except TaskError:
                legacy = {}
            sections = [dict(scope='document', heading=h) for h in legacy.get('document_sections', ())]
            sections += [dict(scope='item', heading=h) for h in (
                *legacy.get('display_sections', ())[1:], *legacy.get('body_sections', ()))]
            # The old profile is also reused for free-form block workflows.
            # It is not, by itself, a declaration of a fixed content template.
            template = {heading for heading, _, _ in _headings(getattr(active, 'rendered', ''))}
            contract = (SkillOutputContract(sections=sections)
                        if sections and all(s['heading'] in template for s in sections) else None)
        if contract is not None:
            result.append(OutputBinding(skill_key=key, revision=active.revision, contract=contract))
    return tuple(result)


def guidance(bindings):
    import json
    if not bindings:
        return ''
    return ('\n[本轮 Skill 输出约定]\n'
            '以下要求来自已选 Skill 的固定版本。JSON只承载正文，不取消章节要求；'
            '可见标题和正文均写入markdown/text，不以可选索引title代替。'
            'document作用于整组，item作用于每个独立条目；同一作用域按声明顺序完整保留章节。\n'
            + json.dumps([b.model_dump(mode='json') for b in bindings], ensure_ascii=False))


def _headings(text):
    """ATX headings outside code fences; indexed titles are never visible text."""
    headings = []
    fence = None
    offset = 0
    for line in text.splitlines(keepends=True):
        marker = re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$', line.rstrip('\r\n'))
        if marker:
            run, tail = marker.groups()
            if fence is None:
                fence = (run[0], len(run))
            elif run[0] == fence[0] and len(run) >= fence[1] and not tail.strip():
                fence = None
        elif fence is None:
            match = re.match(r'^ {0,3}(#{1,6})[\t ]+(.+?)\s*$', line.rstrip('\r\n'))
            if match:
                title = re.sub(r'[\t ]+#+[\t ]*$', '', match[2]).strip()
                headings.append((title, offset, offset + len(line)))
        offset += len(line)
    return headings


def _check(text, sections, path, binding):
    headings = _headings(text)
    issues = []
    previous = -1
    for section in sections:
        found = [(i, h) for i, h in enumerate(headings) if h[0] == section.heading]
        reason = None
        if not found:
            reason = '缺少必需章节：' + section.heading
        elif len(found) > 1:
            reason = '必需章节重复：' + section.heading
        else:
            index, (_, start, end) = found[0]
            if start < previous:
                reason = '必需章节顺序错误：' + section.heading
            elif section.require_body:
                stop = headings[index + 1][1] if index + 1 < len(headings) else len(text)
                if not text[end:stop].strip(' \r\n\t-'):
                    reason = '必需章节正文为空：' + section.heading
            previous = start
        if reason:
            issues.append({'path': path, 'reason': reason,
                           'skill_key': binding.skill_key, 'revision': binding.revision})
    return issues


def validate(document, bindings):
    if not bindings:
        return
    from .content_objects import render
    from .content_blocks import render_blocks
    issues = []
    for binding in bindings:
        sections = binding.contract.sections
        issues.extend(_check(render(document), [s for s in sections if s.scope == 'document'],
                             '$.document', binding))
        for index, item in enumerate(document.items):
            text = (render_blocks(item.blocks, text_format=document.text_format) if item.blocks else
                    '\n\n'.join(p for p in (item.display_prefix, item.body) if p))
            issues.extend(_check(text, [s for s in sections if s.scope == 'item'],
                                 f'$.document.items[{index}]', binding))
    if issues:
        raise SkillOutputError(issues, bindings)
