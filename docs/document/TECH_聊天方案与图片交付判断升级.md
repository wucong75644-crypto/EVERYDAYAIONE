# 聊天方案与图片交付判断升级

状态：本地已实现并验证，未部署。生产基线为 `83bd3426`；本次在同一任务工作树结合前一轮尚未发布的收尾修复实现。

## 目标与边界

普通聊天依次支持写新稿、修订指定旧稿、按稿提交图片、按实际结果收尾。相同输入只有一份生效的动作决定。恢复可以换执行任务，不改变用户要求。重试沿用原业务操作身份。

本次在原有工具、Actor、稿件记录、操作账本和检查点内升级。保持现有 API、工具名、用户界面及数据库结构。兼容层继续读取已有计划、回执和旧检查点。无需引入额外审核模型、工作流引擎或并行状态账本。

## 改动清单

| 顺序 | 现有文件与函数 | 升级内容 | 直接受影响的代码或行为 |
| --- | --- | --- | --- |
| 1. 统一动作准入 | `backend/services/agent/image/ecommerce_planner/workflow.py` 的 `classify_workflow`、`identify`、`refresh_action`；`backend/services/task_execution/action_target_contract.py`；`request_resolution.py` 的 `select`、`freeze_frame`；`request_window.py` 的 `Action`、`action`、`projection` | 初次路由与目标纠正汇入同一个动作合同。模型理解本轮完整用户语义，返回动作、目标、所选稿件版本、条目、张数和等待条件。修正目标默认沿用已核验动作。只有当前输入明确支持动作变化时才允许改动作；证据不足用现有的解释/澄清工具，明确写稿则仍可保存。模型引用原话用于追溯，退出“只要子串存在就允许继续出图”的规则。检查模式覆盖新生成、按稿执行、改图、重做和写完出图。 | `content_tools.semantic_intent`、`semantic_context`、工具投放、主动追加要求、参考图与历史目标选择、电商 ready 方案的动作投影。历史素材可用于确定对象和内容，不能成为本轮执行授权。 |
| 2. 收拢保存与派发 | `request_resolution.py::check`；`backend/services/handlers/chat/execution_engine.py::_execute_tools_impl` 中保存分支和 `prepare_image_operations` 前；`content_action.py::evaluate`。审查 `content_tools.py::model_tools` 的每个工具投放分支 | 已绑定的新稿走现有 document，旧稿走现有 base + updates。稿件工具的 continue_execution/new_content 保留旧协议兼容，现代绑定路径从本轮动作导出后续执行要求，历史有图与否不再决定本轮稿件类型。校验与归一化在冻结新参数及生成调用摘要之前完成，旧调用已冻结的参数与哈希继续原样重放。所有受本轮控制的新增聊天生图在操作登记前读取同一动作、目标和修订版本，并沿用既有等待确认及预算校验。展示与复用旧图保留独立的只读身份检查。 | `content_revision.py` 的读取回执和版本修订、`content_source.py` 的来源准备、`saved_image_revision.py` 的修订后出图、`item_confirmation.py` 的逐条批准、`inline_image_action.py` 的直接生图、`direct_loop.py` 的组装与复用、`image_operations.py` 的绑定/保留操作、`pending_batch.py` 的中断恢复。电商 ready 的 plan_source 继续使用原生选项和图片条目方案。 |
| 3. 统一收尾 | `backend/services/task_execution/completion.py::execution_required`、`content_action.py::evaluate`、`content_completion.py::phase`、`content_completion.py::incomplete_text`；接入 `model_bridge.py::review_model_completion`、`delivery_finish.py::execute`、`execution_engine.py::_run_loop` 与 `_apply_budget_stop` | 各入口消费同一份剩余交付判断，保留阶段所需的只读事实。分开计算“可以再提交的条目”和“尚未发布的条目”，区分未提交、受理处理中、受理未知、发布完成和执行失败。按真实状态和交付类型输出提示。已完成且无剩余事项时，复用现有终止提交并直接收尾。文字已完成且图片仍进行中，进入等待回执。仍欠文件、视频、确认或用户追加要求时继续对应分支。 | `text_delivery.py` 的解释兜底、`delivery_evidence.py` 的通用稿件/原生计划读取、`native_plan_delivery.py` 的先存后展示、`existing_image_delivery.py` 的旧图展示，以及视频和文件输出。对外任务状态与消息内容类型沿用现有定义。 |
| 4. 保持恢复兼容 | `backend/services/handlers/chat/executor.py` 的已验证图片接续入口；`request_window.py::resume_image_action`；`content_delivery.py::inherited_receipt`；`request_resolution.py::current_image_effects` | 沿用已经验证的原任务、同一用户消息、原调用、子任务和发布结果绑定，匹配后只继承只读事实。新用户输入或真实追加要求重新计算剩余义务，不提前结束；旧回执不可抵扣新一轮请求。 | `image_continuation.py`、`continuation_checkpoint.py`、`receipt_continuation.py`、`followup.py`、`operation_store.py`。这些模块的交易、事件、重试和权限协议继续复用；除已列出的接入点外，只进行兼容核对与回归验证。 |

文字交付的工具入口沿用 respond_without_execution 的 finish_delivery 分支。

## 容易误伤的相邻链路

- **现有图片入口**：普通新图、旧稿执行、选择部分条目、改现成图、明确重画、按电商 ready 方案出图，以及页面直接提交分别核对。页面直接生图仍走原入口和既有权限、预算校验，不强塞聊天动作。展示原图应产生零个供应商提交。明确重做使用原有新变体身份，普通重试保留原身份。
- **保存与修订**：第一份新稿、已经出过图后另写新稿、只改说明/尺寸/标题、改稿后单独出图、分批保存和手动结束分批交付。版本冲突保留原稿，不自动跳到另一版，也不静默执行旧版。
- **出图与发布**：已受理但未发布、供应商调用结果未知、失败、部分成功、重复事件与恢复。如果原结果无法核实，只对原任务查证；无事实可证明前不再创建外部调用。已发布的部分仍可查看。
- **恢复与多轮**：旧检查点和旧参数、响应丢失、在发出前或受理后重启、重复完成事件、发布与用户追加同时到达。重放不得重写请求参数、重新结算或补发已受理图片。无法核实旧输入授权时，只恢复已知事实，不从旧状态推导一次新付费请求。
- **共享完成判断**：视频、文件、原生电商方案、定时/视频回执接续，以及知识问答的外部交付判断。图片收尾新路径仅适用于已验证图片事件及其任务范围；其他业务入口不改原有契约，但要做跨链路回归。

## 实施和放行顺序

1. 先记录修改前的失败证据和相关测试基线，保存脱敏多轮输入、原模型决策、工具回执与前台输出。当前已知反例包括“写一个提示词”被归成写完出图、带否定的原句通过子串校验、图片发布后正文重复。
2. 升级动作准入与保存/派发，完成新稿、修改、逐条确认、电商 ready、旧图展示和历史多版本的定向回归。升级收尾之前，先确认合法的普通单图、组合请求和已有的领域入口仍能执行。
3. 升级剩余项与接续收尾，再跑 PostgreSQL Actor、旧检查点、受理及结算恢复。测试记录必须检查数据库动作与公开消息两侧：保存版本数、派发条数、子任务 ID、发布数、发布后模型调用次数、正文出现次数与费用事务数。
4. 最终候选跑发布全量检查。计划的发布实测路径是：“写一个提示词” → “把方案改成星空，先不出图” → “重新写一个方案” → “按刚才指定版本做一张” → 等结果发布。每个文字轮零图片任务，最后一个出图轮一次派发、一次发布、原方案不再输出。真实模型/供应商另加否定、引用历史指令、明确写完并出图、改图、部分完成与有剩余文件的边界验收。隔离回放与真实供应商验收分开记证据。

已有验证入口：`test_request_window_unification.py`、`test_request_resolution_postgres.py`、`test_saved_revision_workflow.py`、`test_saved_image_revision.py`、`test_content_objects_postgres.py`、`test_request_completion_boundaries.py`、`test_delivery_finish_postgres.py`、`test_task_execution_continuation_postgres.py`、`test_task_execution_receipt_continuation_postgres.py`、`test_chat_image_lifecycle_postgres.py`、`test_unified_image_edit.py`、`test_media_tool_executor.py`、`test_ecommerce_recovery_postgres.py`。可复用 opt-in 的 `manual_skill_formal_entry.py` 做正式 Actor 入口的隔离真实供应商验收，费用与部署另按受控流程授权。

升级不改变数据库结构。若候选失败，按原任务和本地发布流程停止；需要回退时，在原任务按现有流程提交可审查的回退候选并重新验证。已保存稿件和已受理图片不作数据回填或二次派发。

## 外部证据及适用点

- [OpenAI Structured Outputs 的限制](https://openai.com/index/introducing-structured-outputs-in-the-api/#limitations-and-restrictions)：结构合法仍可能填错值。因此保留全句语义理解、用户追加范围和后端确定性准入，单段原话只做来源核对。
- [AWS Builders’ Library：让重试安全](https://aws.amazon.com/builders-library/making-retries-safe-with-idempotent-APIs/)：同一请求的重试沿用原身份，不同意图不能混为同一请求。因此复用项目现有操作身份、对账和回执记录，不加第二个去重表。
- [Temporal：工作流定义和重放](https://docs.temporal.io/workflow-definition)：重放要求遵守已持久化历史，改变工作流路径需考虑兼容。因此保留旧检查点解码与既有已受理事实，使用现有任务恢复设施。


## 本地实施结果

新版模型路由输出结构化 image_execution（requested / not_requested / unclear），原话摘录不再参与授权。已冻结的文字动作和同一输入的否定决定不能被目标纠正升级。原有图片操作身份、保存参数指纹、旧工具名称及旧对话返回契约保留。收尾区分已覆盖的提交条目和已核验发布的条目；发布完成且没有剩余任务时收尾不再调用模型。

814 项定向用例中 783 项通过、31 项条件跳过。范围含新版路由、旧图展示、旧稿版本、图片请求/恢复、视频和定时回执、分批交付、电商恢复以及本地 PostgreSQL。覆盖单图发布后不重新调用模型、不再提交和不重发原文。模型与图片供应商通过测试响应验证。未运行最终候选发布门禁，未部署，未验证真实模型或供应商的生产多轮表现。
