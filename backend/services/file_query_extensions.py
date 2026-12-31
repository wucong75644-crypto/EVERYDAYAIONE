"""
file_list / file_search / file_info / file_edit 扩展（FileExecutor mixin）

将文件查询和编辑操作从 FileExecutor 中拆出。
FileExecutor 通过继承 FileQueryExtensionsMixin 获得这些能力。

假设宿主类（FileExecutor）提供：
- resolve_safe_path(path: str) -> Path
- _format_size(size: int) -> str
- _is_text_file(path: Path) -> bool
- _root: Path（workspace 根目录）

常量由本模块从 file_executor 导入。
"""

import mimetypes
import re
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from loguru import logger
from services.workspace_coordination import coordinated_file_write


def upload_search_name(item: Path) -> str | None:
    """Search hint only. Mirrors FileExecutor.generate_unique_filename, never a locator."""
    if not item.suffix or not re.search(r"_[0-9a-f]{6}\Z", item.stem):
        return None
    if not item.is_file():
        return None
    return item.stem[:-7] + item.suffix


def upload_name_matches(item, query, *, aliases_only=False):
    """Use the existing name equivalence for discovery, never for a file grant."""
    from services.agent.file_path_cache import normalize_filename
    alias = upload_search_name(item)
    if aliases_only and alias is None:
        return False

    def matches(name):
        return name == query or normalize_filename(name) == normalize_filename(query)

    return bool(alias and matches(alias)) or (not aliases_only and matches(item.name) and item.is_file())


def search_name_match(item, relative, keyword, file_pattern, *, original_name=None):
    """None excludes even content search. False leaves content search eligible."""
    from fnmatch import fnmatch
    if original_name is not None:
        return True if upload_name_matches(item, original_name) else None
    alias = upload_search_name(item)
    if file_pattern and not (
        fnmatch(item.name, file_pattern) or fnmatch(relative, file_pattern)
        or (alias and (fnmatch(alias, file_pattern)
                       or fnmatch(str(Path(relative).with_name(alias)), file_pattern)))
    ):
        return None
    needle = keyword.lower()
    return needle in item.name.lower() or (alias is not None and needle in alias.lower())


# 搜索时跳过的目录（从 file_executor 搬过来，搜索专用）
_SKIP_SEARCH_DIRS = frozenset({
    "staging", "__pycache__", "node_modules",
    ".git", ".svn", ".hg",
})


def listing_count(total: int, truncated: bool) -> str:
    return f"仅显示 {total} 项（结果不完整）" if truncated else f"共 {total} 项"


def directory_children(target: Path, show_hidden: bool = False, *, check_entry=None):
    """Candidates for both a one-level listing and its version check."""
    from services.file_executor import _BLOCKED_EXTENSIONS, _BLOCKED_NAMES

    for index, item in enumerate(target.iterdir(), 1):
        if check_entry is not None:
            check_entry(index)
        if not show_hidden and item.name.startswith("."):
            continue
        if item.name in _BLOCKED_NAMES or item.name == "staging":
            continue
        if item.suffix.lower() in _BLOCKED_EXTENSIONS or item.is_symlink():
            continue
        yield item


class FileQueryExtensionsMixin:
    """文件查询 + 编辑操作扩展"""

    async def file_list_entries(
        self,
        path: str = ".",
        show_hidden: bool = False,
        path_filter=None,
    ) -> Dict[str, Any]:
        """列出目录内容（结构化数据）

        Returns:
            {"path": str, "dirs": [...], "files": [...], "error": str|None,
             "truncated": bool}
        """
        from services.file_executor import _MAX_LIST_ENTRIES

        target = self.resolve_safe_path(path)

        if not target.exists():
            return {"path": path, "dirs": [], "files": [], "error": f"目录不存在: {path}", "truncated": False}
        if not target.is_dir():
            return {"path": path, "dirs": [], "files": [], "error": f"不是目录: {path}", "truncated": False}

        dirs: List[Dict[str, Any]] = []
        files: List[Dict[str, Any]] = []
        truncated = False
        try:
            count = 0
            for item in sorted(directory_children(target, show_hidden)):
                if path_filter is not None and not path_filter(item):
                    continue
                try:
                    st = item.stat()
                    if count >= _MAX_LIST_ENTRIES:
                        truncated = True
                        break
                    entry = {
                        "name": item.name,
                        "size": st.st_size,
                        "modified": datetime.fromtimestamp(
                            st.st_mtime, tz=timezone.utc,
                        ).strftime("%Y-%m-%d %H:%M"),
                        "abs_path": str(item),
                    }
                    if item.is_dir():
                        dirs.append(entry)
                    else:
                        files.append(entry)
                except (PermissionError, OSError):
                    continue
                count += 1
        except PermissionError:
            return {"path": path, "dirs": [], "files": [], "error": f"无权限访问目录: {path}", "truncated": False}

        return {"path": path, "dirs": dirs, "files": files, "error": None, "truncated": truncated}

    async def file_list(
        self,
        path: str = ".",
        show_hidden: bool = False,
    ) -> str:
        """列出目录内容（格式化文本，供 API route 和无句柄场景使用）"""
        from services.file_executor import _MAX_LIST_ENTRIES

        data = await self.file_list_entries(path, show_hidden)

        if data["error"]:
            return data["error"]
        if not data["dirs"] and not data["files"]:
            return f"目录为空: {path}"

        total = len(data["dirs"]) + len(data["files"])
        lines = [f"目录: {path} | {listing_count(total, data['truncated'])}"]
        lines.append("─" * 60)
        for d in data["dirs"]:
            lines.append(f"  [目录] {d['name']}/\t\t{d['modified']}")
        for f in data["files"]:
            size_str = self._format_size(f["size"])
            lines.append(f"  [文件] {f['name']}\t{size_str}\t{f['modified']}")
            lines.append(f"         abs: {f['abs_path']}")

        if data["truncated"]:
            lines.append(f"\n已达显示上限（{_MAX_LIST_ENTRIES}项），部分条目未显示")

        return "\n".join(lines)

    async def file_search_entries(
        self, keyword: str = "", path: str = ".", search_content: bool = False,
        file_pattern: Optional[str] = None,
        path_filter=None,
    ) -> Dict[str, Any]:
        """Structured hits are authoritative; presentation never feeds identity."""
        from services.file_executor import _MAX_READ_SIZE, _MAX_SEARCH_RESULTS
        from services.file_resources import workspace_entries
        target = self.resolve_safe_path(path)
        if not target.is_dir():
            return {"entries": [], "truncated": False, "error": f"目录不存在: {path}"}
        entries = []
        truncated = False
        # os.walk yields directories before their children. Record coverage of
        # matching directories in this same pass, after access filtering.
        matched_dirs = {}
        all_files_matched = True
        from services.tools.file_calls import active_file_call
        prepared = active_file_call("file_search")
        original_name = prepared.upload_name if prepared is not None else None
        for item in workspace_entries(self, path):
            if path_filter is not None and not path_filter(item):
                continue
            relative = str(item.relative_to(self._root))
            matches = search_name_match(item, relative, keyword, file_pattern, original_name=original_name)
            if matches is None:
                if not item.is_dir():
                    all_files_matched = False
                if item.parent in matched_dirs:
                    matched_dirs[item.parent]['children_complete'] = False
                continue
            hit = {"path": relative, "abs_path": str(item), "name": item.name,
                   "is_dir": item.is_dir(), "line": None, "preview": None}
            if not matches and search_content and item.is_file() and self._is_text_file(item):
                if item.stat().st_size <= _MAX_READ_SIZE:
                    text = item.read_text(encoding="utf-8", errors="ignore")
                    for line_no, line in enumerate(text.splitlines(), 1):
                        if keyword.lower() in line.lower():
                            hit.update(line=line_no, preview=line.strip()[:100])
                            matches = True
                            break
            if matches:
                if len(entries) == _MAX_SEARCH_RESULTS:
                    truncated = True
                    break
                entries.append(hit)
                if hit['is_dir']:
                    matched_dirs[item] = hit
                    hit['children_complete'] = True
            else:
                if not hit['is_dir']:
                    all_files_matched = False
                if item.parent in matched_dirs:
                    matched_dirs[item.parent]['children_complete'] = False
        if truncated:
            for hit in matched_dirs.values():
                hit['children_complete'] = False
        return {"entries": entries, "truncated": truncated, "error": None,
                "all_files_matched": all_files_matched and not truncated}

    async def file_search(
        self, keyword: str = "", path: str = ".", search_content: bool = False,
        file_pattern: Optional[str] = None,
    ) -> str:
        data = await self.file_search_entries(keyword, path, search_content, file_pattern)
        if data["error"]:
            return data["error"]
        if not data["entries"]:
            mode = "文件名+内容" if search_content else "文件名"
            return f"未找到匹配「{keyword}」的结果（{mode}搜索）"
        lines = []
        for hit in data["entries"]:
            suffix = f":{hit['line']} | {hit['preview']}" if hit["line"] is not None else ""
            tag = "目录" if hit["is_dir"] else "文件"
            lines.append(f"  [{tag}] {hit['path']}{suffix}")
        header = f"搜索「{keyword}」| 找到 {len(lines)} 项"
        if data["truncated"]:
            header += "（已达上限，结果不完整）"
        return header + "\n" + "─" * 60 + "\n" + "\n".join(lines)

    async def file_info(self, path: str) -> str:
        """获取文件/目录元信息"""
        target = self.resolve_safe_path(path)

        if not target.exists():
            return f"路径不存在: {path}"

        st = target.stat()
        info_lines = [
            f"路径: {path}",
            f"类型: {'目录' if target.is_dir() else '文件'}",
            f"大小: {self._format_size(st.st_size)}",
            f"修改时间: {datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}",
            f"创建时间: {datetime.fromtimestamp(st.st_ctime, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}",
        ]

        if target.is_file():
            mime, _ = mimetypes.guess_type(str(target))
            info_lines.append(f"MIME: {mime or '未知'}")
            info_lines.append(f"可读文本: {'是' if self._is_text_file(target) else '否'}")

        if target.is_dir():
            try:
                count = sum(1 for _ in target.iterdir())
                info_lines.append(f"子项数量: {count}")
            except PermissionError:
                info_lines.append("子项数量: 无权限")

        mode = stat.filemode(st.st_mode)
        info_lines.append(f"权限: {mode}")

        return "\n".join(info_lines)

    @coordinated_file_write
    async def file_edit(
        self,
        path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> str:
        """精确字符串替换（对标 Claude Code Edit 工具）"""
        from services.file_executor import FileOperationError

        target = self.resolve_safe_path(path)

        if not target.exists():
            raise FileOperationError(f"文件不存在: {path}")
        if not target.is_file():
            raise FileOperationError(f"不是文件: {path}")
        if not self._is_text_file(target):
            raise FileOperationError(f"二进制文件不支持编辑: {path}")
        if old_string == new_string:
            raise FileOperationError("old_string 和 new_string 相同，无需修改")

        try:
            content = target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            try:
                content = target.read_text(encoding="gbk")
            except Exception:
                raise FileOperationError(f"无法解码文件 {path}")

        count = content.count(old_string)
        if count == 0:
            raise FileOperationError(
                f"未找到匹配内容。old_string 在文件中不存在。\n"
                f"请确认 old_string 与文件中的文本完全一致（包括缩进和空格）。"
            )

        if not replace_all and count > 1:
            raise FileOperationError(
                f"找到 {count} 处匹配，但 replace_all=false。\n"
                f"请提供更多上下文使 old_string 唯一，或设置 replace_all=true 替换全部。"
            )

        if replace_all:
            new_content = content.replace(old_string, new_string)
            replaced_count = count
        else:
            new_content = content.replace(old_string, new_string, 1)
            replaced_count = 1

        target.write_text(new_content, encoding="utf-8")

        logger.info(
            f"FileExecutor edit | path={path} | "
            f"replaced={replaced_count} | replace_all={replace_all}"
        )
        return f"已替换 {replaced_count} 处 | 文件: {path}"
