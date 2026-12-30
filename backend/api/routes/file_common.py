"""
文件路由共享模块

提供 workspace 路由共用的 schema、常量和工厂函数。
"""

import os
import stat
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional

from pydantic import BaseModel, Field

from api.deps import OrgCtx
from core.exceptions import AppException

if TYPE_CHECKING:
    from services.file_executor import FileExecutor


# ============================================================
# 共享常量（上传白名单 + 大小上限）
# ============================================================

# workspace 允许的文件扩展名（含图片，所有用户附件统一双写工作区）
WORKSPACE_ALLOWED_EXTENSIONS = frozenset({
    "txt", "csv", "json", "yaml", "yml", "xml", "md", "log", "tsv",
    "py", "js", "ts", "html", "css", "sql",
    "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx",
    "zip",
    # 图片：不含 svg —— SVG 可嵌入 JS 通过 CDN 上下文执行 XSS
    "png", "jpg", "jpeg", "gif", "webp", "bmp",
})

# workspace 单文件大小上限 (100MB)
WORKSPACE_MAX_FILE_SIZE = 100 * 1024 * 1024


# ============================================================
# 共享 Schema
# ============================================================


class WorkspaceFileItem(BaseModel):
    """workspace 文件列表项"""
    name: str
    is_dir: bool
    size: int = 0
    modified: str = ""
    cdn_url: Optional[str] = None
    thumbnail_url: Optional[str] = None
    mime_type: Optional[str] = None
    workspace_path: Optional[str] = None


class WorkspacePathRequest(BaseModel):
    """单路径请求"""
    path: str = Field(..., description="相对路径", max_length=500)


class WorkspaceSuccessResponse(BaseModel):
    """通用成功响应"""
    success: bool = True


# ============================================================
# 工厂：构建 FileExecutor 实例
# ============================================================


def get_executor(ctx: OrgCtx) -> "FileExecutor":
    """构建 FileExecutor 实例（workspace 路由共用）"""
    from core.config import get_settings
    from services.file_executor import FileExecutor

    settings = get_settings()
    if not settings.file_workspace_enabled:
        raise AppException(
            code="FILE_WORKSPACE_DISABLED",
            message="文件操作功能未启用",
            status_code=403,
        )
    return FileExecutor(
        workspace_root=settings.file_workspace_root,
        user_id=ctx.user_id,
        org_id=ctx.org_id,
    )


def resolve_preview_file(executor: "FileExecutor", path: Optional[str], url: Optional[str]):
    """Resolve a single local locator. A URL never grants access or initiates a fetch."""
    from urllib.parse import unquote, urlsplit

    if (path is None) == (url is None) or not (path or url or "").strip():
        raise AppException(code="MISSING_PATH", message="请仅提供一个文件路径或链接", status_code=400)
    if url is not None:
        from core.config import get_settings
        try:
            parsed = urlsplit(url)
            prefix = "/workspace/"
            if parsed.scheme not in ("http", "https") or not parsed.hostname or not parsed.path.startswith(prefix):
                raise ValueError
            key = Path(unquote(parsed.path[len(prefix):], errors="strict"))
            if key.is_absolute() or ".." in key.parts:
                raise ValueError
            path = str(Path(get_settings().file_workspace_root).resolve() / key)
        except ValueError:
            raise AppException(code="INVALID_URL", message="仅支持工作区文件链接", status_code=400) from None
    try:
        target = executor.resolve_safe_path(path)
        if target.is_file():
            return target
    except PermissionError:
        raise AppException(code="FILE_FORBIDDEN", message="无权查看该文件", status_code=403) from None
    except (OSError, ValueError, RuntimeError):
        pass
    raise AppException(code="FILE_NOT_FOUND", message="文件不可用", status_code=404)


def open_preview_file(target: Path, root: Path):
    """Pin a regular file without following links swapped after path validation."""
    try:
        relative = target.relative_to(root)
        with ExitStack() as stack:
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, directory)
            for part in relative.parts[:-1]:
                directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                stack.callback(os.close, directory)
            fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            source = os.fdopen(fd, "rb")
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or not os.path.samestat(info, target.lstat()):
                    raise OSError
                return source
            except BaseException:
                source.close()
                raise
    except (OSError, ValueError):
        raise AppException(code="FILE_CHANGED", message="文件已变更或不可用", status_code=409) from None
