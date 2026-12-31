"""
社交媒体爬虫工具定义

为 Agent Loop 提供 MediaCrawler 相关的工具定义。
由 agent_tools.py 导入合并。
"""

from typing import Any, Dict, List, Set

CRAWLER_INFO_TOOLS: Set[str] = {
    "social_crawler",
}

CRAWLER_TOOL_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "social_crawler": {
        "required": ["platform", "keywords"],
        "properties": {
            "platform": {"type": "string"},
            "keywords": {"type": "string"},
            "max_results": {"type": "integer"},
            "crawl_type": {"type": "string"},
        },
    },
}

def build_crawler_tools() -> List[Dict[str, Any]]:
    """构建社交媒体爬虫工具定义（1个 INFO 工具）"""
    return [
        {
            "type": "function",
            "function": {
                "name": "social_crawler",
                "description": (
                    "爬取社交媒体平台的搜索结果。适用于：用户想了解某个话题在"
                    "社交平台上的讨论、口碑、推荐、评测等场景。"
                    "支持小红书/抖音/快手/B站/微博/贴吧/知乎。"
                    "仅在用户明确需要社交平台内容时使用，关键词会发送到指定的外部平台。"
                    "结果只反映本次取得的内容，可能因返回条数、展示长度或解析异常而不完整。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "platform": {
                            "type": "string",
                            "enum": [
                                "xhs", "dy", "ks",
                                "bili", "wb", "tieba", "zhihu",
                            ],
                            "description": (
                                "目标平台代码："
                                "xhs=小红书, dy=抖音, ks=快手, "
                                "bili=B站, wb=微博, tieba=贴吧, zhihu=知乎。"
                                "用户指定了平台时，使用该平台。"
                            ),
                        },
                        "keywords": {
                            "type": "string",
                            "description": (
                                "可向目标平台公开发送的搜索关键词，多个用英文逗号分隔。"
                            ),
                        },
                        "max_results": {
                            "type": "integer",
                            "description": "本次最多返回的条数（默认10，最大30，还受服务配置限制），不限制外部抓取量。",
                        },
                        "crawl_type": {
                            "type": "string",
                            "enum": ["search", "detail"],
                            "description": (
                                "爬取类型：search=搜索（默认），"
                                "detail=详情页"
                            ),
                        },
                    },
                    "required": ["platform", "keywords"],
                },
            },
        },
    ]
