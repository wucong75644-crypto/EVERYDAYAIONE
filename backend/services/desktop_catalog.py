"""Shared, read-time authorization for desktop discovery and inference."""

from dataclasses import dataclass
from typing import Callable

from config.kie_models import KIE_MODEL_CONFIGS
from services.adapters.dashscope.chat_adapter import DASHSCOPE_PRICING
from services.adapters.factory import get_model_config
from services.desktop_inference import InferenceError
from services.subscription_service import KNOWN_MODEL_IDS, SubscriptionService

IMAGE_ALIASES = {
    f'everydayai-image-{variant}': (
        f'gpt-image-2-5-{variant}-text-to-image',
        f'gpt-image-2-5-{variant}-image-to-image',
    )
    for variant in ('flare', 'sunburst')
}


@dataclass(frozen=True)
class ChatModel:
    alias: str
    model_id: str
    context_window: int
    max_output_tokens: int
    stream: bool = True
    tools: bool = True

    def available(self) -> bool:
        # Other adapters need their own token cap, pricing and local-tool wire tests.
        config = get_model_config(self.model_id)
        price = DASHSCOPE_PRICING.get(self.model_id)
        return bool(
            self.model_id == 'qwen3.8-flash'
            and self.model_id in KNOWN_MODEL_IDS and config
            and config.provider_model == self.model_id
            and 0 < self.context_window <= config.context_window
            and 0 < self.max_output_tokens <= min(config.max_tokens, self.context_window)
            and (not self.tools or config.supports_tools)
            and price and price.credits_per_1m_input > 0 and price.credits_per_1m_output > 0
        )


class SubscribedModels:
    """Intersect an explicit enterprise grant with the current website subscription."""

    def __init__(self, db, enterprise_grant: Callable[[str, str, str], bool]):
        self.subscriptions = SubscriptionService(db)
        self.enterprise_grant = enterprise_grant

    def __call__(self, org_id, user_id, model_id):
        if self.enterprise_grant(org_id, user_id, model_id) is not True:
            return False
        return any(row['model_id'] == model_id
                   for row in self.subscriptions.get_user_subscriptions(user_id))


class DesktopCatalog:
    """The supplied policy must check the employee, enterprise and subscription."""

    def __init__(self, *, allow: Callable[[str, str, str], bool], chats=(), images=True):
        self._allow = allow
        self._chats = {}
        for chat in chats:
            if not chat.alias or chat.alias in IMAGE_ALIASES or chat.alias in self._chats:
                raise ValueError('Invalid desktop model alias')
            self._chats[chat.alias] = chat
        self._images = images

    def _permitted(self, org_id, user_id, model_id):
        return bool(org_id and user_id and self._allow(org_id, user_id, model_id) is True)

    def _chat_allowed(self, org_id, user_id, chat):
        return chat.available() and self._permitted(org_id, user_id, chat.model_id)

    def _image_allowed(self, org_id, user_id, model):
        config = KIE_MODEL_CONFIGS.get(model, {})
        price = config.get('user_credits_per_image_by_resolution', {}).get('1K')
        return (self._images and model in KNOWN_MODEL_IDS and config.get('is_active') is True
                and type(price) is int and price > 0 and self._permitted(org_id, user_id, model))

    def permits(self, org_id, user_id, model_id):
        if any(model_id in pair for pair in IMAGE_ALIASES.values()):
            return self._image_allowed(org_id, user_id, model_id)
        return any(chat.model_id == model_id and self._chat_allowed(org_id, user_id, chat)
                   for chat in self._chats.values())

    def image(self, org_id, user_id, alias, edit: bool) -> str:
        pair = IMAGE_ALIASES.get(alias)
        if pair and self._image_allowed(org_id, user_id, pair[edit]):
            return pair[edit]
        raise InferenceError(403, 'model_forbidden', '当前图片模型或操作不可用')

    def chat(self, org_id, user_id, alias) -> ChatModel:
        chat = self._chats.get(alias)
        if chat and self._chat_allowed(org_id, user_id, chat):
            return chat
        raise InferenceError(403, 'model_forbidden', '当前聊天模型不可用')

    def models(self, org_id, user_id):
        items = []
        common = dict(object='model', created=0, owned_by='everydayai')
        for chat in self._chats.values():
            if self._chat_allowed(org_id, user_id, chat):
                items.append(dict(
                    **common, id=chat.alias, context_window=chat.context_window,
                    max_output_tokens=chat.max_output_tokens,
                    capabilities=dict(type='chat', stream=chat.stream, tools=chat.tools, vision=False),
                ))
        for alias, pair in IMAGE_ALIASES.items():
            generation, edit = (self._image_allowed(org_id, user_id, model) for model in pair)
            if generation or edit:
                items.append(dict(**common, id=alias, capabilities=dict(
                    type='image', generation=generation, edit=edit,
                )))
        return dict(object='list', data=items)

    def __call__(self, org_id, user_id):
        items = self.models(org_id, user_id)['data']
        default = next((m['id'] for m in items if m['capabilities']['type'] == 'chat'), None)
        return dict(default_model=default, capabilities=dict(
            chat=default is not None,
            image_generation=any(m['capabilities'].get('generation') for m in items),
            image_edit=any(m['capabilities'].get('edit') for m in items),
            embeddings=False,
        ))
