# 技术导航

系统分层、工具和任务调用链、授权与恢复见 [平台架构与职责边界](TECH_平台架构与职责边界.md)。本页维护工程入口。早期架构 v1.1 中的接口样例、模型价格、部署模板和规划已退出现行说明，需考古时从本文件 Git 历史取回。

## 服务和接口

- [Web 入口](../../frontend/src/main.tsx) 装载 React 应用，路由查 [App](../../frontend/src/App.tsx)。从 [请求服务](../../frontend/src/services/) 核对请求体、状态同步和响应消费者。依赖和脚本见 [package.json](../../frontend/package.json)。
- [FastAPI 入口](../../backend/main.py) 装配路由与后台任务。沿 [routes](../../backend/api/routes/)、[身份依赖](../../backend/api/deps.py)、[schemas](../../backend/schemas/) 查实际接口与验证，再进 [services](../../backend/services/) 核查写入及事务。组织权限与数据范围分别查 [permissions](../../backend/services/permissions/) 和 [组织数据访问](../../backend/core/org_scoped_db.py)。
- 独立进程按职责查 [会话 worker](../../backend/conversation_worker_main.py)、[同步 worker](../../backend/sync_worker_main.py) 和 [企微 runner](../../backend/wecom_ws_runner.py)。代码默认值查 [配置](../../backend/core/config.py)，安装清单查 [后端依赖](../../backend/requirements.txt)。部署是否启用须单独核验。

### 从聊天回复整理 Skill

[聊天输入](../../frontend/src/components/chat/input/useInputExternalEvents.ts)通过新聊天消息的 `params.skill_draft_source_message_id` 指定当前会话中的助手回复。[消息接口](../../backend/api/routes/message.py)只在聊天发送操作接受这个字段，丢弃客户端提供的内部来源信息。[来源校验](../../backend/services/skills/message_source.py)核对会话、组织和助手消息，保存消息编号与内容摘要。所选回复只作为参考资料，不授予工具权限或代替用户确认。

[准备模型请求](../../backend/services/handlers/chat/stream_setup.py)时重新核对来源，重放时不重复插入引文。消息已变化时应重新选择。排查时先核对[前端事件](../../frontend/src/components/chat/input/__tests__/useInputExternalEvents.test.ts)，再查[来源和重试测试](../../backend/tests/test_skill_chat_20.py)。

## 数据和持久化

[数据库入口](../../backend/core/database.py) 提供 PostgreSQL 同步、异步客户端和 Redis 客户端。查询行为见 [local_db](../../backend/core/local_db.py)，结构变化从 [正向迁移及回退资料](../../backend/migrations/) 按表、函数和调用方追溯。开发库基线按 [开发 bootstrap](../development/CLOUD_SCHEMA_BOOTSTRAP.md) 使用，生产执行与迁移账本遵循 [发布流程](../development/APPROVED_DELIVERY.md)。

文件与对象存储从 [工作区](../../backend/core/workspace.py)、[存储服务](../../backend/services/storage_service.py) 和 [OSS 服务](../../backend/services/oss_service.py) 查。定位持久化问题应区分对象、数据库记录、缓存和客户端视图，分别核查写入方、读取权限和恢复方式。

## 社交采集结果

`social_crawler` 要求明确指定平台，只传可向该平台公开发送的关键词。[工具定义](../../backend/services/tools/definitions/crawler_schemas.py)中的 `max_results` 限制返回条数，默认 10，最多 30，还受服务配置限制。外部实际采集量不受这个参数约束。

从[采集服务](../../backend/services/crawler/service.py)到[工具回执](../../backend/services/agent/crawler_tool_mixin.py)，分别核对本次输出中的有效条数 `total_found`、裁剪后返回条数 `returned_count` 和摘要展示条数 `displayed_count`。例如取得 3 条、只返回并展示 1 条时，回执为 `partial`。这些数量不能推断平台总量或是否查全，接口不提供页码或续页游标。

采集服务的 `format_preview` 将标题、作者和摘要分别放在单行，保留原始记录。每条展示结果都有独立的“来源链接”行，只取采集记录的链接字段。即使帖子正文里写着“来源链接”，该字段为空时也显示“未提供”。链接仅供定位，工具未核验页面是否可访问或帖子内容是否属实。

链接展示复用[来源链接处理](../../backend/services/agent/source_links.py)。普通链接保留定位参数和锚点。未通过格式检查或含已知凭据的链接整条隐藏，来源行标明“已隐藏”。链接受限不代表采集失败或结果为空。检查范围不含正文中的任意敏感文本，也不修改站点执行引用。预览预算包含来源说明，放不下的记录整条省略，避免截断网址。核对正常和部分失败的预览时，应同时检查展示条数及聊天、工具循环消息。

进程正常结束且输出文件有效、记录为空才返回 `empty`。条数或展示内容截断、异常后仍有可用记录时返回 `partial`。缺少输出、解析失败、需要登录、限流或依赖不可用且无可用记录时返回 `error`，超时且无可用记录时返回 `timeout`。部分结果与故障不进入成功缓存，错误提示不授权自动重发。[异常、截断与缓存用例](../../backend/tests/test_crawler_service.py)
