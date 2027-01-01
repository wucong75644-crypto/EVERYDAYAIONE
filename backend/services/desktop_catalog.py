"""Shared, read-time authorization for desktop discovery and inference."""

from dataclasses import dataclass, replace
from typing import Callable

from config.kie_models import KIE_MODEL_CONFIGS
from services.adapters.dashscope.chat_adapter import DASHSCOPE_PRICING, DashScopeModelPricing
from services.adapters.factory import DESKTOP_QWEN, get_model_config
from services.desktop_kie_models import KIE_CHATS
from services.desktop_chat_limits import CHAT_BYTES, INLINE_BYTES
from services.desktop_inference import InferenceError
from services.desktop_claims import CLAIM_PARALLEL, CLAIM_RATE
from core.config import settings
from services.desktop_video_price import VIDEO_MODELS, video_available
from services.subscription_service import KNOWN_MODEL_IDS, SubscriptionService

DEEPSEEK = 'deepseek-v4-pro'
# Keep the approved employee tariff local to desktop. Website estimates are independent.
DESKTOP_PRICES = {
    DEEPSEEK: DashScopeModelPricing(credits_per_1m_input=29, credits_per_1m_output=113),
    'qwen4-35b-a3b': DashScopeModelPricing(credits_per_1m_input=6, credits_per_1m_output=34),
    'qwen4-max': DashScopeModelPricing(credits_per_1m_input=142, credits_per_1m_output=425),
}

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
    vision: bool = False
    video_input: bool = False

    max_workspace_images: int = 8
    max_workspace_videos: int = 1
    max_inline_images: int = 8
    max_inline_videos: int = 1

    def media_limits(self):
        """Same normalized limits for discovery and preflight, before any asset I/O."""
        limits = {}
        for kind, fallback in (('image', 8), ('video', 1)):
            enabled = self.allows_media(kind + '_url')
            for mode in ('workspace', 'inline'):
                key = f'max_{mode}_{kind}s'
                value = getattr(self, key, None)
                if type(value) is not int or not 0 <= value <= 2**53 - 1:
                    value = fallback
                ceiling = 64 if kind == 'video' else (
                    2048 if mode == 'workspace' and self.model_id == 'qwen4-max' else 250)
                limits[key] = min(value, ceiling) if enabled else 0
        return limits

    def allows_media(self, kind: str) -> bool:
        if self.model_id in KIE_CHATS:
            return kind == 'image_url' and self.vision is True
        if self.model_id not in DESKTOP_QWEN:
            return False
        return ((kind == 'image_url' and self.vision is True)
                or (kind == 'video_url' and self.video_input is True))

    def available(self) -> bool:
        if spec := KIE_CHATS.get(self.model_id):
            return (self.alias == self.model_id and self.context_window == spec.context
                    and self.max_output_tokens == spec.output and self.tools == spec.tools
                    and not self.video_input)
        # Other adapters need their own token cap, pricing and local-tool wire tests.
        config = get_model_config(self.model_id)
        price = DESKTOP_PRICES.get(self.model_id) or DASHSCOPE_PRICING.get(self.model_id)
        return bool(
            self.model_id in DESKTOP_CHAT_IDS
            and (self.model_id in KNOWN_MODEL_IDS or self.model_id in DESKTOP_QWEN) and config
            and config.provider_model == self.model_id
            and 0 < self.context_window <= config.context_window
            and 0 < self.max_output_tokens <= min(config.max_tokens, self.context_window)
            and (not self.tools or config.supports_tools)
            and price and price.credits_per_1m_input > 0 and price.credits_per_1m_output > 0
        )


DESKTOP_CHATS = (
    ChatModel('xl-chat', 'qwen4-35b-a3b', 1_000_000, 131072,
              max_workspace_images=250, max_workspace_videos=64, max_inline_images=250, max_inline_videos=64),
    ChatModel('qwen4-max', 'qwen4-max', 1_000_000, 262144,
              max_workspace_images=2048, max_workspace_videos=64, max_inline_images=250, max_inline_videos=64),
    ChatModel(DEEPSEEK, DEEPSEEK, 1_000_000, 65536),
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

    def __init__(self, *, allow: Callable[[str, str, str], bool], chats=(), images=True, videos=False,
                 async_queue=False, claim_rate=CLAIM_RATE,
                 workspace_chat=True, workspace_edit=True,
                 workspace_ready: Callable[[], bool] | None = None,
                 workspace_outputs_ready: Callable[[], bool] | None = None):
        self._workspace_chat, self._workspace_edit = workspace_chat, workspace_edit
        self._workspace_ready = workspace_ready
        self._workspace_outputs_ready = workspace_outputs_ready
        self._allow = allow
        self._chats = {}
        for chat in chats:
            if (not chat.alias or chat.alias in IMAGE_ALIASES or chat.alias in VIDEO_MODELS
                    or chat.alias in self._chats):
                raise ValueError('Invalid desktop model alias')
            self._chats[chat.alias] = chat
        self._async_queue = async_queue
        self._claim_rate = claim_rate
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

    def _effective_chat(self, chat):
        if not self._workspace_chat or (self._workspace_ready is not None and self._workspace_ready() is not True):
            return replace(chat, max_workspace_images=0, max_workspace_videos=0)
        return chat

    def chat(self, org_id, user_id, alias) -> ChatModel:
        # Cached v1.4 clients retain the old input spelling, never the old permission.
        chat = self._chats.get(DEEPSEEK if alias == 'deepseek-v3.2' else alias)
        if chat and self._chat_allowed(org_id, user_id, chat):
            return self._effective_chat(chat)
        raise InferenceError(403, 'model_forbidden', '当前聊天模型不可用')

    def models(self, org_id, user_id):
        items = []
        common = dict(object='model', created=0, owned_by='everydayai')
        for chat in self._chats.values():
            if self._chat_allowed(org_id, user_id, chat):
                items.append(dict(
                    **common, id=chat.alias, context_window=chat.context_window,
                    max_output_tokens=chat.max_output_tokens,
                    capabilities=dict(type='chat', stream=chat.stream, tools=chat.tools,
                                      max_chat_request_bytes=CHAT_BYTES,
                                      max_inline_media_request_bytes=INLINE_BYTES,
                                      vision=False, **self._effective_chat(chat).media_limits()),
                ))
                if spec := KIE_CHATS.get(chat.model_id):
                    items[-1]['display_name'] = spec.name
                    items[-1]['capabilities'].update(
                        thinking=spec.thinking, vision=chat.allows_media('image_url'), video_input=False,
                    )
                elif chat.model_id in DESKTOP_QWEN:
                    items[-1]['display_name'] = get_model_config(chat.model_id).display_name
                    items[-1]['capabilities'].update(
                        thinking=chat.model_id == 'qwen4-max',
                        vision=chat.allows_media('image_url'),
                        video_input=chat.allows_media('video_url'),
                    )
        for alias, pair in IMAGE_ALIASES.items():
            generation, edit = (self._image_allowed(org_id, user_id, model) for model in pair)
            if generation or edit:
                capabilities = dict(type='image', generation=generation, edit=edit)
                if self._async_queue:
                    capabilities.update(
                        async_queue=True, realtime_notification=True, batch_status=True,
                        max_concurrent_tasks=settings.rate_limit_global_tasks,
                        image_claim_per_minute=self._claim_rate,
                        image_claim_concurrency=CLAIM_PARALLEL,
                    )
                items.append(dict(**common, id=alias, capabilities=capabilities))
        for alias, variants in VIDEO_MODELS.items():
            if any(self._video_allowed(org_id, user_id, model) for model in variants):
                items.append(dict(**common, id=alias, capabilities=dict(type='video', quote_required=True)))
        return dict(object='list', data=items)

    def __call__(self, org_id, user_id):
        items = self.models(org_id, user_id)['data']
        chats = [m['id'] for m in items if m['capabilities']['type'] == 'chat']
        default = next((alias for alias in chats if alias != 'qwen4-max' and alias not in KIE_CHATS), None)
        capabilities = dict(
            chat=bool(chats),
            image_generation=any(m['capabilities'].get('generation') for m in items),
            image_edit=any(m['capabilities'].get('edit') for m in items),
            embeddings=False,
        )
        if self._videos:
            capabilities['video_generation'] = any(m['capabilities']['type'] == 'video' for m in items)
        enabled = self._workspace_ready is not None and self._workspace_ready() is True
        can_generate = (capabilities['image_generation'] or capabilities['image_edit']
                        or capabilities.get('video_generation', False))
        capabilities.update(
            workspace=enabled,
            workspace_chat=enabled and self._workspace_chat and any(
                m['capabilities'].get('max_workspace_images') or m['capabilities'].get('max_workspace_videos') for m in items
            ),
            workspace_edit=enabled and self._workspace_edit and capabilities['image_edit'],
            workspace_outputs=(enabled and can_generate and self._workspace_outputs_ready is not None
                               and self._workspace_outputs_ready() is True),
        )
        return dict(default_model=default, capabilities=capabilities)
