# 代码定位

从 [平台架构与职责边界](document/TECH_平台架构与职责边界.md) 确认负责层。从 [技术导航](document/TECH_ARCHITECTURE.md) 找入口。旧手工函数表混合规划和实现，已停止维护，可从本文件历史追溯。

在任务树根目录按符号同时查定义、真实调用和测试。例如追踪一次 Web 消息到工具执行的路径，可分段检索。

```bash
rg -n 'sendMessage\(|messages/generate' frontend/src
rg -n 'generate_message\(|start_generation_task\(|execute_chat\(' backend
rg -n 'prepare_tool_turn\(|tool_runtime\.execute\(|ToolRuntime\(' backend
```

动态分派再查 [定义](../backend/services/tools/definitions/)、[注册](../backend/services/tools/registry.py)、[分派](../backend/services/tools/dispatcher.py) 和 [接入测试](../backend/tests/test_tool_production_integration.py)。搜索命中、文档里的名字和测试替身都不足以证明当前请求实际经过该路径。

## 从界面反查

**单文件分析入口或结果不可用。** 先查[四项门槛与迁移 415](document/TECH_有状态代码执行.md#单文件分析的四项门槛)，再查[开关和结果复核](../backend/services/single_file_turn.py)与[本轮调用](../backend/services/handlers/chat/single_file_session.py)。

**用法查得到，报错却没有对应案例。** 对照[控制工具说明](document/TECH_工具可见性与发现盘点.md#内部控制的参数与回执)、[本次可见定义](../backend/services/handlers/chat/catalog_usage.py)、[原调用关联](../backend/services/handlers/chat/catalog_recovery.py)和[示例匹配](../backend/services/tools/definitions/recovery.py)。跟踪同一次输入的调用编号及结构化错误字段。归档后纠错次数不一致时对照[保存检查点](development/CONTENT_BLOCKS_PROTOCOL.md#保存纠错与旧入口)。

**有扣费却找不到工具记录。** 先按[工具审计与聊天积分](document/TECH_平台架构与职责边界.md#工具审计与聊天积分)核对任务及流水。再查[审计派发](../backend/services/handlers/chat_tool_mixin.py)、[写入](../backend/services/agent/tool_audit.py)与[分区告警](../backend/services/scheduler/tool_audit_partitions.py)。同一会话内按调用逐项核实，工具调用次数不能推算扣费次数。

**正文缺项或定时预览看似消失。** 先区分[严格正文的澄清与登记](development/CONTENT_BLOCKS_PROTOCOL.md#严格正文的澄清与登记)和普通文字。[消息展示](../frontend/src/components/chat/message/MessageContentBlocks.tsx)只在助手消息已完成且未流式输出或重新生成时，折叠紧跟空字段 `scheduled_task_confirm` 表单的完整旧版确认副本。可展开查看原文。含“任务预览”的普通说明、引用、成果和未完成正文保留。见[展示测试](../frontend/src/components/chat/message/__tests__/MessageContentBlocks.test.tsx)。

**断线后缺消息或步骤顺序异常。** 从[历史分页](../frontend/src/utils/messageHistory.ts)的 `readLatestMessages` 查恢复作用域、会话和本地历史边界。已有历史且首批满 30 条、没有重叠时，继续按游标读到已知消息或末页。游标停滞、续页失败时保留原边界，重试时补齐整个缺口。再查[重连处理](../frontend/src/contexts/WebSocketContext.tsx)与[跨页恢复测试](../frontend/src/hooks/__tests__/reconnectHistory.test.ts)。同文可能来自不同事件，核对[实时分块](../frontend/src/contexts/wsMessageHandlers.ts)和[流式存储](../frontend/src/stores/slices/streamingSlice.ts)的消息、交付和步骤编号。

**网页有结果、企微缺项。** 按[分目标核对](document/TECH_定时任务可靠投递.md#分目标核对)查[发送证据](../backend/services/wecom/delivery_evidence.py)和[运行历史](../backend/services/scheduler/delivery_history.py)。先核实原目标与已受理项，再判断能否补送。

**切换消息后操作状态或评分异常。** 按[消息操作与专项反馈](document/TECH_平台架构与职责边界.md#消息操作与专项反馈)分别查[消息归属](../frontend/src/components/chat/message/useActionScope.ts)、图片任务版本和方法候选或试用编号。

**组织 MCP 接入、调用与交付。** 先查[管理、读写准入、原单恢复、文件交付与迁移 403–405](document/TECH_受管MCP连接器.md)，再按请求号核对[页面状态](../frontend/src/components/admin/useManagedMcp.ts)与[管理接口](../backend/api/routes/org_mcp.py)。

**重连后步骤重复、正文或表格不一致。** 从[展示边界](document/TECH_平台架构与职责边界.md#步骤正文与成果展示)核对[公开回执](../backend/services/public_tool_steps.py)、[调用与来源](../frontend/src/utils/toolStepProjection.ts)及[正文分块](../frontend/src/components/chat/message/MessageItem.tsx)。工作区文件另核[当前权限与定位](../backend/api/routes/file_common.py)和[转换缓存](../backend/api/routes/file_office_convert.py)。

**工具卡显示结束，业务是否成功。** 先锁定同一请求、同一次采样和同一条提议，再按 `tool_call_id` 对照[启动通知](../backend/services/handlers/chat/tool_loop.py)、[步骤展示](../frontend/src/components/chat/message/ToolStepCard.tsx)和[历史投影](../backend/services/handlers/chat_context/history_outcomes.py)。按[业务状态说明](document/TECH_平台架构与职责边界.md#工具结果与业务状态)分别核对 `execution_status`、`business_facts` 和原单。通用循环查 [tool_outcomes](../backend/services/agent/tool_loop_executor.py)，定时任务再查 [completion_gate](../backend/services/scheduler/scheduled_task_workflow.py)。同号重试、隐藏步骤或旧记录缺证时对照[回执回归](../backend/tests/test_result_facts_26.py)，不能仅凭编号或正文补出业务成功。

**一个工具失败后，其他查询为什么也停了。** 查[聊天局部失败与停止范围](document/TECH_平台架构与职责边界.md#聊天局部失败与停止范围)。按调用编号区分派发前拒绝和执行后失败，核对共同引用、资源授权及独立项的实际回执。恢复时先查原单和检查点中的停止原因。

**聊天发送后没收到回包。** 先区分[拒绝恢复与送达待核](document/TECH_平台架构与职责边界.md#普通聊天草稿与送达核对)。核对[输入区提示](../frontend/src/components/chat/message/PendingSendReceipts.tsx)、[待核身份](../frontend/src/services/sendReceipts.ts)和[原请求回执](../backend/services/message_idempotency_service.py)，用[隔离数据库测试](../backend/tests/test_chat_http_admission_postgres.py)查重复入库和越权。

**录音或引用无法发送。** 核对[模型能力与录音存储](document/TECH_平台架构与职责边界.md#聊天录音与私有存储)、[原文与图片来源](document/TECH_平台架构与职责边界.md#聊天原文与图片来源)，再查[发送条件和附件顺序](../frontend/src/components/chat/input/useInputSubmission.ts)。

**审批通过后为何仍缺成果。** 先区分[范围检查与完整试跑](../backend/services/scheduler/scheduled_task_change_adapter.py)，再按[交付目标与证据核验](document/TECH_平台架构与职责边界.md#交付目标与证据核验)对照批准版本、实际来源、文件和必需步骤。聊天查[任务进度](../backend/services/task_execution/progress.py)，定时查[运行历史](../frontend/src/components/scheduled-tasks/TaskRunHistory.tsx)与投递状态。

**定时任务超时或连续查单提前停止。** 先核对[业务状态和恢复帮助](document/TECH_平台架构与职责边界.md#工具结果与业务状态)，再查[循环进展与恢复入口](document/TECH_平台架构与职责边界.md#通用工具循环的局部失败与安全恢复)。读取要比较实际数据和游标，写入要核原单。普通任务列表不能证明某笔写入已经完成。

**用户改口后，已执行的操作显示为跳过或顺序错位。** 按[用户改口与已执行回执](document/TECH_平台架构与职责边界.md#用户改口与已执行回执)比对同轮提议、处理器返回和模型实际收到的调用编号。停止时另查中断记录。重新派发前先核原单，不能凭消息次序推断是否已执行。

**任务恢复后只有调用状态，或旧成果无法再用。** 沿[原结果恢复与复用](document/TECH_平台架构与职责边界.md#原结果恢复与复用)核对同一任务、轮次和调用。先用 [read_task_result](../backend/services/task_execution/controller.py) 定位原调用。只有调用状态时不能确认业务完成。已有成果用其 `artifact_id` 回看，检查当前身份、工具权限、原始参数及文件是否仍可访问。已受理但没有终态的操作继续查原单。工作簿已生成、发送失败时分开核对文件和渠道回执，不能因为投递失败就重新生成。若内部续接被拒，按[宿主事件迁移与回退](document/TECH_平台架构与职责边界.md#宿主事件迁移与回退)核对读写版本和事件来源，禁止改历史文案强行接回。

**点击确认后断线。** 从[弹窗](../frontend/src/components/chat/modals/ToolConfirmModal.tsx)追到 [WebSocketContext](../frontend/src/contexts/WebSocketContext.tsx) 的确认或拒绝回调。[send](../frontend/src/hooks/useWebSocket.ts) 在连接未打开时返回 `false`，这次明确未发，回调仍清弹窗。若发送抛错，后面的清除语句不会执行。发送返回成功后断线，客户端仍无法据此判断服务端是否已记录。

- 按会话、任务和确认请求的 `tool_call_id` 查 [WS 接收](../backend/api/routes/ws.py)。这个值来自 [确认绑定](../backend/services/handlers/chat_tool_mixin.py) 的摘要。Actor 路径查 `APPROVAL_RESULT` 原命令与 `_poll_durable_tool_confirmation` 的消费，冲突响应不能覆盖首次决定。即使客户端没看到结果也可能已入库。legacy 查 `resolve_confirm` 的本地等待方，不能套用持久恢复。见[确认边界测试](../backend/tests/test_tool_confirmation_boundary_08.py)。
- 从绑定回到原调用，按[架构中的派发路径](document/TECH_平台架构与职责边界.md#从能力到真实调用)查策略、处理器、领域原单和 `ToolResult`。在[聊天引擎](../backend/services/handlers/chat/execution_engine.py)查 `apply_tool_results` 与下一轮实际消息、工具定义，向前追本轮输入和生成请求。决定已存仍需核实执行结果，未知时勿重派。

**追问后重新生成用错输入。** 按[原轮次](document/TECH_平台架构与职责边界.md#重试与重新生成的原轮次)查[回复来源](../frontend/src/services/replySource.ts)和[准入检查](../backend/api/routes/message_turn_anchors.py)。

**暂停后仍有进度或继续后不能再停。** 先查[控制回执](../frontend/src/services/controlReceipt.ts)与[任务状态](document/TECH_用户中断与恢复机制.md#聊天任务控制)，再查[暂停周期与快照迁移](document/TECH_用户中断与恢复机制.md#暂停周期与快照迁移)。

**工具确认后丢失回包。** 按[原决定查证](document/TECH_平台架构与职责边界.md#通用工具确认与原决定查证)核对 [WS 处理](../backend/api/routes/ws.py)和[确认窗口](../backend/services/tool_confirmation_receipts.py)。先查用户决定，再查实际执行结果。

**确认弹窗未送出、等待核实或已到期。** 按[断线恢复](document/TECH_平台架构与职责边界.md#确认弹窗与断线恢复)查[队列](../frontend/src/contexts/toolConfirmationQueue.ts)与[连接归属](../frontend/src/contexts/WebSocketContext.tsx)。同号重试还需核对[执行预占](../backend/services/tools/execution.py)。

**定时任务已删除或仍在投递。** 先查[删除与只读历史](document/TECH_定时任务可靠投递.md#删除与只读历史)，再核对[确认与锁后复核](../backend/services/scheduler/scheduled_task_change_adapter.py)、[归档条件](../backend/migrations/416_scheduled_task_archive.sql)和[历史摘要](../backend/api/routes/scheduled_tasks.py)。

**定时任务表单断线或缺少变更单号。** 按[原表单与迁移 401](document/TECH_平台架构与职责边界.md#定时任务表单提交与断线核对)查[提交和读回](../frontend/src/components/chat/message/useFormReceipt.ts)、[原单关联与重规划](../backend/services/scheduler/chat_form_receipts.py)。

**追加要求有没有到达。** 从[追加命令](../frontend/src/components/chat/input/useSteerCommand.ts)按 `request_id` 对照 [WS 回执](../backend/api/routes/ws.py)和[追加与撤回记录](document/TECH_平台架构与职责边界.md#运行中追加与撤回)。沿原任务和事件查[安全点](../backend/services/conversation_turn_runtime.py)对 `STEER` 的消费，再查聊天引擎的 `_inject_runtime_steers` 和下一次实际模型请求。

**当前资料为什么不能沿用。** 先对照[本轮输入](../backend/services/task_execution/request_window.py)的用户消息及已送达补充，再查实际发送的工具定义和读取权限。附件派生信息查 [project_derivatives](../backend/services/handlers/chat_context/attachments.py) 与[版本用例](../backend/tests/test_attachment_versions.py)。知识查询和导出分开核对已用来源与权限，见[跨轮知识用例](../backend/tests/test_knowledge_host_scope.py)。若只有个别调用失败，按[执行入口](../backend/services/handlers/chat/execution_engine.py)的依赖关系追踪同批其他调用，再用[进展判定](../backend/services/handlers/chat/tool_progress.py)区分重复周期与新输入、换页或版本变化。

**生图后普通说明消失。** 对照同一消息的实时分块与[历史加载](../frontend/src/hooks/useMessageLoader.ts)返回的 `content`。若原块仍有“说明：第二张有误，请勿投放”，查[多块渲染](../frontend/src/components/chat/message/MessageContentBlocks.tsx)。消息含 `generate_image` 工具步时，普通文本经过 [imagePlanText](../frontend/src/components/chat/message/chatImageDisplay.ts)，从匹配的“说明：”行起可能整段截掉。带 `content_artifact_id` 或 `content_delivery_id` 的文本绕过该过滤。[已有用例](../frontend/src/components/chat/message/__tests__/chatImageDisplay.test.ts)覆盖旧回执裁剪。整条复制另从 [MessageItem](../frontend/src/components/chat/message/MessageItem.tsx) 经 [getTextContent](../frontend/src/utils/messageUtils.ts) 读取文本块或旧字符串，再交给 [MessageActions](../frontend/src/components/chat/message/MessageActions.tsx)，复制内容可能仍然完整。

**原块缺失或状态回退。** 对照[任务查询](../backend/api/routes/task.py)、[事件处理](../frontend/src/contexts/wsMessageHandlers.ts)与 WebSocketContext 的 `recoverMissedCompletions`。按会话、消息、任务及生成尝试区分旧事件和新结果。对 `message_chunk` 等调用 [acceptDelivery](../frontend/src/contexts/messageStreamProjection.ts) 的事件，任务、流、执行尝试和游标齐备时可拒绝旧尝试，同流同次按 `delivery_seq` 去重、遇缺口请求重订阅。无序号直接通过这层检查。图片路径有 `staleImageAttempt` 判断，缺会话的文本增量仍可按消息 ID 追加。再查[任务恢复](../frontend/src/utils/taskRestoration.ts)、订阅和历史重载，区分服务端未保存、客户端漏收与展示过滤。
