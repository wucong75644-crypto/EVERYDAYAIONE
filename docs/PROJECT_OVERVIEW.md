# EVERYDAYAIONE 项目概览

平台通过 Web 和企业微信提供会话、文件和媒体处理，结合知识、Skill 与任务调度执行用户请求。可见能力随用户、组织、入口、配置与任务状态变化。

开发先看 [项目规则](../AGENTS.md) 和 [平台架构与职责边界](document/TECH_平台架构与职责边界.md)。[技术导航](document/TECH_ARCHITECTURE.md) 指向实际工程入口，[代码定位](FUNCTION_INDEX.md) 说明如何查实现与调用方。

以下保留原始变更记录，仅用于对应版本的兼容和迁移追溯。
<!-- docs:history -->
## 更新记录

- **2026-07-17**：企微入站统一 Actor 与附件原子消费
  - 新增 `130_wecom_actor_attachment_consumption.sql` 及可独立执行的回滚脚本
  - TEXT/VOICE/IMAGE/MIXED 不再由企微同步旧链路处理
  - 下一条指令在数据库会话锁内原子消费 active 附件，重试不会误消费后续附件
  - 群聊 Actor 入队按 `conversation_channel_bindings` 校验 corp/chatid，并在消息上保留真实发送人
  - 删除 `conversation_actor_wecom_enabled`；企微生成入口不再存在运行时双轨切换
  - 删除企微旧同步生成与结果持久化尾链；新增
    `backend/tests/test_wecom_reply_and_media.py`，将超限测试按职责拆分
  - 新增 `services/handlers/chat/execution_scope.py`，群聊执行分离操作者与资源 owner
  - 新增 `chat_tool_helpers.py`、`conversation_tool_mixin.py`、
    `file_describe_mixin.py`、`erp_child_factory_mixin.py`，使受影响工具文件均低于 500 行
  - 群聊不读取个人 Memory/偏好/位置，不开放个人数据及定时任务工具；
    文件、Sandbox、ERP 与图片产物统一进入 channel Workspace
- **2026-07-17**：企微 FILE 统一为原始资产 `FilePart` 后，删除已无生产调用的
  `services/wecom/file_parser.py` 及其孤立测试；文件内容理解统一由标准工具链按需完成。
- **2026-07-17**：企业微信图表能力回退（已被 2026-07-18 文本降级策略取代）
  - Web 继续渲染统一 `ChartPart`，支持 ECharts、Plotly 和 Vega-Lite
  - 企微通道不运行浏览器图形渲染器；当前 chart 降级为格式化 JSON，diagram 降级为原始 Mermaid 源码
  - Outbox 保留原始 content index 检查点，并为结构化图形产生稳定文本投递项
  - 删除企微 Playwright/Chromium/ECharts runtime 与部署安装链路
- **2026-07-16**：新增消息发送草稿事务与幂等协议技术设计
  - 统一文字、图片、视频和电商图的输入草稿提交时序
  - 设计 `Idempotency-Key`、请求指纹、响应重放和不确定结果安全重试
  - 规划 `message_generation_requests` 专用表、原子 claim RPC 与完整回滚路径
  - 详见 [TECH_消息发送草稿事务与幂等协议.md](document/TECH_消息发送草稿事务与幂等协议.md)
  - 前端发送协议已接入固定 request/task/message ID 与 `Idempotency-Key`
  - timeout、网络错误、无业务错误码的 502/503/504 最多使用同一请求安全重试 2 次
  - 结果未知时保留乐观消息和任务订阅，等待后续恢复；明确业务拒绝保持原回滚行为
- **2026-06-22**：工作区分类筛选 + 图片视频预览 + 批量下载 ZIP
  - 新增 `frontend/src/utils/fileCategory.ts`：扩展名白名单 + mime 兜底分类（image/video/document）
  - 新增 `frontend/src/components/workspace/WorkspaceCategoryTabs.tsx`：3 个 Tab（全部/文档/图片与视频）+ 蓝色下划线
  - 新增 `frontend/src/components/chat/media/VideoPreviewModal.tsx`：视频全屏 Modal（Portal + ESC + ←→ 切换）
  - `useWorkspace.ts`：加 `categoryFilter` 状态；默认排序改 `modified desc` 并持久化；images Tab 自动切 grid
  - `WorkspaceView.tsx`：接入 Tab + 客户端 filter + 双击图片/视频分发到对应 Modal（顺带修双击 PNG 走下载的 bug）
  - 后端新增 `POST /workspace/download_zip`（zipstream-ng 流式 + 500 文件/2GB 上限）
  - **后端 file.py 拆分**：原 790 行单文件按职责拆为 `file.py`（25 行聚合）+ `file_common.py` / `file_upload.py` / `file_browse.py` / `file_manage.py` / `file_download.py`，所有子模块 ≤251 行
  - 新增依赖 `zipstream-ng==1.7.1`（纯 Python 流式 ZIP，UTF-8 中文文件名）
  - 测试：前端新增 43 个用例（fileCategory），后端新增 14 个用例（test_workspace_zip）
  - 详见 [TECH_工作区分类与批量下载.md](document/TECH_工作区分类与批量下载.md)
- **2026-05-03**：交互式图表（ECharts 替代 matplotlib）
  - 新增 `ChartPart` content block 类型（后端 `schemas/message.py` + 前端 `types/message.ts`）
  - 沙盒 `.echart.json` 检测 → JSON 读取 → `_chart_options` 传播链（executor → tool_executor → chat_tool_mixin → chat_handler）
  - 前端 `ChartBlock.tsx` ECharts 按需动态加载 + 6 套主题跟随 + toolbox 全开
  - 前端 `echartsThemes.ts` 6 套主题配置（classic/claude/linear × light/dark）
  - 提示词改造：matplotlib → ECharts JSON 输出 + 图表选择参考 + 反模式护栏
  - 新增 10 个后端测试（`test_chart_block.py`）
- **2026-03-07**：记忆智能过滤功能
  - 新增 `memory_filter.py` 千问精排过滤器（降级链：turbo → plus → 跳过）
  - Mem0 search 加 `threshold=0.5` 相似度阈值初筛
  - `format_memory()` 保留 score 字段
  - `DASHSCOPE_BASE_URL` 统一提取到 `config.py`，消除跨文件重复
- **2026-03-01**：修复刷新恢复场景僵尸消息
  - `MessageResponse` 添加 `field_validator` 处理 Supabase JSONB 字符串 → dict 转换
  - `/tasks/pending` API 增加 `client_task_id` 返回字段
  - `taskRestoration.ts` WS 订阅优先使用 `client_task_id`（与后端推送 ID 一致）
  - 清理 `task_completion_service.py` 中遗留的 debug print
- **2026-02-08**：Webhook 回调改造（回调为主 + 轮询兜底 + 多 Provider 兼容）
  - 新增 `task_completion_service.py` 统一任务完成处理（幂等、OSS 上传、handler 分发）
  - 新增 `webhook.py` 多 Provider Webhook 路由（`/api/webhook/{provider}`）
  - 适配器基类新增 `parse_callback()` / `extract_task_id()` 抽象方法
  - KIE 图片/视频适配器实现回调解析
  - Handler 基类新增 `_build_callback_url()` 回调地址构建
  - `BackgroundTaskWorker` 轮询间隔从 30s 降级到 120s，仅作兜底
  - 消除双路径格式不一致问题（polling/handler 统一走 TaskCompletionService）
- **2026-03-23**：工具系统统一架构（v5.0）
  - 新增 `config/tool_registry.py`：统一工具注册表（ToolEntry + 26 工具 + 同义词表）
  - 新增 `services/tool_selector.py`：三级匹配（同义词+tags+qwen-turbo）+ action 筛选
  - 废弃 v1 Agent Loop：删除 `_execute_loop_v1`、`AGENT_TOOLS`、`AGENT_SYSTEM_PROMPT`、`model_search.py`
  - 提示词精简：ERP_ROUTING_PROMPT 105行→40行，LOCAL_ROUTING_PROMPT 删除
  - action description 内嵌 13 条危险模式警告（5 个 registry 文件）
  - 兜底扩充机制：ToolExpansionNeeded（工具/action 各最多补充 1 次）
- **2026-02-04**：完成聊天任务刷新恢复功能
  - 新增 `ChatStreamManager` 后台协程管理器，支持 SSE 断开后继续处理
  - 新增 `/tasks/{task_id}/stream` SSE 恢复端点，支持断点续传
  - 新增 `tabSync.ts` 跨标签页广播同步
  - 完善 `taskRestoration.ts` 任务恢复逻辑（chat/image/video）
  - 统一任务恢复入口：`onRehydrateStorage` → `restoreAllPendingTasks`
- **2026-02-03**：滚动系统从 Virtuoso 迁移到 Virtua
  - 使用 `useVirtuaScroll.ts` 统一入口，删除旧的 `useVirtuosoScroll.ts`
  - 移除 `react-virtuoso` 依赖，改用更轻量的 `virtua`（~3KB）
  - 更好的动态高度支持，解决消息闪烁问题
- **2026-02-02**：完成聊天系统综合重构阶段5-7（状态管理重设计、占位符持久化、性能优化）
  - 消息合并算法优化 O(n²) → O(n)，图片加载失败重试机制
- **2026-02-01**：完成聊天系统综合重构阶段0-4（34/35任务，97%进度）
  - 统一消息发送架构（mediaSender、mediaGenerationCore）
  - 统一缓存写入（setMessages 兼容层）
  - 统一占位符组件（LoadingPlaceholder、MediaPlaceholder）
- **2026-01-31**：完成登录/注册弹窗化重构（Modal、AuthModal、LoginForm、RegisterForm）
- **2026-01-24**：完成视频生成功能集成（Sora 2 系列 3 个模型）
- **2026-01-21**：完成基础架构搭建（FastAPI + React + Supabase）
