"""多模态消息中的文本和媒体内容部件。"""

from typing import Literal, Optional

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class TextQuote(BaseModel):
    """Half-open Unicode code point range in one immutable text block."""

    model_config = ConfigDict(extra="forbid")

    source_message_id: UUID
    source_content_index: int = Field(strict=True, ge=0)
    start: int = Field(strict=True, ge=0)
    end: int = Field(strict=True, gt=0)
    excerpt: str = Field(min_length=1, max_length=16000)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_artifact_id: str | None = Field(default=None, min_length=1, max_length=256)


class TextPart(BaseModel):
    """文本内容。"""

    type: Literal["text"] = "text"
    text: str
    quote: Optional[TextQuote] = None
    image_confirmation_pending: Optional[bool] = None
    content_artifact_id: Optional[str] = None
    content_incomplete: Optional[bool] = None
    content_delivery_id: Optional[str] = None
    content_append_only: Optional[bool] = None


class ImagePart(BaseModel):
    """图片内容及可选的 Workspace 资产信息。"""

    type: Literal["image"] = "image"
    url: Optional[str] = None
    original_url: Optional[str] = None
    thumbnail_url: Optional[str] = None
    preview_url: Optional[str] = None
    download_url: Optional[str] = None
    asset_id: Optional[str] = None
    task_id: Optional[str] = None
    source_task_id: Optional[str] = None
    source_message_id: Optional[str] = None
    source_content_index: Optional[int] = None
    image_presentation: Optional[Literal['existing_image']] = None
    has_transparency: Optional[bool] = None
    quality_checks: Optional[dict] = None
    width: Optional[int] = None
    height: Optional[int] = None
    alt: Optional[str] = None
    failed: Optional[bool] = None
    error: Optional[str] = None
    retry_context: Optional[dict] = None
    name: Optional[str] = None
    workspace_path: Optional[str] = None
    size: Optional[int] = None
    mime_type: Optional[str] = None


class VideoPart(BaseModel):
    """视频内容。"""

    type: Literal["video"] = "video"
    url: str
    duration: Optional[float] = None
    thumbnail: Optional[str] = None


class AudioPart(BaseModel):
    """音频内容。"""

    type: Literal["audio"] = "audio"
    url: str
    duration: Optional[float] = None
    transcript: Optional[str] = None


class FilePart(BaseModel):
    """文件内容及任务级资产身份。"""

    type: Literal["file"] = "file"
    url: str
    name: str
    mime_type: str
    size: Optional[int] = None
    workspace_path: Optional[str] = None
    asset_id: Optional[str] = None
