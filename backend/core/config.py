"""
应用配置管理

使用 pydantic-settings 加载环境变量，提供类型安全的配置访问。
"""

from functools import lru_cache
from typing import Literal, Optional

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """应用配置类"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # 数据库配置（本地 PostgreSQL）
    database_url: str  # PostgreSQL 连接串（必填）
    db_pool_min: int = 2  # 连接池最小连接数
    db_pool_max: int = 20  # 连接池最大连接数（支持 10 Worker 并发 + 聚合/死信消费者）

    # DuckDB 导出引擎（大报表流式导出，设计文档：docs/document/TECH_DuckDB导出引擎.md）
    duckdb_memory_limit: str = "256MB"  # 最大内存（超出自动溢出到磁盘）
    duckdb_threads: int = 2  # 工作线程数（不超过服务器 CPU 核心的一半）
    export_subprocess_timeout: int = 120  # export 子进程超时（秒），子进程内部提前 5s 优雅退出

    # JWT 配置
    jwt_secret_key: str
    jwt_algorithm: str = "HS256"
    # 部署须知：前端无感刷新上线后，通过 .env 设置 JWT_ACCESS_TOKEN_EXPIRE_MINUTES=30
    # 默认 1440（24h）保持向后兼容——老前端无 silentRefresh，缩短 TTL 会频繁踢出用户
    jwt_access_token_expire_minutes: int = 1440
    jwt_refresh_token_expire_days: int = 7  # refresh token 7 天有效

    # Redis 配置
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_password: Optional[str] = None
    redis_db: int = 0
    redis_ssl: bool = False

    # 阿里云短信配置
    aliyun_sms_access_key_id: Optional[str] = None
    aliyun_sms_access_key_secret: Optional[str] = None
    aliyun_sms_sign_name: Optional[str] = None
    aliyun_sms_template_register: Optional[str] = None
    aliyun_sms_template_reset_pwd: Optional[str] = None
    aliyun_sms_template_bind_phone: Optional[str] = None

    # 阿里云 OSS 配置
    oss_access_key_id: Optional[str] = None
    oss_access_key_secret: Optional[str] = None
    oss_bucket_name: Optional[str] = None
    oss_endpoint: Optional[str] = None  # 外网端点（用于生成 CDN URL）
    oss_internal_endpoint: Optional[str] = None  # 内网端点（用于上传，免流量费）
    oss_region: Optional[str] = None
    oss_cdn_domain: Optional[str] = None  # CDN 加速域名，如 cdn.everydayai.com.cn

    # KIE API 配置
    kie_mcp_callback_base_url: str = "https://everydayai.com.cn"
    kie_mcp_token: Optional[str] = None  # 独立个人 MCP 凭证；未配置则拒绝访问
    desktop_kie_chat_enabled: bool = True
    kie_api_key: Optional[str] = None
    kie_base_url: str = "https://api.kie.ai/v1"

    # 豆包搜索（方舟 Responses API；仅在启用该 provider 时使用）
    web_search_provider: Literal["auto", "doubao", "legacy"] = "auto"
    web_search_ark_api_key: Optional[str] = None
    web_search_ark_base_url: str = "https://ark.cn-beijing.volces.com/api/v3"
    web_search_ark_model: str = "doubao-seed-2-1-pro-260628"

    # V1 rollout: owner explicitly authorized all signed-in accounts on 2026-10-19.
    # An explicit false remains the operational kill switch.
    # Human source editing stays independent while the AI projection is rebuilt.
    knowledge_ai_processing_enabled: bool = False
    knowledge_derivation_enabled: bool = False
    knowledge_ai_journal_enabled: bool = True  # Personal knowledge branch; requires migration 333.
    knowledge_evidence_assessment_enabled: bool = True
    knowledge_default_scope_enabled: bool = True
    knowledge_media_enabled: bool = True
    knowledge_vision_model: str = "qwen3.8-flash"
    knowledge_asr_model: str = "qwen3-asr-flash"
    knowledge_semantic_enabled: bool = True
    knowledge_embedding_model: str = "text-embedding-v3"
    knowledge_derivation_model: str = "qwen3.8-flash"
    knowledge_derivation_timeout: float = 90.0
    knowledge_retrieval_max_calls: int = 32
    knowledge_retrieval_max_chars: int = 48000
    knowledge_retrieval_timeout: float = 180.0
    knowledge_workspace_enabled: bool = True
    knowledge_workspace_user_ids: str = ""
    knowledge_workspace_org_ids: str = ""
    # Agent Reach adapters are enabled only after their deployment checks.
    social_ops_enabled: bool = False
    social_ops_analytics_enabled: bool = False
    social_ops_scheduled_publish_enabled: bool = False
    agent_reach_enabled: bool = False
    agent_reach_platforms: str = "web,github,rss"
    agent_reach_write_actions: str = ""  # platform:action pairs, enabled after account validation
    agent_reach_media_staging_dir: str = "/tmp/everydayai-reach-media"
    agent_reach_bin_dir: str = "/opt/everydayai-agent-reach/bin"
    agent_reach_timeout_seconds: float = Field(default=60.0, gt=0, le=180)
    # Multi-image publishing includes identity, upload, editing and submission.
    agent_reach_xhs_publish_timeout_seconds: float = Field(default=180.0, gt=0, le=180)
    agent_reach_exa_api_key: Optional[str] = None
    agent_reach_youtube_api_key: Optional[str] = None
    # Operator-owned mapping: connection UUID -> dedicated XHS REST origin.
    agent_reach_xhs_origins_json: str = "{}"
    agent_reach_xhs_slots_json: str = "{}"  # org UUID -> dedicated login slots
    agent_reach_google_client_id: Optional[str] = None
    agent_reach_google_client_secret: Optional[str] = None
    agent_reach_google_redirect_uri: Optional[str] = None

    # Google API 配置（统一适配器 Phase 6 使用）
    google_api_key: Optional[str] = None

    # Webhook 回调配置
    callback_base_url: Optional[str] = None  # 公网可访问的回调地址，未配置则纯轮询模式
    callback_token: Optional[str] = None  # Provider 回调鉴权 Token，与回调地址必须同时配置
    poll_interval_seconds: int = 0  # 轮询间隔秒数（0=自动：有回调120s，无回调15s）

    # 应用配置
    app_env: str = "development"
    app_debug: bool = True
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    conversation_actor_web_enabled: bool = False
    conversation_actor_worker_enabled: bool = False
    # Version 0 still writes v1 for record_required and ToolResults unsafe to project to legacy AgentResult alone.
    tool_result_payload_write_version: int = Field(default=1, ge=0, le=1)

    # CORS 允许的域名（逗号分隔，生产环境必须配置）
    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000,http://localhost:5173"

    # 限流配置
    rate_limit_global_tasks: int = 15
    rate_limit_conversation_tasks: int = 15

    # DashScope（阿里云灵积）配置
    dashscope_builtin_tools_enabled: bool = True
    dashscope_session_cache_enabled: bool = True
    # Only uniformly public, reviewed wire prefixes may share admission state.
    enterprise_cache_enabled: bool = True
    enterprise_cache_approvals: str = ""
    # Paid prefix writes still require protocol, price and reuse admission.
    llm_cache_writes_enabled: bool = True
    dashscope_cache_mode: str = "explicit"
    kie_cache_mode: str = "explicit"
    # Verified Claude channels only. Explicit empty string restores static admission.
    kie_rolling_cache_models: str = "claude-haiku-5-5,claude-sonnet-5-6"
    llm_cache_model_modes: str = "{}"

    @field_validator("llm_cache_writes_enabled", mode="before")
    @classmethod
    def paid_writes_switch(cls, value):
        # Invalid optional configuration must not prevent ordinary generation.
        return value is True or (isinstance(value, str) and value.lower() in {"1", "true", "on", "yes"})

    # Independent kill switches. The desktop assembly also pins the verified channel.
    desktop_workspace_enabled: bool = True
    desktop_workspace_chat: bool = True
    desktop_workspace_edit: bool = True
    desktop_workspace_outputs: bool = True
    desktop_qwen_fast_max_workspace_images: int = 250
    desktop_qwen_fast_max_workspace_videos: int = 64
    desktop_qwen_fast_max_inline_images: int = 250
    desktop_qwen_fast_max_inline_videos: int = 64
    desktop_qwen_max_max_workspace_images: int = 2048
    desktop_qwen_max_max_workspace_videos: int = 64
    desktop_qwen_max_max_inline_images: int = 250
    desktop_qwen_max_max_inline_videos: int = 64

    @field_validator('desktop_qwen_fast_max_workspace_images', 'desktop_qwen_fast_max_workspace_videos',
                     'desktop_qwen_fast_max_inline_images', 'desktop_qwen_fast_max_inline_videos',
                     'desktop_qwen_max_max_workspace_images', 'desktop_qwen_max_max_workspace_videos',
                     'desktop_qwen_max_max_inline_images', 'desktop_qwen_max_max_inline_videos', mode='before')
    @classmethod
    def desktop_media_count(cls, value, info):
        if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 16:
            value = int(value)
        if type(value) is int and 0 <= value <= 2**53 - 1:
            return value
        return 8 if info.field_name.endswith('images') else 1

    desktop_qwen_fast_vision: bool = True
    desktop_qwen_fast_video_input: bool = True
    desktop_qwen_max_vision: bool = True
    desktop_qwen_max_video_input: bool = True
    dashscope_api_key: Optional[str] = None
    dashscope_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"

    # OpenRouter 配置（多模型统一网关）
    openrouter_api_key: Optional[str] = Field(default=None, validation_alias="APP_OPENROUTER_API_KEY")
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_app_title: str = "EverydayAI"

    # 记忆功能配置（Mem0）
    @property
    def effective_db_url(self) -> str:
        """Mem0/知识库用的 PostgreSQL URL（与主数据库相同）"""
        return self.database_url
    memory_extraction_model: str = "qwen3.8-flash"  # 记忆提取用 LLM（DashScope）
    memory_embedding_model: str = "text-embedding-v3"  # 嵌入模型（1024维，DashScope）
    memory_enabled_default: bool = True  # 新用户默认开启记忆
    memory_filter_model: str = "qwen3.8-flash"  # 记忆精排主模型
    memory_filter_fallback_model: str = "qwen3.8-flash"  # 记忆精排备用模型
    memory_filter_timeout: float = 10.0  # 记忆精排读取超时（秒），connect=5s

    # schema 智能过滤（data_query 上下文注入）
    schema_filter_model: str = "qwen-turbo-latest"  # schema 过滤降级 LLM（DashScope）
    schema_filter_timeout: float = 3.0  # schema 过滤读取超时（秒）

    # 建议问题生成
    suggestion_generator_timeout: float = 5.0  # 建议生成读取超时（秒）

    # 对话上下文配置（token 预算驱动，替代旧的固定条数滑窗）
    # 设计文档：docs/document/TECH_上下文工程重构.md
    chat_context_limit: int = 20  # 摘要触发阈值（消息数超此值才生成摘要，_update_summary_if_needed 用）
    chat_context_max_images: int = 5  # 上下文历史图片最大数量
    context_history_token_budget: int = 8000  # 历史消息专属 token 预算（替代旧 chat_context_limit + chat_context_max_chars）
    context_tool_token_budget: int = 6000  # 工具结果专属 token 预算
    context_max_tokens: int = 32000  # messages 总 token 预算（分桶兜底）

    # messages 数组结构净化：attachments XML 从 user content 拆到独立 system message
    # 历史加载时自动剥离旧 XML（DB 存储不变，向后兼容）
    # 设计文档：docs/document/TECH_messages数组结构净化.md
    messages_attachments_as_system: bool = True

    # V2: prompt cache_control 显式标记 (PromptBuilder L1+L2a 末尾)
    # 开启后用 Anthropic 风格 cache_control: ephemeral, 千问/Gemini OpenAI 兼容
    # 关闭则降级走 implicit cache (千问自动)
    # 紧急回滚: 设 False, 重启 backend 即可
    prompt_cache_control_enabled: bool = True

    # 对话历史摘要压缩配置
    context_summary_enabled: bool = True  # 是否启用摘要压缩
    context_summary_model: str = "qwen3.8-flash"  # 摘要主模型
    context_summary_fallback_model: str = "qwen3.8-flash"  # 摘要备用模型
    context_summary_timeout: float = 30.0  # 摘要读取超时（秒），connect=5s
    context_summary_max_chars: int = 2000  # 摘要最大字符数（结构化模板需更多空间，原 1000）
    context_summary_update_interval: int = 5  # 每N条新消息更新摘要

    # 工具循环上下文压缩配置（层4+层5）
    context_tool_keep_turns: int = 10  # 层4: 安全网兜底（企微链路用），主力归档靠 enforce_tool_budget 的 token 预算
    context_loop_summary_trigger: float = 0.8  # 层5: token 占比超此值时触发循环内摘要

    # Web 端上下文压缩配置（按用户对话回合 + 容量触发，企微不受影响）
    # 全部 4 步压缩（Step 1-4）共用一套大预算，避免桶级预算绕过 Step 1 的 70% 阈值
    # Step 2/3 桶级预算特意设为等于 max_tokens，让 Step 1 容量阈值主导压缩时机，
    # 桶级仅在总容量已爆炸时兜底（行业惯例：不让分桶预算抢先于全局阈值触发）
    context_web_keep_user_turns: int = 10  # Web 层4: 保留最近 N 次用户对话回合的工具结果
    context_web_compact_trigger: float = 0.7  # Web 层4: 上下文使用率超此值才触发压缩
    context_web_max_tokens: int = 200000  # Web 层4: 真实模型容量基数，用于阈值计算
    context_web_tool_token_budget: int = 200000  # Web 层6: 工具桶预算（= max_tokens，不抢先触发）
    context_web_history_token_budget: int = 200000  # Web 层6: 历史桶预算（= max_tokens，不抢先触发）

    # 智能路由配置
    intent_router_model: str = "qwen3.8-flash"  # 主路由模型（DashScope）
    intent_router_fallback_model: str = "qwen3.8-flash"  # 降级路由模型
    intent_router_enabled: bool = True  # 是否启用智能路由
    intent_router_timeout: float = 15.0  # 路由读取超时（秒），connect=5s

    # Agent Loop 配置（多步工具编排）
    agent_loop_enabled: bool = True  # Agent Loop 总开关（False 退回 IntentRouter）
    agent_loop_provider: str = "dashscope"  # 大脑提供商："dashscope" | "openrouter"
    agent_loop_max_turns: int = 8  # 最大循环轮数（支持多步查询+汇总）
    agent_loop_max_tokens: int = 100000  # 每次运行的总 token 预算（工具定义大，每轮约10K）
    agent_loop_model: str = "deepseek-v4-pro"  # Agent 大脑模型（dashscope）
    agent_loop_openrouter_model: str = "anthropic/claude-sonnet-4.6"  # Agent 大脑模型（openrouter）
    agent_loop_fallback_model: str = "deepseek-v4-flash"  # 降级模型
    agent_loop_timeout: float = 120.0  # FC 调用读取超时（秒），connect=5s
    agent_loop_brain_context_limit: int = 10  # 注入对话历史条数
    agent_loop_brain_context_max_chars: int = 3000  # 历史文本最大字符数
    agent_loop_brain_max_images: int = 8  # 历史注入最大图片数（控制 token 消耗）
    # agent_loop_v2_enabled 已移除：v1 已废弃，全量走 v2
    # erp_use_dag 已移除：旧 tool loop 已废弃，全量走 DAG 编排
    # dag_round_timeout / dag_compute_timeout 已移除：单域查询不需要 Round 超时
    dag_global_timeout: float = 180.0   # ERP 查询全局兜底超时（秒）

    # Agent 知识库配置
    kb_enabled: bool = True                              # 旧经验库兼容总开关，不控制新画布或指标
    kb_legacy_search_enabled: bool = False               # Compatibility only; not the new workspace.
    kb_legacy_extraction_enabled: bool = False
    kb_legacy_scoring_enabled: bool = False
    kb_legacy_seed_enabled: bool = False
    kb_metrics_enabled: bool = True                     # Independent of legacy knowledge retirement.
    kb_extraction_model: str = "qwen3.8-flash"           # 知识提取模型
    kb_extraction_fallback_model: str = "qwen3.8-flash"   # 降级模型
    kb_extraction_timeout: float = 30.0                # 知识提取读取超时（秒），connect=5s
    kb_search_limit: int = 5                         # 路由检索最大条数
    kb_search_threshold: float = 0.5                 # 向量相似度阈值
    kb_max_nodes: int = 5000                         # 知识节点上限
    kb_cache_ttl: int = 600                          # 检索缓存 TTL（秒）
    kb_confidence_boost: float = 0.1                 # 命中时置信度增量
    kb_confidence_decay_days: int = 30               # 未命中衰减周期（天）

    # 快麦ERP 配置
    kuaimai_app_key: Optional[str] = None
    kuaimai_app_secret: Optional[str] = None
    kuaimai_access_token: Optional[str] = None
    kuaimai_refresh_token: Optional[str] = None
    kuaimai_base_url: str = "https://gw.superboss.cc/router"
    kuaimai_timeout: float = 10.0  # 请求超时（秒）

    # 快麦ERP 本地索引同步配置
    erp_sync_enabled: bool = True              # 同步总开关（False 时不启动 ErpSyncWorker）
    erp_sync_interval: int = 60                # 增量同步间隔（秒），默认1分钟
    erp_archive_retention_days: int = 90       # 热表保留天数，超过后归档到冷表
    erp_platform_map_interval: int = 21600     # 平台映射同步间隔（秒），默认6小时
    erp_sync_lock_ttl: int = 300               # Redis 分布式锁 TTL（秒），默认5分钟
    erp_sync_initial_days: int = 1825          # 首次全量回溯天数（5年覆盖全部历史）
    erp_sync_shard_days: int = 1               # 时间窗口分片大小（天），快麦API单次查询数据量有限
    erp_warehouse_ids: str = "87227,436208"  # 库存同步仓库ID列表（逗号分隔），排除虚拟仓444522
    erp_stock_full_refresh_interval: int = 21600    # 库存全量刷新间隔（秒），默认6小时（增量已足够准确）
    erp_stock_full_qps: float = 2.0                  # 库存全量请求速率上限，避免全量扫描瞬时打满接口
    erp_sync_worker_count: int = 10               # Worker 协程数（并发消费任务）
    erp_sync_max_org_concurrency: int = 3         # 单企业最大并发同步数（防大企业霸占 Worker）
    erp_sync_task_lock_ttl: int = 60              # per-(org, sync_type) 任务锁 TTL（秒），配合续期
    erp_sync_kit_refresh_throttle: int = 30       # 套件库存物化视图刷新节流（秒）
    erp_sync_queue_key: str = "erp_tasks"         # Redis Sorted Set 队列名
    erp_reconcile_interval: int = 86400           # 订单对账间隔（秒），默认24小时
    erp_reconcile_hour: int = 3                   # 对账触发时间（0-23），默认凌晨3点
    erp_reconcile_tolerance: int = 5              # COUNT对账容差，≤此值视为一致

    # 快麦奇门自定义接口配置（淘宝网关，需单独申请凭证）
    qimen_app_key: Optional[str] = None  # 淘宝平台 appKey（非ERP的appKey）
    qimen_app_secret: Optional[str] = None  # 淘宝平台 appSecret（签名用）
    qimen_customer_id: Optional[str] = None  # 商家路由ID（授权时从快麦获取）
    qimen_order_url: str = "http://33c367ryyg.api.taobao.com/router/qm"
    qimen_refund_url: str = "http://z29932hpkn.api.taobao.com/router/qm"
    qimen_target_app_key: str = "23204092"

    # MediaCrawler 社交媒体爬虫配置
    crawler_enabled: bool = False
    crawler_dir: str = "external/mediacrawler"
    crawler_timeout: int = 120  # 单次爬取超时（秒）
    crawler_max_notes: int = 30  # 最大抓取条数上限
    crawler_headless: bool = True  # 无头浏览器模式
    crawler_login_type: str = "cookie"  # 登录方式：cookie / qrcode
    crawler_cookies_xhs: Optional[str] = None
    crawler_cookies_dy: Optional[str] = None
    crawler_cookies_ks: Optional[str] = None
    crawler_cookies_bili: Optional[str] = None
    crawler_cookies_wb: Optional[str] = None
    crawler_cookies_tieba: Optional[str] = None
    crawler_cookies_zhihu: Optional[str] = None

    # 代码执行沙盒配置
    single_file_turn_enabled: bool = False  # 开放前须完成受限执行四项验收
    sandbox_enabled: bool = True                  # 沙盒总开关（False 时返回"功能关闭"）
    scheduled_task_direct_enabled: bool = True   # Requires migrations 254/255 and upgraded scheduler workers.
    sandbox_timeout: float = 120.0                # 代码执行超时（秒）
    sandbox_max_result_chars: int = 50000          # 结果最大字符数（对标 Claude DEFAULT_MAX_RESULT_SIZE_CHARS=50000，子进程安全网）
    sandbox_max_code_length: int = 5000            # 代码最大字符数
    sandbox_api_concurrency: int = 10              # ERP API 并发限制
    sandbox_max_pages: int = 200                   # erp_query_all 最大翻页数

    # 沙盒 IO 统一协议(2026-06 正式版)
    # 沙盒里 emit_chart/emit_file/emit_image/emit_table → [EMIT] marker
    # → 主进程解析 → 前端 block。详见 docs/document/TECH_沙盒IO统一协议.md
    # 默认始终启用,旧 _scan_chart_options + .echart.json 链路已删除

    # 文件操作配置
    file_workspace_enabled: bool = True                          # 文件操作总开关
    audio_storage_root: Optional[str] = None  # Private recording mount, separate from skills and workspaces
    file_workspace_root: str = "/mnt/nas-workspace"              # NAS 挂载路径（生产）或本地路径（开发）

    # Skill 控制面与 Actor Turn Runtime，均默认关闭。
    mcp_connectors_enabled: bool = False
    # Independent of the fixed test-readonly connector. Only operator-managed
    # destinations can be installed. The JSON and its endpoints are private.
    mcp_management_enabled: bool = False
    mcp_management_profiles_json: SecretStr = Field(default=SecretStr("[]"), repr=False, exclude=True)
    # Operator-vetted read-only identity and definition bindings. Never client input.
    mcp_read_grants_json: str = Field(default="[]", repr=False, exclude=True)
    mcp_write_grants_json: str = Field(default="[]", repr=False, exclude=True)
    skill_catalog_enabled: bool = False
    skill_runtime_enabled: bool = False
    skill_recommendations_enabled: bool = False
    skill_chat_creation_enabled: bool = False
    skill_draft_trial_enabled: bool = False
    # UTF-8 budgets: body, one rendered Skill (including attachments), all active Skills.
    skill_max_body_bytes: int = Field(default=262_144, gt=0)
    skill_max_rendered_bytes: int = Field(default=393_216, gt=0)
    skill_max_turn_rendered_bytes: int = Field(default=1_048_576, gt=0)
    skill_storage_root: Optional[str] = None  # SKILL_STORAGE_ROOT，开启后显式配置

    # Staging 清理配置（已废弃：NAS 替代后不再需要清理，保留字段兼容旧引用）
    staging_file_ttl_seconds: int = 86400        # [废弃] 孤儿文件过期时间
    staging_max_size_mb: int = 500               # [废弃] 单用户 staging 目录容量上限
    staging_registry_max_entries: int = 20       # [废弃] 单会话 registry 条目上限

    # 多维预算配置（主 Agent 工具循环，对标大厂：turns + 压缩器 + 墙钟）
    budget_max_turns: int = 15               # 轮次上限（主控制，对标 OpenAI/LangGraph）
    budget_max_wall_time: float = 600.0      # 墙钟上限（纯兜底，10 分钟）
    context_window_tokens: int = 128_000     # 模型上下文窗口大小（压缩器基于此控制每轮上下文）

    # ERPAgent 内部工具循环配置（从域路由器升级为领域专家）
    erp_agent_max_turns: int = 8               # ERPAgent 内部轮次上限
    erp_agent_tool_timeout: float = 30.0       # ERPAgent 单工具超时

    # 有 budget 的聊天：排队/首包、分块空闲上限；无 budget：整次请求上限
    chat_stream_timeout: float = 60.0         # 普通模型
    chat_thinking_timeout: float = 120.0      # 专用推理模型
    image_generation_timeout: float = 180.0   # 图片生成轮询超时
    # Only gates acceptance. Readers, settlement and recovery must remain active.
    chat_image_async_enabled: bool = False
    chat_inline_image_enabled: bool = True
    chat_single_image_edit_enabled: bool = True  # Model input only; recorded calls remain recoverable.
    chat_image_allowed_user_ids: str = ""  # CSV; empty means all users when enabled.
    chat_image_transparent_enabled: bool = False
    chat_image_max_requests: int = Field(default=15, ge=1, le=15)
    ecom_image_planning_enabled: bool = False
    agent_task_execution_enabled: bool = False  # New-task admission only; keep disabled until full verification.
    agent_task_model_directed_enabled: bool = True  # Enrollment only; saved policies always retain their decoder.
    agent_task_erp_write_enabled: bool = False  # Deferred domain; original ERP Agent and existing receipts remain available.
    detail_page_generation_enabled: bool = False
    # Ten products, up to 15 images each; legacy task admission remains unchanged.
    detail_page_image_concurrency: int = Field(default=150, ge=1, le=150)
    detail_page_planning_seconds: int = Field(default=1200, ge=600, le=1800)
    detail_page_planning_concurrency: int = Field(default=20, ge=1, le=32)
    detail_page_maintenance_concurrency: int = Field(default=20, ge=1, le=32)
    detail_page_maintenance_timeout_seconds: int = Field(default=120, ge=30, le=600)
    detail_kimi_inline_images: bool = True
    detail_gemini_overseas_images: bool = True
    detail_gemini_enabled: bool = False  # Service incident: keep page planning on Kimi until recovery.
    detail_kimi_json_output: bool = True
    ecom_analysis_memory_mb: int = Field(default=384, ge=128, le=1024)
    detail_kimi_input_credits_per_million: float | None = Field(default=None, gt=0)
    detail_kimi_output_credits_per_million: float | None = Field(default=None, gt=0)
    detail_gemini_input_credits_per_million: float | None = Field(default=None, gt=0)
    detail_gemini_output_credits_per_million: float | None = Field(default=None, gt=0)
    # KIE GPT 6 Luna cost quote verified 2026-10-10; no recharge bonus assumed.
    detail_gpt_enabled: bool = False
    detail_gpt_input_credits_per_million: float | None = Field(default=6, gt=0)
    detail_gpt_output_credits_per_million: float | None = Field(default=30, gt=0)
    ecom_image_planning_model: str = "openai/gpt-6.1-sol"
    ecom_image_planning_non_thinking_model: str = "qwen3.8-flash"
    ecom_image_planning_reasoning: str = "medium"
    ecom_image_planning_stage_timeout: float = Field(default=180, ge=10, le=600)
    ecom_image_planning_input_credits_per_million: float | None = Field(default=None, gt=0)
    ecom_image_planning_output_credits_per_million: float | None = Field(default=None, gt=0)
    chat_image_max_credits: int = Field(default=300, ge=1, le=300)

    chat_image_processing_concurrency: int = Field(default=20, ge=1, le=32)
    chat_image_processing_timeout_seconds: int = Field(default=300, ge=60, le=900)
    chat_image_submission_lease_seconds: int = Field(default=60, ge=10, le=300)
    chat_image_queue_timeout_seconds: int = Field(default=600, ge=60, le=3600)
    chat_image_uncertain_timeout_seconds: int = Field(default=900, ge=60, le=86400)

    @field_validator(
        "memory_extraction_model", "memory_filter_model", "memory_filter_fallback_model",
        "context_summary_model", "context_summary_fallback_model", "intent_router_model",
        "intent_router_fallback_model", "kb_extraction_model", "kb_extraction_fallback_model",
        "image_enhance_model", "image_enhance_fallback_model", "agent_loop_model",
        "ecom_image_planning_model", "ecom_image_planning_non_thinking_model",
        mode="before",
    )
    @classmethod
    def upgrade_qwen_model(cls, value):
        from config.model_aliases import canonical_model_id
        return canonical_model_id(value) if isinstance(value, str) else value

    @field_validator("chat_image_allowed_user_ids")
    @classmethod
    def validate_chat_image_allowed_users(cls, value: str) -> str:
        from uuid import UUID
        return ",".join(sorted({str(UUID(item.strip())) for item in value.split(",") if item.strip()}))
    video_generation_timeout: float = 600.0   # 视频生成轮询超时（Sora 等，合理长时间）

    # 电商图模式配置（设计文档：docs/document/TECH_电商图片Agent.md）
    # 提示词增强（enhance API → DashScope）
    # 文字模式统一使用 qwen3.8-flash
    # 图生图模式（有图片）用 VL 模型（能看图分析商品）
    image_enhance_model: str = "qwen3.8-flash"              # 主选：文字模式，稳定可靠
    image_enhance_vl_model: str = "qwen-vl-max"            # 图生图模式：能看图，最强VL
    image_enhance_fallback_model: str = "qwen3.8-flash"     # 降级备选（同系列 Flash）
    image_enhance_timeout: float = 60.0                    # 超时秒数（v2 三层prompt 6700字 + VL图片理解需要更长时间）
    # 图片生成（ImageAgent → KIE adapter，复用现有生图基础设施）
    image_agent_kie_model: str = "gpt-image-2-5-sunburst-text-to-image"       # 文生图默认模型
    image_agent_kie_i2i_model: str = "gpt-image-2-5-sunburst-image-to-image"  # 图生图模型
    image_agent_timeout: float = 120.0                             # 单张生成超时（秒）
    image_agent_max_images: int = 8                                # 单次最大生成张数

    # Chat ModelGateway：每个服务进程的模型 stream 上限（Actor 任务并发仍为 5）。
    # 超额等待计入既有模型 deadline；不表示跨 worker/Provider 账号的全局配额。
    model_gateway_max_concurrency: int = Field(default=5, ge=1)

    # 熔断器配置（Provider 级别）
    circuit_breaker_failure_threshold: int = 3      # 连续失败次数阈值 → 触发 OPEN
    circuit_breaker_failure_window: float = 60.0    # 失败计数滑动窗口（秒）
    circuit_breaker_open_duration: float = 30.0     # OPEN 状态持续时间（秒）

    # 企业微信智能机器人配置（长连接模式 — 群聊）
    wecom_bot_id: Optional[str] = None       # 智能机器人 Bot ID
    wecom_bot_secret: Optional[str] = None   # 智能机器人 Secret
    wecom_bot_enabled: bool = True           # 长连接总开关（有 bot_id+secret 时自动启用）

    # 企业微信自建应用配置（URL 回调模式 — 私聊）
    wecom_corp_id: Optional[str] = None              # 企业 ID
    wecom_agent_id: Optional[int] = None             # 自建应用 AgentID
    wecom_agent_secret: Optional[str] = None         # 自建应用 Secret
    wecom_token: Optional[str] = None                # 回调验证 Token
    wecom_encoding_aes_key: Optional[str] = None     # 回调消息加密密钥（43 位）

    # 企微 OAuth 扫码登录配置
    frontend_url: Optional[str] = None  # 前端域名（OAuth 回调重定向目标）
    wecom_oauth_redirect_uri: Optional[str] = None  # 企微 OAuth 回调地址（需在企微后台配置）

    # 企微通用配置
    wecom_stream_timeout: float = 300.0  # 企微流式回复超时（秒），企微上限 6 分钟

    # IP 地理位置（高德 API）
    amap_api_key: Optional[str] = None           # 高德 Web 服务 API Key（未配置则禁用 IP 定位）
    ip_location_timeout: float = 3.0             # 高德 API 请求超时（秒）
    ip_location_cache_ttl: int = 86400           # IP→城市 Redis 缓存 TTL（秒，默认 24h）

    # 企业配置加密密钥（AES-256-GCM，32 字节 base64 编码）
    org_config_encrypt_key: Optional[str] = None

    # Sentry 错误监控配置
    sentry_dsn: Optional[str] = None
    environment: str = "development"

    @property
    def web_chat_uses_actor(self) -> bool:
        return self.conversation_actor_web_enabled or self.agent_task_execution_enabled

    @property
    def new_chat_task_protocol(self) -> Literal["legacy", "plan_led", "model_directed"]:
        if not self.agent_task_execution_enabled:
            return "legacy"
        return "model_directed" if self.agent_task_model_directed_enabled else "plan_led"

    @property
    def is_production(self) -> bool:
        """是否为生产环境"""
        return self.app_env == "production"

    @property
    def redis_url(self) -> str:
        """Redis 连接 URL"""
        scheme = "rediss" if self.redis_ssl else "redis"
        if self.redis_password:
            return f"{scheme}://:{self.redis_password}@{self.redis_host}:{self.redis_port}/{self.redis_db}"
        return f"{scheme}://{self.redis_host}:{self.redis_port}/{self.redis_db}"


@lru_cache
def get_settings() -> Settings:
    """
    获取应用配置（单例模式）

    使用 lru_cache 确保配置只加载一次，提高性能。
    """
    return Settings()


# 全局配置实例
settings = get_settings()
