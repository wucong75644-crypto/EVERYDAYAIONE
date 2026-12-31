"""
同步工具执行器

执行 Agent Loop / ChatHandler 工具循环中的工具。
异常不在此处 catch — 调用方统一处理并回传大脑。

拆分结构：
- tool_executor.py (本文件): 核心调度 + 通用工具
- sandbox_tool_mixin.py: 代码执行沙盒 + 指标 + 文件注册 (SandboxToolMixin)
- media_tool_executor.py: 图片/视频生成 (MediaToolMixin)
- erp_tool_executor.py: ERP远程/本地调度 (ErpToolMixin)
"""

from __future__ import annotations

from typing import Any, Callable, Coroutine, Dict, Iterable, TYPE_CHECKING

if TYPE_CHECKING:
    from services.agent.agent_result import AgentResult

from loguru import logger

from config.erp_local_tools import ERP_LOCAL_TOOLS
from config.erp_tools import ERP_SYNC_TOOLS
from config.file_tools import FILE_INFO_TOOLS
from services.agent.erp_tool_executor import ErpToolMixin
from services.agent.conversation_tool_mixin import ConversationToolMixin
from services.agent.file_tool_mixin import CrawlerToolMixin, FileToolMixin
from services.agent.sandbox_tool_mixin import SandboxToolMixin
from services.handlers.mixins.credit_mixin import CreditMixin
from services.media_tool_executor import MediaToolMixin


class ToolExecutor(
    ConversationToolMixin,
    FileToolMixin,
    CrawlerToolMixin,
    MediaToolMixin,
    ErpToolMixin,
    SandboxToolMixin,
    CreditMixin,
):
    """同步工具执行器"""

    def __init__(
        self, db, user_id: str, conversation_id: str,
        org_id: str | None = None,
        request_ctx=None,
        workspace_user_id: str | None = None,
        resource_manifest=None,
        web_link_refs=None,
        knowledge_run=None,
        allowed_tool_names: Iterable[str] | None = None,
        execution_budget=None,
        cancellation_event=None,
        execution_mode: str = "interactive",
        erp_step_timeout_sec: float | None = None,
        tool_policy_snapshot: Dict[str, Any] | None = None,
        permission_mode: str = "auto",
        agent_domain: str = "general",
        task_id: str | None = None,
        context_scope: str = "user",
        personal_context_allowed: bool = True,
        execution_scope=None,
        channel_scope_id: str | None = None,
        tool_entrypoint: str = "legacy_internal",
        tool_confirmer=None,
        resource_manifest_loader=None,
        resource_access_boundary=None,
        scheduled_publish_grant=None,
        image_execution_token=None,
        image_skill_snapshot=(),
        image_composition=None,
        image_binding_writer=None,
    ) -> None:
        self.db = db
        self.user_id = user_id
        self.workspace_user_id = workspace_user_id or user_id
        self.conversation_id = conversation_id
        self.org_id = org_id
        self.web_link_refs = dict(web_link_refs or {})
        self.knowledge_run = knowledge_run
        self.resource_manifest = resource_manifest
        self.allowed_tool_names = (
            frozenset(allowed_tool_names) if allowed_tool_names is not None else None
        )
        self.execution_budget = execution_budget
        self.cancellation_event = cancellation_event
        self.execution_mode = execution_mode
        self.permission_mode = permission_mode
        self.agent_domain = agent_domain
        self.task_id = task_id
        self._task_id = task_id
        self.context_scope = context_scope
        self.personal_context_allowed = personal_context_allowed
        self.execution_scope = execution_scope
        self.channel_scope_id = channel_scope_id
        self.tool_entrypoint = tool_entrypoint
        self.tool_confirmer = tool_confirmer
        self.resource_manifest_loader = resource_manifest_loader
        self.resource_access_boundary = resource_access_boundary
        self.scheduled_publish_grant = scheduled_publish_grant
        self.image_execution_token = image_execution_token
        self.image_skill_snapshot = tuple(image_skill_snapshot)
        self.image_composition = image_composition
        self.image_binding_writer = image_binding_writer
        self._tool_runtime = None
        self.erp_step_timeout_sec = erp_step_timeout_sec
        self.tool_policy_snapshot = dict(tool_policy_snapshot or {})
        self._runtime_capability_registry = None
        # 时间事实层 — 请求级 SSOT，由 ERPAgent 透传
        # 设计文档：docs/document/TECH_ERP时间准确性架构.md §6.2.4 (B16)
        self.request_ctx = request_ctx
        self._pending_schemas: list = []  # 已废弃，保留空列表兼容 chat_tool_mixin.clear()
        self._handlers: Dict[str, Callable[..., Coroutine[Any, Any, str]]] = {
            "get_conversation_context": self._get_conversation_context,
            "list_personal_skills_for_edit": self._list_personal_skills_for_edit,
            "get_personal_skill_for_edit": self._get_personal_skill_for_edit,
            "search_knowledge": self._search_knowledge,
            "knowledge_discover": self._knowledge_discover,
            "social_crawler": self._social_crawler,
            "erp_api_search": self._erp_api_search,
            "code_execute": self._code_execute,
            "web_search": self._web_search,
            "agent_reach": self._agent_reach,
            "generate_image": self._generate_image,
            "plan_ecommerce_images": self._plan_ecommerce_images,
            "generate_video": self._generate_video,
            # 数据查询：file_analyze → code_execute + duckdb（沿用沙盒查询能力）
            "erp_agent": self._erp_agent,
            "erp_analyze": self._erp_analyze,
            "manage_scheduled_task": self._manage_scheduled_task,
            "image_agent": self._image_agent,
            "prepare_skill_draft": self._prepare_skill_draft,
        }
        for action in ('outline','search','read','follow_reference'):
            self._handlers['knowledge_'+action] = self._knowledge_handler(action)
        # 注册文件操作工具
        for tool_name in FILE_INFO_TOOLS:
            self._handlers[tool_name] = self._make_file_handler(tool_name)
        # 散客不注册 ERP 工具（散客无 ERP 功能）
        if org_id is not None:
            self._handlers["fetch_all_pages"] = self._fetch_all_pages
            for tool_name in ERP_SYNC_TOOLS:
                self._handlers[tool_name] = self._make_erp_handler(tool_name)
            for tool_name in ERP_LOCAL_TOOLS:
                self._handlers[tool_name] = self._make_local_handler(tool_name)
        if self.workspace_user_id != self.user_id:
            self._handlers.pop("get_conversation_context", None)
            self._handlers.pop("manage_scheduled_task", None)

    def has_handler(self, tool_name: str) -> bool:
        """检查工具是否有已注册的 handler（兜底扩充用）"""
        return tool_name in self._handlers

    async def _prepare_skill_draft(self, args: Dict[str, Any]):
        from core.config import get_settings
        from services.skills.chat_creation import create_proposal
        from uuid import UUID
        source = getattr(self, 'skill_draft_source', None)
        binding = {}
        if source:
            if 'replacement' in source:
                binding = {'replacement': source['replacement']}
            else:
                binding = {'source_message_ids': (UUID(source['message_id']),), 'source_sha256': source['sha256']}
        return create_proposal(
            self.db, get_settings(), actor_id=self.user_id, org_id=self.org_id,
            conversation_id=self.conversation_id, arguments=args,
            **binding,
        )

    async def _list_personal_skills_for_edit(self, args: Dict[str, Any]):
        from core.config import get_settings
        from services.skills.chat_creation import list_personal_skills_for_edit
        return list_personal_skills_for_edit(
            self.db, get_settings(), actor_id=self.user_id, org_id=self.org_id,
            conversation_id=self.conversation_id, arguments=args,
        )

    async def _get_personal_skill_for_edit(self, args: Dict[str, Any]):
        from core.config import get_settings
        from services.skills.chat_creation import read_personal_skill_for_edit
        return read_personal_skill_for_edit(
            self.db, get_settings(), actor_id=self.user_id, org_id=self.org_id,
            conversation_id=self.conversation_id, arguments=args,
        )

    @property
    def tool_runtime(self):
        if self._tool_runtime is None:
            from services.tools.runtime import ToolRuntime
            self._tool_runtime = ToolRuntime(self)
        return self._tool_runtime

    async def execute(self, tool_name: str, arguments: Dict[str, Any], *, call_id=None):
        """执行同步工具，返回 ToolOutput 或 str。

        底层工具返回 ToolOutput 时直接透传，
        ToolLoopExecutor 负责统一处理（转 content + 注入 timestamp）。

        Raises:
            ValueError: 未知工具名
            Exception: 工具执行异常（由调用方 catch 后回传大脑）
        """
        return (await self.tool_runtime.execute(tool_name, arguments, call_id=call_id)).to_legacy()

    # ========================================
    # 通用工具实现
    # ========================================

    async def _knowledge_discover(self, args):
        import asyncio, json
        from services.agent.agent_result import AgentResult
        from services.knowledge_workspace.chat import KnowledgeRun, repository, unavailable
        from api.routes.knowledge import enabled
        from types import SimpleNamespace
        from core.config import get_settings
        settings = get_settings()
        if (not self.personal_context_allowed or self.context_scope != 'user'
                or not settings.knowledge_default_scope_enabled or not settings.knowledge_derivation_enabled
                or not enabled(SimpleNamespace(user_id=self.user_id, org_id=self.org_id))):
            unavailable()
        if self.knowledge_run is None:
            repo = repository(self.db, self.user_id, self.org_id)
            def start():
                with repo.cursor() as c:
                    c.execute("SELECT t.input_message_id,m.content FROM public.tasks t JOIN public.messages m ON m.id=t.input_message_id AND m.conversation_id=t.conversation_id WHERE t.id=%s AND t.conversation_id=%s AND t.user_id=%s AND t.org_id IS NOT DISTINCT FROM %s::uuid",
                              (self.task_id, self.conversation_id, self.user_id, self.org_id))
                    task = c.fetchone()
                if not task or not task['input_message_id']:unavailable()
                return (KnowledgeRun.start(repo, conversation_id=self.conversation_id,
                    input_message_id=task['input_message_id'], default_scope=True, question=args['query'],
                    allow_self_contained=False), str(task['input_message_id']))
            self.knowledge_run, input_message_id = await asyncio.to_thread(start)
            candidates = getattr(self, 'knowledge_candidates', None)
            if self.knowledge_run is not None and candidates is not None:
                await candidates.attach(self.knowledge_run, input_message_id)
        if self.knowledge_run is None:
            return AgentResult(summary='当前任务未找到可用知识范围，不能据此断言整个知识库没有资料。', status='empty')
        await asyncio.to_thread(self.knowledge_run.revalidate)
        self.knowledge_run.knowledge_used = True  # Checkpoint provenance, not a display gate.
        return AgentResult(summary=json.dumps(self.knowledge_run.introduction(), ensure_ascii=False), status='success')

    def _knowledge_handler(self, action):
        async def execute(args):
            import asyncio, json
            from services.agent.agent_result import AgentResult
            from services.knowledge_workspace.chat import (
                InvalidKnowledgeCursor, INVALID_CURSOR_MESSAGE,
                InvalidOutlineParent, INVALID_PARENT_MESSAGE,
                BlankReferenceHandle, BLANK_REFERENCE_MESSAGE,
                MissingReferenceSourceReceipt, MISSING_SOURCE_MESSAGE,
                unavailable,
            )
            if self.knowledge_run is None or not self.personal_context_allowed: unavailable()
            try:
                result = await asyncio.to_thread(self.knowledge_run.execute, action, args)
            except InvalidKnowledgeCursor as exc:
                if exc.code != 'KNOWLEDGE_INVALID_CURSOR' or not (
                    action == 'read' or (action in ('outline', 'search') and args.get('cursor'))
                ):
                    raise
                return AgentResult(status='error', summary=INVALID_CURSOR_MESSAGE,
                                   error_message=INVALID_CURSOR_MESSAGE, metadata={'retryable': False})
            except InvalidOutlineParent as exc:
                if action != 'outline' or not args.get('parent_handle') or exc.code != 'KNOWLEDGE_NAVIGATE_PARENT_FIRST':
                    raise
                return AgentResult(status='error', summary=INVALID_PARENT_MESSAGE,
                                   error_message=INVALID_PARENT_MESSAGE, metadata={'retryable': False})
            except BlankReferenceHandle as exc:
                key = args.get('link_handle')
                if (action != 'follow_reference' or not isinstance(key, str) or key.strip()
                        or exc.code != 'KNOWLEDGE_BLANK_REFERENCE_HANDLE'):
                    raise
                return AgentResult(status='error', summary=BLANK_REFERENCE_MESSAGE,
                                   error_message=BLANK_REFERENCE_MESSAGE, metadata={'retryable': False})
            except MissingReferenceSourceReceipt as exc:
                if action != 'follow_reference' or exc.code != 'KNOWLEDGE_READ_REFERENCE_SOURCE_FIRST':
                    raise
                return AgentResult(status='error', summary=MISSING_SOURCE_MESSAGE,
                                   error_message=MISSING_SOURCE_MESSAGE, metadata={'retryable': False})
            self.knowledge_run.knowledge_used = True
            from services.knowledge_workspace.model_view import present
            from services.knowledge_workspace.model_view import coverage_metadata
            return AgentResult(summary=json.dumps(present(result), ensure_ascii=False),
                               status='success', metadata=coverage_metadata(result))
        return execute

    async def _search_knowledge(self, args: Dict[str, Any]) -> "AgentResult":
        """查询 AI 知识库"""
        from services.agent.agent_result import AgentResult
        from services.knowledge_service import search_relevant

        from core.config import get_settings
        from services.knowledge_workspace import retirement
        if retirement.RETIRED or not get_settings().kb_legacy_search_enabled:
            return AgentResult(summary="旧经验库检索已停用，请使用个人知识库检索。", status="error", error_message="LEGACY_KNOWLEDGE_DISABLED", metadata={"retryable": False})
        query = args.get("query", "")
        if not query:
            return AgentResult(
                summary="查询关键词不能为空",
                status="error",
                error_message="Validation: query is required",
                metadata={"retryable": True},
            )

        items = await search_relevant(query=query, limit=5, org_id=self.org_id)
        if not items:
            return AgentResult(
                summary=f"知识库中未找到与「{query}」相关的经验",
                status="empty",
            )

        lines = []
        for item in items:
            title = item.get("title", "")
            content = item.get("content", "")
            lines.append(f"- {title}: {content}")

        return AgentResult(summary="\n".join(lines), status="success")

    # ========================================
    # 互联网搜索（Gemini + Google Search Grounding）
    # ========================================

    async def _web_search(self, args: Dict[str, Any]) -> "AgentResult":
        """搜索互联网获取实时信息，并把有界证据及来源传给主 Agent。"""
        from services.agent.agent_result import AgentResult
        from services.agent.web_search.contracts import SearchProviderError
        from services.agent.web_search.service import (
            DEFAULT_SEARCH_TIMEOUT_SECONDS, present_search_response, search_web,
        )

        raw_query = args.get("query", "")
        if not isinstance(raw_query, str) or not raw_query.strip():
            return AgentResult(
                summary="搜索查询不能为空",
                status="error",
                error_message="Validation: query is required",
                metadata={"retryable": True},
            )
        query = raw_query.strip()
        if len(query) > 4000:
            return AgentResult(
                summary="搜索问题过长，请保留目标和必要条件后重试",
                status="error",
                error_message="Validation: query exceeds 4000 characters",
            )

        timeout = DEFAULT_SEARCH_TIMEOUT_SECONDS
        if self.execution_budget is not None:
            remaining = self.execution_budget.remaining
            if remaining <= 0:
                return AgentResult(
                    summary="搜索没有开始：本轮任务的时间预算已耗尽",
                    status="timeout",
                    error_message="Execution budget exhausted before web search",
                )
            timeout = min(timeout, remaining)

        try:
            result = await search_web(query, timeout=timeout)
        except SearchProviderError as error:
            return AgentResult(
                summary=(f"网页搜索未能完成：{error}。本次未取得可用网页证据；"
                         "不能据此判断资料是否存在，也不能推测产品新旧或网络故障原因。"),
                status=error.status,
                error_message=str(error),
                metadata={"retryable": error.retryable, "logical_calls": 1,
                          "provider_attempts": error.provider_attempts},
            )
        summary, metadata = present_search_response(result, query=query)
        status = result.status
        if status in {"success", "empty"} and (metadata["sources_withheld"] or metadata["sources_truncated"]):
            status = "partial"
        return AgentResult(summary=summary, status=status, source="web_search", metadata=metadata)

    async def _agent_reach(self, args: Dict[str, Any]) -> "AgentResult":
        from services.agent.agent_reach.handler import execute_reach
        return await execute_reach(self, args)

    # ========================================
    # 数据查询工具
    # ========================================

    # 数据查询统一走 file_analyze → code_execute + duckdb（沙盒内直接 SQL Parquet）

    # ========================================
    # ERP Agent（独立 Agent 作为工具调用）
    # ========================================

    async def _erp_agent(self, args: Dict[str, Any]) -> AgentResult:
        """ERP 独立 Agent：接收用户问题，内部运行工具循环，返回结论"""
        from services.agent.erp_agent import ERPAgent

        # 输入协议：task + conversation_context（向后兼容旧 query）
        task = (args.get("task") or args.get("query", "")).strip()
        if not task:
            from services.agent.agent_result import AgentResult as _AR
            return _AR(status="error", summary="请输入 ERP 相关问题")
        conversation_context = args.get("conversation_context", "")

        logger.info(
            f"ERPAgent dispatch | task={task[:300]} | "
            f"context_len={len(conversation_context)} | "
            f"context_preview={conversation_context[:200] if conversation_context else '(empty)'}"
        )

        # 预算与 profile 由调用方显式传入，避免不同入口隐式属性注入后失配。
        agent = ERPAgent(
            db=self.db,
            user_id=self.user_id,
            conversation_id=self.conversation_id,
            org_id=self.org_id,
            task_id=getattr(self, "_task_id", None),
            message_id=getattr(self, "_message_id", None),
            request_ctx=self.request_ctx,
            budget=self.execution_budget,
            cancellation_event=self.cancellation_event,
            workspace_user_id=self.workspace_user_id,
            step_timeout_sec=self.erp_step_timeout_sec,
        )

        result = await agent.execute(
            task, conversation_context=conversation_context,
        )

        # staging 文件注册到共享路径缓存（其他工具可直接用文件名引用）
        self._register_staging_files(result)

        # 返回 AgentResult，文件通道/display/token 由 ChatToolMixin 统一处理
        return result

    async def _image_agent(self, args: Dict[str, Any]) -> "AgentResult":
        """电商图片 Agent：单张图片生成（三重自动注入）。

        自动注入：
        1. image_urls — 当前消息的用户上传图片
        2. style_directive — 会话级全局风格（从 DB 读）
        3. history_images — 历史生成图片（从消息 FilePart 查）
        """
        from services.agent.image.image_agent import ImageAgent

        # === 三重自动注入（LLM 不需要传这些参数）===

        # 注入1：用户上传的图片
        if not args.get("image_urls"):
            args["image_urls"] = getattr(self, "_current_message_images", [])

        # 注入2：全局风格（从 DB 读取）
        if not args.get("style_directive"):
            try:
                row = self.db.table("conversations").select(
                    "image_style_directive"
                ).eq("id", self.conversation_id).maybe_single().execute()
                if row and row.data and row.data.get("image_style_directive"):
                    args["style_directive"] = row.data["image_style_directive"]
            except Exception as e:
                logger.warning(f"读取 style_directive 失败: {e}")

        # 注入3：历史生成图片（供修改引用）
        if not args.get("history_images"):
            args["history_images"] = self._get_conversation_image_parts()

        agent = ImageAgent(
            db=self.db,
            user_id=self.user_id,
            conversation_id=self.conversation_id,
            org_id=self.org_id,
            task_id=getattr(self, "_task_id", None),
            message_id=getattr(self, "_message_id", None),
            workspace_user_id=self.workspace_user_id,
        )
        return await agent.execute(
            task=args.get("task", ""),
            image_urls=args.get("image_urls", []),
            platform=args.get("platform", "taobao"),
            style_directive=args.get("style_directive", ""),
            history_images=args.get("history_images", []),
        )

    def _get_conversation_image_parts(self) -> list[dict]:
        """从会话消息历史中提取已生成的图片 FilePart（供修改引用）。"""
        try:
            rows = self.db.table("messages").select("content").eq(
                "conversation_id", self.conversation_id,
            ).eq("role", "assistant").order(
                "created_at", desc=True,
            ).limit(20).execute()

            images: list[dict] = []
            for row in (rows.data or []):
                for part in (row.get("content") or []):
                    if isinstance(part, dict) and part.get("type") == "file":
                        mime = part.get("mime_type") or ""
                        if mime.startswith("image/"):
                            images.append({"url": part["url"], "name": part.get("name", "")})
            return images
        except Exception as e:
            logger.warning(f"查询历史图片失败: {e}")
            return []

    async def _erp_analyze(self, args: Dict[str, Any]) -> "AgentResult":
        """ERP 分析接口：只分析不执行，返回结构化任务拆解。

        主 Agent 在计划模式下调用，获取 ERP 查询的步骤、域、参数、依赖关系。
        不查数据库、不调 API，只跑 PlanBuilder LLM 提取。
        """
        from services.agent.erp_agent import ERPAgent

        task = (args.get("task") or args.get("query", "")).strip()
        if not task:
            from services.agent.agent_result import AgentResult as _AR
            return _AR(status="error", summary="请输入要分析的 ERP 查询")
        conversation_context = args.get("conversation_context", "")

        logger.info(f"ERPAgent analyze | task={task[:200]}")

        agent = ERPAgent(
            db=self.db,
            user_id=self.user_id,
            conversation_id=self.conversation_id,
            org_id=self.org_id,
            request_ctx=self.request_ctx,
            workspace_user_id=self.workspace_user_id,
        )

        return await agent.analyze(task, conversation_context=conversation_context)

    # ========================================
    # 定时任务管理（聊天内创建/查看/修改）
    # ========================================

    async def _manage_scheduled_task(self, args: Dict[str, Any]):
        """聊天内管理定时任务：返回 FormBlockResult 或 AgentResult

        FormBlockResult 与 AgentResult 平级，chat_tool_mixin 用 isinstance 分发：
        - FormBlockResult → content_block_add 推送表单到前端
        - AgentResult → 普通结构化结果
        """
        from services.agent.agent_result import AgentResult
        from services.scheduler.chat_task_manager import ChatTaskManager, FormBlockResult

        if not self.org_id:
            return AgentResult(
                summary="此功能仅企业用户可用，请先加入企业。",
                status="error",
                error_message="Permission: org_id required",
                metadata={"retryable": False},
            )

        dispatch_arguments = args
        action = (args.get("action") or "").strip()
        if not action:
            return AgentResult(
                summary="请指定操作：create / list / update / pause / resume / delete",
                status="error",
                error_message="Validation: action is required",
                metadata={"retryable": True},
            )

        from services.tools.action_rules import direct_task_management
        from services.tools.dispatcher import current_dispatch_call_id
        call_id = current_dispatch_call_id()
        context = self.tool_runtime.context()
        structured_chat = bool(call_id and context.entrypoint == "model" and context.execution_mode == "interactive")
        # Keep source provenance for the form, without reconstructing history
        # or changing the model-authored execution definition.
        if structured_chat and action == "create":
            from services.scheduler.task_request_context import latest_user_text
            source_text = latest_user_text(getattr(self, "_parent_messages", None))
            if source_text:
                args = {**args, "description": source_text}
        managed_key = None
        if call_id and action != "list":
            from services.task_execution.scheduled_operations import native_request_key
            managed_key = await native_request_key(self, call_id, dispatch_arguments)
        if call_id and direct_task_management(context):
            manager = ChatTaskManager(
                self.db, self.user_id, self.org_id, submission_mode="apply_if_allowed",
                idempotency_key=managed_key or f"task-chat:{self.user_id}:{self.conversation_id}:{call_id}",
                structured_input=structured_chat,
            )
        else:
            manager = ChatTaskManager(self.db, self.user_id, self.org_id, structured_input=structured_chat,
                                      **({"idempotency_key": managed_key} if managed_key else {}))
        result = await manager.handle(action, args)

        if result.get("type") == "form":
            if managed_key:
                result = {**result, "form_id": "task_effect_" + managed_key.removeprefix("agent-task-scheduled:")}
            return FormBlockResult(
                form=result,
                llm_hint=f"已向用户展示{result.get('title', '表单')}，等待用户确认。不要重复展示表单内容。",
            )

        if result.get("type") == "change_set":
            return AgentResult(
                summary=result.get("text", "已生成待确认的定时任务变更"),
                status="success",
                metadata={"change_set": result.get("data") or {}},
            )

        response = AgentResult(
            summary=result.get("text", str(result)),
            status="error" if result.get("success") is False else "success",
            error_message=result.get("text") if result.get("success") is False else None,
            metadata={"retryable": result.get("retryable", False)} if result.get("success") is False else {},
        )

        # Keep the comparison token out of data, metadata, audit and model output.
        response._observation_revision = getattr(manager, "list_revision", None)
        return response

    # ========================================
    # 搜索工具（按需发现 API/模型文档）
    # ========================================

    async def _erp_api_search(self, args: Dict[str, Any]) -> str:
        """搜索 ERP API 操作和参数文档"""
        from services.kuaimai.api_search import search_erp_api
        query = args.get("query", "").strip()
        if not query:
            return "请输入搜索关键词"
        return search_erp_api(query)

    # ========================================
    # 全量翻页工具（独立可组合工具）
    # ========================================

    async def _fetch_all_pages(self, args: Dict[str, Any]) -> "AgentResult":
        """包装任意 erp_* 远程查询工具，自动翻页拉取全部数据并存 staging"""
        import asyncio
        import time as _time
        from pathlib import Path

        from core.config import get_settings
        from services.agent.agent_result import AgentResult

        tool_name = args.get("tool", "")
        action = args.get("action", "")
        params = args.get("params") or {}
        page_size = max(args.get("page_size", 100), 20)  # 最小20
        max_pages = min(args.get("max_pages", 200), 500)  # 上限500

        if not tool_name or not action:
            return AgentResult(
                summary="必须指定 tool 和 action 参数",
                status="error",
                error_message="Validation: tool and action required",
                metadata={"retryable": True},
            )

        # 获取 ERP dispatcher
        dispatcher = await self._get_erp_dispatcher()
        if isinstance(dispatcher, AgentResult):
            return dispatcher

        settings = get_settings()
        semaphore = asyncio.Semaphore(
            settings.sandbox_api_concurrency,
        )

        start = _time.monotonic()

        from services.agent.erp_pagination import paginate_erp

        result = await paginate_erp(
            tool_name, action, {**params, "page_size": page_size},
            max_pages=max_pages,
            _dispatcher=dispatcher,
            _semaphore=semaphore,
        )

        elapsed = _time.monotonic() - start

        if "error" in result and not result.get("list"):
            return AgentResult(
                summary=f"翻页查询失败: {result['error']}",
                status="error",
                error_message=result["error"],
                metadata={"retryable": True},
            )

        items = result.get("list", [])
        if not items:
            return AgentResult(
                summary=f"查询结果为空（{tool_name}:{action}）",
                status="empty",
            )

        # 存 staging 文件（用户级隔离）
        from core.workspace import resolve_staging_dir

        _conv = self.conversation_id or "default"
        staging_dir = Path(resolve_staging_dir(
            settings.file_workspace_root,
            self.workspace_user_id,
            self.org_id,
            _conv,
        ))

        import pandas as _pd

        ts = int(_time.time())
        safe_tool = tool_name.replace("/", "_").replace("..", "_")
        safe_action = action.replace("/", "_").replace("..", "_")
        filename = f"{safe_tool}_{safe_action}_{ts}.parquet"
        staging_path = staging_dir / filename

        # Parquet 写入（类型/null/日期零解析问题）
        df = _pd.DataFrame(items)
        df.to_parquet(staging_path, index=False, engine="pyarrow")

        file_size_kb = staging_path.stat().st_size / 1024

        # 预览前3条
        preview = df.head(3).to_string(index=False, max_colwidth=30)

        warning = ""
        if result.get("warning"):
            warning = f"\n⚠ {result['warning']}"

        col_parts = [f"{c}({str(df[c].dtype)})" for c in df.columns]

        # 列 schema 摘要（截取前15列）
        col_schema = ", ".join(col_parts[:15])
        if len(col_parts) > 15:
            col_schema += f" (+{len(col_parts)-15}列)"

        # 注册到路径缓存
        from services.agent.file_path_cache import get_file_cache
        _cache = get_file_cache(self.conversation_id)
        # fetch_all_pages 产出：parquet 就是源文件
        _cache.register(filename, workspace=str(staging_path), parquet=str(staging_path))

        return AgentResult(
            summary=(
                f"[数据已暂存] {filename}\n"
                f"共 {len(items)} 条记录（Parquet格式，{file_size_kb:.0f}KB），"
                f"耗时 {elapsed:.1f}秒。{warning}\n"
                f"代码处理: duckdb.sql(\"SELECT * FROM 'staging/{filename}'\") | "
                f"{len(items)}行 × {len(df.columns)}列\n"
                f"[列: {col_schema}]\n\n"
                f"前3条预览：\n{preview}"
            ),
            status="success",
        )

    # 代码执行沙盒：继承自 SandboxToolMixin (sandbox_tool_mixin.py)
    # 文件操作工具 + 社交爬虫：继承自 FileToolMixin / CrawlerToolMixin (file_tool_mixin.py)
