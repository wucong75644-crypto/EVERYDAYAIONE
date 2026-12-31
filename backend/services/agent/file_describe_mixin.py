"""文件搜索命中单文件后的描述与多模态返回。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from loguru import logger


class FileDescribeMixin:
    def _file_reference_line(
        self, executor, path: Path, *, sources=None, reference=None, include_read_call=True, single_file=False,
    ) -> str:
        import json
        from services.file_resources import FileTargetResolver
        from services.agent.file_id import compute_fid
        from services.agent.file_path_cache import get_file_cache
        if reference is None:
            reference = FileTargetResolver(self, executor, action="list").reference(path)
        if sources is not None:
            sources.setdefault('list', []).append(reference)
        relative = str(path.relative_to(Path(executor.workspace_root)))
        cache = get_file_cache(self.conversation_id)
        cache.register(relative, workspace=str(path))
        line = (f"  [文件] [{compute_fid(self.org_id, relative)}] {json.dumps(relative, ensure_ascii=False)}"
                f"\n    resource_ref: {reference}")
        if path.suffix.lower() in self._ANALYZE_EXTENSIONS:
            from services.tools.resource_access import resource_boundary
            if not resource_boundary(self).permits("read", relative):
                return line + "\n    已定位文件，当前仅允许列出，未获得读取权限。"
            if not include_read_call:
                return line
            from config.file_call_contract import file_analyze_arguments
            arguments = file_analyze_arguments(resource_ref=reference)
            if single_file:
                line += "\n    已定位文件。下方仅为可选的表格分析参数示例。若本轮允许执行代码、读权覆盖整个工作区且有实际可读路径，也可用 Python 直接分析支持的原件。文件编号和资源引用不能作路径。"
            line += f"\n    按需读表 read_call (file_analyze): {json.dumps(arguments, ensure_ascii=False)}"
        return line

    async def _describe_single_file(
        self,
        executor: Any,
        abs_path: str,
        *, scope: str = "workspace",
    ) -> Any:
        """描述单文件，图片直接返回多模态引用。"""
        from services.agent.agent_result import AgentResult
        from services.agent.file_path_cache import get_file_cache

        name = Path(abs_path).name
        from services.file_resources import FileTargetResolver
        reference = FileTargetResolver(self, executor, action="list").reference(Path(abs_path))
        reference_line = self._file_reference_line(executor, Path(abs_path), reference=reference, single_file=True)
        size_text = self._fmt_size(os.path.getsize(abs_path))
        from services.agent.file_listing_archive import listing_index
        relative_path = str(Path(abs_path).relative_to(executor.workspace_root))
        archive = listing_index([(1, relative_path, reference)], 1, scope=scope, truncated=False)
        cache = get_file_cache(self.conversation_id)
        cache.register(name, workspace=abs_path)
        cache.register(relative_path, workspace=abs_path)
        extension = (
            "." + name.rsplit(".", 1)[-1].lower()
            if "." in name else ""
        )
        is_image = extension in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
        if is_image:
            from schemas.multimodal import FileReadResult

            cdn_url = (
                executor.get_cdn_url(relative_path)
                if hasattr(executor, "get_cdn_url") else ""
            )
            if cdn_url:
                return FileReadResult(
                    type="image",
                    text=f"{name} ({size_text}) — 图片已注入视觉，可直接观察。\n{reference_line}",
                    image_url=cdn_url,
                    _resource_ref=reference,
                    _file_listing_archive=archive,
                )
            logger.warning(f"file_search image | no CDN URL for {abs_path}")
        summary = f"{name} ({size_text})\n{reference_line}"
        if extension not in self._ANALYZE_EXTENSIONS:
            detail = "未核图" if is_image else "尚未读取正文"
            summary += f"\n\n已定位工作区相对路径，{detail}。"
        return AgentResult(
            summary=summary,
            status="success", metadata={"workspace_sources": {"list": [reference]},
                                        "file_listing_archive": archive},
        )

    @staticmethod
    def _fmt_size(size: int) -> str:
        if size < 1024:
            return f"{size} B"
        if size < 1024 * 1024:
            return f"{size / 1024:.1f} KB"
        if size < 1024 * 1024 * 1024:
            return f"{size / (1024 * 1024):.1f} MB"
        return f"{size / (1024 * 1024 * 1024):.1f} GB"
