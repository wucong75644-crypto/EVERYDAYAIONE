"""Collect a single assistant stream into visible text and its original save document."""
import copy
import os
import re

from .contracts import TaskError

GUIDANCE = (
    '在普通助手回复中按 Skill 写完整可见 Markdown；同时用以下独立行标记分块。'
    '每个方案从 [[PLAN:1]]、[[PLAN:2]] 依序开始，即使只有一个方案也写 [[PLAN:1]]。'
    '方案标题紧跟 PLAN；每个方案至少一个 BLOCK，每个正文板块前用 [[BLOCK:1]]、[[BLOCK:2]] 依序标记，'
    '每个新方案的板块编号从 1 重新开始。共同内容使用独立行 [[SHARED:1]]，在其后写共同正文。'
    '输出的第一个非空行必须是 [[SHARED:1]]（有共同内容时）或 [[PLAN:1]]。'
    '每个方案的每个二级标题之前都必须插入一个 [[BLOCK:n]]，编号逐个加一。'
    '即使同名标题在其他方案出现，也要重新标记。只写 PLAN 会导致整份稿件无法保存。'
    '标记紧贴下方可见标题，独立一行。保持 Markdown 本身和 Skill 要求。'
    '格式示例（正文内容仍按 Skill 创作）：\n'
    '[[SHARED:1]]\n# 全组共用说明\n正文\n[[PLAN:1]]\n# 第一方案\n'
    '[[BLOCK:1]]\n## 画面设定\n正文\n[[BLOCK:2]]\n## 完整提示词\n正文\n'
    '[[PLAN:2]]\n# 第二方案\n[[BLOCK:1]]\n## 画面设定\n正文\n'
    '[[BLOCK:2]]\n## 完整提示词\n正文。\n'
    '后台从这份普通回复自动登记。需要逐方案明确素材、规格或分批状态时，可以随同正文调用 save_task_text，'
    '填 reply_text=true，只填各方案的元数据，按 PLAN 顺序排列；不复制正文，不通过工具参数代写正文。'
    '后续生图要实际使用的参考图使用 usage=input，只分析才用 analysis。保存本身不提交图片。'
)
_MARKER = re.compile(r'\[\[(PLAN|BLOCK|SHARED):([1-9][0-9]{0,2})\]\][ \t]{0,8}\r?\n?')
_STARTS = ('[[PLAN:', '[[BLOCK:', '[[SHARED:')
_FENCES = ('```', '~~~')
_FENCE = re.compile(r'([~]{3,}|[`]{3,})(.*)')
_ATX = re.compile(r'#{1,6}[ 	]+(.+?)(?:[ 	]+#+)?')
_BOLD = re.compile(r'\*\*(.+)\*\*')


def enabled():
    return os.getenv('CHAT_REPLY_CONTENT_SOURCE_ENABLED', 'true').lower() in {'true', '1', 'yes'}


PLAIN_GUIDANCE = (
    '按用户要求在普通助手正文中直接写完整Markdown，不使用PLAN/BLOCK标记或JSON承载正文。'
    '保留用户要求的格式和编号，单段内容不必补标题。'
    '后台尝试从这份原文建立可执行条目，会话正文的保存不依赖条目登记成功。无需调用保存工具复制正文。'
    '未能自动建立条目时原文仍保留在会话；后续执行先用read_conversation_text读取原消息，'
    '再按save_task_text的message_source JSON案例引用原消息及已核实的行范围，不重新编写原文。'
    '确需逐方案补充素材或规格时，save_task_text填写reply_text=true及各方案元数据，不复制正文。'
    '正文输出不表示可执行条目已登记或图片任务已提交，结果以实际回执为准。'
)


class PlainReplyDocument:
    """Index existing author boundaries, preserving every original byte."""

    def __init__(self, expected_count=None, minimum_count=1):
        self.minimum_count = minimum_count
        self.text = ''
        self.expected_count = expected_count

    def feed(self, delta, *, final=False):
        self.text += delta
        return delta

    def completed(self):
        from .content_groups import index_document, _HEADING, _heading_number
        from .content_objects import ContentDocument
        text = self.text
        if not text.strip():
            return None
        try:
            indexed = index_document(text, allow_plain=True)
        except ValueError:
            return None
        if indexed is None:
            # An ambiguous numbered group cannot become one executable item.
            if (self.minimum_count > 1 or self.expected_count and self.expected_count != 1 or
                    len(list(_HEADING.finditer(text))) > 1 or
                    any(_heading_number(h[2], allow_chinese=True) is not None for h in _HEADING.finditer(text)) or
                    re.search(r'^(?:#{1,6}\s+)?(?:方案\s*)?\d+(?=[.、．)）：:\s]|$)', text, re.M)):
                return None
            items = [{'blocks': [{'text': text}]}]
            shared = []
        else:
            if (len(indexed.document.items) < self.minimum_count or
                    self.expected_count and len(indexed.document.items) != self.expected_count):
                return None
            starts = []
            for item, (start, _) in zip(indexed.document.items, indexed.ranges):
                prefix = item.display_prefix
                boundary = text.rfind(prefix, starts[-1] + 1 if starts else 0, start) if prefix else -1
                if boundary < 0:
                    return None
                starts.append(boundary)
            shared = [{'text': text[:starts[0]], 'purpose': 'display'}] if text[:starts[0]].strip() else []
            # Leading whitespace belongs to the first item when no shared prose exists.
            if not shared:
                starts[0] = 0
            items = [{'title': item.title, 'blocks': [{'text': text[start:end]}]}
                     for item, start, end in zip(indexed.document.items, starts, [*starts[1:], len(text)])]
        document = {'version': 3, 'text_format': 'markdown_complete_v1', 'items': items,
                    'shared_blocks': shared}
        try:
            return ContentDocument.model_validate(document).model_dump(mode='json', exclude_none=True)
        except ValueError:
            return None


def offer(tool, *, plain=False, continue_execution=False):
    tool = copy.deepcopy(tool)
    fn = tool['function']
    schema = fn['parameters']
    schema['properties'].pop('text', None)
    schema['properties']['reply_text'] = {'type': 'boolean', 'const': True}
    schema['required'] = ['reply_text']
    schema.pop('oneOf', None)
    schema.pop('examples', None)
    document = schema['properties']['document']
    document['properties'].pop('shared_blocks', None)
    item = schema['$defs']['ContentItem']
    item['properties'].pop('blocks', None)
    item['required'] = []
    current_refs = fn['description'].partition(' 本轮上传图可填写在')[2]
    fn['description'] = (PLAIN_GUIDANCE if plain else GUIDANCE) + (' 本轮上传图可填写在' + current_refs if current_refs else '')
    schema['examples'] = [{'reply_text': True, 'delivery_complete': True,
                           'continue_execution': continue_execution}]
    return tool


class ReplyDocument:
    """Incrementally route text with a bounded holdback for a split control line."""

    def __init__(self):
        self.items = []
        self.shared = []
        self.pending = ''
        self.at_line_start = True
        self.block = None
        self.item = None
        self.block_number = 0
        self.invalid = False
        self.fence = None
        self.skip_control = False

    def _mark(self, kind, number):
        if kind == 'PLAN':
            if number != len(self.items) + 1 or number > 100:
                self.invalid = True
            self.item = {'blocks': []}
            self.items.append(self.item)
            self.block_number = 0
            self.block = {'text': ''}
            self.item['blocks'].append(self.block)
        elif kind == 'BLOCK':
            if self.item is None or number != self.block_number + 1 or number > 100:
                self.invalid = True
            self.block_number = number
            self.block = {'text': ''}
            if self.item is not None:
                self.item['blocks'].append(self.block)
        else:
            if number != len(self.shared) + 1 or number > 100:
                self.invalid = True
            self.item = None
            self.block = {'text': ''}
            self.shared.append(self.block)

    def feed(self, delta, *, final=False):
        self.pending += delta
        visible = []
        while self.pending:
            newline = self.pending.find('\n')
            end = newline + 1 if newline >= 0 else len(self.pending)
            line = self.pending[:end]
            if self.skip_control:
                self.pending = self.pending[end:]
                self.at_line_start = newline >= 0
                self.skip_control = not self.at_line_start
                continue
            if self.at_line_start:
                lead = line.lstrip(' ')
                fence_candidate = len(line) - len(lead) <= 3 and any(
                    prefix.startswith(lead) or lead.startswith(prefix) for prefix in _FENCES)
                control_candidate = self.fence is None and any(
                    prefix.startswith(line) or line.startswith(prefix) for prefix in _STARTS)
                if newline < 0 and not final and (
                        fence_candidate and len(line) <= 128 or control_candidate and len(line) <= 40):
                    break
                candidate = lead.rstrip('\r\n')
                if fence_candidate and (fence := _FENCE.fullmatch(candidate)):
                    sequence, rest = fence.groups()
                    if self.fence is None:
                        self.fence = sequence
                    elif sequence.startswith(self.fence) and not rest.strip():
                        self.fence = None
                elif self.fence is None and (marker := _MARKER.fullmatch(line)):
                    self._mark(marker[1], int(marker[2]))
                    self.pending = self.pending[end:]
                    self.at_line_start = True
                    continue
                elif self.fence is None and (line.startswith(_STARTS) or
                        final and line.startswith('[[') and control_candidate):
                    self.invalid = True
                    self.pending = self.pending[end:]
                    self.at_line_start = newline >= 0
                    self.skip_control = not self.at_line_start
                    continue
            visible.append(line)
            if self.block is not None:
                self.block['text'] += line
            elif line.strip():
                self.invalid = True
            self.pending = self.pending[end:]
            self.at_line_start = newline >= 0
        return ''.join(visible)

    def completed(self):
        if self.invalid or self.fence is not None or not self.items:
            return None
        doc = {'items': copy.deepcopy(self.items), 'shared_blocks': copy.deepcopy(self.shared)}
        def add_index_title(block):
            first = next((line.strip() for line in block['text'].splitlines() if line.strip()), '')
            if match := _ATX.fullmatch(first) or _BOLD.fullmatch(first):
                title = match[1].strip()
                if title and len(title) <= 300:
                    block['title'] = title

        for item in doc['items']:
            blocks = item['blocks']
            if len(blocks) < 2:  # Every plan requires an explicit BLOCK boundary.
                return None
            has_plan_heading = bool(blocks[0]['text'].strip())
            if not has_plan_heading:
                blocks.pop(0)  # A standalone heading before BLOCK:1 is optional.
            if any(not block['text'].strip() for block in blocks):
                return None
            for block in blocks:
                add_index_title(block)
            if has_plan_heading and (title := blocks[0].get('title')):
                item['title'] = title
        if any(not block['text'].strip() for block in doc['shared_blocks']):
            return None
        for block in doc['shared_blocks']:
            add_index_title(block)
        return doc


def materialize(arguments, document):
    if not document:
        raise TaskError('CONTENT_REPLY_BOUNDARY_INVALID')
    arguments = copy.deepcopy(arguments)
    arguments.pop('reply_text', None)
    metadata = arguments.pop('document', None)
    document = copy.deepcopy(document)
    if metadata is not None:
        items = metadata.get('items', [])
        if len(items) != len(document['items']):
            raise TaskError('CONTENT_REPLY_METADATA_COUNT_MISMATCH')
        if 'title' in metadata:
            document['title'] = metadata['title']
        for item, row in zip(document['items'], items):
            item.update({key: row[key] for key in ('title', 'materials', 'options') if key in row})
    arguments['document'] = document
    return arguments
