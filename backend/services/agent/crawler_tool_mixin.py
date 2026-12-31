"""社交媒体爬虫工具 Mixin。"""

from __future__ import annotations

from typing import Any, Dict

from services.agent.agent_result import AgentResult
from services.crawler.errors import CrawlFailure, CrawlerError
from services.crawler.models import PLATFORM_NAMES, SUPPORTED_PLATFORMS


def _failure(reason: CrawlFailure) -> AgentResult:
    return AgentResult(
        summary=f"爬取失败：{reason}",
        status="timeout" if reason == CrawlFailure.TIMEOUT else "error",
        error_message=reason.value,
        metadata={
            "error_code": reason.name.lower(),
            "retryable": reason in {
                CrawlFailure.TIMEOUT, CrawlFailure.RATE_LIMITED,
                CrawlFailure.PROCESS_ERROR, CrawlFailure.INVALID_KEYWORDS,
            },
        },
    )


class CrawlerToolMixin:
    """社交媒体爬虫工具 Mixin"""

    async def _social_crawler(self, args: Dict[str, Any]) -> AgentResult:
        """爬取社交媒体平台搜索结果。"""
        from core.config import get_settings
        from services.crawler.service import CrawlerService

        if not get_settings().crawler_enabled:
            return _failure(CrawlFailure.DISABLED)

        raw_keywords = args.get("keywords")
        if not isinstance(raw_keywords, str):
            return _failure(CrawlFailure.INVALID_KEYWORDS)
        keywords = [k.strip() for k in raw_keywords.split(",") if k.strip()]
        if not keywords:
            return _failure(CrawlFailure.INVALID_KEYWORDS)

        platform = args.get("platform")
        if not isinstance(platform, str) or platform not in SUPPORTED_PLATFORMS:
            return _failure(CrawlFailure.INVALID_PLATFORM)
        max_results = args.get("max_results", 10)
        if type(max_results) is not int or max_results < 1:
            return _failure(CrawlFailure.INVALID_LIMIT)

        try:
            service = CrawlerService()
            if not service.is_available():
                return _failure(CrawlFailure.DEPENDENCY)
            result = await service.execute(
                platform=platform,
                keywords=keywords,
                max_notes=min(max_results, 30),
                crawl_type=args.get("crawl_type", "search"),
            )
        except CrawlerError as exc:
            return _failure(exc.failure)
        except TimeoutError:
            return _failure(CrawlFailure.TIMEOUT)
        except (FileNotFoundError, PermissionError):
            return _failure(CrawlFailure.DEPENDENCY)
        except Exception:
            # 不把外部进程异常（可能包含命令行参数）交给通用异常回执。
            return _failure(CrawlFailure.PROCESS_ERROR)

        reason = result.error
        if reason is not None and not isinstance(reason, CrawlFailure):
            reason = CrawlFailure.PROCESS_ERROR
        if reason and not result.items:
            return _failure(reason)

        preview = service.format_preview(result.items)
        returned = len(result.items)
        truncated = result.total_found > returned or preview.truncated
        metadata = {
            "platform": platform,
            "total_found": result.total_found,
            "returned_count": returned,
            "displayed_count": preview.displayed_count,
            "truncated": truncated,
        }
        if not returned:
            return AgentResult(
                summary=f"{PLATFORM_NAMES[platform]}本次未找到相关内容",
                status="empty",
                metadata=metadata,
            )
        summary = preview.summary
        status = "success"
        if reason or truncated:
            status = "partial"
            if reason:
                metadata["error_code"] = reason.name.lower()
            detail = f"{reason}。" if reason else ""
            summary = (
                f"仅部分结果。{detail}本次有效 {result.total_found} 条，"
                f"返回 {returned} 条，展示 {preview.displayed_count} 条。"
                + ("内容已截断。" if truncated else "")
                + f"\n{summary}"
            )
        return AgentResult(summary=summary, status=status, metadata=metadata)
