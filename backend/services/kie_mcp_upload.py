"""Personal MCP image ingress; storage and public URLs belong to the existing OSS service."""
import asyncio
import base64
import binascii
from io import BytesIO
import warnings
from uuid import NAMESPACE_URL, uuid5

from PIL import Image, UnidentifiedImageError

from services.storage_service import StorageService
from services.kie_video_models import validate_url


def decode_image(image_data: str) -> tuple[bytes, str]:
    # Bound decoding and verify actual image bytes, not a caller-provided extension/MIME.
    max_encoded = 4 * ((StorageService.MAX_FILE_SIZE + 2) // 3)
    if not image_data or len(image_data) > max_encoded + 64:
        raise ValueError("Image must be nonempty and at most 10MB")
    encoded = image_data
    declared_type = None
    if image_data.startswith('data:'):
        header, separator, encoded = image_data.partition(',')
        if not separator or not header.endswith(';base64'):
            raise ValueError("Expected a base64 image data URL")
        declared_type = header[5:-7]
        if declared_type not in StorageService.ALLOWED_IMAGE_TYPES:
            raise ValueError("Supported images: JPEG, PNG, GIF, WebP")
    if len(encoded) > max_encoded:
        raise ValueError("Image exceeds 10MB")
    try:
        content = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("Invalid base64 image data") from None
    if not content or len(content) > StorageService.MAX_FILE_SIZE:
        raise ValueError("Image must be nonempty and at most 10MB")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(BytesIO(content)) as image:
                content_type = Image.MIME.get(image.format)
                image.verify()
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError,
            Image.DecompressionBombWarning, Image.DecompressionBombError):
        raise ValueError("Invalid or oversized image dimensions") from None
    if content_type not in StorageService.ALLOWED_IMAGE_TYPES:
        raise ValueError("Supported images: JPEG, PNG, GIF, WebP")
    if declared_type and declared_type != content_type:
        raise ValueError("Image bytes do not match the declared MIME type")
    return content, content_type


async def upload_image_data(image_data: str) -> dict:
    content, content_type = await asyncio.to_thread(decode_image, image_data)
    # Same owner as personal-MCP video archival; never attach to website user billing.
    owner = str(uuid5(NAMESPACE_URL, 'everydayai:personal-kie-mcp'))
    url = await StorageService(None).upload_image(
        user_id=owner, file_data=content, content_type=content_type,
    )
    validate_url(url)
    return {'url': url, 'content_type': content_type, 'size': len(content)}
