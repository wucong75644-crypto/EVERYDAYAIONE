"""Shared, read-time authorization for desktop discovery and inference."""

from dataclasses import dataclass
from typing import Callable

from config.kie_models import KIE_MODEL_CONFIGS
from services.adapters.dashscope.chat_adapter import DASHSCOPE_PRICING
from services.adapters.factory import get_model_config
from services.desktop_inference import InferenceError
from services.desktop_video_price import VIDEO_MODELS, video_available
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
            self.model_id in DESKTOP_CHAT_IDS
            and self.model_id in KNOWN_MODEL_IDS and config
            and config.provider_model == self.model_id
            and 0 < self.context_window <= config.context_window
            and 0 < self.max_output_tokens <= min(config.max_tokens, self.context_window)
            and (not self.tools or config.supports_tools)
            and price and price.credits_per_1m_input > 0 and price.credits_per_1m_output > 0
        )


DESKTOP_CHATS = (
    ChatModel('xl-chat', 'qwen3.8-flash', 1_000_000, 131072),
    ChatModel('deepseek-v3.2', 'deepseek-v3.2', 131_072, 65536),
    ChatModel('kimi-k2.5', 'kimi-k2.5', 262_144, 32768),
)
DESKTOP_CHAT_IDS = frozenset(chat.model_id for chat in DESKTOP_CHATS)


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
    """Session checks enforce membership. The policy controls company and personal grants."""

    def __init__(self, *, allow: Callable[[str, str, str], bool], chats=(), images=True, videos=False):
        self._allow = allow
        self._chats = {}
        for chat in chats:
            if (not chat.alias or chat.alias in IMAGE_ALIASES or chat.alias in VIDEO_MODELS
                    or chat.alias in self._chats):
                raise ValueError('Invalid desktop model alias')
            self._chats[chat.alias] = chat
        self._images = images
        self._videos = videos

    def _permitted(self, org_id, user_id, model_id):
        return bool(org_id and user_id and self._allow(org_id, user_id, model_id) is True)

    def _chat_allowed(self, org_id, user_id, chat):
        return chat.available() and self._permitted(org_id, user_id, chat.model_id)

    def _image_allowed(self, org_id, user_id, model):
        config = KIE_MODEL_CONFIGS.get(model, {})
        price = config.get('user_credits_per_image_by_resolution', {}).get('1K')
        return (self._images and model in KNOWN_MODEL_IDS and config.get('is_active') is True
                and type(price) is int and price > 0 and self._permitted(org_id, user_id, model))

    def can_read_video(self, org_id, user_id, model):
        return (self._videos and any(model in variants for variants in VIDEO_MODELS.values())
                and self._permitted(org_id, user_id, model))

    def _video_allowed(self, org_id, user_id, model):
        return self._videos and video_available() and self._permitted(org_id, user_id, model)

    def permits(self, org_id, user_id, model_id):
        if any(model_id in variants for variants in VIDEO_MODELS.values()):
            return self._video_allowed(org_id, user_id, model_id)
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
        for alias, variants in VIDEO_MODELS.items():
            if any(self._video_allowed(org_id, user_id, model) for model in variants):
                items.append(dict(**common, id=alias, capabilities=dict(type='video', quote_required=True)))
        return dict(object='list', data=items)

    def __call__(self, org_id, user_id):
        items = self.models(org_id, user_id)['data']
        default = next((m['id'] for m in items if m['capabilities']['type'] == 'chat'), None)
        capabilities = dict(
            chat=default is not None,
            image_generation=any(m['capabilities'].get('generation') for m in items),
            image_edit=any(m['capabilities'].get('edit') for m in items),
            embeddings=False,
        )
        if self._videos:
            capabilities['video_generation'] = any(m['capabilities']['type'] == 'video' for m in items)
        return dict(default_model=default, capabilities=capabilities)
