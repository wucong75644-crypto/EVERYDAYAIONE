"""
Office 文档转 PDF 预览路由

支持的输入：pptx / ppt / doc（docx 走前端 mammoth.js，不经此处）
转换工具：LibreOffice headless (`soffice --headless --convert-to pdf`)
缓存仅使用按主体、源文件与版本分隔的 v2 对象。

返回：直接 stream PDF（带 inline disposition），让前端 iframe / PDF.js 渲染
"""

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from loguru import logger
from pydantic import BaseModel, Field

from api.deps import OrgCtx
from core.database import get_db
from core.exceptions import AppException, ValidationError
from services.websocket_manager import active_task_identity

from .file_common import get_executor, open_preview_file, resolve_preview_file

router = APIRouter()

# 支持的输入扩展名 → LibreOffice 都能处理
SUPPORTED_OFFICE_EXTS = {"pptx", "ppt", "doc"}
# 转换超时（秒）— 防大文件卡死
LIBREOFFICE_TIMEOUT = 60
# OSS 缓存前缀
CACHE_KEY_PREFIX = "workspace-preview-cache"


class PreviewRenderRequest(BaseModel):
    """Office 文档转 PDF 请求"""
    workspace_path: str | None = Field(default=None, max_length=500)
    url: str | None = Field(default=None, max_length=2048)


def _version(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _snapshot(target, root, ctx, copy):
    """Open each component beneath the workspace without following replaced links."""
    relative = target.relative_to(root)
    digest = hashlib.sha256()
    with open_preview_file(target, root) as src, copy.open("xb") as output:
        fd = src.fileno()
        info = os.fstat(fd)
        version = _version(info)
        digest.update(json.dumps([ctx.user_id, ctx.org_id, str(root), str(relative), version]).encode())
        remaining = info.st_size
        while remaining:
            chunk = src.read(min(1024 * 1024, remaining))
            if not chunk:
                raise OSError
            digest.update(chunk)
            output.write(chunk)
            remaining -= len(chunk)
        if _version(os.fstat(fd)) != version:
            raise OSError
    return version, f"{CACHE_KEY_PREFIX}/v2/{digest.hexdigest()}.pdf"


def _convert_to_pdf_sync(src: Path) -> bytes:
    """
    LibreOffice headless 转 PDF（同步阻塞，由 asyncio.to_thread 调用）

    Raises:
        TimeoutError: 转换超时（默认 60s）
        RuntimeError: 转换进程失败
    """
    binary = shutil.which("libreoffice") or shutil.which("soffice")
    if not binary:
        raise RuntimeError("未安装 LibreOffice")
    with tempfile.TemporaryDirectory(prefix="lo-convert-") as outdir:
        # An isolated profile prevents forwarding the document to another running instance.
        profile = (Path(outdir) / "profile").as_uri()
        try:
            subprocess.run(
                [binary, f"-env:UserInstallation={profile}", "--headless",
                 "--convert-to", "pdf", str(src), "--outdir", outdir],
                check=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=LIBREOFFICE_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            raise TimeoutError(f"转换超时（>{LIBREOFFICE_TIMEOUT}s）")
        except (subprocess.CalledProcessError, FileNotFoundError):
            raise RuntimeError("libreoffice 转换失败") from None

        # 输出文件：outdir/{src 文件名去扩展名}.pdf
        out_pdf = Path(outdir) / f"{src.stem}.pdf"
        if not out_pdf.exists():
            raise RuntimeError("libreoffice 未生成 PDF 输出")
        return out_pdf.read_bytes()


@router.post(
    "/workspace/preview/render",
    summary="把 Office 文档（pptx/ppt/doc）转 PDF 用于浏览器预览",
)
async def render_office_to_pdf(ctx: OrgCtx, body: PreviewRenderRequest):
    """Authorize the original file before every lookup, including cache hits."""
    try:
        return await asyncio.to_thread(_render, ctx, body)
    except TimeoutError:
        raise AppException(code="CONVERT_TIMEOUT", message="转换超时", status_code=504) from None
    except (OSError, ValueError):
        raise AppException(code="FILE_CHANGED", message="文件已变更或不可用", status_code=409) from None
    except RuntimeError:
        raise AppException(code="CONVERT_FAILED", message="文件转换失败，请下载查看", status_code=500) from None


def _render(ctx, body):
    from services.oss_service import get_oss_service

    executor = get_executor(ctx)
    target = resolve_preview_file(executor, body.workspace_path, body.url)
    if target.suffix[1:].lower() not in SUPPORTED_OFFICE_EXTS:
        raise ValidationError(message="不支持的转换类型")
    root = Path(executor.workspace_root)

    def recheck():
        current = resolve_preview_file(executor, body.workspace_path, body.url)
        if current != target or _version(current.stat()) != version:
            raise OSError
        if not active_task_identity(get_db(), ctx.user_id, ctx.org_id):
            raise AppException(code="FILE_FORBIDDEN", message="无权查看该文件", status_code=403)

    with tempfile.TemporaryDirectory(prefix="office-source-") as tmp:
        source = Path(tmp) / ("source" + target.suffix)
        version, key = _snapshot(target, root, ctx, source)
        recheck()
        oss = get_oss_service()
        cached = None
        try:
            if oss.bucket.object_exists(key):
                cached = oss.bucket.get_object(key).read()
        except Exception:
            logger.warning("Office preview cache lookup failed")
        if cached is not None:
            recheck()
            return _stream_pdf(cached, target.name)

        pdf = _convert_to_pdf_sync(source)
        recheck()
        try:
            oss.bucket.put_object(key, pdf, headers={
                "Content-Type": "application/pdf", "x-oss-object-acl": "private",
            })
        except Exception:
            logger.warning("Office preview cache store failed")
        recheck()
        return _stream_pdf(pdf, target.name)


def _stream_pdf(pdf_bytes: bytes, source_name: str) -> StreamingResponse:
    """以 inline disposition stream PDF（浏览器 inline 渲染，不触发下载）"""
    # 用源文件名 + .pdf 后缀，便于用户保存时识别
    pdf_name = source_name.rsplit(".", 1)[0] + ".pdf"

    def iter_bytes():
        yield pdf_bytes

    encoded_name = quote(pdf_name)
    headers = {
        "Content-Disposition": f"inline; filename*=UTF-8''{encoded_name}",
        "Cache-Control": "private, no-store",
    }
    return StreamingResponse(iter_bytes(), media_type="application/pdf", headers=headers)
