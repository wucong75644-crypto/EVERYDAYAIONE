"""爬虫领域错误。只向调用方返回固定消息，不转发子进程诊断。"""

import re
from enum import StrEnum


class CrawlFailure(StrEnum):
    DISABLED = "社交媒体爬虫功能未启用"
    DEPENDENCY = "社交媒体爬虫或运行依赖未安装或不可用"
    INVALID_PLATFORM = "不支持的平台"
    INVALID_LIMIT = "最大返回条数及配置上限必须为正整数"
    INVALID_KEYWORDS = "搜索关键词不能为空"
    TIMEOUT = "爬取超时"
    LOGIN_REQUIRED = "目标平台需要登录"
    RATE_LIMITED = "目标平台限制了请求频率"
    PROCESS_ERROR = "爬虫执行异常"
    MISSING_OUTPUT = "缺少爬取结果文件"
    INVALID_OUTPUT = "爬取结果无法完整解析"


class CrawlerError(Exception):
    """爬虫服务基础异常"""

    failure = CrawlFailure.PROCESS_ERROR


class CrawlerNotInstalledError(CrawlerError):
    """MediaCrawler 未安装或 venv 不存在"""

    failure = CrawlFailure.DEPENDENCY


class CrawlerTimeoutError(CrawlerError):
    """爬取超时"""

    failure = CrawlFailure.TIMEOUT

    def __init__(self, timeout: int, platform: str = ""):
        self.timeout = timeout
        self.platform = platform
        super().__init__(f"爬取超时（{timeout}秒），平台：{platform}")


class CrawlerLoginRequiredError(CrawlerError):
    """平台需要登录"""

    failure = CrawlFailure.LOGIN_REQUIRED

    def __init__(self, platform: str):
        self.platform = platform
        super().__init__(f"平台 {platform} 需要登录")


class CrawlerProcessError(CrawlerError):
    """仅保留退出码及明确的错误类别。"""

    def __init__(self, returncode: int, stderr: str = ""):
        self.returncode = returncode
        detail = stderr.lower()
        if re.search(
            r"(?m)^\s*429\s*$|\bhttp(?:/\d+(?:\.\d+)?)?\s+429\b|"
            r"too many requests|rate limit(?:ed| exceeded)|限流|请求过于频繁|访问频繁",
            detail,
        ):
            self.failure = CrawlFailure.RATE_LIMITED
        elif re.search(r"login (?:required|failed)|not logged in|请先?登录|需要登录|登录(?:失效|失败|过期)|未登录", detail):
            self.failure = CrawlFailure.LOGIN_REQUIRED
        elif any(s in detail for s in ("modulenotfounderror", "no module named", "executable doesn't exist")):
            self.failure = CrawlFailure.DEPENDENCY
        elif re.search(r"\btimeouterror\b|\btimed out\b|请求超时|连接超时", detail):
            self.failure = CrawlFailure.TIMEOUT
        super().__init__(f"爬虫进程异常退出（code={returncode}）")
