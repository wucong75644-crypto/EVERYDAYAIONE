"""
工作区批量下载路由

- POST /workspace/download_zip: 流式 ZIP 打包多文件/文件夹

单文件下载走 CDN 直连(OSS ObjectMeta 自带 Content-Disposition: attachment),
不需要后端代理。批量必须经后端代理(CDN 无法在线打 ZIP)。
"""

import asyncio
import re
from datetime import datetime
from pathlib import Path
from typing import List
from urllib.parse import quote

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from loguru import logger
from pydantic import BaseModel, Field, field_validator, model_validator

from api.deps import OrgCtx, ScopedDB
from core.exceptions import AppException

from .file_common import get_executor

router = APIRouter()


_ZIP_MAX_FILES = 500
_ZIP_MAX_TOTAL_BYTES = 2 * 1024 ** 3  # 2 GB


def _validate_archive_path(value: str) -> str:
    # Archive names are untrusted too: reject paths that escape on extraction,
    # including Windows separators/drive prefixes, before passing to zipstream.
    if (not value or re.search(r'[\\:\x00-\x1f\x7f<>"|?*]', value)
            or any(not part or part in {".", ".."} or part != part.rstrip(" .") for part in value.split("/"))
            or value == "_errors.txt"):
        raise ValueError("ZIP 内路径必须是安全的相对文件路径")
    return value


class WorkspaceDownloadZipRequest(BaseModel):
    """批量下载请求"""
    paths: List[str] = Field(..., min_length=1, max_length=_ZIP_MAX_FILES,
                             description="文件或文件夹相对路径列表")
    archive_paths: List[str] | None = Field(None, min_length=1, max_length=_ZIP_MAX_FILES,
                                          description="与 paths 一一对应的 ZIP 内文件路径，仅用于文件")
    archive_name: str | None = Field(None, min_length=1, max_length=180)

    @field_validator("archive_paths")
    @classmethod
    def validate_archive_paths(cls, values):
        if values is not None:
            for value in values:
                _validate_archive_path(value)
                if len(value) > 500:
                    raise ValueError("ZIP 内路径过长")
            if len({value.casefold() for value in values}) != len(values):
                raise ValueError("ZIP 内文件路径不能重复")
        return values

    @field_validator("archive_name")
    @classmethod
    def validate_archive_name(cls, value):
        if value is not None:
            _validate_archive_path(value)
            if "/" in value or not value.lower().endswith(".zip"):
                raise ValueError("下载文件名必须是不含目录的 ZIP 名称")
        return value

    @model_validator(mode="after")
    def validate_mapping(self):
        if self.archive_paths is not None and len(self.archive_paths) != len(self.paths):
            raise ValueError("ZIP 内路径必须与文件路径一一对应")
        return self


def _collect_zip_targets(
    executor,
    paths: List[str],
    archive_paths: List[str] | None = None,
) -> tuple[list[tuple[Path, str]], list[str]]:
    """
    收集 ZIP 打包目标：解析 + 校验 + 递归展开 + 统计大小。

    返回 (targets, errors)：
      - targets: [(绝对路径, ZIP 内 arcname)]
      - errors:  [跳过原因] —— 不存在、越权、IO 异常
    """
    targets: list[tuple[Path, str]] = []
    errors: list[str] = []
    total = 0

    for index, raw in enumerate(paths):
        try:
            abs_path = executor.resolve_safe_path(raw)
        except (PermissionError, ValueError) as exc:
            errors.append(f"{raw}: 路径越权或不合法 ({exc})")
            continue

        if not abs_path.exists():
            errors.append(f"{raw}: 文件不存在")
            continue

        # 文件：直接加入，arcname 用文件名（避免 ZIP 内出现 NAS 路径前缀）
        if abs_path.is_file():
            targets.append((abs_path, archive_paths[index] if archive_paths is not None else abs_path.name))
            total += abs_path.stat().st_size
            if len(targets) > _ZIP_MAX_FILES:
                raise ValueError("TOO_MANY_FILES")
            if total > _ZIP_MAX_TOTAL_BYTES:
                raise ValueError("TOO_LARGE")
            continue

        # 目录：递归收集所有文件，保留目录结构
        if abs_path.is_dir():
            if archive_paths is not None:
                errors.append(f"{raw}: 自定义 ZIP 内路径仅支持文件")
                continue
            base = abs_path.name
            for sub in abs_path.rglob("*"):
                if not sub.is_file():
                    continue
                # 与 listdir/search 行为对齐:跳过隐藏文件(如 .meta.json sidecar)
                if sub.name.startswith("."):
                    continue
                try:
                    rel = sub.relative_to(abs_path)
                    arc = f"{base}/{rel.as_posix()}"
                    targets.append((sub, arc))
                    total += sub.stat().st_size
                    if len(targets) > _ZIP_MAX_FILES:
                        raise ValueError("TOO_MANY_FILES")
                    if total > _ZIP_MAX_TOTAL_BYTES:
                        raise ValueError("TOO_LARGE")
                except OSError as e:
                    errors.append(f"{sub}: {e}")

    return targets, errors


def _resolve_archive_name(paths: List[str]) -> str:
    """决定 ZIP 文件名：单文件夹 → 文件夹名.zip / 其他 → workspace-{ts}.zip"""
    if len(paths) == 1:
        first = paths[0].rstrip("/").split("/")[-1]
        if first:
            return f"{first}.zip"
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"workspace-{ts}.zip"


def _ascii_fallback(name: str) -> str:
    """
    RFC 6266 兼容的 ASCII filename fallback。

    HTTP header 必须 latin-1 编码，含中文/控制字符的 archive_name 直接塞
    `filename="..."` 会让 uvicorn ASGI 层抛 UnicodeEncodeError → 500。
    非 ASCII 字符走 `filename*=UTF-8''xxx`（quote 编码），filename= 部分
    则取此函数返回的 ASCII 安全版本。

    同时清理 " \\ CR LF —— 防 header 注入。
    """
    safe = re.sub(r"[^\x20-\x7e]", "_", name)
    safe = safe.replace('"', "_").replace("\\", "_")
    if not safe.lower().endswith(".zip"):
        return "download.zip"
    return safe


@router.post(
    "/workspace/download_zip",
    summary="批量下载workspace文件为ZIP",
)
async def download_workspace_zip(
    ctx: OrgCtx,
    body: WorkspaceDownloadZipRequest,
):
    """打包多个文件/文件夹为 ZIP，流式返回。

    单文件下载请走 CDN 直连(OSS ObjectMeta 自带 attachment header,前端 a.click 即可)。
    本端点专用于多文件/文件夹的批量打包,CDN 无法在线打 ZIP。

    - ZIP 内文件名使用 UTF-8（zipstream-ng 默认）
    - 路径全部经 executor.resolve_safe_path 校验
    - 上限：500 文件 / 2GB；超出返回 413
    - 不存在 / 越权的条目写入 _errors.txt 入 ZIP 末尾，不阻塞下载
    - 可选 archive_paths 为文件指定 ZIP 内分类路径，不改变工作区原文件
    """
    from zipstream import ZIP_DEFLATED, ZipStream

    executor = get_executor(ctx)

    # 收集 + 校验（同步阻塞 IO 走线程池）
    try:
        targets, errors = await asyncio.to_thread(_collect_zip_targets, executor, body.paths, body.archive_paths)
    except ValueError as e:
        if str(e) == "TOO_MANY_FILES":
            raise AppException(code="TOO_MANY_FILES",
                               message=f"文件数超过 {_ZIP_MAX_FILES} 个，请分批下载",
                               status_code=413)
        if str(e) == "TOO_LARGE":
            raise AppException(code="TOO_LARGE",
                               message="总大小超过 2GB，请分批下载",
                               status_code=413)
        raise

    if not targets:
        raise AppException(
            code="FILE_NOT_FOUND",
            message="所选文件均不存在或无法访问",
            status_code=404,
        )

    # 构建流式 ZIP（compress_level=1 取速度优先；图片/视频本身已压缩）
    zs = ZipStream(compress_type=ZIP_DEFLATED, compress_level=1)
    for abs_path, arcname in targets:
        try:
            zs.add_path(str(abs_path), arcname=arcname)
        except OSError as e:
            errors.append(f"{arcname}: {e}")

    # 错误清单作为 _errors.txt 一并打包（仅有错误时）
    if errors:
        zs.add(("\n".join(errors)).encode("utf-8"), arcname="_errors.txt")

    archive_name = body.archive_name or _resolve_archive_name(body.paths)
    total_size = sum(p.stat().st_size for p, _ in targets if p.exists())
    logger.info(
        f"Workspace ZIP | user={ctx.user_id} | files={len(targets)} | "
        f"size={total_size} | errors={len(errors)} | name={archive_name}"
    )

    # RFC 6266 双轨命名：filename= 用 ASCII fallback（latin-1 兼容 + 防注入），
    # filename*= 用 RFC 5987 UTF-8 percent-encoding 承载真实中文名
    ascii_name = _ascii_fallback(archive_name)
    encoded_name = quote(archive_name)
    headers = {
        "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded_name}",
    }
    return StreamingResponse(zs, media_type="application/zip", headers=headers)


@router.get("/result/{ref}")
def download_result_file(ref: str, ctx: OrgCtx, db: ScopedDB, conversation_id: str, call_id: str):
    """Reopen an authorized tool attachment without issuing a transferable URL."""
    from fastapi import Response
    from services.tools.mcp_resource import load_result_file, MCPError
    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    try:
        data = load_result_file(db, ref, org_id=ctx.org_id, user_id=ctx.user_id,
                                conversation_id=conversation_id, call_id=call_id)
    except MCPError:
        return Response(status_code=404, headers=headers)
    headers["Content-Disposition"] = 'attachment; filename="result.txt"'
    return Response(content=data, media_type="text/plain", headers=headers)
