# 平台架构与职责边界

## 架构总纲

**开发必读，读到下一节「详细机制」前即可。** 以下职责适用于新增、改造和修复。链接供按需查证。

用户通过界面或渠道表达目标，[宿主](#宿主和入口)组织输入、等待与恢复。需要模型时，模型可借助产品 Skill 选择方法，平台核验调用条件，领域服务执行并返回事实。手动操作或直接 API 沿实际服务查证，无需引入模型循环。

查输入和展示看[从用户操作到可见结果](#从用户操作到可见结果)，查工具、授权和执行看[从能力到真实调用](#从能力到真实调用)，查生效、送达或重试看[状态、交付和恢复](#状态交付和恢复)。

按当前工作树的代码、开关、权限和存量协议判断哪些机制实际生效。部分入口已接入的保护不能推定其他入口也有，拟建能力不能当作现有保障。

### 先判断谁负责

| 责任方 | 应回答的问题 | 从哪里查 |
| --- | --- | --- |
| 用户 | 决定目标、对象、范围和停点，保留哪些决定待自己确认 | 核对用户原话、显式选择、后续变更及其对应的[请求版本](../../backend/services/task_execution/request_window.py)，定时执行另查批准的任务配置 |
| 聊天（流式或 Actor）、定时任务等宿主 | 谁发起、当前目标和输入是什么、在哪个会话或任务内运行、何时等待、如何续跑和投递 | [聊天引擎](../../backend/services/handlers/chat/execution_engine.py)、[定时调度](../../backend/services/scheduler/) |
| 模型 | 在用户目标和本轮可用能力内选方法、工具、依赖顺序和参数，根据回执调整或说明缺口 | 查最终送出的消息、函数定义和实际返回。上下文从 [提示构建](../../backend/services/prompt_builder/) 和宿主逐轮拼装，适配见 [模型网关](../../backend/services/model_gateway.py) |
| 平台通用层 | 哪些能力可见、哪些动作在当前范围可执行、哪些资源仍有效、是否需要确认、调用是否真正发出 | [工具定义与运行时](../../backend/services/tools/)、[任务执行与证据](../../backend/services/task_execution/) |
| 单工具和领域服务 | 业务参数和目标是否合法、如何调供应商、产生了什么结果、如何查询或补偿 | 沿 [分派器](../../backend/services/tools/dispatcher.py) 的 handler 追到 [工具执行器](../../backend/services/agent/tool_executor.py) 和具体服务，例如 [文件操作](../../backend/services/file_executor.py) |
| 产品 Skill | 提供可复用的方法、资源、版本与工具上限，保留显式选择和组合约束 | [产品 Skill 服务](../../backend/services/skills/)。仓库的开发技能只用于协作 |
| 前端与渠道 | 怎样提交输入、呈现真实状态、回传决定、断线对齐和送达 | [Web 服务](../../frontend/src/services/)、[消息与任务同步](../../frontend/src/hooks/)、[企微](../../backend/services/wecom/) |

**授权和停点**　用户请求决定要交付什么、允许做到哪一步。只要求写方案就交付文字，要求先看稿就停在约定处。已授权范围内模型可调整用法与顺序。方法变化不产生额外授权，缺少决定性的目标、范围或确认就保留已有结果并说明所缺条件。等待或恢复后，执行前复核权限和资源版本，旧确认不能授权新目标。平台只对已接入的结构化事实实施强制检查，自然语言意图仍需模型判断。模型生成的计划、Skill 内的示例、历史结果和外部内容均不能自行授权。

### 新行为放在哪里

先把需求拆成具体决定。同一功能可以跨层，每个决定都要能找到依据和负责方。

- **换一种做法，仍能在授权内达成目标吗？** 可替换的步骤交给模型选择，需要沉淀的业务方法优先复用已有产品 Skill。宿主传递输入、控制等待和恢复。保留用户指定方式、协议约束和必要的安全限制，别把示例顺序、业务关键词或一次选错工具固化成通用路由。
- **换个业务，规则还成立吗？** 平台根据结构化事实核验身份、授权、资源版本、实际副作用与结果证据。具体动作含义、对象是否合法、业务限额和供应商受理由领域工具或服务核实并返回。平台允许派发后，领域仍可拒绝。领域允许也不能越过平台拒绝。缺证时保留未知，不能靠模型文字或页面状态补齐。
- **换个入口，谁仍须守住约束？** 同一动作的共性检查放在各入口实际共用的执行边界。宿主提供各自的身份、批准范围和生命周期，前端与渠道提交选择、呈现回执、按原操作对齐状态。入口可提前提示，服务端仍须在执行时复核。不要为单一业务复制平台的工具目录、权限检查或执行循环。
- **哪些证据能证明这一步完成？** 授权说明允许做什么，业务核验说明对象和条件是否合规。按原操作标识查执行回执，区分受理与提交，再按要证明的结果查生效版本、实际产物或渠道送达记录。只报告证据覆盖的结果。按契约取证，允许直接执行的动作不加确认，结果不明先对账，禁止盲目重派。

按需查已有定义、策略、处理器和回执。能直接复用就接入，已有机制失效就修在负责处。删除重复判断前查调用方、旧快照、在途任务、迁移和回放，保留仍有读者的兼容处理及不同信任边界的校验。只有现有机制无法表达所需行为时才在对应层补缺。改动影响多个入口时，用不同入口验证共同约束，再改变一个关键条件验证应有差异。

**总纲结束。** 完成前按[文档复核](../development/COLLABORATION.md#文档复核)同步受影响的说明。

## 详细机制（按需查阅）

下文的“已实现”表示仓库有执行路径，“部分实现”仅在注明的范围内成立，“计划”不作为排障前提。生产配置和真实交付须另有证据。

### 从用户操作到可见结果

**职责约定**　从一次操作核对入口、身份、授权范围和任务版本，沿受影响的环节找首次偏差，入口见[从界面反查](../FUNCTION_INDEX.md#从界面反查)。界面应保留用户原话、选择及来源，依据原操作的回执说明结果和下一步。没有模型调用时直接对照界面与实际服务。下表以 Web 聊天为例，缺少本次请求或消费证据的环节保留为未知。

| 交接 | 当前路径与局限 |
| --- | --- |
| 用户选择 → 前端输入 | [输入提交](../../frontend/src/components/chat/input/useInputSubmission.ts)取出本轮 Skill、分离附件。[文本发送](../../frontend/src/hooks/handlers/useTextMessageHandler.ts)优先按混合附件顺序构造内容。对照选择时的对象与提交值，同址图片不能只凭 URL 区分。普通消息提交失败时，`rejected` 分支尝试恢复原文和附件，`uncertain` 不做这两项恢复。追加要求和录音另查各自入口。 |
| 前端提交 → 平台接收 | 普通生成请求按 `client_request_id` 和指纹[核对原请求](../../backend/services/message_idempotency_service.py)，超时先查是否受理。[请求错误](../../frontend/src/services/api.ts)与[输入控件](../../frontend/src/components/chat/input/InputControls.tsx)的提示可能不完整。工具确认另走 WebSocket，弹窗关闭不能证明服务端收到决定。 |
| 平台 → 本次模型请求 | 对照目标、输入版本、消息和工具定义。[流式准备](../../backend/services/handlers/chat/stream_setup.py)按授权调整工具和内置搜索，再核对适配器实际请求。例如 [DashScope](../../backend/services/adapters/dashscope/chat_adapter.py) 可用 [Responses](../../backend/services/adapters/dashscope/responses.py) 内置搜索替换本地搜索函数。 |
| 模型返回 → 平台派发 | Web 流式与 Actor 路径都进入 [execute_chat](../../backend/services/handlers/chat/execution_engine.py)。[聊天助手](../../backend/services/handlers/chat_tool_helpers.py) 合并增量，部分工具在名称预览时即可标为 `running`，只读范围内需按参数判定动作的工具则等准入后才显示运行，不能证明已执行。按调用 ID 追完整参数、策略决定、确认绑定及处理器是否进入，再查领域受理。 |
| 平台回执 → 前端恢复 | 分开核对交回模型的工具结果、任务状态、消息分块与事件。[状态同步](../../frontend/src/hooks/useTaskStatusSync.ts)负责调度，[恢复逻辑](../../frontend/src/utils/taskRestoration.ts)对齐任务与消息。重连本身不能证明漏掉的决定或事件已补齐。 |
| 界面展示 → 用户操作 | 多块回复的可见文字和整条复制各有取值路径。核对重开历史后的正文、复制内容及下一步实际提交的对象。按钮也可能只显示提示，例如[消息操作](../../frontend/src/components/chat/message/MessageActions.tsx)中的朗读。 |

**本次请求实际提供了哪些工具？** 按[网关](../../backend/services/model_gateway.py)返回的请求与尝试 ID 对齐 `attempt_context` 中的[工具快照](../../backend/services/model_tool_offer.py)。聊天与[通用工具循环](../../backend/services/agent/tool_loop_executor.py)按轮重置 `consumed_attempt`，只查本轮消费的尝试。直接调用适配器的 `chat_sync` 没有网关身份。

- `tool_offer` 为空表示缺证。有快照且 `tools` 为空表示本次未提供。按 `protocol` 对照原结构，`functions` 和 `hosted` 分列声明的函数与供应商工具。核对 `tool_choice` 的禁用、必选或指定目标后才能判断模型选择范围。快照仅留内存，不能替代调用权限或执行回执。
- [聊天循环](../../backend/services/handlers/chat/execution_engine.py)与通用循环从消费的响应读取本次可选择的本地函数。`none`、空表、仅内置、缺证、传输异常和缺少参数定义均不授权本地调用。指定函数时只接受该目标，`required` 不增加可选项。退出信号、计划、预览与保存提案也受该边界约束。严格正文的宿主登记、已核实的内部交接和恢复原单沿用原生合同。
- 请求范围提前拒绝时，每次调用仍有独立模型回执。公开步骤复用安全失败信息，未启动的请求直接显示未执行。只读时需按参数判断动作的工具等准入后再显示运行。相同输入、权限、版本和操作的连续拒绝可以汇总次数，已有步骤完成或失败后重新计数。内部控制、无权名称和原始参数不进入拒绝卡片。见[拒绝回执与历史对照](../../backend/tests/test_request_denial_projection.py)。
- 查找入口自身须可用。同批按名和用途查询共享一次新鲜资格检查。`ready` 返回本次公开定义，`hosted` 仅说明供应商形式，`check_next_turn` 表示可尝试下轮加载。旧回执不能恢复授权。模型可直接调用本次提供的工具，按公开参数与短引用校验后仍须通过原生版本、权限、确认和派发检查。见[实调与查询对照](../../backend/tests/test_consumed_dispatch.py)。
- 同名工具也要区分本地函数与供应商内置能力。[KIE](../../backend/services/adapters/kie/chat_adapter.py) 按定义来源区分，关闭内置搜索仍保留同名本地函数。推理模式、参数兼容及发送前拒绝条件查对应适配器。
- 传输异常不能证明供应商收到请求，只有结束标记的响应也可能没有交给宿主的事件。空事件也会关闭自动重试窗口。按快照的 `evidence` 分辨传输结果，另查可见正文、工具增量、实际受理和结算。见[隔离传输对照](../../backend/tests/test_attempt_tools.py)。

**定位示例**

- 正确工具根本没送到模型，先核对投影、权限和适配。定义齐全却选错，比较真实模型输入、目标歧义和 Skill 方法。参数合法却业务拒绝，查具体处理器。固定回包只能验证消费行为。
- 删除前文件已换版，即使用户确认过旧目标也要在执行边界停下。模型可以改选仍获授权的资源，不能替用户授权新范围。若多个宿主都会越权，修共用边界，保留领域最后一次校验。
- 异步任务已受理但没看到图，先查原操作、任务终态、成果和渠道投递。只有页面漏展示时修同步或渲染。重新生成可能重复计费。

### 宿主和入口

**Web 聊天已实现，分支由配置与存量状态决定。** [sendMessage](../../frontend/src/services/messageSender.ts) 提交到 [generate_message](../../backend/api/routes/message.py)。服务端校验上下文与幂等请求，区分控制命令和新输入，建立消息及轮次锚点，经 `start_generation_task` 交给选定的 handler。收到任务 ID 只说明请求被受理。手动图片、视频有自己的 [处理器](../../backend/services/handlers/)，不必经过聊天工具循环。

- [ChatHandler.start](../../backend/services/handlers/chat_handler.py) 按 [web_chat_uses_actor](../../backend/core/config.py) 选择流式路径或 `enqueue_web_chat`。前者从 `stream_runner` 进入 `execute_chat`。后者由 [ConversationWorker](../../backend/services/conversation_worker.py) 唤醒或扫描，[ConversationExecutionService](../../backend/services/conversation_execution.py) 认领、续租并提交结果，经 [Actor 执行器](../../backend/services/handlers/chat/executor.py) 进入同一聊天引擎。Redis 唤醒之外还有数据库候选扫描。
- 会话与续租共享 Worker 事件循环。避免阻塞其他会话，复用异步池时保留身份和事务连接边界。参见[显式口径订单统计](../../backend/services/kuaimai/erp_order_scope.py)、[active_async_peer](../../backend/core/database.py)与[订单分类引擎](TECH_ERP数据完整性与查询准确性.md)。
- Actor 可单独启用。`agent_task_execution_enabled` 打开时 Web 也走 Actor。新任务由 `new_chat_task_protocol` 区分 legacy、plan_led、model_directed。恢复沿已保存协议。模型主导分支的 [工作计划](../../backend/services/task_execution/model_directed.py) 可调整，操作账本另行记录。旧控制协议、专用工作流和宿主提示仍存在。
- [企微入站](../../backend/services/wecom/wecom_ingress_mixin.py) 有独立身份、消息归一化与入队路径。[执行作用域](../../backend/services/handlers/chat/execution_scope.py) 用数据库会话与投递上下文核对操作者，群聊使用频道工作区，禁用个人上下文。通过 [企微运行进程](../../backend/wecom_ws_runner.py) 等渠道设施投递。Web 用 [WebSocket](../../backend/api/routes/ws.py) 收事件，结合 [任务查询](../../backend/api/routes/task.py)、[状态同步](../../frontend/src/hooks/useTaskStatusSync.ts) 和消息重载恢复。客户端展示、已生成、渠道已送达分别核实。

**定时任务已实现，执行环境不同。** 查 [任务接口](../../backend/api/routes/scheduled_tasks.py) 和聊天内任务管理的 [变更适配器](../../backend/services/scheduler/scheduled_task_change_adapter.py)，区分修改任务定义与执行一次任务。规划时由 [get_core_specs](../../backend/config/chat_tools.py) 提供核心定义，交给 [CapabilityRegistry.from_specs](../../backend/services/planner/registry.py)。[预检](../../backend/services/scheduler/scheduled_task_workflow.py) 保留名称查询接口。创建计划时复用一次目录解析的结果，先与固定 Skill 范围取交集，再按当前动作资格生成简短用途说明。此处不复制参数定义，计划验证仍由原能力目录负责。执行仍受批准时冻结的范围约束。[后台扫描](../../backend/services/background_task_worker.py)后由 [ScheduledTaskExecutor](../../backend/services/scheduler/task_executor.py) 调 [ScheduledTaskAgent](../../backend/services/agent/scheduled_task_agent.py)，经 [ToolLoopExecutor](../../backend/services/agent/tool_loop_executor.py) 使用共同工具运行时。检查授权快照、执行时权限和完成判定，再追运行记录、结果消息与 [投递 worker](../../backend/services/scheduler/delivery_worker.py)。无人值守不能靠模型补确认。

**例如，暂停后刷新页面。** [聊天提交](../../backend/services/scheduler/chat_task_manager.py)的暂停请求可按策略直接应用或等待批准。[变更卡片](../../frontend/src/components/chat/message/ChangeSetCard.tsx)按原变更 ID 查询。点击确认不能证明已生效，[回执](../../backend/services/scheduler/task_submission.py)为 `applied` 才能说这次暂停已应用。[暂停的是后续自动调度](../../backend/migrations/295_scheduled_conditional_notifications.sql)，已开始的一次仍可继续。当前是否仍暂停查最新任务配置，该次是否结束、结果是否送达分别查运行和投递记录。

**Skill 集成按入口部分实现。** [解析器](../../backend/services/skills/resolver.py) 处理候选及工具上限，[SkillRuntime](../../backend/services/skills/runtime.py) 按开关和上下文装入手选、会话绑定或允许动态激活的内容，处理附件与检查点。组合冲突查 [coordination](../../backend/services/skills/coordination.py)。[定时绑定](../../backend/services/skills/scheduled.py) 使用任务保存的 revision 快照，校验版本与权限。Skill 声明不能扩大调用者权限。专用工作流可有服务端固定绑定。

**运行时资源已实现。** [静态层](../../backend/services/prompt_builder/layers/static_layer.py) 读取 [提示模板](../../backend/services/prompt_builder/templates/)。[策划资源加载器](../../backend/services/agent/image/ecommerce_planner/prompt_resources.py) 按版本读取并核验 [策划资源包](../../backend/config/ecommerce_planner_prompts/)。修改其中的 Markdown 会改变应用输入，需按实际消费方验证。

### 从能力到真实调用

1. **定义与发现已实现。** [definitions](../../backend/services/tools/definitions/) 生成 [ToolSpec](../../backend/services/tools/spec.py)。[catalog](../../backend/services/tools/catalog.py) 区分静态定义、含受开关控制连接器的运行目录和包含关闭能力的能力映射。[聊天配置](../../backend/config/chat_tools.py) 按组织、领域和模式选择核心工具，[展示器](../../backend/services/tools/legacy.py) 从同一目录选取开关允许的 Skill 编辑工具。[聊天初始化](../../backend/services/handlers/chat/stream_setup.py) 只保存经初始上下文筛选的候选名称。每轮在宿主上限内复核身份与权限，[prepare_tool_turn](../../backend/services/handlers/chat/tool_loop.py) 将候选和已发现名称交给 [ToolRegistry.resolve](../../backend/services/tools/registry.py)，按本轮上下文与策略筛选后生成新的工具定义。临时拒绝不改写宿主上限。Skill、任务阶段和宿主控制还会增减本轮定义。检查最终发给 [适配器](../../backend/services/adapters/) 的 schema，不能从注册或发现推断授权。
   - 账号和定时管理工具先过名称资格，再由 [ToolPolicy.offered_actions](../../backend/services/tools/policy.py) 使用[领域动作事实](../../backend/services/tools/action_rules.py)和当前模式决定可展示的操作。[公开定义和候选说明](../../backend/services/tools/model_contracts.py)使用同一结果，只修改本次生成的参数。精确查询和新调用仍以本次消费的实际定义为准。回归对照见[动作资格测试](../../backend/tests/test_action_offers.py)。
   - 普通定时与预检的账号工具只提供六项读取，含只在读取间选择的 `auto`。点赞属于写入。交互入口具备确认渠道和归属范围时可展示需审批动作，执行时仍要核对实际调用编号、账号、对象和参数。专用定时发布由受审工作进程消费精确授权，不向模型开放。
   - 定时管理工具在只读范围内仅保留 `list`。其结果是时间、状态和短 ID 等摘要，不能据此认定时区、版本和完整配置。其他动作按[直提条件](../../backend/services/tools/action_rules.py)区分提案与可申请提交，创建表单、归属、同名选择、版本和批准仍由[任务管理](../../backend/services/scheduler/chat_task_manager.py)与变更单核验。只有生效回执才能证明配置已改变。
2. **模型选择和宿主调度分开。** 宿主按请求、配置与可用性选择模型，[ModelGateway.open_chat](../../backend/services/model_gateway.py) 通过 [factory](../../backend/services/adapters/factory.py) 创建适配器，处理流、超时和有条件的重试。模型可直接答复、查找能力或提出调用。没有依赖的安全读取可由宿主并行，有依赖先取回真实结果。[工具发现](../../backend/services/handlers/chat/content_tools.py) 可与发现前已公开且独立、满足安全条件的读取同批。名称、能力、用途匹配和旧稿读写前置判断共用规范化的查找词。新发现项留待后续轮次重新投影。混有控制或潜在副作用的批次仍有屏障。见 [发现与读取反例](../../backend/tests/test_discovery_reads.py)。
3. **结构化授权检查已实现，跨轮停点按版本生效。** [运行上下文](../../backend/services/tools/runtime_context.py) 区分操作者、工作区所有者、组织、会话、任务、模式和资源。[ToolPolicy.decide](../../backend/services/tools/policy.py) 依据[动作识别](../../backend/services/tools/action_rules.py)，结合真实动作、业务权限、授权范围与风险判定。计划模式限制写入与生成，预检仅允许符合条件的读取或分析。普通定时任务禁止危险动作，专用定时发布另验精确授权。危险动作需要绑定调用、参数、范围、资源和定义的有效批准。[聊天确认](../../backend/services/handlers/chat_tool_mixin.py) 校验批准者与调用标识。自动模式、模型自报批准和历史确认均不能替代当前批准。拒绝、失效或无可用确认渠道时不得派发。领域的变更确认、费用、配额和供应商受理另行检查。
   - 聊天跨轮请求对照[目标解析](../../backend/services/task_execution/request_resolution.py)和[请求窗口](../../backend/services/task_execution/request_window.py)中的输入版本与选定目标，旧决定不能替代当前输入。
   - 在接入 `bind_limit` 的[工作流](../../backend/services/agent/image/ecommerce_planner/workflow.py)中，按用户、会话、目标与来源版本核对停点。补材料、重选目标或修参数不能自行解禁。解除原停点须有针对同一目标且经核实的新用户输入，仍要通过工具授权。[聊天引擎](../../backend/services/handlers/chat/execution_engine.py) 将 `action_limit` 交给 [调用前检查](../../backend/services/handlers/chat/tool_loop.py) 和 `ToolPolicy.within_request`。只读范围逐次按实际操作判断。没有这些入口的旧版本不能假定已有跨轮限制。
4. **执行与资源保护按工具生效。** [ToolRuntime.execute](../../backend/services/tools/runtime.py) 经 [执行服务](../../backend/services/tools/execution.py) 和分派器调用处理器。核对当前权限、取消、预算与生命周期。[文件调用](../../backend/services/tools/file_calls.py) 解析真实目标、访问范围和版本，[工作区协调](../../backend/services/workspace_coordination.py) 与 [沙盒](../../backend/services/sandbox/) 处理并发和提交前校验。等待后须复核，资源失效、撤权或执行权丢失不能沿旧事实写入。能换选与必须停止的反馈见 [资源反例](../../backend/tests/test_resource_progress.py)。
   - [工具审计](../../backend/services/agent/tool_audit.py)异步写入，记录缺失不能证明未执行，也不能据此重派。[Sync Worker](../../backend/sync_worker_main.py)负责[检查分区](../../backend/services/scheduler/tool_audit_partitions.py)，覆盖范围和默认分区回迁见[迁移 394](../../backend/migrations/394_tool_audit_partition_coverage.sql)。分区维护不再清理历史，也无法重建丢失的记录。
5. **回执与纠错部分统一。** [参数契约](../../backend/services/tools/model_contracts.py) 和 [解码](../../backend/services/tools/argument_validation.py) 处理结构与本轮公开参数，领域规则仍由处理器核实。[ToolResult](../../backend/services/tools/result.py) 分开业务结果、执行元数据、错误与产物，经 [失败反馈](../../backend/services/tools/feedback.py) 和 `apply_tool_results` 等交回模型。未派发时按安全错误位置、允许字段或当前可选资源修正，保留同批成功项。[聊天纠错](../../backend/services/handlers/chat/tool_argument_repairs.py) 对适用调用记录有限次数及检查点。无进展、缺授权、预算耗尽或受理不明时停止相应重试。控制调用、图片与 [独立循环停点](../../backend/services/agent/stop_policy.py) 仍有各自约束。
6. **缓存限于有条件的复用。** [独立循环助手](../../backend/services/agent/tool_loop_helpers.py) 传入 [ToolResultCache](../../backend/services/agent/tool_result_cache.py) 的路径按策略、参数、有效期、大小与结果完整性判断，命中仍检查资源。聊天的 `ChatToolMixin` 调用运行时传生命周期，不能据此假定它也传入同一个缓存。新鲜读取、失败、不确定结果和有状态的沙盒代码不能当普通成功缓存复用。模型上下文缓存、跨调用结果复用和同一操作的持久回放分开查。

### 状态、交付和恢复

- **空回复与补充输入（已实现）**　[聊天循环](../../backend/services/handlers/chat/execution_engine.py)优先核实等待、交付和任务状态。同一输入的普通空回复在预算内最多整理一次，预留收尾轮不重复合成，恢复整理时仍关闭函数与内置搜索。返回前在安全点接收补充，有预算按当前授权继续，否则保留并明示未处理。旧检查点按宿主消息格式、输入版本、采样位置、调用回执配对和纠错记录核实，无法区分先后的旧普通会话同文输入仅保留一次并只整理，防止重派。无正文时只报告状态，保留工具卡与已交付成果。见[聊天执行测试](../../backend/tests/test_chat_execution_engine.py)。
- **已实现**　[Skill 上下文](../../backend/services/skills/context.py)按本轮提供的工具和附件加载状态展示平台说明。恢复旧快照时更新平台展示，固定正文只保留一份。摘要不证明已读或授权。[定时任务循环](../../backend/services/agent/tool_loop_executor.py)保留原首轮工具策略，主动压缩和超限恢复均在原调用配对内归档旧工具大结果，保留用户任务、短回执与近期轮次。带文件产物、已受理或结果未知的结构化回执保留原模型可见内容，不从输出文字推断受理状态。压缩后仍超预算则停止。

- **已实现**　[轮次安全点](../../backend/services/conversation_turn_runtime.py) 接收控制命令并保存可恢复上下文。[用户控制](../../backend/services/task_execution/user_control.py) 与 [请求变更](../../backend/services/task_execution/requirement_changes.py) 分别处理任务控制和目标更新，排查追加要求后仍按旧目标执行时检查派发前的变更检查。[检查点](../../backend/services/replay_checkpoint_store.py)、[任务回放](../../backend/services/task_execution/replay.py) 和 [未完成批次](../../backend/services/task_execution/pending_batch.py) 配合恢复。先核对身份、执行权、请求版本与授权，再区分未派发、已受理、已完成、失败和结果不明。
- **部分实现**　[调用记录](../../backend/services/tool_invocation_store.py) 和 [原生调用生命周期](../../backend/services/task_execution/native_results.py) 在适用路径绑定任务、调用和输入，结合 [操作存储](../../backend/services/task_execution/operation_store.py) 核对领域回执。已受理先查原任务，状态不明先对账。不能假定所有外部动作都可自动重放或恰好执行一次。
- **部分实现**　[文字交付证据](../../backend/services/task_execution/delivery_evidence.py) 对照保存正文与原生稿件发布状态，两边均称完成也可能仍未确认。按 [稿件回执](../../backend/services/task_execution/content_delivery.py) 和 [完成条件](../../backend/services/task_execution/completion.py) 分别查应交付项、已存版本与图片进度。接入 `delivery_required` 的版本从当前请求投影核实交付要求，文字收尾不能代替图片执行。视频和文件还查 [聊天交付证据](../../backend/services/handlers/chat/content_tools.py) 的 `delivery_evidence`，区分受理与产物发布。[渠道送达](../../backend/services/conversation_delivery.py) 单独核实。计划勾选、模型自述和进度块都不能代替成果。
- **计划**　统一每次请求的能力和用法查询、跨工具结构化结果与错误影响范围、目标到交付证据的完整对应、跨渠道确认和投递对账、统一接入验收仍有缺口。不得把讨论方案或其他分支的提示清理当成本分支行为。新增能力先沿上述入口验证差距。

环境、数据与迁移入口见 [技术导航](TECH_ARCHITECTURE.md)。专题设计与历史证据按 [文档中心](../README.md) 查阅。
