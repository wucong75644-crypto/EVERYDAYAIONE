"""Server-owned company policy. Never infer the tenant or origins from requests."""
import shutil
from dataclasses import replace
from urllib.parse import urlsplit

import oss2
from PIL import features

from api.routes.desktop import build_desktop
from api.routes.desktop_workspace import WORKSPACE_QUOTAS
from services.desktop_workspace import build_workspace
from services.desktop_claims import CLAIM_PATH, CLAIM_RATE, CLAIM_IP_RATE
from core import database
from services.adapters.kie.client import KieClient
from services.desktop_kie_models import KIE_CHATS
from services.desktop_kie_gateway import DesktopGateway, carry_ready
from services.desktop_catalog import ChatModel, DESKTOP_CHATS, DESKTOP_CHAT_IDS, IMAGE_ALIASES
from services.desktop_images import DesktopImages, PrivateReferences
from services.desktop_video_price import VIDEO_MODELS
from services.desktop_video_provider import DesktopVideoProvider
from services.desktop_wecom import _origin
from services.model_gateway import get_model_gateway
from services.sms_service import get_sms_service

# Existing company identity used by the website's enterprise integration.
COMPANY = 'eadc4c11-7e83-4279-a849-cfe0cbf6982b'
QUOTAS = {
    **WORKSPACE_QUOTAS,
    'start': 60, 'qr': 120, 'result': 600, 'cancel': 60, 'send': 5, 'verify': 20,
    'exchange': 60, 'refresh': 120, 'logout': 120, 'bootstrap': 120, 'usage': 30,
    '/api/v1/models': 120, '/api/v1/chat/completions': 60,
    '/api/v1/images/generations': 10, '/api/v1/images/edits': 10,
    CLAIM_PATH: CLAIM_RATE, CLAIM_PATH + ':ip': CLAIM_IP_RATE,
    '/api/desktop/ws-ticket': 30, '/api/desktop/ws-ticket:ip': 180,
    '/api/desktop/images/status': 60, '/api/desktop/images/status:ip': 360,
    'image_async': 50, 'image_async:ip': 150,
    '/api/desktop/requests/{request_id}/cancel': 60,
    '/api/desktop/requests/lookup': 60,
    '/api/desktop/requests/{request_id}': 120,
    '/api/v1/videos/estimate': 20, '/api/v1/videos/generations': 6,
    '/api/v1/videos/{request_id}': 120,
}


def _storage(settings):
    if not all((settings.oss_endpoint, settings.oss_bucket_name, settings.oss_access_key_id,
                settings.oss_access_key_secret)):
        return None
    endpoint = urlsplit(settings.oss_endpoint if '://' in settings.oss_endpoint
                        else 'https://' + settings.oss_endpoint)
    if not endpoint.hostname or endpoint.username or endpoint.password:
        return None
    auth = oss2.Auth(settings.oss_access_key_id, settings.oss_access_key_secret)
    bucket = oss2.Bucket(auth, 'https://' + endpoint.hostname, settings.oss_bucket_name)
    return PrivateReferences(bucket, host=settings.oss_bucket_name + '.' + endpoint.hostname,
                             ttl_seconds=900)


def _chat_models(settings):
    # Missing configuration or missing local validators must never enable attachments.
    endpoint = getattr(settings, 'dashscope_base_url', None)
    if (not isinstance(endpoint, str)
            or endpoint.rstrip('/') != 'https://dashscope.aliyuncs.com/compatible-mode/v1'):
        return DESKTOP_CHATS
    names = {'qwen4-35b-a3b': 'desktop_qwen_fast', 'qwen4-max': 'desktop_qwen_max'}
    models = []
    for chat in DESKTOP_CHATS:
        prefix = names.get(chat.model_id)
        if prefix:
            chat = replace(
                chat,
                **{key: getattr(settings, prefix + '_' + key, None) for key in chat.media_limits()},
                vision=(getattr(settings, prefix + '_vision', False) is True
                        and features.check('webp')),
                video_input=(getattr(settings, prefix + '_video_input', False) is True
                             and shutil.which('ffprobe') is not None),
            )
        models.append(chat)
    return tuple(models)


class _DesktopPool:
    def connection(self, *args, **kwargs):
        return database.get_db().pool.connection(*args, **kwargs)


class _DesktopDatabase:
    """Routes capture the pool at import time. Resolve the singleton only on use."""
    pool = _DesktopPool()

    def table(self, *args, **kwargs):
        return database.get_db().table(*args, **kwargs)

    def rpc(self, *args, **kwargs):
        return database.get_db().rpc(*args, **kwargs)


def build_production(settings):

    if not settings.is_production:
        raise ValueError('Desktop production assembly requires production settings')
    callback = settings.wecom_oauth_redirect_uri or ''
    origin = callback.removesuffix('/api/auth/wecom/callback') if callback.endswith(
        '/api/auth/wecom/callback') else 'https://everydayai.com.cn'
    try:
        if not _origin(origin).startswith('https://'):
            raise ValueError
    except ValueError:
        origin = 'https://everydayai.com.cn'
    try:
        storage = _storage(settings)
    except (ValueError, oss2.exceptions.ClientError):
        # Disable edits without impacting website login or ordinary generation.
        storage = None
    kie_key = (settings.kie_api_key or '').strip()
    from services.provider_callback import provider_callback_url
    images = DesktopImages(client=KieClient(kie_key), storage=storage,
                           callback_url=provider_callback_url(settings, 'kie'),
                           result_hosts={'tempfile.aiquickdraw.com'})

    videos = DesktopVideoProvider(kie_key, storage) if kie_key and storage else None

    chats = _chat_models(settings)
    gateway = get_model_gateway()
    kie_enabled = (getattr(settings, 'desktop_kie_chat_enabled', False) is True
                   and bool(kie_key) and getattr(settings, 'kie_base_url', '').rstrip('/')
                   in {'https://api.kie.ai', 'https://api.kie.ai/v1'})
    if kie_enabled:
        chats += tuple(ChatModel(name, name, spec.context, spec.output, tools=spec.tools,
                                 vision=features.check('webp'))
                       for name, spec in KIE_CHATS.items())
        gateway = DesktopGateway(gateway, kie_key)

    def grant(org, user, model):
        if org != COMPANY or not user:
            return False
        if model in KIE_CHATS:
            return kie_enabled and carry_ready(db.pool)
        if model in DESKTOP_CHAT_IDS:
            return bool((settings.dashscope_api_key or '').strip())
        if any(model in variants for variants in VIDEO_MODELS.values()):
            return videos is not None
        if model not in IMAGE_ALIASES['everydayai-image-sunburst']:
            return False
        return bool(kie_key and (storage or not model.endswith('-image-to-image')))

    db = _DesktopDatabase()
    return build_desktop(
        workspace=build_workspace(storage, settings=settings, db=db) if storage else None,
        db=db, redis=database.get_redis_client(), enabled_orgs={COMPANY},
        public_origin=origin, model_base_url=origin+'/api/v1', frame_origins=[origin],
        quotas=QUOTAS, access_seconds=900, family_seconds=30*86400,
        enterprise_grant=grant, price_version='xl-v1',
        chat_models=chats, require_subscription=False,
        chat=gateway, images=images, sms=get_sms_service(), videos=videos,
    )
