"""MediaCrawler 子进程封装服务

通过 CLI 参数启动 MediaCrawler 子进程，解析 JSON 输出，
返回格式化结果供 Agent 大脑消费。
"""

import asyncio
import json
import shutil
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Dict, List, Optional

from loguru import logger

from core.config import get_settings
from services.agent.source_links import source_link
from services.crawler.errors import (
    CrawlFailure,
    CrawlerError,
    CrawlerNotInstalledError,
    CrawlerProcessError,
    CrawlerTimeoutError,
)
from services.crawler.models import (
    PLATFORM_NAMES,
    SUPPORTED_PLATFORMS,
    CrawlItem,
    CrawlPreview,
    CrawlResult,
)


class CrawlerService:
    """MediaCrawler 子进程封装"""

    def __init__(self) -> None:
        settings = get_settings()
        self._crawler_dir = Path(settings.crawler_dir).resolve()
        self._python_bin = self._crawler_dir / "venv" / "bin" / "python"
        self._timeout = settings.crawler_timeout
        self._max_notes = settings.crawler_max_notes
        self._headless = settings.crawler_headless
        self._login_type = settings.crawler_login_type

    def is_available(self) -> bool:
        """检查 MediaCrawler 是否已安装"""
        return self._python_bin.exists() and (self._crawler_dir / "main.py").exists()

    def get_cookie_for_platform(self, platform: str) -> str:
        """从 Settings 获取指定平台的 Cookie"""
        settings = get_settings()
        cookie_map: Dict[str, Optional[str]] = {
            "xhs": settings.crawler_cookies_xhs,
            "dy": settings.crawler_cookies_dy,
            "ks": settings.crawler_cookies_ks,
            "bili": settings.crawler_cookies_bili,
            "wb": settings.crawler_cookies_wb,
            "tieba": settings.crawler_cookies_tieba,
            "zhihu": settings.crawler_cookies_zhihu,
        }
        return cookie_map.get(platform, "") or ""

    async def execute(
        self,
        platform: str,
        keywords: List[str],
        max_notes: int = 10,
        crawl_type: str = "search",
    ) -> CrawlResult:
        """执行爬取任务

        Args:
            platform: 平台代码 (xhs/dy/ks/bili/wb/tieba/zhihu)
            keywords: 搜索关键词列表
            max_notes: 最大返回条数（不限制外部抓取量）
            crawl_type: 爬取类型 (search/detail)

        Returns:
            CrawlResult 包含爬取结果或错误信息
        """
        if not self.is_available():
            raise CrawlerNotInstalledError(CrawlFailure.DEPENDENCY)

        if platform not in SUPPORTED_PLATFORMS:
            return CrawlResult(platform=platform, error=CrawlFailure.INVALID_PLATFORM)

        if type(max_notes) is not int or max_notes < 1 or self._max_notes < 1:
            return CrawlResult(platform=platform, error=CrawlFailure.INVALID_LIMIT)
        max_notes = min(max_notes, self._max_notes)
        start_time = time.monotonic()
        output_dir = tempfile.mkdtemp(prefix="crawl_")

        try:
            cli_args = self._build_cli_args(
                platform=platform,
                keywords=keywords,
                max_notes=max_notes,
                crawl_type=crawl_type,
                output_dir=output_dir,
            )

            failure = None
            try:
                await self._run_subprocess(cli_args)
            except CrawlerError as exc:
                # 超时或异常退出前可能已写入部分可读文件。
                failure = exc.failure

            result = self._parse_results(output_dir, platform)
            result.error = failure or result.error
            result.items = result.items[:max_notes]
            result.elapsed_seconds = round(time.monotonic() - start_time, 1)
            logger.info(
                "CrawlerService | platform={} | valid={} | elapsed={} | error={}",
                platform, result.total_found, result.elapsed_seconds, result.error,
            )
            return result
        finally:
            shutil.rmtree(output_dir, ignore_errors=True)

    def _build_cli_args(
        self,
        platform: str,
        keywords: List[str],
        max_notes: int,
        crawl_type: str,
        output_dir: str,
    ) -> List[str]:
        """构建 MediaCrawler CLI 参数"""
        args = [
            str(self._python_bin),
            "main.py",
            "--platform", platform,
            "--type", crawl_type,
            "--keywords", ",".join(keywords),
            "--save_data_option", "json",
            "--save_data_path", output_dir,
            "--headless", str(self._headless).lower(),
            "--get_comment", "false",
            "--get_sub_comment", "false",
        ]

        # 登录方式
        cookie = self.get_cookie_for_platform(platform)
        if self._login_type == "cookie" and cookie:
            args.extend(["--lt", "cookie", "--cookies", cookie])
        elif self._login_type == "qrcode":
            args.extend(["--lt", "qrcode"])
        else:
            # cookie 模式但没配置 cookie，仍然尝试（依赖缓存的登录态）
            args.extend(["--lt", "cookie", "--cookies", ""])

        return args

    async def _run_subprocess(self, cli_args: List[str]) -> None:
        """启动子进程并等待完成"""
        process = await asyncio.create_subprocess_exec(
            *cli_args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self._crawler_dir),
        )

        # 删除临时目录前收回本次进程。等待退出时保持 stderr 消费，避免 PIPE 填满。
        communication = asyncio.create_task(process.communicate())
        try:
            _, stderr_bytes = await asyncio.wait_for(asyncio.shield(communication), self._timeout)
        except (asyncio.CancelledError, TimeoutError) as exc:
            # 后续取消只中断本次等待。回收任务始终是同一个，目录由 execute 最后清理。
            cancelled = exc if isinstance(exc, asyncio.CancelledError) else None
            cleanup = asyncio.create_task(self._reap_process(process, communication))
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError as signal:
                    cancelled = cancelled or signal
                except Exception:
                    break
            try:
                cleanup.result()
            finally:
                if cancelled is not None:
                    raise cancelled from None
            raise CrawlerTimeoutError(self._timeout) from exc

        if process.returncode != 0:
            raise CrawlerProcessError(process.returncode, stderr_bytes.decode("utf-8", errors="replace"))

    @staticmethod
    async def _reap_process(process: asyncio.subprocess.Process, communication: asyncio.Task) -> None:
        with suppress(ProcessLookupError):
            process.kill()
        try:
            await process.wait()
        finally:
            # 原 communicate 仍在排空 PIPE，不能用第二次读取或提前取消代替。
            await communication

    def _parse_results(self, output_dir: str, platform: str) -> CrawlResult:
        """只有成功读取全部内容文件且记录列表为空，才是可信的空结果。"""
        result = CrawlResult(platform=platform)
        json_dir = Path(output_dir) / platform / "json"
        files = sorted(json_dir.glob("*contents*.json"))
        if not files:
            result.error = CrawlFailure.MISSING_OUTPUT

        for json_file in files:
            try:
                raw_items = json.loads(json_file.read_text(encoding="utf-8"))
            except (ValueError, OSError, RecursionError):
                result.error = CrawlFailure.INVALID_OUTPUT
                continue
            if not isinstance(raw_items, list):
                raw_items = [raw_items]
            for raw in raw_items:
                item = self._normalize_item(raw, platform)
                if item is None:
                    result.error = CrawlFailure.INVALID_OUTPUT
                else:
                    result.items.append(item)

        result.total_found = len(result.items)
        return result

    def _normalize_item(self, raw: Dict, platform: str) -> Optional[CrawlItem]:
        """将各平台原始数据标准化为 CrawlItem"""
        if not isinstance(raw, dict):
            return None
        title = raw.get("title") or raw.get("desc")
        if not isinstance(title, str) or not title.strip():
            return None

        content = raw.get("desc") or raw.get("content") or ""
        if not isinstance(content, str) or any(
            raw.get(key) and not isinstance(raw[key], str)
            for key in ("image_list", "tag_list", "nickname", "note_url", "url")
        ):
            return None

        # 图片列表：多平台字段名不同
        images_str = raw.get("image_list", "")
        images = [u.strip() for u in images_str.split(",") if u.strip()] if images_str else []

        # 标签
        tags_str = raw.get("tag_list", "")
        tags = [t.strip() for t in tags_str.split(",") if t.strip()] if tags_str else []

        # URL
        url = raw.get("note_url", "") or raw.get("url", "")

        return CrawlItem(
            platform=platform,
            title=title[:255],
            title_truncated=len(title) > 255,
            content=content[:2000],
            author=raw.get("nickname", ""),
            url=url,
            liked_count=_safe_int(raw.get("liked_count")),
            comment_count=_safe_int(raw.get("comment_count")),
            share_count=_safe_int(raw.get("share_count")),
            collected_count=_safe_int(raw.get("collected_count")),
            publish_time=str(raw.get("time", "")),
            images=images[:5],
            tags=tags[:10],
            source_keyword=raw.get("source_keyword", ""),
        )

    def format_for_brain(self, items: List[CrawlItem], max_chars: int = 4000) -> str:
        """格式化为大脑可读文本。"""
        return self.format_preview(items, max_chars).summary

    def format_preview(self, items: List[CrawlItem], max_chars: int = 4000) -> CrawlPreview:
        """展示数量及裁剪事实与正文在同一处计算。"""
        if not items:
            return CrawlPreview("未找到相关内容", 0, False)

        # 外部资料只能占本字段所在行，正文中的换行不能伪造下一条记录或来源栏。
        def inline(text: str) -> str:
            return " ".join(text.splitlines())

        platform_name = PLATFORM_NAMES.get(items[0].platform, items[0].platform)
        header = f"{platform_name}本次返回 {len(items)} 条结果。仅展示平台资料，未核验链接可达性和帖子内容。"
        if len(header) > max_chars:
            return CrawlPreview("结果未显示"[:max(0, max_chars)], 0, True)
        lines = [header]
        used = len(header)
        displayed = 0
        truncated = False

        for i, item in enumerate(items, 1):
            entry = f"{i}. 【{inline(item.title)}】\n"
            stats = []
            if item.liked_count:
                stats.append(f"赞{item.liked_count}")
            if item.collected_count:
                stats.append(f"藏{item.collected_count}")
            if item.comment_count:
                stats.append(f"评{item.comment_count}")
            if item.author or stats:
                author = f"作者：{inline(item.author)}" if item.author else ""
                entry += " | ".join(filter(None, [author, "/".join(stats)])) + "\n"
            if item.content and item.content != item.title:
                preview = inline(item.content[:200])
                if len(item.content) > 200:
                    truncated = True
                    preview += "..."
                entry += f"摘要：{preview}\n"

            if item.url:
                url = source_link(item.url).url
                entry += f"来源链接：{url}" if url else "来源链接已隐藏，无法通过该链接核验。"
            else:
                entry += "来源链接：未提供"

            # 只展示完整记录，不能截断来源网址。
            if used + 1 + len(entry) > max_chars:
                omitted = f"...还有 {len(items) - displayed} 条结果未显示"
                if used + 1 + len(omitted) <= max_chars:
                    lines.append(omitted)
                break
            lines.append(entry)
            used += 1 + len(entry)
            displayed += 1
            truncated |= item.title_truncated

        return CrawlPreview("\n".join(lines), displayed, truncated or displayed < len(items))


def _safe_int(value) -> int:
    """安全转换为整数"""
    if value is None:
        return 0
    try:
        return int(value)
    except (ValueError, TypeError, OverflowError):
        return 0
