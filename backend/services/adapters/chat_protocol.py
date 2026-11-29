"""Normalize multimodal planner messages at the Chat Completions boundary."""


def chat_messages(messages):
    from services.handlers.chat_context.history_outcomes import model_history
    result = model_history(messages)
    for message in result:
        message.pop('_image_locator_projection', None)
        message.pop('_visual_input_sources', None)
        message.pop('_host_context_kind', None)
        if message.get("role") == "developer":
            message["role"] = "system"
        if not isinstance(message.get("content"), list):
            continue
        for part in message["content"]:
            part.pop('_visual_reference', None)
            if part.get("type") == "input_text":
                part["type"] = "text"
            elif part.get("type") == "input_image":
                part["type"] = "image_url"
                url = part.pop("image_url", None)
                part["image_url"] = {"url": url} if isinstance(url, str) else url
    return result
