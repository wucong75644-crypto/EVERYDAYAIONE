"""Admit the actual recording and hydrate it only at the provider boundary."""
from __future__ import annotations

import asyncio

from core.exceptions import ValidationError
from schemas.media_parts import AudioPart
from services.audio_service import read_recording


def supports_audio_input(model_id):
    from services.adapters.factory import get_model_config
    from services.adapters.types import ModelProvider

    config = get_model_config(model_id) if model_id else None
    return bool(config and config.supports_audio and config.provider == ModelProvider.GOOGLE)


def recording(content):
    parts = [part for part in content if isinstance(part, AudioPart)]
    if len(parts) > 1:
        raise ValidationError("一条消息仅支持一段录音")
    return parts[0] if parts else None


async def authorize_recording(body, user_id, org_id):
    from schemas.message import GenerationType, infer_generation_type

    part = recording(body.content)
    if part is None:
        return
    if ((body.generation_type or infer_generation_type(body.content)) != GenerationType.CHAT
            or not supports_audio_input(body.model)):
        raise ValidationError("当前模型不支持录音输入，请选择支持的聊天模型")
    if part.transcript is not None:
        raise ValidationError("录音说明请使用独立的文字块")
    _, part.duration = await asyncio.to_thread(read_recording, user_id, org_id, part.url)


def mark_recording(messages, content):
    """Keep only a reference in the immutable turn, never audio bytes."""
    part = recording(content)
    if part is not None:
        if not messages or messages[-1].get("role") != "user":
            raise ValidationError("无法定位录音所属消息")
        message = messages[-1]
        text = message["content"]
        blocks = ([{"type": "text", "text": text}] if isinstance(text, str) else list(text))
        messages[-1] = {**message, "content": [*blocks, {"type": "recording", "url": part.url}]}


async def provider_recording(messages, part, model_id, user_id, org_id, *, allowed):
    """Recheck owner and exact input on every provider attempt, including fallback."""
    if not allowed or not supports_audio_input(model_id):
        raise ValidationError("当前模型或权限不支持录音输入")
    targets = [(i, j) for i, message in enumerate(messages) if message.get("role") == "user"
               and isinstance(message.get("content"), list)
               for j, block in enumerate(message["content"]) if isinstance(block, dict)
               and block.get("type") == "recording"]
    if len(targets) != 1:
        raise ValidationError("录音所属消息不明确")
    i, j = targets[0]
    blocks = list(messages[i]["content"])
    if blocks[j].get("url") != part.url:
        raise ValidationError("录音与原消息不一致")
    data, _ = await asyncio.to_thread(read_recording, user_id, org_id, part.url)
    blocks[j] = {"type": "input_audio", "input_audio": {"format": "wav", "data": data}}
    outgoing = list(messages)
    outgoing[i] = {**messages[i], "content": blocks}
    return outgoing
