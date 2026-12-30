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
