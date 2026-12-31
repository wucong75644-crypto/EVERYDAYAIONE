"""Personal MCP image ingress; storage and public URLs belong to the existing OSS service."""
import asyncio
from uuid import NAMESPACE_URL, uuid5

from services.image_input import decode_image
from services.storage_service import StorageService
from services.kie_video_models import validate_url


async def upload_image_data(image_data: str) -> dict:
    content, content_type = await asyncio.to_thread(decode_image, image_data)
    # Same owner as personal-MCP video archival; never attach to website user billing.
    owner = str(uuid5(NAMESPACE_URL, 'everydayai:personal-kie-mcp'))
    url = await StorageService(None).upload_image(
        user_id=owner, file_data=content, content_type=content_type,
    )
    validate_url(url)
    return {'url': url, 'content_type': content_type, 'size': len(content)}
