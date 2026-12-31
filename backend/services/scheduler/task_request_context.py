"""Project the latest user input as the form source without reconstructing history."""
from typing import Any


def _text(message: dict[str, Any]) -> str:
    content = message.get('content')
    if isinstance(content, list):
        # UserLayer's first text is the user's input; subsequent parts can be
        # generated attachment references and are not instruction authority.
        content = next((part['text'] for part in content if isinstance(part, dict)
                        and part.get('type') == 'text' and isinstance(part.get('text'), str)), '')
    return content.strip() if isinstance(content, str) else ''


def latest_user_text(messages: list[dict[str, Any]] | None) -> str:
    """Current source text only; never infer clarification boundaries or intent."""
    return next((_text(message) for message in reversed(messages or [])
                 if message.get('role') == 'user'), '')
