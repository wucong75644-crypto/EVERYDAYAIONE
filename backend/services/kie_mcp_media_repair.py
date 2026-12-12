"""Repair transport only: preserve image bytes and every creative/billable parameter."""
import asyncio
import base64
from copy import deepcopy
from uuid import uuid4, uuid5, NAMESPACE_URL
from urllib.parse import urlsplit, unquote
import hashlib
import mimetypes

import httpx

IMAGE_FIELDS = ('image_urls', 'reference_image_urls', 'keyframe_urls', 'first_frame_url', 'last_frame_url')


def image_sources(payload):
    result = []
    for field in IMAGE_FIELDS:
        value = payload['input'].get(field)
        if value is None:
            continue
        values = value if isinstance(value, list) else [value]
        if not all(isinstance(url, str) and url.startswith('https://') for url in values):
            raise ValueError('Invalid image transport inputs')
        result.extend(values)
    return list(dict.fromkeys(result))


def owned_object_key(source):
    from services.oss_service import is_configured_external_oss_url
    parsed = urlsplit(source)
    owner = str(uuid5(NAMESPACE_URL, 'everydayai:personal-kie-mcp'))
    short = hashlib.md5(owner.encode(), usedforsecurity=False).hexdigest()[:8]
    key = unquote(parsed.path).lstrip('/')
    if (not is_configured_external_oss_url(source) or parsed.username or parsed.password
            or parsed.port not in (None, 443) or parsed.query or parsed.fragment
            or not key.startswith('personal/'+short+'/images/') or '..' in key.split('/')):
        raise ValueError('Image is not an owned MCP upload')
    return key


async def diagnose_image_access(row):
    """Generic provider 500 is not evidence of image failure; confirm owned URL denial."""
    sources = image_sources(row['payload'])
    if not sources:
        return None
    try:
        for source in sources:
            owned_object_key(source)
        async with asyncio.timeout(10):
            # No credentials, redirects, arbitrary hosts or response-body download.
            async with httpx.AsyncClient(timeout=3, follow_redirects=False) as client:
                for source in sources:
                    async with client.stream('GET', source) as response:
                        if response.status_code in (401, 403, 404, 410):
                            return {'anonymous_http_status': response.status_code,
                                    'owned_image_count': len(sources)}
    except (ValueError, httpx.HTTPError, TimeoutError):
        pass
    return None


async def repair_payload(row):
    from core.config import get_settings
    from services.oss_service import get_oss_service
    from services.workspace_coordination import finish_file_io
    from services.kie_mcp_upload import decode_image
    from services.adapters.kie.client import KieClient
    from services.kie_video_models import validate_url

    sources = image_sources(row['payload'])
    if not sources:
        raise ValueError('No image to repair')
    mapping = {}
    oss = get_oss_service()
    async with asyncio.timeout(80):
        async with httpx.AsyncClient(timeout=25, headers={'Authorization': 'Bearer '+get_settings().kie_api_key}) as client:
            for source in sources:
                key = owned_object_key(source)
                def read_owned():
                    obj = oss.bucket.get_object(key)
                    try:
                        return obj.read(10 * 1024 * 1024 + 1)
                    finally:
                        obj.close()
                content = await finish_file_io(read_owned)
                content, mime = await asyncio.to_thread(decode_image, base64.b64encode(content).decode('ascii'))
                target = await KieClient.upload_image_bytes(client, content, mime, uuid4().hex+(mimetypes.guess_extension(mime) or '.img'))
                validate_url(target)
                mapping[source] = target
    payload = deepcopy(row['payload'])
    for field in IMAGE_FIELDS:
        value = payload['input'].get(field)
        if value is not None:
            payload['input'][field] = [mapping[url] for url in value] if isinstance(value, list) else mapping[value]
    return payload
