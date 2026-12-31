"""Frame ordinary assistant replies before any visible delta or history write.

Only the host opts a turn in. The control line is a wire delimiter, never a
classifier of natural language. Unframed text cannot become a public fallback.
"""
from __future__ import annotations


OPEN = "::public-reply::"
CONTRACT = f"""[Assistant output contract]
正文只用于直接交付给用户的答复。不要输出内部分析、对用户意图的复述、工具选择理由或草稿。需要使用工具时直接发起调用，平台会展示执行进度。不要用文本模拟调用。
除用户明确要求外，不展示内部记录标识或协议字段。普通答复用单独一行 {OPEN} 开始，下一行直接给用户结果。无需结束标签。每轮最多使用一次。用户要求的分析、理由、引用或代码照常完整交付。工具参数和另有专用格式的输出不加该标记。"""


def enable(messages: list[dict]) -> list[dict]:
    """Attach only to the current request, never to the stored transcript."""
    return [*messages, {"role": "system", "content": CONTRACT}]


class PublicOutput:
    def __init__(self):
        self.opened = False
        self._prefix: str | None = ""

    def after_redaction(self, text: str) -> str:
        """Redacting a span cannot join fragments into a control line."""
        if self._prefix is not None and (self._prefix or text.startswith(OPEN[0])):
            return " " + text
        return text

    def feed(self, text: str) -> str:
        if self.opened:
            return text
        # A delimiter can straddle arbitrary deltas. Never retain private prose.
        while text:
            line, newline, rest = text.partition("\n")
            if self._prefix is not None:
                candidate = self._prefix + line
                if newline and candidate.rstrip("\r") == OPEN:
                    self.opened = True
                    self._prefix = ""
                    return rest
                self._prefix = candidate if (OPEN + "\r").startswith(candidate) else None
            if newline:
                self._prefix = ""
            text = rest
        return ""
