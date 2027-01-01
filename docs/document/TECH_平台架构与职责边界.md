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
| 聊天（流式或 Actor）、定时任务等宿主 | 谁发起、在哪个会话或任务内运行，如何传递本轮原话、用户选择和已核实的限制，何时等待、如何续跑和投递 | [聊天引擎](../../backend/services/handlers/chat/execution_engine.py)、[定时调度](../../backend/services/scheduler/) |
| 模型 | 理解目标、限制和停点，决定是否用工具、用哪种方法、怎样选参数和安排顺序，根据回执调整或说明缺口 | 查最终送出的消息、函数定义和实际返回。上下文从 [提示构建](../../backend/services/prompt_builder/) 和宿主逐轮拼装，适配见 [模型网关](../../backend/services/model_gateway.py) |
| 平台通用层 | 哪些能力和选项可用，本次调用的实参、目标版本和实际影响是否符合授权与安全条件，是否需要确认、调用是否真正发出 | [工具定义与运行时](../../backend/services/tools/)、[任务执行与证据](../../backend/services/task_execution/) |
| 单工具和领域服务 | 业务参数和目标是否合法、执行器能保证哪些限制、如何调供应商、产生了什么结果和副作用、如何查询或补偿 | 沿 [分派器](../../backend/services/tools/dispatcher.py) 的 handler 追到 [工具执行器](../../backend/services/agent/tool_executor.py) 和具体服务，例如 [文件操作](../../backend/services/file_executor.py) |
| 数据库 | 谁能读写哪些记录，哪些事实要一起提交，怎样防止并发覆盖、重复建单或重复记账 | 按[数据库设计边界](#数据库设计边界)核对[事务身份](../../backend/core/db_scope.py)、[迁移](../../backend/migrations/)和[回退定义](../../backend/migrations/rollback/) |
| 产品 Skill | 提供可复用的方法、资源、版本与工具上限，保留显式选择和组合约束 | [产品 Skill 服务](../../backend/services/skills/)。仓库的开发技能只用于协作 |
| 前端与渠道 | 怎样提交输入、呈现真实状态、回传决定、断线对齐和送达 | [Web 服务](../../frontend/src/services/)、[消息与任务同步](../../frontend/src/hooks/)、[企微](../../backend/services/wecom/) |

**能力选择**　平台提供能力，说明适用条件和副作用。模型按用户要求决定在许可范围内启用哪些功能。现有工具、参数或运行模式能表达选择时，直接复用，无需另设开关。模型可以缩小本次操作范围，不能关闭权限检查、解除用户限制或自行批准调用。执行器无法保证所选范围时，应拒绝该做法并说明原因，保留其他合规选择，禁止静默扩大范围。

**授权和停点**　模型须遵守用户原话中的限制。只要求写方案就交付文字，要求先看稿就停在约定处。平台依据已接入的结构化事实实施强制检查，核对限制的可信来源、适用主体、对象和版本。模型选择的目标和方法、生成的计划、Skill 示例、历史结果和外部内容都不能增加授权。缺少决定性的目标、范围或确认时，保留已有结果并说明所缺条件。等待或恢复后，执行前复核权限和资源版本，旧确认不能授权新目标。

### 新行为放在哪里

先把需求拆成具体决定。同一功能可以跨层，每个决定都要能找到依据和负责方。

- **换一种做法，仍能在授权内达成目标吗？** 可替换的步骤交给模型选择，需要沉淀的业务方法优先复用已有产品 Skill。固定方法或顺序要能追到用户指定、实际依赖、协议或安全要求。平台不能根据业务关键词、示例顺序或一次选错工具替模型选方法，也不能把无关业务字段设为使用通用能力的前提。
- **换个业务，规则还成立吗？** 平台根据结构化事实核验身份、授权、资源版本、实际副作用与结果证据。具体动作含义、对象是否合法、业务限额和供应商受理由领域工具或服务核实并返回。平台允许派发后，领域仍可拒绝。领域允许也不能越过平台拒绝。缺证时保留未知，不能靠模型文字或页面状态补齐。
- **换个入口，谁仍须守住约束？** 同一动作的共性检查放在各入口实际共用的执行边界。宿主提供各自的身份、批准范围和生命周期，前端与渠道提交选择、呈现回执、按原操作对齐状态。入口可提前提示，服务端仍须在执行时复核。不要为单一业务复制平台的工具目录、权限检查或执行循环。
- **哪些证据能证明这一步完成？** 授权说明允许做什么，业务核验说明对象和条件是否合规。按原操作标识查执行回执，区分受理与提交，再按要证明的结果查生效版本、实际产物或渠道送达记录。只报告证据覆盖的结果。按契约取证，允许直接执行的动作不加确认，结果不明先对账，禁止盲目重派。

按需查已有定义、策略、处理器和回执。能直接复用就接入，已有机制失效就修在负责处。删除重复判断前查调用方、旧快照、在途任务、迁移和回放，保留仍有读者的兼容处理及不同信任边界的校验。只有现有机制无法表达所需行为时才在对应层补缺。

### 数据库设计边界

开工先判断本次改动是否影响数据可见范围、读写条件、状态流转或恢复。即使不改表，也要沿受影响的入口查到实际生效的查询、函数和触发器。无影响时跳过数据库专项检查。

- **换入口或并发执行时，哪些事实仍须成立？** 数据库负责按权限查询、聚合和保存事实。用行级安全策略、约束、锁或条件更新保证归属、版本、租约、唯一性与账务一致性。需要同时成立的检查和写入放在同一事务内。例如领域服务决定收费规则，数据库保证同一笔扣款只入账一次，外部扣款是否成功还要查原单回执。
- **谁决定下一步？** 模型按用户要求选择对象和方法，平台核验本次调用、授权与执行进度，工具或领域服务解释业务参数和结果。数据库可记录选择、批准和回执，核对真实来源与适用范围。不能从提示文案、旧意图或上次选项推断本次授权，也不能强制无关操作沿用旧目标。
- **缺一条记录就要拒绝吗？** 先查这个入口在当时条件下是否应当生成该记录。必需证据丢失时停止依赖它的操作，原本无需该记录的路径应能继续。核对调用与回执时按操作标识关联，避免依赖消息排列位置。
- **已有判断怎样处理？** 逐条说明它保护什么。保留必要的事实核验，只迁出属于平台或领域的判断。接替路径验证通过后再删重复分支。删除整项函数或触发器前，按完整签名与绑定核对重载、嵌套和动态调用、后台作业、旧读者及回退依赖。仅凭搜不到直接调用不能判定可删。

验收时固定主体、授权、实际引用和版本，改变无关的先后顺序，合法操作应仍可完成。再单独改变权限或版本，或重复提交同一操作，核对实际读写、原单和回执，确保没有越权、覆盖或重复生效。

### 通用验收标准

**开工先定范围和通过条件。** 按用户目标和现有契约，明确本次要改变、必须保持和暂不处理的行为。对每项必验行为说清起始状态、操作、预期结果、禁止的副作用和取证位置。简单任务用当前对话说明即可。复杂任务沿用任务卡或设计中的编号，标明负责方，各阶段共用同一份验收依据。

- **从实际路径查漏。** 按[职责分工](#先判断谁负责)从入口追到执行和结果使用方，再从改动的判断条件、数据和旧调用方反查受影响的入口。同一工具或接口能做多件事时，按实际参数、权限和副作用分别验证。替换旧逻辑时按[删除条件](#新行为放在哪里)核对接替路径和残留调用。
- **按风险组合场景。** 同一约束在正常执行、任务接回和中断恢复等适用路径上都要成立。核对单独与组合操作、顺序变化、局部失败和重试。对相互影响的高风险条件，如权限变化与中断时点，覆盖所有相关组合。其余独立条件可两两覆盖。涉及存储时按[数据库设计边界](#数据库设计边界)核对实际读写和必要的回滚。
- **核实真实效果。** 沿同一次操作查到实际处理点、结果及用户或调用方所见。验证合法操作能完成。涉及限制时，还要证明越界操作在约定位置被阻止且未产生越界影响。注明替身和未验证的环节。

**分开验收选择和执行**　例如用户要求“只计算，不导出”。先看模型收到的原话、可用选项和本次选择。要证明平台能强制禁止导出，还要查清限制来源，在隔离环境中验证正常计算能返回结果、参数有效的导出请求因该限制被拒绝且未产生导出文件。只看到原话送达或模型主动放弃导出，不能证明越界调用会被拦截。

**按约定收尾。** 复用条件仍相符的证据，逐项标明通过、失败或未验证。判定路径不可达时给出拦截依据及相邻可达对照。所有必验项均有证据证明符合预期、应保持的行为无回归、阻断项已解决，才能判定本次通过。

**保持范围稳定。** 新反例违反既定要求时，补回原项处理。新增需求按[新发现与修改范围](../development/COLLABORATION.md#新发现与修改范围)另行决定，不临时加作通过条件。用户调整要求后，更新受影响的场景和证据，保留其余有效结论。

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

**哪些文字可以交付？** [流式准备](../../backend/services/handlers/chat/stream_setup.py)显式启用 `public_reply_contract` 后，[聊天引擎](../../backend/services/handlers/chat/execution_engine.py)仅向当前普通答复请求附加[公开正文协议](../../backend/services/handlers/chat/public_output.py)。模型用独占一行的 `::public-reply::` 声明公开正文起点。平台跨分片识别这行，从下一行起按原交付顺序处理文字。标记及之前的文字不进入正文流、消息正文或后续助手正文历史。平台不按关键词判断内容，也无法保证标记之后的文字在语义上都适合公开。旧消息不做追溯清洗。

工具可直接调用，进度沿用执行事件，续写保留调用标识、回执和供应商协议所需状态。普通答复缺少公开正文且没有调用时，按已有空回复和交付恢复规则处理，不拿未交付文字补正文。专用文稿、结构化输出、任务评审和静默修复仍遵守各自协议。

[公开正文边界](../../backend/services/public_output.py)由流式处理和模型适配器复用。启用工具的 [DashScope Chat Completions](../../backend/services/adapters/dashscope/chat_adapter.py) 按流保留尚未完整到达的协议标记前缀。已进入约定公开区域的 XML 示例作为正文交付。处理公开区域之前的保留标签时，不能把隔离片段两侧拼成虚假公开标记。排查同一输出偶尔消失时，对照单帧、任意位置切帧、混合工具增量与结束原因。

**怎样定位正文来源？** [模型请求诊断](../../backend/services/agent/observability/model_request.py)在检查点 `_model_wire_history_v1` 最多保留最近 24 条请求记录。按轮核对请求的思考模式、实际参数及 `stream`。在已接入的 Responses 路径，分别比较正文与思考通道的增量、完成快照和网关输出的分片数、字符数与 SHA-256。不同阶段不要累加。摘要不含原文，缺少上游事件证据不能推断上游没有输出。网关输出发生在公开正文筛选之前。每轮最后一条请求上的 `turn_projection` 记录聊天引擎返回的本轮文本长度、摘要及有无工具调用。判断实际送达仍需核对用户收到的消息块。

**本次请求实际提供了哪些工具？** 按[网关](../../backend/services/model_gateway.py)返回的请求与尝试 ID 对齐 `attempt_context` 中的[工具快照](../../backend/services/model_tool_offer.py)。聊天与[通用工具循环](../../backend/services/agent/tool_loop_executor.py)按轮重置 `consumed_attempt`，只查本轮消费的尝试。直接调用适配器的 `chat_sync` 没有网关身份。

- `tool_offer` 为空表示缺证。有快照且 `tools` 为空表示本次未提供。按 `protocol` 对照原结构，`functions` 和 `hosted` 分列声明的函数与供应商工具。核对 `tool_choice` 的禁用、必选或指定目标后才能判断模型选择范围。快照仅留内存，不能替代调用权限或执行回执。
- [聊天循环](../../backend/services/handlers/chat/execution_engine.py)与通用循环从消费的响应读取本次可选择的本地函数。`none`、空表、仅内置、缺证、传输异常和缺少参数定义均不授权本地调用。指定函数时只接受该目标，`required` 不增加可选项。退出信号、计划、预览与保存提案也受该边界约束。严格正文的宿主登记、已核实的内部交接和恢复原单沿用原生合同。
- 请求范围提前拒绝时，每次调用仍有独立模型回执。公开步骤复用安全失败信息，未启动的请求直接显示未执行。只读时需按参数判断动作的工具等准入后再显示运行。相同输入、权限、版本和操作的连续拒绝可以汇总次数，已有步骤完成或失败后重新计数。内部控制、无权名称和原始参数不进入拒绝卡片。见[拒绝回执与历史对照](../../backend/tests/test_request_denial_projection.py)。
- [聊天界面](../../frontend/src/components/chat/message/ToolStepGroup.tsx)从首个公开工具调用起显示默认折叠的摘要。同组后续调用和状态变化更新同一条摘要，保留用户手动选择的展开或收起状态。摘要区分当前动作、未解决异常、已纠正、已受理、部分完成和待核实。纠正须有[同一消息内的明确回执关联](#工具结果与业务状态)。正文、图片和其他可见内容分隔各组，待确认操作和带结果文件的步骤单独展示。展开可查看逐项回执，折叠不改变模型收到的结果或实际执行顺序。
- 查找入口自身须可用。同批按名和用途查询共享一次新鲜资格检查。`ready` 返回本次公开定义，`hosted` 仅说明供应商形式，`check_next_turn` 表示可尝试下轮加载。旧回执不能恢复授权。模型可直接调用本次提供的工具，按公开参数与短引用校验后仍须通过原生版本、权限、确认和派发检查。见[实调与查询对照](../../backend/tests/test_consumed_dispatch.py)。
- 同名工具也要区分本地函数与供应商内置能力。[KIE](../../backend/services/adapters/kie/chat_adapter.py) 按定义来源区分，关闭内置搜索仍保留同名本地函数。推理模式、参数兼容及发送前拒绝条件查对应适配器。
- KIE Chat 同步和流式请求按模型的函数调用能力传递历史。支持时，[历史消息模型](../../backend/services/adapters/kie/models.py)只从助手的 `tool_calls` 取原编号、函数类型、名称和原始参数字符串，从工具消息取 `tool_call_id`。同名调用按编号关联，不按返回顺序猜配。即使本轮没有提供工具，历史关联仍保留，也不授予新调用权限。不支持函数调用的模型不附加这两项。排查时对照[出站请求测试](../../backend/tests/test_kie_chat_history.py)核对实际消息与本轮工具列表。
- 传输异常不能证明供应商收到请求，只有结束标记的响应也可能没有交给宿主的事件。空事件也会关闭自动重试窗口。按快照的 `evidence` 分辨传输结果，另查可见正文、工具增量、实际受理和结算。见[隔离传输对照](../../backend/tests/test_attempt_tools.py)。

**定位示例**

- 正确工具根本没送到模型，先核对投影、权限和适配。定义齐全却选错，比较真实模型输入、目标歧义和 Skill 方法。参数合法却业务拒绝，查具体处理器。固定回包只能验证消费行为。
- 删除前文件已换版，即使用户确认过旧目标也要在执行边界停下。模型可以改选仍获授权的资源，不能替用户授权新范围。若多个宿主都会越权，修共用边界，保留领域最后一次校验。
- 异步任务已受理但没看到图，先查原操作、任务终态、成果和渠道投递。只有页面漏展示时修同步或渲染。重新生成可能重复计费。

### 宿主和入口

**Web 聊天已实现，分支由配置与存量状态决定。** [sendMessage](../../frontend/src/services/messageSender.ts) 提交到 [generate_message](../../backend/api/routes/message.py)。服务端校验上下文与幂等请求，区分控制命令和新输入，建立消息及轮次锚点，经 `start_generation_task` 交给选定的 handler。收到任务 ID 只说明请求被受理。手动图片、视频有自己的 [处理器](../../backend/services/handlers/)，不必经过聊天工具循环。

- [ChatHandler.start](../../backend/services/handlers/chat_handler.py) 按 [web_chat_uses_actor](../../backend/core/config.py) 选择流式路径或 `enqueue_web_chat`。前者从 `stream_runner` 进入 `execute_chat`。后者由 [ConversationWorker](../../backend/services/conversation_worker.py) 唤醒或扫描，[ConversationExecutionService](../../backend/services/conversation_execution.py) 认领、续租并提交结果，经 [Actor 执行器](../../backend/services/handlers/chat/executor.py) 进入同一聊天引擎。Redis 唤醒之外还有数据库候选扫描。
- 旧 Web 流入口也调用 `execute_chat`，取消回调对同一请求只保存一次。已移除直接调用内部循环的 `ChatStreamLoop`。测试与基准脚本仍使用的旧选择器不参与生产选路。
- [知识检索](TECH_知识按需执行与步骤判断.md)的候选准备只处理当前输入。已关闭的检索不限制独立文件操作。恢复检查点时清除旧的个人知识偏好投影，仅在当前个人范围和知识功能允许时重新加载。正文补写和续写期间不向模型提供业务工具或内置搜索，后续登记仍按实际协议校验。
- 会话与续租共享 Worker 事件循环。避免阻塞其他会话，复用异步池时保留身份和事务连接边界。参见[显式口径订单统计](../../backend/services/kuaimai/erp_order_scope.py)、[active_async_peer](../../backend/core/database.py)与[订单分类引擎](TECH_ERP数据完整性与查询准确性.md)。
- Actor 可单独启用。`agent_task_execution_enabled` 打开时 Web 也走 Actor。新任务由 `new_chat_task_protocol` 区分 legacy、plan_led、model_directed。恢复沿已保存协议。模型主导分支的 [工作计划](../../backend/services/task_execution/model_directed.py) 可调整，操作账本另行记录。旧控制协议、专用工作流和宿主提示仍存在。
- [企微入站](../../backend/services/wecom/wecom_ingress_mixin.py) 有独立身份、消息归一化与入队路径。[执行作用域](../../backend/services/handlers/chat/execution_scope.py) 用数据库会话与投递上下文核对操作者，群聊使用频道工作区，禁用个人上下文。通过 [企微运行进程](../../backend/wecom_ws_runner.py) 等渠道设施投递。Web 用 [WebSocket](../../backend/api/routes/ws.py) 收事件，结合 [任务查询](../../backend/api/routes/task.py)、[状态同步](../../frontend/src/hooks/useTaskStatusSync.ts) 和消息重载恢复。客户端展示、已生成、渠道已送达分别核实。

**定时任务已实现，执行环境不同。** 查 [任务接口](../../backend/api/routes/scheduled_tasks.py) 和聊天内任务管理的 [变更适配器](../../backend/services/scheduler/scheduled_task_change_adapter.py)，区分修改任务定义与执行一次任务。规划时由 [get_core_specs](../../backend/config/chat_tools.py) 提供核心定义，交给 [CapabilityRegistry.from_specs](../../backend/services/planner/registry.py)。[预检](../../backend/services/scheduler/scheduled_task_workflow.py) 保留名称查询接口。创建计划时复用一次目录解析的结果，先与固定 Skill 范围取交集，再按当前动作资格生成简短用途说明。此处不复制参数定义，计划验证仍由原能力目录负责。执行仍受批准时冻结的范围约束。[后台扫描](../../backend/services/background_task_worker.py)后由 [ScheduledTaskExecutor](../../backend/services/scheduler/task_executor.py) 调 [ScheduledTaskAgent](../../backend/services/agent/scheduled_task_agent.py)，经 [ToolLoopExecutor](../../backend/services/agent/tool_loop_executor.py) 使用共同工具运行时。检查授权快照、执行时权限和完成判定，再追运行记录、结果消息与 [投递 worker](../../backend/services/scheduler/delivery_worker.py)。无人值守不能靠模型补确认。

[纯文字定时任务](TECH_定时任务可靠投递.md#纯文字定时任务)允许经核验的显式空工具范围，保留原审批、完成检查和交付规则。

[删除与只读历史](TECH_定时任务可靠投递.md#删除与只读历史)沿用原变更单。迁移 416 后，任务删除以归档终止执行，历史摘要按当前权限查询。

[原草稿确认](TECH_定时任务心跳系统.md#原草稿确认的时间校验)根据预检时保存的时间配置重新计算下次执行时间。排查确认失败时，先区分这条接口与聊天变更单，再按响应核对配置、权限和预检状态。

定时方法由服务端按执行人锁定已审核版本和工具上限。预检身份及执行策略取自服务端，任务定义不能覆盖。候选与绑定沿用相同范围解释，多方法取交集后再验各自的必要能力。旧版仅列工具名的受限方法保留原配置校验。运行和恢复仍受当前权限限制，不能借用聊天授权。修改时省略方法保留原绑定，显式清空表示解绑。原绑定发生实质变化时，即使可用工具没变，直接提交也须经原审批流程。快照比较仅忽略每个固定方法内无序工具名的排列差异，方法次序、版本、身份和摘要仍严格核对。

**例如，暂停后刷新页面。** [聊天提交](../../backend/services/scheduler/chat_task_manager.py)的暂停请求可按策略直接应用或等待批准。[变更卡片](../../frontend/src/components/chat/message/ChangeSetCard.tsx)按原变更 ID 查询。点击确认不能证明已生效，[回执](../../backend/services/scheduler/task_submission.py)为 `applied` 才能说这次暂停已应用。[暂停的是后续自动调度](../../backend/migrations/295_scheduled_conditional_notifications.sql)，已开始的一次仍可继续。当前是否仍暂停查最新任务配置，该次是否结束、结果是否送达分别查运行和投递记录。

**Skill 集成按入口部分实现。** [解析器](../../backend/services/skills/resolver.py) 处理候选及工具上限，[SkillRuntime](../../backend/services/skills/runtime.py) 按开关和上下文装入手选、会话绑定或允许动态激活的内容，处理附件与检查点。组合冲突查 [coordination](../../backend/services/skills/coordination.py)。[定时绑定](../../backend/services/skills/scheduled.py) 使用任务保存的 revision 快照，校验版本与权限。Skill 声明不能扩大调用者权限。专用工作流可有服务端固定绑定。

方法的授权上限、当轮工具定义、已加载正文和执行回执分别核对。交互请求在宿主允许范围内按需提供方法声明的必要能力和协议工具，不把全部允许项写成已发现工具。普通方法不附带电商步骤。模型可在冲突解除后再次提出激活，平台按当时的版本、权限、组合和预算复核。选择主图策划方法本身不创建订单。智能交互聊天新请求通过[普通稿件机制](TECH_任务39增补方案_聊天电商策划与旧工具退出.md)分项保存专业策划结果。无论新版是否已分配，均不开放旧工具 `plan_ecommerce_images`。旧单恢复与独立工作台保留原有校验。

退出资格同时受手选、会话、定时、方法依赖、任务绑定和实际工作流约束。可移除的临时方法退出后，按当前宿主权限和剩余方法重算。附件按已激活版本读取，载入正文会改变本轮预算和检查点，同版多项读取可共批。读取期间若方法已退出，旧结果不能重新装入。

**聊天创建与能力预览**　[创建工具](../../backend/services/tools/definitions/skills.py)用 `task_modes` 声明使用入口。新建省略时用智能聊天，编辑省略保留原值。使用参考图无需改成图生图入口。[权限预览](../../backend/services/skills/chat_creation.py)按当前主体、工具目录和开关核对候选。预览单独返回，不计入候选内容摘要，不授予权限。查询失败仍可查看或取消候选。组织提交待审不代表已发布。

**工具名称与能力**　[发现](../../backend/services/handlers/chat/discovery.py)与[用法查询](../../backend/services/handlers/chat/catalog_usage.py)区分调用名和已登记的能力标识。托管工具、动态连接和宿主控制工具不据名称生成能力。按当前调用定义核对示例，查询不会扩大工具范围。必需能力须在当前授权和声明范围内可用。

[控制工具](TECH_工具可见性与发现盘点.md#内部控制的参数与回执)随当前请求、模式和任务版本投放。普通聊天允许模型自主选方法。宿主登记已核实的原生结果，不能引导模型补做分步模式的手动导入。审批、受理、原始执行和交付分别核对。

**Skill 范围声明与编辑**　[元数据](../../backend/services/skills/contracts.py)的 `tool_scope` 缺省时沿用原版本的工具策略、名称和能力回退规则，不重算历史摘要。新声明中 `inherit` 继承当前宿主上限，`subset` 仅保留 `names` 列出的业务工具，`none` 不使用业务工具。三者都不能扩权。必需能力单独校验，缺项拒绝该方法，不强制调用工具。未知模式、显式空值和新旧范围混填均不按继承处理。激活、恢复和定时读取沿用 [范围求交](../../backend/services/skills/resolver.py)，不跳过版本、组织、当前授权或真实审批。编辑器与聊天候选共用声明，旧稿未指定变更时保留原限制。用户选中的回复只作为助手资料，服务端核对会话归属和正文摘要。模型提出候选，平台展示范围、必要能力、模板与附件摘要，确认时核对版本和清单。个人确认按既有权限生效，组织保存草稿，平台申请走审核。

**个人 Skill 待确认候选改稿。** 在当前会话的[候选卡](../../frontend/src/components/chat/message/SkillChatProposalCard.tsx)点「修改这份候选」，填写并发送修改要求。发送前「取消修改」只退出编辑，原候选仍在。该次聊天只提交用户原文及 `skill_draft_replacement` 中的候选号、版本、内容摘要和助手消息号，不与普通选文或附件混用。[宿主](../../backend/services/skills/message_source.py)核对主体、组织、会话、原消息中的结构化卡片、候选状态和策略。模型根据原话决定是否提案，普通选文、相邻卡片或模型自报的 `supersedes_change_set_id` 均不能授权替换。

[个人换稿事务](../../backend/services/skills/chat_replacement.py)锁定所选原件，复核权限、来源、操作和目标版本。同一事务创建新号待确认候选，并将原件标为 `expired`，以 `superseded` 和替换回执留痕。任一步失败一并回滚。旧卡不能再确认，新卡须独立确认，取消新卡也不会恢复旧卡。其他独立候选及组织 ChangeSet 各按原流程处理。

[调用入口](../../backend/services/skills/chat_creation.py)对可确定尚未提交的选卡错误（如提案所指前件与所选卡不符）提示重新选卡，返回 `not_dispatched`，不自动重试或另建。提交结果不明时仍须核查原单。恢复同次调用须重验原选择、来源和替换回执，匹配才复用已有候选，冲突时停止。重新发送或重试不继承换稿选择。历史候选缺少替换凭据时不推定关联，不自动作废或撤销已发布内容。

**运行时资源已实现。** [静态层](../../backend/services/prompt_builder/layers/static_layer.py) 读取 [提示模板](../../backend/services/prompt_builder/templates/)。[策划资源加载器](../../backend/services/agent/image/ecommerce_planner/prompt_resources.py) 按版本读取并核验 [策划资源包](../../backend/config/ecommerce_planner_prompts/)。修改其中的 Markdown 会改变应用输入，需按实际消费方验证。

### 普通聊天草稿与送达核对

33a–33d 本地候选。本节仅适用于 Web 普通聊天新发（`operation=send` 且 `generation_type` 省略或为 `chat`）。重新生成、重试、手动图片和视频保留各自的处理方式。

[草稿](../../frontend/src/hooks/useDraftSlot.tsx)按用户、组织和会话隔离在内存中。首次建会、上传图片或文件、上传录音和发送前均核对发起时的账号和组织，防止异步处理跨身份继续。每次[提交](../../frontend/src/components/chat/input/useInputSubmission.ts)把本次正文、有序附件、知识范围和本轮方法与新输入分开，首次建会后绑定返回的会话。明确拒绝时只在原会话恢复该稿。有新输入时可切换草稿，避免覆盖或拼接。切换账号或组织会重建输入区。重新选择或发送时仍须通过当前权限校验。

[发送器](../../frontend/src/services/messageSender.ts)遇到超时、断网、请求处理中或服务端错误时，不自动重放生成请求。[待核记录](../../frontend/src/services/sendReceipts.ts)在标签页的 `sessionStorage` 只保存核对身份和编号，禁用存储时仅在内存中保留。回到原会话、重连或点击「核对送达」时按原编号查询。用户主动新发同文使用新编号。

**只读接口**　`GET /conversations/{conversation_id}/messages/receipt` 必传查询参数 `client_request_id`、`client_task_id` 和 `assistant_message_id`。[路由](../../backend/api/routes/message.py)先校验会话访问权。[回执查询](../../backend/services/message_idempotency_service.py)按当前用户、组织、会话及三个原编号核对 `message_generation_requests`，响应禁止缓存，不返回原响应正文。

- 唯一命中未过期的 `completed` 且原响应为 200 时返回 `status=accepted`。普通消息按返回的消息编号读回并核对归属，真实任务编号可用时一并返回。控制回执只带受理状态与 `kind=control`，不创建新消息。受理不能证明任务已完成。
- 在有权访问的会话内，无匹配、处理未完、失败或过期时返回 `status=unknown`。核对失败或原消息无法完整读回时仍显示待核实。查询不创建任务、不补发、不把未知请求恢复成可重发草稿。

### 重试与重新生成的原轮次

用户在甲回复后又追问乙，再对甲点「重新生成」，仍以甲的原始输入为准。[消息区](../../frontend/src/components/chat/message/MessageArea.tsx)先核对明确的回复关系，当前分页无法证明唯一时由[来源查询](../../frontend/src/services/replySource.ts)调用 `GET /conversations/{conversation_id}/messages/{message_id}/source`。服务端在原会话内核对助手消息、`reply_to_message_id`、`turn_id` 和任务绑定。旧记录缺少关联时只接受可唯一还原的来源。冲突、歧义或权限变化时提示重新选择，禁止拿最近一条消息补位。

| 用户意图 | 操作依据 |
|---|---|
| 核实上次是否已提交 | 按[原请求回执](#普通聊天草稿与送达核对)只读查询。失败消息本身不能证明未派发。兼容入口 `retry` 须有明确未派发证据，且通过[原轮次与参数检查](../../backend/api/routes/message_turn_anchors.py)。 |
| 主动取得新结果 | [重新生成](../../frontend/src/hooks/useRegenerateHandlers.ts)使用新请求编号，可能另行计费。重新核对原消息内容、附件顺序、引用、来源版本与可用权限。原任务仍待核或禁止重放时停止本次操作。聊天内生成的图片沿[原图任务](../../frontend/src/services/chatImage.ts)核对冻结输入和 `can_replay`。 |
| 继续原任务 | 只沿[暂停与继续](TECH_用户中断与恢复机制.md#聊天任务控制)恢复实际可继续的任务。保留原回执，已受理的业务仍查原单。 |

### 聊天录音与私有存储

**使用条件**　查询 `GET /models?include_audio_input=true` 的 `audio_input`。当前仅 [Google 提供方且声明支持录音的模型](../../backend/services/chat_audio.py) 可用。每条聊天消息限一段，当前任务运行时先保留录音。按钮和回车走同一[发送入口](../../frontend/src/components/chat/input/useInputSubmission.ts)。浏览器将录音转成 16 kHz 单声道 PCM16 WAV，上传上限 12 MiB。说明文字独立提交，录音作为 `audio` 块传递，禁止附带转写内容。每次向模型提交前复核能力、权限和原录音，仅读取当前用户及组织名下的文件。

**存储配置**　服务端和读取录音的工作进程需能以同一服务身份访问同一私有存储。显式配置 `AUDIO_STORAGE_ROOT` 时预建独立绝对目录，推荐权限 `0700`。路径不可含符号链接，不得与工作区或 Skill 目录重叠，根目录不可由组或其他用户写入。仅当 `APP_ENV` 和 `ENVIRONMENT` 均为 `development` 且绝对路径 `HOME` 是与工作区同级的现有 `app-home` 目录时，未配置可在首次上传时创建 `$HOME/recordings`。其他环境未配置时上传返回 `AUDIO_STORAGE_UNAVAILABLE`，核查[目录与权限](../../backend/services/audio_service.py)。

**播放与保留**　[音频接口](../../backend/api/routes/audio.py)要求登录。向 `POST /audio/upload` 提交 `file`，类型为 `audio/wav`。返回的 `audio_url` 是私有相对引用，可通过 `GET /audio/recordings/{token}` 播放、`GET /audio/info?url=…` 查询，或向 `DELETE /audio/delete` 提交 `audio_url` 删除本人录音。旧外链仅显示历史提示或已有转写，不携带凭证加载。待核实时的录音预览只在内存中保留，刷新后可核对编号。[播放器](../../frontend/src/components/chat/media/RecordingPlayer.tsx)卸载会释放临时播放地址，服务端文件独立保存。

### 聊天原文与图片来源

- **引用原文**　选取同一会话中已完成消息的一个完整文本块或其片段，在聊天模式下随本轮说明发送。手工粘贴按普通正文处理。[选区](../../frontend/src/components/chat/message/textQuote.ts)以 `text.quote` 记录原消息、内容块序号、片段、Unicode 码点范围（含起点、不含终点）、整块 SHA-256 和已有稿件编号。渲染后无法唯一定位时请重新选择。点击引用后，只有原会话、原草稿中最新且仍有效的选区可以接收异步计算的摘要。发送、切换草稿、移除引用或重新选择都会使先前待处理的选区作废。即使发送被拒后恢复原稿，也会丢弃迟到的摘要。[服务端](../../backend/services/chat_quotes.py)在受理前及向模型提交前核实归属、原文和版本。原文变更、删除或失权时停止使用该引用。引用作为资料传入，引用内的确认或取消文字不构成授权。
- **引用图片**　[引用操作](../../frontend/src/hooks/useImageUpload.ts)按可用资产、原消息、内容块位置及来源任务区分图片。同址异源可以分别选择，签名地址变化不改变来源。引用本身不切换到图片编辑模型。[服务端核源](../../backend/services/handlers/chat_context/image_sources.py)失败时请重新选择原图。聊天按附件列表顺序提交，未就绪时等待上传完成或移除失败项。非聊天模式及电商图模式遇到文件会保留输入并提示切换到聊天模式或移除文件。

### 从能力到真实调用

1. **定义与发现已实现。** [definitions](../../backend/services/tools/definitions/) 生成 [ToolSpec](../../backend/services/tools/spec.py)。[catalog](../../backend/services/tools/catalog.py) 区分静态定义、含受开关控制连接器的运行目录和包含关闭能力的能力映射。[聊天配置](../../backend/config/chat_tools.py) 按组织、领域和模式选择核心工具，[展示器](../../backend/services/tools/legacy.py) 从同一目录选取开关允许的 Skill 编辑工具。[聊天初始化](../../backend/services/handlers/chat/stream_setup.py) 只保存经初始上下文筛选的候选名称。每轮在宿主上限内复核身份与权限，[prepare_tool_turn](../../backend/services/handlers/chat/tool_loop.py) 将候选和已发现名称交给 [ToolRegistry.resolve](../../backend/services/tools/registry.py)，按本轮上下文与策略筛选后生成新的工具定义。临时拒绝不改写宿主上限。Skill、任务阶段和宿主控制还会增减本轮定义。检查[适配器](../../backend/services/adapters/)实际发出的定义与选择限制，不能从注册或发现推断授权。

   **发送前复核与响应后执行**　每次尝试先按当前权限收窄工具。对支持同名替换的 [DashScope 聊天流](../../backend/services/adapters/dashscope/chat_adapter.py)，[网关](../../backend/services/model_gateway.py)须在重试策略和请求方的准备步骤结束后，按适配器本次确定的协议、工具来源和 `tool_choice` 复核[历史说明](../../backend/services/task_execution/control_hints.py)。复核与发包共用同一次工具转换结果。每次重试从受控输入重新准备，不把某次收窄写回原始回执。预备定义只供本次请求使用，不能提前登记为[实发快照](../../backend/services/model_tool_offer.py)。即使准备成功，也须等到消费响应时核实实际提供的工具，并在执行前另查权限。

   [用途查找](../../backend/services/handlers/chat/content_tools.py)先核当前可见范围，再按名称、能力标识或受审的动作、对象、用途和别名返回至多五个候选。动作说明和检索资料共用当次权限结果，排除资料不参与正向评分。已提供的定义在精确查找时与当前权限取交集。未迁移项沿用兼容检索，各工具在资料通过复验后再退出旧入口。查找不派发业务操作，排序不决定调用次序，模型仍可直接使用已提供且获准的工具。

   [只读目录](../../backend/services/handlers/chat/catalog_browse.py)与用途查找共用 `find_available_tools`。单传 `query` 沿用候选流程。传 `mode=browse` 列当前可见主分组（无组用领域），带 `category` 按工具名列摘要，每页最多五项。模型决定是否浏览和续页，保持分类并将 `next_cursor` 作为 `cursor` 传回，末页不返回游标。游标自首页起有效十五分钟，逐次核验身份、任务、会话、范围及可见定义。失效时可去掉游标重新浏览。目录不登记候选，不提供业务分页凭据。`available` 表示可查找，`ready`、`hosted`、`prerequisite` 分别标识已提供、托管和缺前置。重放时若目录项已不可见，或原有本地、托管状态不再成立，整页缩为历史标记，不能删改个别条目后沿用原分页边界。

   [按动作查用法](../../backend/services/handlers/chat/catalog_usage.py)沿用 `find_available_tools`，传 `mode=usage`、`tool` 和可选的 `action`。仅对本轮实际提供的本地工具返回当前权限内的参数。未知及无权的工具或动作统一返回 `unavailable`。查阅不登记候选、不派发业务、不改变审批状态。模型可直接调用已提供且获准的工具。返回的 `version` 标识定义与用法内容，不能充当执行凭据。[请求准备](../../backend/services/handlers/chat/stream_setup.py)按当次范围重新比对。仍由供应商托管且用法页一致时，保留托管说明，不附本地参数和样例。本地与托管互换、撤权或用法失效时，旧页只保留 `historical` 标记。见[用法复核](TECH_工具可见性与发现盘点.md#按动作查用法)。

   [候选加载](../../backend/services/handlers/chat/discovery.py)以本次实际发送的定义和当前权限为准。用途命中逐项区分已提供、托管、缺前置、待下轮核验。仅待加载项新登记名称与定义摘要。源或定义变更后旧候选不自动加载，缺少摘要的历史记录仍可查证，模型可以再次发现。检查点不授予执行权，独立读取按原请求边界复核。重试逐项核对混合结果，旧候选不能在适配器确认实发前升级为可调用。精确查询的托管命中可能没有工具行，须从同批唯一配对的查询定位目标，再按本次声明和权限复核。结果批次内只复用按需构建的能力映射，不复用授权决定。
   - 账号和定时管理工具先过名称资格，再由 [ToolPolicy.offered_actions](../../backend/services/tools/policy.py) 使用[领域动作事实](../../backend/services/tools/action_rules.py)和当前模式决定可展示的操作。[公开定义和候选说明](../../backend/services/tools/model_contracts.py)使用同一结果，只修改本次生成的参数。精确查询和新调用仍以本次消费的实际定义为准。回归对照见[动作资格测试](../../backend/tests/test_action_offers.py)。
   - 普通定时与预检的账号工具只提供六项读取，含只在读取间选择的 `auto`。点赞属于写入。交互入口具备确认渠道和归属范围时可展示需审批动作，执行时仍要核对实际调用编号、账号、对象和参数。专用定时发布由受审工作进程消费精确授权，不向模型开放。
   - 定时管理工具在只读范围内仅保留 `list`。其结果是时间、状态和短 ID 等摘要，不能据此认定时区、版本和完整配置。其他动作按[直提条件](../../backend/services/tools/action_rules.py)区分提案与可申请提交，创建表单、归属、同名选择、版本和批准仍由[任务管理](../../backend/services/scheduler/chat_task_manager.py)与变更单核验。只有生效回执才能证明配置已改变。
2. **模型选择和宿主调度分开。** 宿主按请求、配置与可用性选择模型，[ModelGateway.open_chat](../../backend/services/model_gateway.py) 通过 [factory](../../backend/services/adapters/factory.py) 创建适配器，处理流、超时和有条件的重试。模型可直接答复、查找能力或提出调用。没有依赖的安全读取可由宿主并行，有依赖先取回真实结果。[工具发现](../../backend/services/handlers/chat/content_tools.py) 可与发现前已公开且独立、满足安全条件的读取同批。名称、能力、用途匹配和旧稿读写前置判断共用规范化的查找词。新发现项留待后续轮次重新投影。混有控制或潜在副作用的批次仍有屏障。见 [发现与读取反例](../../backend/tests/test_discovery_reads.py)。
3. **结构化授权检查已实现，跨轮停点按版本生效。** [运行上下文](../../backend/services/tools/runtime_context.py) 区分操作者、工作区所有者、组织、会话、任务、模式和资源。[ToolPolicy.decide](../../backend/services/tools/policy.py) 依据[动作识别](../../backend/services/tools/action_rules.py)，结合真实动作、业务权限、授权范围与风险判定。计划模式限制写入与生成，预检仅允许符合条件的读取或分析。普通定时任务禁止危险动作，专用定时发布另验精确授权。危险动作需要绑定调用、参数、范围、资源和定义的有效批准。[聊天确认](../../backend/services/handlers/chat_tool_mixin.py) 校验批准者与调用标识。自动模式、模型自报批准和历史确认均不能替代当前批准。拒绝、失效或无可用确认渠道时不得派发。领域的变更确认、费用、配额和供应商受理另行检查。
   - 聊天跨轮请求对照[目标解析](../../backend/services/task_execution/request_resolution.py)和[请求窗口](../../backend/services/task_execution/request_window.py)中的输入版本与选定目标，旧决定不能替代当前输入。
   - 聊天在提交工具批次前，由[执行入口](../../backend/services/handlers/chat_tool_mixin.py)按[本轮目录](../../backend/services/handlers/chat/turn_catalog.py)重新核对本地登记。执行目录只保留本轮已有项。工具已移除，或来源、处理器标识、风险级别、回放要求等发生变化时，不转派给同名工具。参数定义兼容的更新可继续，图片能力取当前与原范围的交集。原提议及实发摘要保留。
   - 聊天批次等待结束后，[工具运行时](../../backend/services/tools/runtime.py)在读取缓存或新派发前再次核对非受管项的登记。模型生图按图片契约复核，纳入[模型参数检查](../../backend/services/tools/model_contracts.py)的新调用用当前定义校验原参。已核实的原单回放不重走新调用校验。受管连接器另按[原绑定与现行资格](TECH_受管MCP连接器.md)核验。排查换版时对照[聊天连续性测试](../../backend/tests/test_chat_execution_continuity.py)，分别检查发送、批次绑定和等待后的定义。
   - [Worker 入口](../../backend/services/handlers/chat/executor.py)按已核验的会话身份建立请求上下文。还没有业务任务状态时，[受管读取](../../backend/services/task_execution/native_results.py)使用本次已核验的启动身份限定执行器和调用账本，不创建业务任务。结果导入仍须有相应任务状态。
   - 智能聊天[手选方法及依赖](TECH_Skill聊天编辑.md#激活退出与定时执行)共同限制可用工具。多个兼容方法同时参与时，[稿件保存](../../backend/services/task_execution/content_objects.py)在新稿定义提供候选，模型用 `method_skill_id` 选择本稿的执行依据。平台拒绝漏选和未激活的方法，不按加载顺序兜底。单方法沿用原绑定机制，修订不能借此改绑。[即时生图](../../backend/services/task_execution/inline_image_action.py)按当轮动作和来源另行核验，加载方法本身不决定立即执行。
   - 用户或模型明确选用主图策划时，[策划服务](../../backend/services/agent/image/ecommerce_planner/workflow.py)核对服务开关、方法版本、协议冲突与已有绑定。加载方法不会批准图片生成。聊天只把同会话上一轮已完成任务绑定的可续改方案作为候选。跨轮续改时，模型显式传入方案编号和版本，[策划工具](../../backend/services/agent/image/ecommerce_planner/service.py)重查归属与版本并保留新轮次的执行标识。同轮续改已产生就绪版本时，复核素材和输入后回放原单。新做仍使用本轮素材。独立读取在方法激活前后均按本轮身份登记。就绪方案卡片随消息保存，同一条消息中相同方案版本只展示一次。仅有工作计划时，[进度查询](../../backend/services/task_execution/progress.py)将已结束但仍有待办的轮次显示为尚未完成，消息结束不补写工具回执。
   - [知识指标](../../backend/services/knowledge_metrics.py)由连接池上下文或受管事务负责提交和回滚。[启动恢复](../../backend/main.py)中的孤儿任务回收、消息锚点对账各自只释放持有的锁令牌。
   - 首次进入模型主导聊天时，[聊天宿主](../../backend/services/handlers/chat/execution_engine.py)在图片工作流前核对 v2 目录的当前消息、任务、基线版本与工具上下文。[模型上下文](../../backend/services/task_execution/direct_loop.py)沿用原目标和目录，补充附件位置、权限模式与手选 Skill 版本。同一输入从检查点恢复时，沿原目录及执行器读取的消息重建这些事实。已保存的 v2 目录缺少版本或当前行时拒绝恢复，不能按旧协议放行。已有选择却缺原目录时，工作计划不能替代目录，也不使用新读的目录补齐。已完成回执沿原提交路径返回。无新版记录的旧单沿原协议处理。解析回退不能证明用户要求等待。
   - `input_facts.host_bounds` 关联本次输入、主体、资源范围和版本及宿主工具上限的摘要。读取范围仍由资源边界逐项核实，摘要不授予权限。宿主传入的上限和当前真实权限在调用前核验。图片分类的同名字段不能改变上限。计算、修改原件、隔离临时处理、持久化、交付与外部访问分别核对。仅有原话时模型已收到要求，执行保护未证。旧分类结果合并丢失的字段不能反推。
   - 运行中追加按收件箱事件顺序处理。文字与附件整批投影、核对输入来源成功后才标记送达，同文不同事件分别保留。模型已处理、已送达和操作获批分别核对。没有选定目标时也检查输入版本及投递状态，等待期间输入变化须重新规划。续轮回执不能充当新指令。普通追加不触发图片重判。新消息使旧调用失效，投递并经模型处理后可以重新定位资料。保存过稿件不妨碍查看其他资料。重新定位不改绑已有操作或批准。
   - 普通首次输入（含附图提问）在两种识别开关下均独立核实，不自动写入已选目标。智能交互聊天新请求不再因手选、试探激活或会话固定启动电商专用流程。仅恢复经服务端核实的旧绑定时按原版本和当前权限加载该流程。候选 Skill 试探时隔离请求目录、选择和专业状态，激活失败不写回。普通生图按本次 draft、编辑素材或 content_source 走图片服务。已选本轮上传图时，核对来源、输入版本和调用实际底图。专用策划保留 plan_source、原有组合和预算限制。新稿等待条件在提交前检查。普通文字登记保留附件来源。已选本轮上传图仅用作分析材料时，核对来源与输入版本后可保存文字。附图或要求继续执行本身不触发专业判断，下一步独立核验。无关历史记录不触发初始化。有效停点与待确认对象仍按原范围生效。同版恢复和首次选择均可核对目录对象，选择本身不能批准保存、生成或执行代码。新输入的通用计算不要求图片目标。聊天宿主依据工具声明的内核与工作区影响核对本轮权限和资源范围，完整范围内继续执行原策略和提交前检查。需要完整工作区的内核须有有效的根目录读取范围。仅能读取根路径、工具名单包含该能力或激活 Skill 均不能补足目录授权。工作区范围缺失、已收窄或失效时保留拦截。原内核执行器尚未证明能限定为只计算、不交付产物。来源无法核实的解除记录不能撤销保护。歧义可纠正，分类失败和空动作记录不授予执行权限。缺失目录标识但仍有新版轮次或短引用标记的快照不能降级。[模型尝试准备](../../backend/services/handlers/chat/stream_setup.py)在每次尝试按当前读取限制核对内置搜索。
   - [普通图片调用](../../backend/services/task_execution/request_resolution.py)按本次实参核验来源。展示原图要有明确的 show_image 调用和可访问的真实引用，view_image 只供模型查看。无底图的独立新绘不继承之前看过的底图或稿件。新对话不按已查看的数量自动构造生成批次。[进度](../../backend/services/task_execution/completion.py)按当前输入对应的原生操作和已发布图片计算，受理、完成和状态未知分开处理。
   - **分批策划。** 对声明阶段范围的方法，[阶段退出](../../backend/services/task_execution/direct_loop.py)核对实际已提交产物与当前交付回执。首批成功但交付未完成时保留方法，完成后按绑定解除阶段限制。退出阶段不替代生图授权。已有稿件保留来源，后续按实际版本和条目引用。
   - **结构化新稿保存。** 当本轮存稿协议提供 `text` 与 `document` 两种写法时，[保存参数校验](../../backend/services/task_execution/save_parameter_repair.py)对含对象型 `document` 的新稿仅忽略并列的 `text=""` 占位。含 `base`、`message_source`、`updates` 或 `shared_block_ops` 时不适用。保留原始调用记录，继续校验结构、正文、素材与授权。展示不代表保存成功，修参仍不得改写已展示正文。见[首轮提交回归](../../backend/tests/test_initial_save_wire.py)。
   - **保存参数出错。** [新稿截断与多余闭合符](TECH_JSON首轮取证与图片绑定统一方案_20261202.md#新稿截断与多余闭合符)分别走续写和模型确认修复。

   - **普通聊天跨轮选稿生图。** 用户续写多个独立方案时，模型用 `save_task_text` 分项保存完整执行内容和所用素材。若历史消息只有概览，先回读原文或补全并保存稿件，不能从表格序号推定已有执行稿。用户选定第二稿时，模型从[当轮稿件目录](../../backend/services/task_execution/content_reference_catalog.py)引用当前版本和对应条目。新调用中，若该条目自身有标为 `input` 的块，可省略 `block_ids`，[生图参数编译](../../backend/services/task_execution/content_objects.py)取该条目和共享部分的全部 `input`，排除 `display`。显式选块须与这组输入一致。Markdown 条目自身没有 `input` 时仍须显式选块。旧版回放沿用原规则。选稿不代替授权和审批。[跨轮回归](../../backend/tests/test_reference_followup_chain.py)对照省略和显式传入块编号时的任务接回。
   - [接回事务](../../backend/migrations/395_agent_followup_evidence.sql)在原租约下核对根任务、窗口和输入摘要。任务级接回只在可核来源唯一时转移执行权。多个任务时按本批操作的真实稿件引用核对同一根，读取顺序和目录排序不指定接回对象。新稿件编号包含根任务的身份。待确认项按各根当前版本展示，批准只对实际核实的稿件和条目生效。事务按先后拼接原任务与本轮的收件箱和处理游标，保留事件归属及附件。合成接回事件不覆盖真实追加。交接前若有插话，安全点或事务锁内核验原输入前缀和新增事件，停止未提交的提议。由原执行者投递新增输入，交给模型重新决定。模型可单独接回、直接引用稿件或在同批提出其他调用。显式接回和实际引用共用同一次交接；没有控制调用时不生成控制编号。宿主按调用编号核对回执，交接前不派发业务调用。同批待办随原输入保存，接回后仅在输入未变化且接回事件尚未处理时，核对原参数摘要并按当前权限、资源、版本和审批复验。失权或新增输入不沿用旧提议。接回在本地确定失败时，无依赖且获准的读取可继续。交接结果不明时先核对执行权和原单。插话使未提交接回和待办逐项作废，保留完整调用声明、拒绝及已执行结果。在首个可恢复检查点用 `_task_resume_attempt` 绑定调用编号、实际引用子集、来源、输入和参数摘要。稿件记录 `_content_response_v1` 保留材料和交付证据，不能独立恢复派发。数据库只核对本次凭据、原声明、回执和引用事实，无关查询不要求带稿件。中断恢复先核对实际执行权和来源，未转移且输入未变时复用原提议，已转移时只接续尚未处理的待办。事务按锁定检查点中的本次编号核对唯一声明与回执，并验证作废提议属于已处理输入的严格前缀。调用排列和回执位置不改变接回资格。原提议保留供追溯，不能再次派发。当前携带的调用仍核对完整输入版本、提议摘要和实际引用。归属或游标矛盾仍报错。按稿件接回另核提议、引用版本和条目，交接不派发。恢复后按原参数重新验证，归属矛盾时拒绝执行。
   - [原单恢复](../../backend/services/task_execution/image_operations.py)按原操作标识读取已受理回执，结果不明先对账。已完成项只有在后发用户输入中明确提出重做时才绑定新的请求标识。重试不增加订单，其他条目的等待、权限和费用核验保持独立。
   - **普通聊天按调用核验依赖。** [聊天宿主](../../backend/services/handlers/chat/execution_engine.py)保留一份调用声明，按编号记录拒绝、待办和已完成回执。[依赖检查](../../backend/services/handlers/chat/content_tools.py)沿实际结果引用、同一稿件的修订与使用、同一事件的逐项确认查找受影响的调用。流式预览只用平台稳定编号展示，保留本轮模型调用号用于核对参数。显式引用同批尚未取得的输出时，消费者收到未派发回执，模型可在获得结果后按实际值重新提议。独立项继续核验。普通文件名中的工具名和字段不构成依赖。恢复未派发调用时用本轮目录和当前实参重新核验，已绑定但未预占的调用仍需核对当前工具和授权。已准备但尚未预占的即时生图恢复时，[配方核验](../../backend/services/task_execution/direct_loop.py)按原绑定重查底图版本，素材缺失或已替换时停止该项，不改写原配方。已受理调用按原单核对。参数错误、短引用过期或某项工作区范围不足时，独立调用仍需通过各自的核验。改稿前的说明文字、查询和保存的排列都不改变接回资格。新版本必须先取得保存回执才能引用。
   - [交付记录](../../backend/services/task_execution/content_delivery.py)只在能恢复对应操作时保存检查点。改稿与查询同批时，接回前随已核实的当次凭据保存。改稿成功后，稿件与保存回执一起落库。[恢复未完成调用](../../backend/services/task_execution/pending_batch.py)先核对尚未完成的调用，再判断本轮能否结束。用户插话或撤权时保留已保存的版本，停止受影响的未执行项。已绑定的操作沿原生命周期核实结果，不能按新调用再次派发。
   - 普通聊天在首个含待办的检查点按调用编号保存实发定义摘要及原提议摘要，核对执行者、主体、会话、轮次、来源、输入版本和原始参数。尚无业务根的查询也要先预占再执行。接回时核对原批次和实际引用，把原定义证据关联至续办调用。恢复时不得根据现有目录补造原提议。[数据库扩展校验](../../backend/migrations/396_agent_task_call_extensions.sql)按调用、步骤、产物和结果核实新增记录，保留原记录前缀。表写入保护既有产物、结果和归属。允许先绑定再补配方，含生图准备标记的检查点须能关联本次绑定、配方和执行者。标记中的保存编号由轮次与调用编号推导，引用须与配方来源和同次保存的真实稿件、条目及摘要一致。局部准备凭据失效时，保留拒绝及异常证据，独立调用分别核对。生图准备记录只证明材料和参数已编译。计算须经原生操作预占，知识发现即使无副作用也要核实原提议及访问范围。恢复时，[受管读取](../../backend/services/task_execution/native_results.py)先查本轮执行记录。只有原提议一致、没有新输入或操作绑定、执行前必须在数据库预占的读取，才可在查无记录后走正常准入与原子预占。权限、资源与租约仍在派发前复核。并发预占以数据库结果为准，已有结果按原记录回放，在途或结果不明时不重发。
   - 个人聊天恢复先按原消息的数据库 JSONB 文本口径核对摘要、摘录和附件；不重建旧目录。模型重试只在本轮已提供范围内按当前权限收窄。文件查询和分析结果随原调用保存签名来源。[平台](../../backend/services/tools/resource_access.py)按调用号汇集内部来源，[文件服务](../../backend/services/file_resources.py)按当前工作区和浏览或读取范围核对路径、类型与版本，生成可见条目。一次交付的消息、步骤和公开卡片共用核验结果，进度、模型重试及首次提交恢复分别重验。交接中的待办回执不代表工具已执行。工具派生图片与该次调用及文件关联，用户上传的同址图片独立处理。失权时保留操作状态和仍可见的条目，不改写原账本。混批核图的图片在本批回执齐全后才进入模型消息，核图不会自动展示给用户。
   - 系统中断按原调用编号对账。插话已捕获但未投递时中断，恢复时在有效租约下核对检查点、输入前缀、调用账本和原操作。只有能证明未派发的提议才供模型选择。保留或修改时按同一对象和版本重新核对当前公开引用。混批和单次调用都先校验模型实收定义，内部只处理已转换的参数。用户插话时，只在模型返回、未派发关口或交接明确作废时保留可引用的原始参数。[提议处理](../../backend/services/task_execution/pending_batch.py)在新事件投递后按执行者、逻辑根、会话、输入前缀和当轮工具范围提供临时控制 revise_pending_call。模型可保留、取消或替换指定顶层字段，新增仍调原工具。互斥、过期及未表态的提议不派发。保留和修改会使用新调用编号，沿正常入口重新验证定义、权限、审批及资源。提议取消不撤原单。
   - [逐项等待](../../backend/services/task_execution/item_confirmation.py)沿用稿件版本、条目及媒体决定记录。普通聊天中有待确认图片稿时，`generate_image` 可随 `content_source` 提交[逐项提议](../development/CONTENT_BLOCKS_PROTOCOL.md#展示与执行的边界)，用当轮定义给出的唯一字符串引用指向最新已送达的用户输入。模型理解用户确认的范围，同一消息确认多项时在同一批逐项调用。宿主核对稿件保存后已送达且模型已处理的用户事件、当前版本和待确认条目，复用该事件的唯一媒体决定记录。仅已有匹配的有效授权时免重复确认，缺少授权时走原有确认流程，失效或越界则拒绝派发。带附件的确认按同一事件核对附件引用，附件本身不能表示批准。确认引用不转给供应商，缺少引用的等待项仍返回 CHAT_MEDIA_AWAITING_USER。已登记的决定用于校验与去重，不凭历史记录批准新的请求。无等待条件的稿件沿原权限、资源和提交检查执行。
   - 普通聊天不设置全局目标。恢复时优先核对已保存的任务状态。入队协议只有在会话作用域符合首次准入条件时才要求个人目录。群聊继续使用原渠道工作区。需要时只用原目录，缺失或锚点失效在采样前停止。已完成回执和已核实的专用续跑按原协议处理。模型按每次调用填写对象引用，缺资料时查询、读取或询问用户。新输入送达后即更新模型看到的事实，派发仍核对处理进度。接回同一逻辑任务后，当前执行编号可以与稿件创建编号不同。对已接回状态中登记的稿件，按本次引用核验版本、已读条目和修改范围。仅目录可见或存在候选记录不能证明已接回。提供、发现和完成检查不受上一次查看对象的限制。查看对象的变化不改绑已受理原单。独立新稿按实际引用检查素材和来源，修订检查原稿、版本、读取证据和条目。是否继续执行只影响后续流程。已保存的本次脚本可以直接通过真实引用进入[来源检查](../../backend/services/task_execution/content_source.py)和原生编译，条目等待、授权与费用仍独立核验。
   - [聊天引擎](../../backend/services/handlers/chat/execution_engine.py)将宿主动作上限交给[调用前检查](../../backend/services/handlers/chat/tool_loop.py)和 `ToolPolicy.allows_request_action`。新窗口不从图片分类继承或解除限制，普通 Skill 也无需先选图片目标。旧协议与专业流程保留各自读者，真实暂停、撤回、正式审批、媒体等待和原单继续按原机制核对。
   - 私人网页普通聊天由[宿主](../../backend/services/task_execution/host_action.py)在原任务记录动作上限。同一输入恢复时，已绑定上限与当前上限取严。只读和写入路径均在相关锁等待结束后、事务返回前按数据库时间复核执行资格。资格失效时停止本次绑定。旧协议沿用原有规则。
   - 同一轮内，串行批次提交新状态后，[聊天宿主](../../backend/services/handlers/chat_tool_mixin.py)在下一批开始前核对原任务、执行身份、输入和已提交版本，再更新共用执行器的快照。归属不符或版本未确认时停止。并行批次执行期间不切换共享快照。后续独立查询仍须逐项校验，读取当前已生效的配置，待确认的提案保持待确认。
   - 只读工具的可选副作用由[工具定义](../../backend/services/tools/spec.py)声明。只读和预检隐藏产生副本等参数及其说明，派发前按原生参数复核。局部读取仅接受宿主已绑定片段、没有选择参数和缓存的受审核读取器。现有文件分析和通用代码执行器不能证明只读片段或无导出，不能凭模型承诺开放。调度只凭名称不能把可能产生工作区产物的能力判为只读。
   - [模型网关](../../backend/services/model_gateway.py)在取得槽位后等待[聊天请求准备](../../backend/services/handlers/chat/stream_setup.py)刷新身份，再按本轮上限和现权收窄原定义。内置与显式搜索共用资格。取权失败时，受保护的工作区回执按不可核验处理。通用工具的[缓存](../../backend/services/tools/runtime.py)绑定实际准入范围，目录结果依赖可见集合，固定文件按当前权限、路径和版本复核。缓存不能代替审批或原单。
   - 工具预览与派发前的公开步骤沿用 `running` 和 `execution_status=not_started`，页面显示“准备中”。[派发器](../../backend/services/tools/dispatcher.py)确认处理器启动后，同一调用移除未启动标记，页面才显示“执行中”。终态先到时，迟到的预览不会覆盖终态。请求拒绝仍逐调用回给模型。公开步骤保留 `status=error`，有未启动证据时附带 `execution_status=not_started`。[消息卡片](../../frontend/src/components/chat/message/ToolStepCard.tsx)直接显示“未执行”。旧消息没有此字段时保留原状态，不按文案猜测。
4. **执行与资源保护按工具生效。** [ToolRuntime.execute](../../backend/services/tools/runtime.py) 经 [执行服务](../../backend/services/tools/execution.py) 和分派器调用处理器。核对当前权限、取消、预算与生命周期。[文件调用](../../backend/services/tools/file_calls.py) 解析真实目标、访问范围和版本，[工作区协调](../../backend/services/workspace_coordination.py) 与 [沙盒](../../backend/services/sandbox/) 处理并发和提交前校验。等待后须复核，资源失效、撤权或执行权丢失不能沿旧事实写入。能换选与必须停止的反馈见 [资源反例](../../backend/tests/test_resource_progress.py)。
   - [工具审计](../../backend/services/agent/tool_audit.py)异步写入，记录缺失不能证明未执行，也不能据此重派。[Sync Worker](../../backend/sync_worker_main.py)负责[检查分区](../../backend/services/scheduler/tool_audit_partitions.py)，覆盖范围和默认分区回迁见[迁移 394](../../backend/migrations/394_tool_audit_partition_coverage.sql)。分区维护不再清理历史，也无法重建丢失的记录。
5. **回执与纠错部分统一。** [参数契约](../../backend/services/tools/model_contracts.py) 和 [解码](../../backend/services/tools/argument_validation.py) 处理结构与本轮公开参数，领域规则仍由处理器核实。[ToolResult](../../backend/services/tools/result.py) 分开业务结果、执行元数据、错误与产物，经 [失败反馈](../../backend/services/tools/feedback.py) 和 `apply_tool_results` 等交回模型。未派发时按安全错误位置、允许字段或当前可选资源修正，保留同批成功项。[聊天纠错](../../backend/services/handlers/chat/tool_argument_repairs.py) 对适用调用记录有限次数及检查点。无进展、缺授权、预算耗尽或受理不明时停止相应重试。控制调用、图片与 [独立循环停点](../../backend/services/agent/stop_policy.py) 仍有各自约束。
   - **模型能否继续。** [保存参数错层](../development/CONTENT_BLOCKS_PROTOCOL.md)按本轮定义给模型受限补丁。生成图片时误用展示块、漏选执行块可反馈给模型修正，素材选择与绑定不符时提示重读来源。[选稿提议](../../backend/services/task_execution/selection_offer.py)区分可修正的批次、参数、稿号错误与必须停用旧提议的定义变化、选择失效。仅在允许范围内继续，不能借修正重写正文、修改授权或重发已受理任务。
   - **执行与交付分开核对。** 普通工具返回错误时，已有公开错误码优先。其余受支持的建议可提示询问用户或升级处理。无法确认安全重试时，将重试建议收窄为核实状态。建议不授予执行权。[沙盒](../../backend/services/sandbox/executor.py)按下载地址、仅工作区路径、仅生成记录分别统计文件和图片。计算成功仍可能缺少下载地址，不能声称全部交付或重跑整段代码。
   - **核实反馈是否进入请求。** [模型请求记录](../../backend/services/agent/observability/model_request.py)在协议转换后、发送前，将上一轮调用的 `call_sha256`（DashScope 转换过长或保留编号时用 `wire_call_sha256`）与下一轮 `tool_feedback` 的 `call_sha256` 比对，用 `result_sha256` 比对最终工具输出。每个请求最多取最近 16 条带调用编号的工具回执，紧凑历史保留最近 24 次请求。指纹不含原文，缺记录不能直接判定漏发。另核实上游响应、模型后续提议及实际业务回执，不能仅凭本地消息或请求指纹判定模型已纠正。
   - [按公开错误查恢复案例](TECH_工具可见性与发现盘点.md#按公开错误查恢复案例)沿用 `find_available_tools` 的只读入口。模型决定是否查阅、如何修正和是否继续。[宿主](../../backend/services/handlers/chat/catalog_recovery.py)关联当前输入的结构化错误回执，核对主体、工具、动作、公开错误标识和实发定义。错误类别、模型自述及处理器返回成功均不能单独证明业务结果。原调用与查例请求各有调用编号。原回执只在当前输入的执行流内关联，不从对话文本或检查点重建。[重放](../../backend/services/handlers/chat/stream_setup.py)按查例请求编号核实页面摘要、输入范围、当前权限和用法版本。页面提及图片查单时还要核对本轮是否仍提供对应字段。原本地工具改由供应商托管后，不能继续展示原本地恢复案例。缺少凭据的旧页只保留历史标记。查例不占用或补充业务纠错次数，混批时业务调用仍按原目标计数。
6. **缓存限于有条件的复用。** [独立循环助手](../../backend/services/agent/tool_loop_helpers.py) 传入 [ToolResultCache](../../backend/services/agent/tool_result_cache.py) 的路径按策略、参数、有效期、大小与结果完整性判断，命中仍检查资源。聊天的 `ChatToolMixin` 调用运行时传生命周期，不能据此假定它也传入同一个缓存。新鲜读取、失败、不确定结果和有状态的沙盒代码不能当普通成功缓存复用。模型上下文缓存、跨调用结果复用和同一操作的持久回放分开查。

### 工具审计与聊天积分

同一聊天可多次调用工具，工具被拒或查空时也可能已产生模型用量。核对时分三步。

1. **核对调用。** 先按组织、用户、会话和任务限定范围，再按轮次、`tool_call_id` 对照执行记录、原单及 `tool_audit_log`。接回时先确认当前执行任务和原操作的归属。[聊天审计](../../backend/services/handlers/chat_tool_mixin.py)仅在当前追踪号与任务编号一致时写入 `trace_id`，否则留空。追踪号只能辅助排查。缺行先查该路径是否应写、查询权限与范围，再查分区维护和以下告警。证据不足标为未知，禁止重发或补扣。
   - [聊天](../../backend/services/handlers/chat_tool_result_mixin.py)和[通用循环](../../backend/services/agent/loop_hooks.py)派发审计失败记 `dispatch`，[异步写入](../../backend/services/agent/tool_audit.py)失败记 `write`。告警保留任务、调用、阶段及错误类别，不输出异常原文。
   - 查告警时，规范 UUID 和符合 `_ACTOR_CALL` 格式的调用号可直接检索。其他非空字符串按原值编码为 UTF-8（`surrogatepass`），用 `sha256:` 加完整 64 位小写十六进制摘要检索。缺失编号留空，表内任务和调用编号保持原值。
2. **核对聊天扣费。** 本分支 398 后的 `399_chat_credit_task_link.sql` 仅为[Actor 终态提交](../../backend/services/conversation_execution.py)的新付费聊天绑定流水。五参 `deduct_credits_atomic` 成功时增返新行主键 `history_id`。`commit_generation_turn` 在同一事务按该主键核对用户、组织、`conversation_cost`、负扣款额和空关联，再将锁定的 `tasks.id` 写入 `credits_history.related_id`。不接受客户端指定绑定。未命中则扣款和提交一起回滚。零费不扣，同一有效执行令牌重放已提交结果不再扣。任务与消息上的金额是同一笔消耗，不相加。
3. **核对媒体原单。** 图片和视频按父任务、原调用和子单查实际交易、结算及退款，区分预算、冻结与实扣。[图片成本报表](../../backend/migrations/274_chat_image_settlement.sql)分列用户退款与供应商成本估算，`unconfirmed` 不能证明实际供应商费用。普通聊天图片写回失败时，按[图片原单恢复与迁移 406](TECH_聊天图片失败原位重试.md#发布与回滚)核查消息、资产与交易。

迁移保持四参函数、现有签名及权限。旧[直扣路径](../../backend/services/handlers/chat_handler.py)和历史流水缺少可靠关联时保留未知，不按时间、模型或金额猜单，不回填。受控回退使用 `399_chat_credit_task_link_rollback.sql` 恢复 398 的两个函数定义，保留已写关联和账务事实，回退后的新流水不再保证有任务编号。

[旧回执的兼容边界](../../backend/services/agent/stop_policy.py)以结构化执行状态判断。未提供可信回执的旧错误不能从文案推断重试资格。已受理或结果未知时，不允许通过换一个调用编号重复写入。收到 `check_state` 时只使用能关联原操作的有效查询入口。没有此类入口时说明无法核实，不能伪造结果或自行重发。

### 工具结果与业务状态

[知识结果](../../backend/services/knowledge_workspace/model_view.py)只按实际范围投影。命中片段、目录、全部请求条目、整个框架分别核实。个人 Skill 列表和知识查询用结构化分页事实标明后页。模型收到摘要与平台拿到完整范围是两项检查。网页搜索扣留或截断来源时标出部分覆盖，不能把来源上限当成有效来源总数。

判断一次调用发生了什么，先取同一请求、同一次尝试的原回执。模型根据回执和用户目标决定是否继续、如何选路。宿主保留调用证据，领域工具报告实际结果，平台按[公开字段](../../backend/schemas/tool_facts.py)传递[业务事实](../../backend/services/tools/business_facts.py)。工具名称预览、处理器启动、业务受理、产物可用和渠道送达分别取证。消息结束不能证明用户目标已达成。

| 要核对的事实 | 读取方式与反例 |
| --- | --- |
| 处理器与业务 | `dispatch` 区分启动、未启动、缓存、重放和未知。另查 `submission_state` 与 `business_status`。处理器可以成功返回拒绝回执。等待批准、已经受理、仅有计划、执行超时和结果未知均不能算成品已交付。 |
| 范围与缺口 | `coverage` 记录完整、部分或未知。查 `has_more`、截断和续页依据。[文件搜索](../../backend/services/agent/file_tool_mixin.py)在已核范围内返回有效空结果。若仍有后页或结果被截断，保留部分覆盖，不能从页长推断全量。[工作区空结果](../../backend/services/file_resources.py)按检索范围核对。只有当前授权与原范围吻合时才保留查空事实。范围变化时由[资源校验](../../backend/services/tools/resource_access.py)重新核实可见来源。原范围无法核实时，受限步骤标记 `restricted=true`，去掉旧来源和产物引用，不再沿用原结果与覆盖结论。 |
| 来源与产物 | [结果存储](../../backend/services/tools/result_payload.py)在 v1 扩展中保留原回执的 `receipt_id`。公开的 `source_ref` 和 `artifact_ref` 只供关联，不授予读取权限。旧回执缺少标识时不补造，产物是否可读仍须按当前授权查验。 |

**怎样认定已纠正。** [聊天宿主](../../backend/services/handlers/chat/repair_receipts.py)核实原请求和后续执行的关系，模型决定是否修改参数和继续调用。关联只说明纠正经过，不授权重发。

- **生图。** 原调用须未派发，后续调用须能沿参数纠错记录唯一定位原调用，或在同一用户输入、同稿同版本同条目上取得批次批准。两条路径都要核对本轮操作与实际子任务的受理或完成回执。受理只证明已接单，图片是否可用仍查产物。
- **通用参数校验。** 同一输入版本和工具定义下，原调用在派发前被校验器明确拒绝，紧邻的唯一调用只删掉指出的多余字段，其余参数完全一致。工具须声明必填项并禁止额外字段。宿主核实任务、会话、调用与参数审计。后续步骤须已实际派发且业务成功，覆盖范围为 `complete` 或 `unknown`，没有截断、剩余页或部分完成标记。仅受理时不建立通用参数关联。步骤根字段 `resolution_kind="arguments"` 配合 `resolves_tool_call_ids` 指向唯一的原失败调用，只表示“参数已纠正”。覆盖范围未知时仍须核实数据是否齐全，不能据此宣称完整交付。缓存、回放、歧义或同时改了其他参数时，不建立该关联。内部比对凭据不进入公开步骤。

[公开步骤](../../backend/services/public_tool_steps.py)在后续 `tool_step` 上用可选的 `resolves_tool_call_ids` 列出被纠正的原调用编号。[前端](../../frontend/src/components/chat/message/taskStepPresentation.ts)在流式更新和历史展示时都只认同一消息内、同工具、编号唯一且位于前面的可见失败步骤。展开仍能查原失败。缺少关联的旧记录、受限或结果不明的调用保留原状态，不能凭同名工具后来成功推定已纠正。

**怎样核对页面与模型。** [前端状态判定](../../frontend/src/utils/toolStepState.ts)供流式、回放、收起与展开共用。分别表达未派发、待确认、已取消、部分完成和已受理。受限、证据冲突或结果不明时不能报成功。页面文案不参与状态推断。模型能否核对原步骤见[历史工具回执](TECH_工具可见性与发现盘点.md#核对历史工具回执)。

[OpenAI 工具调用指南](https://platform.openai.com/docs/guides/function-calling)用调用编号配对请求与输出，[MCP 工具规范](https://modelcontextprotocol.io/specification/2025-06-18/server/tools)区分工具执行错误与协议错误，[AI SDK 界面指南](https://ai-sdk.dev/docs/ai-sdk-ui/chatbot-tool-usage)分开展示工具输出与错误。本项目另外核验业务受理和跨调用纠正，单次返回无法证明这两件事。

**原单与旧版读取。** [原生写入](../../backend/services/task_execution/native_writes.py)按同一操作的证据判定业务阶段。已受理为 `waiting`，结果不确定为 `unknown`，完成须有可核证明。调用结束、入库及回放核对同一回执和执行身份，技术状态 `succeeded` 不能代替业务完成。

[写入器](../../backend/services/tool_invocation_store.py)保留 v1 事实。即使 `TOOL_RESULT_PAYLOAD_WRITE_VERSION=0`，要求 `record_required` 或仅存旧版 AgentResult 会丢失关键状态的 ToolResult 仍写完整记录。旧读者可能把未决当成功，因此[兼容层](../../backend/services/tools/result_payload.py)对这类结果仅在旧格式中给出 `error` 和核对原单提示，不带产物。此处表示旧版无法确认，不能据此认定业务失败、重发或退款。普通终态及没有未决提交的部分查询页保留原语义。裸 AgentResult 只作安全转换，不补造执行身份。

**降版前**暂停写入和消费，逐原单核对审批、调用身份、实际操作、账本、已存外层字段及目标旧读者。新写入规则不会修复历史，受理后查询仍为受理也可能不重写。未决旧记录或证据不全时，须隔离旧读者，由当前版本沿原单核实。不能隔离则停止降版。仅切换写入版本不能保证安全。

**恢复帮助。** [错误案例](../../backend/services/handlers/chat/catalog_recovery.py)核对当前主体、输入版本、调用编号和当轮可用定义，再从 `ToolResult.business_facts()` 读取提交阶段。例如图片处理器报告未派发，但同时给出子任务编号，此时阶段为未知。模型收到的提示与[原回执](../../backend/services/tools/result.py)保持一致。提示仅用于解释，不能凭错误标识、调用编号或相同参数重发业务。参见[矛盾证据对照](../../backend/tests/test_arch_contracts.py)。

**聊天与历史。** [聊天请求准备](../../backend/services/handlers/chat/stream_setup.py)在每次采样前复核当前权限，再由 `project_messages` 在请求副本中附上工具事实，核对 `platform_metadata.source=platform_tool_result` 与宿主原记录。工具正文即使仿写同样的标识，也不能作为平台证据。[步骤](../../backend/services/handlers/chat/tool_loop.py)经[消息结构](../../backend/schemas/message.py)保留 `business_facts`。[步骤卡](../../frontend/src/components/chat/message/ToolStepCard.tsx)结合已有执行标识显示查空、部分、等待等状态。[实时与回放合并](../../frontend/src/utils/toolStepProjection.ts)可直接接收完整终态，迟到的运行通知不能使终态倒退。同号终态的可见来源不同则分别保留。完整受限回执会替换同名同号的旧步骤，移除旧输入和代码，后到的普通回放不能重新展示已撤销内容。核对无可见步骤的调用时，按[同次提议](../../backend/services/handlers/tool_digest.py)关联，跨尝试相同编号不能互相覆盖。

**通用循环与定时任务。** [通用循环](../../backend/services/agent/tool_loop_executor.py)在 `LoopResult.tool_outcomes` 中保留原工具名和状态，并按轮次、尝试和调用记录事实。本地调用沿用审计口径。供应商内置事件单列为 `origin=builtin`，只取同一次实际消费的托管结果及可公开来源。声明可用不能证明已执行，内置事件不计入本地成功工具。

### 消息正文写入与视频结算

[图片 406](TECH_聊天图片失败原位重试.md)与[视频 408](../../backend/migrations/408_agent_video_message_content.sql)分别修正写入 `public.messages.content` 的函数。先核两份 397 和 398 至 406 的完整历史及[407 证据保护](../../backend/migrations/407_restore_execution_evidence.sql)，禁止从单链 406 直接升级。停应用写入、队列消费、回调与恢复，核验 `public.publish_agent_video(uuid,jsonb,text,text,boolean,uuid)` 唯一定义、摘要、所有者和权限。TEXT 保留原定义，JSONB 直接写数组，其他列型或定义漂移即停。保持原消息、任务与交易同事务提交。

遇到 `42804` 时保留原任务、消息、外部单号、资产与交易，修复后沿原单恢复。成功只确认一次，失败或未知到期只退一次，未知未到期不可提前退款。并发重放须核对消息、任务费用与原交易一致，禁止重发或批量解冻。[回退 408](../../backend/migrations/rollback/408_agent_video_message_content_rollback.sql)仅在隔离副本停写演练，恢复旧定义会重新引入 JSONB 故障，继续暂停消费、回调和写入。再退 407 会撤去证据保护，仍含 398 至 406，不能作为原库重开。

在 `backend/` 用测试环境执行下列回归。第二条仅可在已核验的完整 408 本机隔离测试库上运行，预先安全设置 `CONVERSATION_ACTOR_TEST_DATABASE_URL`，禁止使用业务库或生产连接。缺少开关或地址会跳过目录核验。

```sh
python -m pytest -q tests/test_legacy_pending_408.py tests/test_native_proof_408.py tests/test_message_storage_contract_408.py
RUN_CONVERSATION_ACTOR_DB_TEST=1 python -m pytest -q tests/test_message_writer_catalog_408.py
```

[目录测试](../../backend/tests/test_message_writer_catalog_408.py)只读核对可能写消息的函数、触发器关联和动态 SQL 入口。签名或摘要变化须先审查写入位置并按实际列型执行事务回归，再更新[清单](../../backend/tests/fixtures/message_writers.json)。清单匹配不能证明每条路径都已实跑。

### 步骤、正文与成果展示

[公开投影](../../backend/services/public_tool_steps.py)用于通知、恢复和历史展示，不改模型输入或原始执行记录。受限步骤只留结构信息和受限提示。未执行不展示结果，已受理仍可等待产物。失败提示不得透出内部路径或供应商诊断原文。生图步骤保留状态，图片由原图片块展示。

[历史渲染](../../frontend/src/components/chat/message/MessageContentBlocks.tsx)在原消息内按工具名、调用编号和来源匹配，只有唯一且仍在运行的无来源预览可以补上来源。保留原块序号供引用。旧数据缺少身份或结果证据时不猜配。步骤协议没有通用的“被取代”标识，不能按同名工具、文字变化或用户改口推定旧操作失效。方法候选和变更单按各自版本与状态核对。

**正文与引用（J16）。** 按结构化块识别真实表单和稿件。无表单时保留提及“任务预览”的正文，生图后也保留纠错说明。对照同一条消息的复制、选区引用、历史及已有分享入口，核对可见内容与原块归属。

**流式表格（P10）。** 流式正文只更新有替换依据的块或已知的末尾草稿，不按相同文案去重。[表格导出](../../frontend/src/utils/tableExport.ts)按助手正文各自的 Markdown 块解析，代码围栏内的示例不导出。多个表按原顺序合并，保留每张表的表头和重复数据行。

[工作区文件卡](../../frontend/src/components/chat/media/WorkspaceFileCard.tsx)预览和下载均重新核对当前文件权限。旧链接仅作定位，拒绝后不换路径重试。文件同址更新后不能据此还原历史内容，独立图片和视频的历史版本也须另有版本记录。Office 转换见[预览缓存隔离](TECH_预览适配器架构.md#工作区转换缓存隔离)。

### 消息操作与专项反馈

[消息操作](../../frontend/src/components/chat/message/MessageActions.tsx)按会话和消息隔离复制与分享状态，空内容不发起文字分享，身份失配时停止操作。普通消息没有通用点赞、点踩或朗读服务，不显示空入口。专项评分只更新原对象，不触发生成、重新投递或发布。

- [聊天图片](../../backend/services/handlers/chat_image_controls.py)按当前用户、组织、个人会话、原助手消息和冻结请求核实图片任务。聊天卡带消息与会话编号时只允许当前版本。原任务入口仍可核验有版本关系的旧图，详情项目按原项目归属校验。同一版本相同评分不重复写入。
- [方法反馈](../../frontend/src/services/skillCreation.ts)区分候选编号和试用记录编号，按原对象核对服务端保存结果。切换身份或对象时不能把迟到回执算到新对象。评分不能代替批准。

### 交付目标与证据核验

以下为 31–33 号本地候选，未部署。模型决定如何在授权范围内完成目标。服务端分别核对必需方法、交付物和实际送达。

**聊天任务。** [目标覆盖](../../backend/services/task_execution/contracts.py)只汇总当前版本中与目标关联、已产出结果的步骤，按产物种类和校验记录计数。新工作区文件按主体、组织和路径对应的标识去重，同一路径经多次调用不能充当多个文件。旧记录缺少标识时沿用原引用。[进度](../../backend/services/task_execution/progress.py)的 `requirement_coverage` 给出目标编号、类型、已核数量、最低数量和 `complete / partial / missing`。这是当时的核验记录，再次使用仍要核对当前访问权和版本。模型直接调用模式的内部绑定不作为用户目标展示。

**定时审批。** [新建与重新规划](../../backend/services/scheduler/scheduled_task_workflow.py)时，`create_plan` 要求至少一项有效结构化目标，`required_evidence` 每项都须引用已有目标编号。审批时对照用户原意逐项核查，纯说明才选 `text`。若将指定来源查询、实际读取或生成文件误列为纯说明，结构校验无法识别这种遗漏，应退回重拟。

**快照与兼容。** [计划编译和复核](../../backend/services/scheduler/scheduled_evidence.py)在 `plan_snapshot.candidate.output_contract` 中保存 `evidence_version=1` 的目标。每项可约束种类、数量、指定来源全部或任选、期间、版本、格式及本次新取要求。目标内可选方法不能解除计划中独立必需的步骤。审批后按策略的 `evidence_hash` 复核计划、工具范围和要求，缺损或不一致时停止。已有审批快照沿用原读取路径。只改时间且规划输入未变时，复核后复用原计划。旧快照中未绑定目标的文字承诺 `required_evidence` 记为缺证，须重新审查计划，不从原文猜测条件或自动补签。

**范围与试跑。** [变更预检](../../backend/services/scheduler/scheduled_task_change_adapter.py)中的 `full_run=false` 只说明做了范围或确定性检查。检查通过时试跑仍为 `skipped`。完整试跑调用定时 Agent，同时要求执行成功和完成检查通过。正式运行重新核验，不借用试跑结果。[定时入口](../../backend/services/agent/scheduled_task_agent.py)设置 `force_tool_use_first=False`，由模型决定首轮是否调用工具。纯说明可直接作答，必需方法和成果仍须逐项核验。其他宿主沿用各自的循环策略。

**逐项验真。** [宿主取证](../../backend/services/agent/scheduled_evidence.py)按本次实际尝试和调用关联回执，[完成检查](../../backend/services/scheduler/scheduled_task_workflow.py)按目标去重统计。同一工具重复列为必需步骤时，单次成功不能证明多个不同对象均已完成。

| 核对项 | 通过条件与常见缺口 |
| --- | --- |
| 业务结果 | 本地调用须有审计成功、派发或有效复用及业务结果。只有工具名和成功标记、失败、等待、截断或仍有后页均不足。空结果须有相应许可。缓存和重放不能证明本次新取，缺少可信期间字段时不能证明指定期间。 |
| 来源与读取 | 搜索命中可证明定位，读取需另有读取回执。仅明确允许内置来源的目标可计入本次已核实、完成且有来源的托管结果。内置事件不能替代必需的本地方法。 |
| 文件 | [沙盒回执](../../backend/services/sandbox/output_receipts.py)核对本次生成或变更及交付前的版本和内容摘要。XLSX 还要通过安全检查并能实际打开工作表。文件名、修改时间或模型声称已生成均不足。 |

**部分与送达。** 默认全部达标。显式批准 `allow_partial` 后，至少一项完整，且缺口仅为未限定来源、新鲜度、期间或版本的普通结果目标时，才可保留部分交付资格。仍须满足必需方法、循环正常结束和非空最终综合等条件。[目标展示](../../frontend/src/components/scheduled-tasks/DeliveryGoals.tsx)区分覆盖情况与检查结论。检查失败不能按成功结果计费、投递。检查通过后仍查通知条件、[执行记录](../../backend/services/scheduler/task_executor.py)及[分目标回执](TECH_定时任务可靠投递.md#分目标核对)区分网页保存、渠道受理与送达证据。

对照用例见[聊天计数](../../backend/tests/test_task_requirement_coverage_31.py)、[定时目标](../../backend/tests/test_scheduled_goals_31.py)和[交付判定](../../backend/tests/test_scheduled_delivery_32.py)。

### 聊天局部失败与停止范围

检查[派发前拒绝](../../backend/services/handlers/chat/execution_engine.py)时，按调用编号读取模型收到的回执正文。改选目标时，若原操作或完整执行范围无法核实，返回 `REQUEST_TARGET_ACTION_REQUIRED`，目标动作未执行。元数据重复记录同一码不代表发生多次拒绝。文件访问返回 `RESOURCE_ACTION_DENIED` 时仍须另查处理器是否启动，不能仅凭错误码推断派发阶段。见[文件访问与异常用例](../../backend/tests/test_tool_execution.py)。

同批查询一项失败时，先核对哪些动作已发生，再决定下一轮能否继续。派发前按[真实引用和共同确认](../../backend/services/handlers/chat/content_tools.py)阻止依赖项。结果返回后，[聊天引擎](../../backend/services/handlers/chat/execution_engine.py)按原调用配齐拒绝、复用和处理器回执，再核对[失败范围](../../backend/services/handlers/chat/failure_scope.py)。

- **局部纠错。** 普通聊天或模型直接执行的混合批次中，须有真实处理器成功或查空的独立结果。按原提议参数追查依赖和共用文档，成功项不能依赖失败项。仅对已核实的输入拒绝、安全读取或分析等适用情形，保留原回执并提示模型等待受阻项，继续已获授权的独立步骤。文件名与工具同名不能证明依赖。
- **资源授权。** [运行时](../../backend/services/tools/runtime.py)按目标、范围及适用版本记录失败。区分单个动作被拒与[授权失效或无法核验](../../backend/services/handlers/chat/tool_progress.py)。后者要求停止并重新确认授权。同一失败重复出现仍受无进展保护。
- **保留保护。** 缓存或重放不能单独证明本轮有独立进展。仅恢复原单、主图专项、等待确认、已受理或提交状态不明的批次不走这条放宽路径。没有充分证据时保留原有停止与修参判断。纠错提示不授予执行权。已经成功的操作不重做，受理或结果未知的先对账。

[正反序及恢复对照](../../backend/tests/test_independent_local_29.py)核对模型收到的逐项回执、后续调用次数和共享授权失效时的停止。

### 通用工具循环的局部失败与安全恢复

[通用循环](../../backend/services/agent/tool_loop_executor.py)与[聊天](#聊天局部失败与停止范围)共用[独立性判断](../../backend/services/handlers/chat/failure_scope.py)。例如，甲查询成功，乙输入无效，丙引用乙的结果，丁独立。保留甲的回执，丙等待有效输入，丁仍按自身权限判断。交换提议顺序不改变引用关系。模型可以在限额内改参或换方法，每次派发仍须核实执行条件。

同一次提议按原调用及原文复用[参数解码](../../backend/services/tools/argument_validation.py)，变更原文后重验。判断[引用依赖](../../backend/services/handlers/chat/content_tools.py)时，按 JSON 解码后的字符串计算模板前紧邻的连续反斜杠。奇数个表示字面量，零个或偶数个保留引用语义。例如查询中出现 `\${b.answer}` 可作为模板文本，`${b.answer}` 或 `{{b.answer}}` 指向已知来源 b 时，即使两旁有文字也须检查依赖。转义不会产生读取权限。

| 判断 | 依据及边界 |
| --- | --- |
| 读取有无进展 | [循环控制](../../backend/services/agent/tool_loop_scope.py)只用本轮真实执行、获准且安全的读取结果更新[进展记录](../../backend/services/handlers/chat/tool_progress.py)。同参查询出现新的业务数据、资源版本或续页游标时，可继续查询。缓存、重放和更换调用编号不能证明进展。连续两轮相同提议没有新进展时，第三次相同提议在派发前停止。更新进展不会重置总预算。 |
| 是否消耗纠错次数 | 同一输入下，参数解析或校验失败按工具和可识别动作每轮记一次，累计三次即返回纠错耗尽提示，后续不再加计。只有整批仍为坏参且本轮前相关额度均已耗尽时，才因该规则停止。混批中的合法修正和独立项仍按权限执行。等待依赖、缺少定义和防重拦截不扣纠错额度，无关成功不清账。 |
| 原操作能否重发 | [停止策略](../../backend/services/agent/stop_policy.py)核对处理器、提交状态和业务结果。明确未提交才可按原策略判断能否修正。收到明确拒绝重试的回执后，即使另一个查询成功，也不能原样再发。已受理、待确认或写入未知时先核实原单。 |
| 其他操作能否继续 | [工具定义](../../backend/services/tools/spec.py)提供目标比较依据。[定时任务](../../backend/services/tools/definitions/task.py)的完整编号和短前缀可能指向同一对象，不能靠切换编号绕过防重。仅有名称或缺少编号不能证明目标独立。经核实的其他目标另验权限。单动作拒绝不撤销整体授权，取消、共享授权失效或硬预算耗尽时停止后续派发。 |

**定时列表与写入目标。** `manage_scheduled_task` 的 `list` 动作按实际读取策略禁用结果缓存。[任务列表](../../backend/services/scheduler/chat_task_manager.py)用任务编号、名称、状态、调度配置和运行次数等比较进展，忽略行顺序和轮询时间。宿主收到改口后重新观察进展和参数纠错，已发生的写入仍受保护。[文件恢复](../../backend/services/tools/definitions/file_sandbox.py)也区分已完成和待核目标。例如不同删除记录可能恢复到同一路径，待核时不能只凭编号不同放行。

**两种恢复入口。** 聊天中管理定时任务时，[Actor 控制器](../../backend/services/task_execution/controller.py)先核对原操作、当前身份、会话、资源范围及查询资格，再由[操作存储](../../backend/services/task_execution/operation_store.py)读取原单。[领域回执](../../backend/services/task_execution/scheduled_operations.py)须与原调用、目标、动作及版本匹配，才能据此推进操作状态。

[定时执行器](../../backend/services/agent/scheduled_task_agent.py)每次构造执行上下文，没有上述 Actor 原单凭证。同一请求恢复时，宿主记录可以保留待核操作、受阻调用和失败计数。旧记录中的普通列表查询失败不会生成待核写入。列表结果、模型消息、缓存和另一次操作成功都不能解除原单限制。没有可信终态时保留相关写入保护，允许按权限查询。模型未给出有效总结时，只按已有回执提示进度或说明尚无完整结论。

[通用循环回归测试](../../backend/tests/test_tool_loop_scope.py)覆盖正反序依赖、恢复后重复写入、并行尝试限额、停止后零派发和空回复。[进展与纠错对照](../../backend/tests/test_arch_loop_evidence.py)覆盖列表状态变化、重复轮询、转义、参数复用和混批耗尽。

### 受管 MCP 服务的管理、读写与交付边界

[组织管理与配置预览](TECH_受管MCP连接器.md)按实例、操作者、凭证和配置版本核对工具资料。定义审核只记录当前快照的批准范围。远端说明与注解不能授予权限。[请求目录](../../backend/services/tools/catalog.py)按本人有效授权、运维分别核准的读写范围与当前开关构建，仍受工具策略约束。模型只提供业务参数，派发与恢复均须复核授权，检查点不授予权限。原只读样例沿用独立入口。

模型可自主选用有资格的动作和修正参数。受管写入另需本人逐次确认，平台在发送前原子核准一次派发。[原操作](../../backend/services/task_execution/mcp_writes.py)绑定稳定编号，服务负责按该编号防重和提供原单状态。失联后只核原单。文件打开和渠道补投按原调用复核当前权限，渠道回执只证明该目标的投递状态。

### 通用工具确认与原决定查证

[聊天执行入口](../../backend/services/handlers/chat_tool_mixin.py)发出 `tool_confirm_request`，用服务端签发的 `tool_call_id` 标识本次确认，`expires_at` 给出截止时间。[WebSocket](../../backend/api/routes/ws.py) 按原会话、任务和确认编号核对。提交 `tool_confirm_response` 必须带布尔值 `approved`。丢回包时发 `tool_confirm_query`，不得携带决定或自动补发同意。

`tool_confirm_receipt` 的 `pending` 表示仍在等待，`expired` 表示已过期，`unconfirmed` 表示无法核实。只有 `recorded` 或 `conflict` 返回的 `approved` 才表明原决定。同值重投沿用记录，反向提交保留先前决定。超时与失联均不能推定用户拒绝。工具执行结果另查[业务状态](#工具结果与业务状态)。

- [Actor 确认](../../backend/services/tool_confirmation_receipts.py)在任务的 `delivery_context` 中暂存待答窗口。窗口绑定原任务、轮次、执行尝试、持有者和[调用参数及作用域](../../backend/services/tools/policy.py)的摘要。核对当前操作者、组织和会话归属后，按原号查 `conversation_control_events` 中的 `approval_result`。已消费或任务结束仍可查原决定。只有持有效租约的原执行方能在期限内消费一次，续接任务不能继承批准。
- [非 Actor 等待](../../backend/services/websocket_manager.py)只认本进程仍在等待的同一请求。旧客户端缺少任务或会话编号时，仅可由已绑定的本地等待方补齐。等待方消失后无法核实，不能用本地决定替代 Actor 事件。

[工具运行时](../../backend/services/tools/runtime.py)只允许原在途尝试使用批准。确认后刷新权限失败且尚未预占时，同号重试仍需重新确认。[执行服务](../../backend/services/tools/execution.py)预占后只保留调用绑定用于去重，同号同参不可再弹窗或重复派发。查询旧批准不能重新授权。

无需新增迁移。切换版本前先处理在途确认，保留原事件，避免新旧服务混用同一批未决请求。回退后若无法查证，停止相应操作并核对原业务记录。

### 确认弹窗与断线恢复

[确认队列](../../frontend/src/contexts/toolConfirmationQueue.ts)按用户和组织隔离，以会话、任务和确认编号区分并发请求。[弹窗](../../frontend/src/components/chat/modals/ToolConfirmModal.tsx)可切换请求，按[脱敏规则](../../frontend/src/utils/confirmationDisplay.ts)展示全部参数项，账号和 `connection_id` 遮蔽显示。按服务端截止时间解除等待，包括未展示的请求。到期不发送拒绝，迟到的有效回执仍可核对原决定。

同意和拒绝发送失败时保留选择，明确未送出才允许用户在有效期内重新选择。已发送但缺回执时只查原号，重连也不补发决定。当前标签页的 `sessionStorage` 仅保存三个编号和截止时间，刷新后仅供查询。存储不可用时只保留内存队列。[连接层](../../frontend/src/hooks/useWebSocket.ts)核对当前用户、组织与本地存储的身份，令牌能读出 `sub` 时还须与当前用户一致。身份失配或切换账号、组织时，关闭旧连接并清除待订阅项和原队列的恢复索引。服务端仍负责鉴权。

### 定时任务表单提交与断线核对

[表单](../../frontend/src/components/chat/message/useFormReceipt.ts)提交或取消未发出时保留当前页面的输入。发送后结果不明，等待 `form_submit_result`，超时、重连或手动核对时读取原消息，不自动重投。[回执处理](../../frontend/src/contexts/formReceipts.ts)按原会话、消息和表单定位，迟到的失败不能覆盖已提交或已取消的结果。

[服务端](../../backend/services/scheduler/chat_form_receipts.py)在认证组织内核对当前权限、本人会话和原助手消息中的唯一表单，按原表单限定可编辑字段、更新目标和提交模式。仅 `open` 可首次提交或取消。先锁定原消息转入 `submitting`，再按原表单键核对变更单或下一张表单。`submitted` 只说明本步已提交，任务是否生效另查变更单。[原有直接提交](../../backend/services/scheduler/chat_task_manager.py)仍须原表单允许、开关开启且通过业务政策。普通提案不附带批准。

若变更单已生成但回写中断，[单条消息 GET](../../backend/services/message_service.py)仅在原创建或更新表单仍为 `submitting`、无变更单引用和后续表单，且原单键、创建人、操作及更新目标均吻合时，在响应中展示已提交和原单号。读取不改库，证据不足继续待核。不得从最近一笔变更或相似参数推断关联。

[独立提交接口](../../backend/api/routes/scheduled_tasks.py)使用独立请求号。旧客户端携聊天引用的普通提交应改走原表单 WebSocket。独立提交与[通用恢复](../../backend/api/routes/change_sets.py)均拒绝 `chat-form:` 和 `chat-replan:` 专用键。带完整聊天引用的显式重规划只接受已冲突、过期或被拒的原单，核对版本、目标和原快照，缺失的原引用经核实后在锁内补挂。按当前权限重新绑定选择，只生成新提案，不复用旧执行计划、策略或批准。

**迁移 401**　先停表单写入并核对列类型及函数定义。`401_chat_form_jsonb.sql` 只修正 247 的状态转换和 250 的变更单关联在 JSONB 列上的写入，保留 TEXT 路径和原数据。用隔离库验证并发提交、关联重试及跨组织拒绝。回退脚本 `rollback/401_chat_form_jsonb_rollback.sql` 恢复原函数，JSONB 库会重现旧写入错误，保持相关写入暂停。

### 运行中追加与撤回

聊天运行时，输入框的「追加」与回车共用[提交入口](../../frontend/src/components/chat/input/useInputSubmission.ts)，暂停独立。文字和已上传的工作区附件作为一个命令发送。无法定位任务、附件不完整、窗口关闭或不支持追加的输入应保留原稿并提示，不自动创建普通消息。追加内容不能替代正式审批、扩大费用授权或撤销已发生的操作。

- [追加命令](../../frontend/src/components/chat/input/useSteerCommand.ts)按会话、任务、草稿和 `request_id` 关联。同一条重投沿用原身份，用户独立提交的两条同文要求各有编号。超时后再次核对只读原回执，原操作未处理时保留草稿，重新发起须由用户明确操作。
- [近期记录](../../frontend/src/components/chat/message/SteerReceipts.tsx)从 `GET /tasks/steer/receipts` 按 `conversation_id` 查询，可加 `request_id` 精查。[服务端](../../backend/services/task_execution/steer_receipts.py)按当前用户、组织、会话和原任务核验事件。入队只证明已收件。安全点保存的同一事件有送达证据时才显示已送达，处理游标证明该轮已处理时才显示已处理。已处理仍须分别核对业务结果。窗口结束时有明确未处理证据才显示未处理。
- 同一编号重投时，[WS 入口](../../backend/api/routes/ws.py)核对原任务、原内容与附件，不能把原编号用于另一条要求。若原请求被识别为任务控制，按编号查询得到的 `control_accepted` 只证明控制已受理，结果仍按[控制回执](TECH_用户中断与恢复机制.md#聊天任务控制)核对。
- 只有服务端返回 `can_withdraw` 才显示撤回。[撤回接口](../../backend/api/routes/task_steer.py) `POST /tasks/steer/withdraw` 核对 `conversation_id`、`task_id`、`request_id` 和 `event_id`。在支持原子捕获的任务上，依次锁定任务、检查点和事件，仍未捕获的待处理命令才可转为 `ignored`。原编号保留。若[安全点](../../backend/services/conversation_turn_runtime.py)已捕获，则不能撤回，按实际状态读回。撤回成功后即使工作进程先前读到了命令也不能让它改变原请求。

### 用户改口与已执行回执

同一轮中，先按原调用编号核对工具名和执行结果，再按提议顺序交给模型。新要求影响接下来做什么。已完成的成果只能证明原操作发生过，是否仍适用要结合用户最新要求和当前权限判断。停止、改参、改口都不能证明外部操作已撤销。

- [聊天引擎](../../backend/services/handlers/chat/execution_engine.py)在普通派发前固定本批调用顺序，分别核对处理器返回和含拒绝、复用项的整批回执。[配对检查](../../backend/services/handlers/chat/tool_loop.py)拒绝缺失、重复、异名或多余的返回。遇到异常先核对原操作，不能整批重发。修订、审批和未发提议仍由[逐项决策](../../backend/services/task_execution/pending_batch.py)处理。
- 整批已返回时，聊天先写入真实回执，按工作区权限过滤，再检查取消。此时取消会将可见结果交给[中断保存](../../backend/services/handlers/interrupt_anchor.py)，不推进下一步。正常路径继续核验原单，在安全点接收补充消息。消息进入收件箱、完成投递和模型读取是三个不同阶段。
- [通用工具循环](../../backend/services/agent/tool_loop_executor.py)在派发前复核已有的改口信号。只把确实未发的项记作未派发。并行项已经返回时保留查空、部分、拒绝、等待、未知和完成等原始事实，配齐回执后再放入用户原话。若并行组中断，只为已经返回的项保留本轮记录、产物并尝试审计，继续抛出中断，不向模型追加半批消息。若已读取补充后产物收集或审计异常，当前上下文保留原话和核对原单的提示，不覆盖后来到达的补充。审计落库仍走原有异步机制。
- 当前通用循环由定时任务创建，定时任务没有新增交互入口。通用循环的插话由测试注入，不能据此推断定时任务可以接受实时消息。聊天与通用循环分别见[改口及中断对照](../../backend/tests/test_independent_steer_28.py)，进程接回与授权见[聊天连续性测试](../../backend/tests/test_chat_execution_continuity.py)。

### 原结果恢复与复用

恢复时按原任务、轮次、调用编号和操作记录逐项对账。同名调用可以处在不同阶段。已经完成的只回看，等待、部分受理和未知只按原操作核实。超时、换租约、缓存未命中或读取被拒都不能证明原操作没有派发。模型决定下一步，恢复本身不新增业务派发或计费。

| 用途 | 应核对的事实 |
| --- | --- |
| 定位与回看 | [任务控制器](../../backend/services/task_execution/controller.py)的 `read_task_result` 不带 `artifact_id` 时只列调用编号、工具、调用状态及已有的完成时间，`status_scope=invocation_only`。有成果编号时按其来源读取或核验。写操作、视频、定时变更另查各自原单。 |
| 导入与继续使用 | [普通只读结果](../../backend/services/task_execution/native_results.py)导入、回看、复用及用于完成步骤时，核对当前主体、组织、工作区、会话、访问范围和工具准入，复核原调用、参数摘要、结果来源及产物内容。[策划核验](../../backend/services/task_execution/plan_fact_sources.py)和[图片资源绑定](../../backend/services/task_execution/image_resources.py)引用原结果也要按当前权限重查。[图片处理器](../../backend/services/handlers/image_handler.py)重新核验方案时使用当前读取权限，旧审核结论不能授予新访问权。缺少可信参数或已撤权时，不披露旧内容，不凭缓存补证。 |
| 历史与缓存 | [结果存储](../../backend/services/tools/result_payload.py)沿用 v1，核对执行字段、截断标记和回执类型。历史缺少状态时保留未知，损坏或未知版本不能作为成功证据。[工具摘要](../../backend/services/handlers/tool_digest.py)保留已有调用编号，文案相同仍按原记录区分空、部分、拒绝、等待和未知。[历史投影](../../backend/services/handlers/chat_context/history_outcomes.py)仅从未受限的结构化回执带入合规的来源标识、覆盖范围与截断标记。[缓存](../../backend/services/agent/tool_result_cache.py)排除表单、截断、部分覆盖和未决业务结果。有效查空仅对原查询范围成立。 |
| 文件可用性 | [重放检查](../../backend/services/tools/runtime_context.py)按当前工作区、读取权限和实际文件复核路径，核对文件引用的有效期和大小。文件失效或丢失时保留原生成事实，不重放文件，不触发补生成。 |

排查时对照[状态往返与混批](../../backend/tests/test_card27_independent.py)、[同一结果撤权前后](../../backend/tests/test_native_recheck_27.py)，再查现有领域凭证。调用成功、内容可用和已送达须分别有证据。

### 原单拒绝核证

[操作存储](../../backend/services/task_execution/operation_store.py)按当前调用和处理结果选择需要的领域凭证。图片和视频核明确未受理且无子任务或消息编号，沙盒核执行阶段，文件与 ERP 核原生登记，社交操作核关联调用及未派发凭证。缺证或矛盾不能认定明确拒绝，也不因此取得重发权限。[F063](../../backend/migrations/341_agent_task_operations.sql) 的 `agent_task_rejection_verified(jsonb,jsonb)` 在开始时复核旧拒绝、完成时核对本次拒绝，仍在原事务内验证。

主线已合并两条迁移历史，397–404 各有两份正向文件。旧链从 [397 恢复执行契约](../../backend/migrations/397_restore_stable_execution_contract.sql) 到 [404 详情摘要](../../backend/migrations/404_detail_runtime_summary.sql)，后并入的链从 [397 视频核证](../../backend/migrations/397_agent_task_video_rejection_evidence.sql) 到 [410 提交门禁](../../backend/migrations/410_change_set_commit_gate.sql)。按[迁移执行器](../../backend/scripts/migration_runner.py)核对完整文件名、摘要和账本，不能仅凭编号推断已执行或按文件名字典序交错执行两条链。本机开发入口须先核对模板与已验收历史，仅在已核实的全新开发库中依序构建。已有实例不自动补跑，不改名顶替或覆盖账本。正式发布按[受控入口](../development/APPROVED_DELIVERY.md)核验相对主线的迁移差异。

视频核证迁移保留原签名和权限，收紧 F063 调用的视频核证函数。未受理回执若同时携带任务或消息编号，不再通过该项核证。[回退脚本](../../backend/migrations/rollback/397_agent_task_video_rejection_evidence_rollback.sql)会恢复旧函数，也会撤销编号冲突检查。受控回退前先核在途原单和应用版本，不重发业务。用[数据库对照](../../backend/tests/test_task_execution_video_queue_postgres.py)验证前进、回退与旧回执。

### 宿主事件迁移与回退

视频核证迁移后接[迁移 398](../../backend/migrations/398_agent_task_host_events.sql)。核对完整文件名、内容摘要与安装账本。出现未核实的同号文件或函数定义与预期不符时保留现场，不能改名顶替。六个函数保持原签名、执行角色和权限，不新增表或改写历史检查点。

1. **先准备兼容读写的宿主。** 397 的读取函数未声明事件版本，写入仍沿用旧消息。新宿主可读取旧消息和结构化事件。升级前排空旧写入、核实消费者版本，避免读取和保存跨越迁移。发布与恢复仍走[受控入口](../development/APPROVED_DELIVERY.md)。
2. **再切换数据库契约。** 两个续接读取函数和用户接回来源返回 `host_event_version=1`。相应写入函数在原事务内核对历史前缀、角色、事件版本与来源。图片核真实发布和摘要，视频及定时核关联操作与原生回执，接回核真实输入消息和执行模式。末条系统消息正文为空，`_task_host_event` 只装核实过的事实。[宿主](../../backend/services/task_execution/host_events.py)在[恢复模型上下文](../../backend/services/handlers/chat/stream_setup.py)时渲染副本。未知版本、额外指令、来源或回执不符均不得据此推进。
3. **回退保留新事件读者。** 排空在途写入，按[398 回退脚本](../../backend/migrations/rollback/398_agent_task_host_events_rollback.sql)恢复六个旧定义。已保存的新事件仍在，运行中的应用必须继续支持其读取。若要再退应用，先确认没有依赖新事件的可恢复检查点。回退后复核原任务归属、事件消费和结果可读性，禁止重发补账。

验证见[宿主投影与旧消息](../../backend/tests/test_task_host_events.py)、[升降级、图片与接回](../../backend/tests/test_task_host_events_postgres.py)、[视频与定时回执](../../backend/tests/test_task_host_receipts_postgres.py)。

### 状态、交付和恢复

- **详情页组控制（403、404 候选）**　[公共调度](../../backend/services/background_jobs.py)按池限制本机新任务，数据库以当前运行批次、计划、租约、代次和累计预算约束规划认领、预约及新图片订单。组暂停和终止保留已获许可的原操作及其结算。跨窗口未决执行先对账。计划状态和历史摘要只用于展示与发现，不能替代执行许可。见[职责、计数和数据边界](TECH_详情页恢复与后台内存治理.md)及[切换与回退限制](../runbooks/detail-execution-containment.md)。

- **结构校验与稿件登记**　[采样记录](../../backend/services/task_execution/pending_batch.py)按实发定义检查撤回候选。[保存检查点](../../backend/services/task_execution/content_delivery.py)校验当时的公开参数并收集可修复字段。[执行入口](../../backend/services/handlers/chat/execution_engine.py)在异步边界后按当前定义重新检查，保留当前拒绝字段。已拒绝的提议没有可供登记的成功检查点，定义变宽也不能补办原登记。引用展开、原生输入、授权和服务直调仍各自核验。提议内复用 JSON 解码结果不构成结构或执行许可。技能排序、候选读取、激活和推荐反馈使用同一提议的严格解码结果，各自保留预算、目录、锁和反馈条件。图片纠错按当前调用独立核对保护字段，预留与回执不能以相同调用编号替代本次参数。
- **工具参数解码**　[严格解析](../../backend/services/tools/argument_validation.py)仅在同批提议的同一原始调用对象、工具名、调用编号和完整参数串均未改变时复用。观测保留原文字节数、摘要及错误位置，消费者获得独立的参数副本或重建的解析错误。解析结果不进入调用、日志或检查点。原生转换后按新调用对象重新解析，即便字节相同也不沿用转换前的结果。同一版本普通读取可复用已知严格解析事实，普通解析成功不能替代严格解析。声明仍逐次核对，改参、恢复与独立直调重新解析。每次仍按当前合同、权限、引用及执行条件核验。
- **闭合历史的工具事实**　[摘要](../../backend/services/handlers/tool_digest.py)只使用宿主步骤与本轮结构化回执。步骤返回不等于业务完成。按调用保留，重复编号无法唯一归属时不推断。旧摘要标为状态未知，已有明确步骤优先。新摘要不解析原始参数或工具正文，保留受理、部分、未知和未派发的区别，截断时显式标注。不展示步骤的未提供工具按宿主拒绝记未派发。仅本次工具发现明确返回 ok=true、status=no_match 时，摘要用 miss 表示“本次查找未匹配”，不推断全局能力、加载状态或权限。图片目录空页、托管和先决条件等仍按实际返回记录，不根据空数组推断。摘要不能授权、触发重试或替代审计。
- **当前附件**　[首发](../../backend/services/handlers/chat_context/attachments.py)和[补传](../../backend/services/task_execution/steer_attachments.py)提供附件引用、大小、尺寸和实际视觉输入等事实，由模型选择操作。首发缓存严格匹配工作区路径和源文件、派生表版本。检查点仅为派生信息附加指纹和生成区段边界，每次发送前按有效读取权限和工具重新核对，再移除内部标记。失效时只保留原始附件事实。旧版重放有原文和有序附件引用证明时才更新宿主区段，纯文本历史中的 XML 可能是用户示例，按原文保留。
- **工具进展和提前收尾**　[聊天循环](../../backend/services/handlers/chat/execution_engine.py)在原重复调用保护内保留最近六批单项探索或纯工具查找批次的摘要。多项工具查找按实际顺序逐项对应参数和回执。[进展判定](../../backend/services/handlers/chat/tool_progress.py)核对输入、权限范围、实际参数、资源版本和回执。相同结果可提示模型，只有同一调用或两项交替形成完整重复周期，且反馈后模型仍携带工具再次完成同一周期、未取得新证据，才结束重复探索。不同参数查空、局部拒绝和混合独立批保留改选机会。未能证明等价的探索沿用总预算。缺失或过期的文件授权仍按资源安全协议停止，可能产生副作用和结果未知的操作保留原保护。恢复时复核当前权限，旧停止原因不能独立触发收尾。提前结束与预算耗尽共用[无工具收尾](TECH_Agent停止策略产品化.md)。见[进展测试](../../backend/tests/test_tool_progress.py)。
- **空回复与补充输入（已实现）**　[聊天循环](../../backend/services/handlers/chat/execution_engine.py)优先核实等待、交付和任务状态。同一输入的普通空回复在预算内最多整理一次，预留收尾轮不重复合成，恢复整理时仍关闭函数与内置搜索。返回前在安全点接收补充，有预算按当前授权继续，否则保留并明示未处理。旧检查点按宿主消息格式、输入版本、采样位置、调用回执配对和纠错记录核实，无法区分先后的旧普通会话同文输入仅保留一次并只整理，防止重派。无正文时只报告状态，保留工具卡与已交付成果。见[聊天执行测试](../../backend/tests/test_chat_execution_engine.py)。
- **已实现**　[Skill 上下文](../../backend/services/skills/context.py)按本轮提供的工具和附件加载状态展示平台说明。恢复旧快照时更新平台展示，固定正文只保留一份。摘要不证明已读或授权。[定时任务循环](../../backend/services/agent/tool_loop_executor.py)保留原首轮工具策略，主动压缩和超限恢复均在原调用配对内归档旧工具大结果，保留用户任务、短回执与近期轮次。带文件产物、已受理或结果未知的结构化回执保留原模型可见内容，不从输出文字推断受理状态。压缩后仍超预算则停止。

- **已实现**　[轮次安全点](../../backend/services/conversation_turn_runtime.py) 接收控制命令并保存可恢复上下文。[用户控制](../../backend/services/task_execution/user_control.py) 与 [请求变更](../../backend/services/task_execution/requirement_changes.py) 分别处理任务控制和目标更新，排查追加要求后仍按旧目标执行时检查派发前的变更检查。[检查点](../../backend/services/replay_checkpoint_store.py)、[任务回放](../../backend/services/task_execution/replay.py) 和 [未完成批次](../../backend/services/task_execution/pending_batch.py) 配合恢复。先核对身份、执行权、请求版本与授权，再区分未派发、已受理、已完成、失败和结果不明。
- **部分实现**　[调用记录](../../backend/services/tool_invocation_store.py) 和 [原生调用生命周期](../../backend/services/task_execution/native_results.py) 在适用路径绑定任务、调用和输入，结合 [操作存储](../../backend/services/task_execution/operation_store.py) 核对领域回执。已受理先查原任务，状态不明先对账。不能假定所有外部动作都可自动重放或恰好执行一次。
- **部分实现**　[文字交付证据](../../backend/services/task_execution/delivery_evidence.py) 对照保存正文与原生稿件发布状态，两边均称完成也可能仍未确认。按 [稿件回执](../../backend/services/task_execution/content_delivery.py) 和 [完成条件](../../backend/services/task_execution/completion.py) 分别查应交付项、已存版本与图片进度。接入 `delivery_required` 的版本从当前请求投影核实交付要求，文字收尾不能代替图片执行。视频和文件还查 [聊天交付证据](../../backend/services/handlers/chat/content_tools.py) 的 `delivery_evidence`，区分受理与产物发布。[渠道送达](../../backend/services/conversation_delivery.py) 单独核实。计划勾选、模型自述和进度块都不能代替成果。
- **计划**　统一每次请求的能力和用法查询、跨工具结构化结果与错误影响范围、目标到交付证据的完整对应、跨渠道确认和投递对账、统一接入验收仍有缺口。不得把讨论方案或其他分支的提示清理当成本分支行为。新增能力先沿上述入口验证差距。

环境、数据与迁移入口见 [技术导航](TECH_ARCHITECTURE.md)。专题设计与历史证据按 [文档中心](../README.md) 查阅。
