# 聊天图片失败原位重试

## 行为

- 失败或取消后重试：保留原消息 ID、创建时间和位置，原占位符进入生成中。
- 成功后重新生成：保留原图片，新增消息占位符。
- 每次生成仍创建独立任务，保留任务快照、计费和失败退款记录。

## 根因与修复

异步图片 replay 路径此前统一创建新任务和新消息，前端也统一追加消息，没有区分失败重试与成功后的新版本。

数据库根据源任务状态决定复用或新增消息；复用时更新消息的当前任务身份和 context_revision。并发重试合并为一次新尝试，请求 ID 继续提供丢失响应后的幂等恢复。

前端按服务端返回的 message_id 更新原消息或追加新消息。WebSocket、任务恢复、详情查询和后端投递共同校验当前任务身份，防止历史尝试覆盖新结果；恢复时使用原消息时间保持顺序。

主要入口：useRegenerateHandlers、wsMessageHandlers、wsTaskMessageHandlers、taskRestoration，以及后端 task 路由、chat_image_controls、chat_image_lifecycle。

## 发布与回滚

[迁移 299](../../backend/migrations/299_chat_image_retry_in_place.sql)引入原位重试。普通聊天图片的发布函数 `publish_chat_image_result` 在 299 中把正文转成 TEXT，写入 JSONB 列时会报 `42804`。供应商可能已经受理，结果和预扣也可能已保存。遇到 `settling` 时沿[图片生命周期](../../backend/services/handlers/chat_image_lifecycle.py)核对原任务、消息位置、资产和交易。按原单恢复，禁止重发生成或重复扣退。

在 405 后应用[迁移 406](../../backend/migrations/406_chat_image_message_content.sql)。先停止图片写入和恢复，核实列类型、函数定义、所有者和授权。JSONB 列直接写入单项数组，TEXT 列保留原定义，未知变体停止。迁移不改历史记录或计费策略。恢复后核对发布和结算各执行一次，迟到回执不能覆盖新的尝试。见[数据库回归](../../backend/tests/test_chat_image_content_postgres.py)。

[回退 406](../../backend/migrations/rollback/406_chat_image_message_content_rollback.sql)会恢复 JSONB 写回故障，须保持停写和暂停恢复，保留原单及交易。不得跳过中间版本直接回退 299，也不得用旧库覆盖新增数据。

## 验证

2026-10-13 本地验证：后端 88 项通过（含真实 PostgreSQL、Redis 生命周期与计费测试）；前端 184 项通过；TypeScript 编译通过；git diff --check 通过。

覆盖失败原位重试、成功新建版本、并发点击、响应丢失恢复、先完成后收到 HTTP 回执、历史通知隔离、刷新恢复和失败退款后成功只扣费一次。未调用外部生图服务，尚未部署生产。

## 排序复查补充

首版已部署后，复查发现终态结果对账仍使用 task.created_at，可能把重试占位符移动到后方。补充修改为优先使用后端返回的 placeholder_created_at，其次使用已缓存消息时间，最后才回退到任务时间；数据库、点击回执和 WebSocket 路径继续保留原消息创建时间。图片列表按创建时间排序，分组沿用列表顺序。

补充验证：任务恢复、重试入口、统一消息排序和图片分组共 54 项通过；新增覆盖有缓存和无缓存两种终态恢复情况。本补充尚未提交部署。
