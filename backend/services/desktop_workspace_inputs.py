"""Resolve only validated desktop asset references, never client-supplied URLs."""
from time import monotonic
from typing import Annotated
from uuid import UUID

from pydantic import AfterValidator, Field

from services.desktop_inference import InferenceError
from services.desktop_chat_media import consume_visual


def _canonical(value: str) -> str:
    normalized = str(UUID(value))
    if normalized != value.lower():
        raise ValueError('Expected an asset UUID')
    return normalized


AssetId = Annotated[str, Field(min_length=36, max_length=36, json_schema_extra={'format': 'uuid'}),
                    AfterValidator(_canonical)]


def _workspace(request):
    workspace = getattr(request.app.state, 'desktop_workspace', None)
    if workspace is None:
        raise InferenceError(400, 'unsupported_capability', '当前未开放工作区素材')
    return workspace


def check_deadline(request):
    deadline = request.scope.get('desktop.chat_media_deadline')
    if deadline is not None and monotonic() >= deadline:
        raise InferenceError(503, 'media_capacity', '素材处理耗时过长，请稍后重试')


async def resolve_chat(request, actor, messages):
    """Rewrite the sampling copy only. Keep order, keyed by validated ID and kind."""
    resolved = {}
    sizes = {}
    for message in messages:
        if not isinstance(message.get('content'), list):
            continue
        for part in message['content']:
            field = part['type']
            if field not in ('image_url', 'video_url') or 'asset_id' not in part[field]:
                continue
            asset_id = part[field]['asset_id']
            kind = field.removesuffix('_url')
            if (asset_id, kind) not in resolved:
                workspace = _workspace(request)
                # Leave headroom for the 300 s reverse proxy and signed URL expiry.
                ttl = getattr(getattr(workspace, 'storage', None), 'ttl', None)
                budget = min(240, ttl * 0.8) if type(ttl) is int else 240
                request.scope.setdefault('desktop.chat_media_deadline', monotonic() + budget)
                check_deadline(request)
                sizes[asset_id, kind] = []
                if hasattr(type(workspace), 'resolve_chat_media'):
                    url = await workspace.resolve_chat_media(actor, asset_id, kind, sizes[asset_id, kind])
                else:
                    url = await workspace.resolve(actor, asset_id, kind)
                resolved[asset_id, kind] = url
                check_deadline(request)
            consume_visual(request.scope, sizes[asset_id, kind])
            part[field] = {'url': resolved[asset_id, kind]}
    return tuple(resolved)


async def validate_edit(request, actor, asset_ids):
    workspace = _workspace(request)
    hashes = {}
    for asset_id in dict.fromkeys(asset_ids):
        hashes[asset_id] = await workspace.validate_edit(actor, asset_id)
    return [hashes[asset_id] for asset_id in asset_ids]


async def resolve_edit(request, actor, asset_ids):
    return await sign_edit(_workspace(request), actor, asset_ids)


async def sign_edit(workspace, actor, asset_ids, *, expected=None, renew=None):
    urls = {}
    hashes = dict(zip(asset_ids, expected, strict=True)) if expected is not None else {}
    for asset_id in dict.fromkeys(asset_ids):
        if renew is not None:
            await renew()
        kwargs = {'expected_sha256': hashes[asset_id]} if hashes else {}
        urls[asset_id] = await workspace.resolve(actor, asset_id, 'image', edit=True, **kwargs)
    return [urls[asset_id] for asset_id in asset_ids]


async def recheck_assets(request, actor, assets):
    """Admission to the provider may come after a queue wait or an asset removal."""
    for asset_id, kind in assets:
        await _workspace(request).check(actor, asset_id, kind)
