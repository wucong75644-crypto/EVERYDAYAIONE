# 工具可见性与发现盘点

## 查找与浏览复核

下方历史矩阵中的 `file_analyze` 已从本候选移除。读表见[沙盒读取与完整性](TECH_有状态代码执行.md#表格读取与完整性)，原有读取权限不自动转换为代码执行权限。

排查“目录里能看到，为什么这轮不能调”时，先取同一请求、同一轮、同一次采样实际发送的工具定义和托管记录，再核当前权限、查找回执、检查点及下一次实发。职责和调用链见[从能力到真实调用](TECH_平台架构与职责边界.md#从能力到真实调用)。模型可直接使用已提供且获准的工具，不必先查目录。

| 要核对的现象 | 在隔离请求中如何复查 | 判据 |
| --- | --- | --- |
| 用途命中与精确名称不同 | 在 [查找入口](../../backend/services/handlers/chat/content_tools.py) 单传 `{"query":"file_search"}`，再单传用途。另将多动作工具收窄为只读 | 已提供工具按精确名称查到的动作取当轮实发与当前权限的交集。已审核的用途资料按可见动作正向匹配，不拼接不同动作。隐藏名称与不存在的名称不能借查找区分。前五项不代表完整目录。[排序反例](../../backend/tests/test_discovery_rank_21.py) · [动态动作](../../backend/tests/test_discovery_current_21.py) |
| 查到多个工具，但只有部分进入候选 | 对照[逐项分类](../../backend/services/handlers/chat/discovery.py)和调用前后的 `candidate_versions`。用途结果为 `mixed` 时逐项查看 `status` | 仅 `check_next_turn` 新登记候选。已提供、托管和缺前置项均不借本次查询加载。检查点缺定义摘要或版本改变时不能据此恢复。新候选须等后续轮次实际提供，才可按对应定义提议调用。[混合结果](../../backend/tests/test_discovery_items_22.py) · [恢复](../../backend/tests/test_discovery_loading_22.py) |
| 分类翻页是否改变后续能力 | 在 `find_available_tools` 单传 `{"mode":"browse"}`，从返回的 `categories` 选一个作为 `category`。续页保留原条件，将上一页的 `next_cursor` 原样作为 `cursor` 传回。另测混传 `query`、换分类和中途撤权 | 浏览的 `available` 仅表示可查找。稳定范围下无重漏，末页省略续页标识。冲突参数和越界游标拒绝，不自动重回首页。纯浏览前后候选及已加载集合不变，业务派发为零。业务列表另用各自翻页协议。[分页反例](../../backend/tests/test_catalog_browse.py) · [入口与检查点](../../backend/tests/test_catalog_lookup_23.py) |

**精确查询返回空列表**　在隔离请求中单传 `{"query":"web_search"}`。命中托管搜索可返回 `status=hosted` 和 `tools=[]`。复核[原调用与回执](../../backend/services/task_execution/control_hints.py)时，按同一助手批次的唯一调用编号找到发现请求，核对[严格解码](../../backend/services/tools/argument_validation.py)后的参数和[查询词](../../backend/services/handlers/chat/content_tools.py)。原查询只定位目标。只有当前仍允许查找且仍明确提供该托管能力，才能继续显示托管。已识别为该类回执，但编号冲突、查询参数重复、切换为本地或已撤权时，应只见历史状态和空列表。普通 `no_match`、用户正文和其他独立查询不受影响。

再做两组对照。将查找与本轮已提供、无依赖的合法读取交换顺序，核实[独立读取](../../backend/tests/test_discovery_batch_22.py)按原请求范围处理。随后撤权并重试，核实[历史候选](../../backend/tests/test_discovery_history_22.py)及[旧目录页](../../backend/tests/test_catalog_history_23.py)不会继续披露失权内容，原始回执仍可追溯。

## 按动作查用法

[工具定义](../../backend/services/tools/spec.py)分别声明使用前置条件、动作说明及可核单字段。目录仅按当轮定义和当前可见动作展示。例如[图片定义](../../backend/services/tools/definitions/media.py)声明稿件版本要求和查单字段。专属定义改变目录行为而公开参数未改时，维护者须同步更新 `catalog_revision`，使[旧候选版本](../../backend/services/handlers/chat/discovery.py)失效。版本匹配仍须复核当前权限。

通过 `find_available_tools` 传 `{"mode":"usage","tool":"manage_scheduled_task","action":"list"}` 查列表动作。无动作区分时省略 `action`，例如 `{"mode":"usage","tool":"web_search"}`。用法请求不能混传 `query`、`category` 或 `cursor`。对照[入口与历史测试](../../backend/tests/test_usage_entry_24.py)，核实仅查用法时业务调用为零，撤销动作后重试不再发送旧参数和案例。

- 先看 `status`。仅 `ready` 提供当前本地参数。`available` 表示可发现，`prerequisite` 表示尚有前置条件，`hosted` 表示由供应商托管。后者不提供本地调用样例。无权与不存在的请求核对 `error=unavailable`。
- 再看 `example_status`。顶层 `examples` 仅在相应状态为 `verified` 时提供[合成正反例](../../backend/services/tools/definitions/usage.py)。核对当前公开结构与隔离的原生参数校验，正例应通过，反例应被拒绝。验证不执行示例，也不能证明真实业务已完成。`missing` 时没有适用的顶层示例，不能照搬旧版本。托管工具标为 `hosted`。
- 对照[用法测试](../../backend/tests/test_catalog_usage_24.py)，把网页搜索反例中的 `q` 与正例的 `query` 对比，日期和来源应保持一致。文件检索用 `keyword`。反例的 `MODEL_TOOL_ARGUMENTS_INVALID` 和 `not_dispatched` 描述示例预期，不能据此对用户请求自动改参、重试或判定执行结果。

[按投放形状核对示例](../../backend/tests/test_checked_tool_examples.py)。Agent Reach 的 10 种动作分别按当前可用的单一动作查验，发帖和上传用合成账号与素材占位符。社交检索与知识发现、目录、搜索、正文、关联查询沿用工具版本核对。验证只覆盖参数结构与适用的原生输入约束，不验证外部账号、签名、知识条目存在或当前业务权限。不得照抄样例发起操作。

[控制工具用法](../../backend/services/handlers/chat/control_usage.py)只在当轮已投放且可见时核对，既不创建目录授权，也不增补动作。工作计划和稿件保存按当轮参数区分版本，修订示例必须替换为读取回执中的真实编号。不可用的合成样例、仅允许特定 Skill 编号或依赖既有资源的控制项仍按原有规则显示内嵌格式示例或 `missing`。不从候选中替模型选择真实账号、方法或处理目标。若 `example_status=verified`，验证范围仅限返回的 `examples.valid` 与 `examples.invalid` 这一对，不外推到参数定义内的其他示例。

图片复用、原图绑定和历史来源导入的正反例只验证合成参数。图片复用还核对嵌套生图参数。查询示例不触发读取、绑定、生成或计费。`respond_without_execution` 的原内嵌示例继续保留 `embedded` 状态，没有内嵌示例时为 `missing`。仅在本轮允许澄清且公开、原生参数检查均通过时，另附 `checked_pair`，其中的 `verified` 只适用于合成澄清示例。仅允许结束交付时不返回该配对，不从当前稿件复制引用构造正例。

**核对模型下一轮能看到什么**　在同一隔离会话中对照用法回执与下一次实际请求中对应调用编号的工具结果。用 [DashScope](../../backend/services/adapters/dashscope/chat_adapter.py) 做以下对照，逐次核实权限、实际工具定义和选择限制，不能只看开关或字符数。

| 前后两次提供的网页搜索 | 下一次请求中的旧用法 |
| --- | --- |
| 本地函数保持不变，权限和用法相同 | 保留 `ready` 及当前本地参数 |
| 同名托管搜索保持不变，权限和用法相同 | 保留 `status=hosted`、`example_status=hosted` 和托管说明，不含本地参数、调用样例 |
| 本地与托管互换、撤权、旧版本失效或无法复核 | 仅保留 `historical`，不能用另一种形态的说明代替旧页 |

切换可用隔离对照构造，不能据此推断会话已输出后会自动换模型。其他适配器须按各自的声明来源核对。例如 [KIE](../../backend/services/adapters/kie/chat_adapter.py) 的 `googleSearch` 与本地 `web_search` 可以并存，不能只凭搜索用途判定替换。

## 选稿生图与逐轮排查

先通过 `find_available_tools` 查询 `{"mode":"usage","tool":"generate_image"}`。[动态用法](../../backend/services/handlers/chat/media_usage.py)核对当轮投放的参数和实际解析器。短引用示例只用于说明格式，合成引用不可执行，示例中的选项不代表用户选择。执行时按用户要求从当前目录复制对应引用，不能跨轮沿用示例。对照[动态用法测试](../../backend/tests/test_dynamic_media_usage.py)。

| 用户要求 | 模型按当前定义提交 |
| --- | --- |
| 按第二稿原样出图 | 无需确认时只传所选稿件的 `content_source`。若为待确认稿、用户本条消息明确要求执行且投放了确认字段，同时按[逐项提议](../development/CONTENT_BLOCKS_PROTOCOL.md#展示与执行的边界)填写顶层 `confirmation_proposal`。若投放短引用，使用当轮 `content_ref` 和实际稿号 `item_index`。不混填 `draft`，顶层和引用内部均不传 `options`。后台按所选版本组装正文、素材和规格。 |
| 明确改变已有稿件规格 | 先核对已存规格和默认值。确有变化时，用 `save_task_text` 的 `base` 和 `updates` 更新规格，执行新回执所指版本。默认规格不变时无需另存。 |
| 独立创作一张新图 | 仅在本轮开放 `draft` 时使用。正文用 `draft.body` 或非空 `draft.blocks`，二选一。用户明确指定的规格放在 `draft.options`。 |
| 编辑所选图片或执行已有原生策划 | 单图编辑使用当轮 `image_ref` 和编辑指令。仅在投放原始定位字段时改用底图消息和从零起算的内容索引定位。只开放 `plan_source` 时，使用相应的真实策划条目。两个入口的参数不能互换。 |

核对[重新生成后的稿件归属](TECH_智能聊天单次授权与技能读取.md#重新生成回复后如何选稿)后，再对照[请求记录](../../backend/services/agent/observability/model_request.py)。私有检查点 `_model_wire_v1` 保留最近一轮的请求信息。单次工具定义超过 64 KiB 时省略完整定义，`schema_omitted=true` 不能据此判断工具未投放。`_model_wire_history_v1` 最多保留最近 24 条请求摘要，可按轮号核对协议、工具摘要、图片输入数量及生图参数结构。结构摘要限用白名单字段，不含用户正文、示例值或图片地址。用 `_model_responses_v1` 对照模型返回的调用，再查工具校验和实际受理回执。请求记录只能说明准备发送的内容，不能证明供应商已执行或图片已送达。见[协议测试](../../backend/tests/test_model_reasoning_contract.py)。

## 内部控制的参数与回执

[查用法](../../backend/services/handlers/chat/catalog_usage.py)须按精确工具名查询本轮实际提供的控制定义。例如 `{"mode":"usage","tool":"resume_task_execution"}` 只在本轮提供接回时可查。控制工具不带业务能力编号，也不接受动作筛选。参数定义内含示例时标记 `example_status=embedded`，示例在 `parameters.examples` 中。它们没有成对反例认证。缺少内嵌示例时标记 `missing`，此时仍须阅读描述和参数。不能将示例身份用作真实操作凭据。

| 模型意图 | 当前入口和约束 | 如何继续 |
| --- | --- | --- |
| 查找方法或工具 | `find_available_tools` 只读查询。按[目录与激活](../../backend/services/skills/runtime.py)核对 `activate_skill`、`deactivate_skill` 与 `read_skill_asset`。 | 同名方法使用目录内稳定标识。冲突时核对现有绑定，不能自动替换固定方法。资源以实际读取回执为准。 |
| 查看上下文、澄清目标 | `read_conversation_text`、`list_conversation_images` 定位历史。按本次投放使用 `resolve_request_target`、`respond_without_execution`。 | [澄清或解释](../../backend/services/task_execution/request_resolution.py)会立即结束本轮，不能用作进度通知或行动预告。信息已足够时直接调用业务工具。读取不转移执行权。多个可接回任务要按稿件和版本定位，接回也不授权重发。 |
| 规划、修订与登记 | [直接聊天](../../backend/services/task_execution/direct_loop.py)可用 `resume_task_execution` 接回原任务，`update_task_plan` 记录进度，`save_task_text` 登记稿件。[分步模式](../../backend/services/task_execution/model_bridge.py)另有 `start_task_execution`、`propose_task_revision`、`review_task_plan`、`complete_task_step`。 | 两个模式中同名计划和保存调用可有不同的参数结构。计划不批准执行，登记不等于完成所有交付。保存失败查[纠错与停用入口](../development/CONTENT_BLOCKS_PROTOCOL.md#保存纠错与旧入口)。 |
| 定位或复用已有材料 | `find_task_text` 返回候选，`read_task_text` 核对当前稿件。分步模式可有 `reuse_task_text`、`reuse_task_image`、`import_task_source`、`bind_task_image_sources`。 | 列表截断或覆盖未知时不得认定唯一。跨任务复制实际来源标识和版本，不能拿历史候选编号直接读当前稿件。绑定图片不触发生图。 |
| 核对原结果 | 代码、定时、其他受支持写操作分别以 `operation_id` 查 `read_task_code_result`、`read_task_scheduled_result`、`read_task_write_result`。已登记成果以 `artifact_id` 查 `read_task_result`。 | 图片受理状态用本轮可见的 `read_conversation_text` 的 `image_task_status` 传原受理 `task_id`。操作编号、受理编号、工具调用编号与成果编号不可混用。 |
| 分步导入 | [控制器](../../backend/services/task_execution/controller.py)按当前身份和版本提供 `import_task_result`、`import_task_code_result`、`import_task_receipt`。 | 对照原生操作和可用产物，代码文件只用原返回的索引。直接模式由宿主自动登记已核实回执，不再手动导入。未知写入不能重复提交。 |

复核时比较同一轮实际定义、原错误回执和下一次出站消息。切换模式、输入版本或权限后，不能沿用前一轮的查询结果。

## 核对历史工具回执

用户问“刚才第二次为什么失败”时，先区分消息与步骤。[历史投影](../../backend/services/handlers/chat_context/history_outcomes.py)从公开的已结束步骤生成摘要，按工具名和调用编号唯一匹配宿主记录。消息时间按北京时间展示，缺失时不推断日期。每条消息的 `step_index` 从 1 重新计数。相邻两轮都用了同一工具时，分轮说明或澄清指代。

当轮实际提供 [read_conversation_text](../../backend/services/handlers/chat/content_tools.py) 时，模型可按需核实更多步骤。

1. 传 `{"list_tool_steps":true}`，从最近 8 条闭合消息中列出助手消息，每条最多 4 步。按 `context_revision` 降序排列，`recency_rank=1` 表示查询范围内最近的助手消息，仍需核实用户所指。查询先校验来源权限、任务操作者、组织和会话，只取任务冻结版本及之前的已完成消息。
2. 指定原助手消息的 `message_id` 后仍受同一权限和版本约束，每页最多 20 步。单条查询无法判断该消息是否最近。需要续页时保留该编号和 `list_tool_steps=true`，把 `next_step_offset` 原值传给 `step_offset`。不混传图片列表或文本匹配参数。每组 `overview.total` 和 `overview.counts` 统计该消息全部可见已结束步骤及其状态分布，`steps` 只列本页明细。受限结果按未知处理。
3. 核对 `state`、`business_status` 及可见的覆盖范围和[纠正关联](TECH_平台架构与职责边界.md#工具结果与业务状态)。`returned` 仅表示调用返回。标准派发前校验失败可见未启动状态与 `arguments` 类别，实际已运行的错误保留原业务事实。只采用受信公开错误类别，受限或无可靠分类时省略。查询不回放原参数、代码和原始输出，不授予资源权限，也不重新执行。

**投放复核。** 在同一请求分别查实际工具定义中的查询参数、查询回执、下一次发给模型的工具输出和页面公开步骤。历史摘要或页面可见不能单独证明模型收到了完整回执。用[历史查询测试](../../backend/tests/test_history_tool_receipts.py)复核跨消息、重复编号、受限内容、分页与越界访问。

## 按公开错误查恢复案例

例如网页搜索收到参数错误，模型可以直接核对当前定义，也可以向 `find_available_tools` 传 `{"mode":"recovery","tool":"web_search","error_code":"MODEL_TOOL_ARGUMENTS_INVALID"}`。有动作时带原 `action`，同码有多笔时可带宿主回传的原调用 `call_id`。不混传查找、分类或分页条件，不接受自报的提交状态。

1. **核实原调用。** [入口](../../backend/tests/test_recovery_entry_25.py)按当前可见范围提供说明。无权和不存在的工具或动作统一返回 `unavailable`。核对 `matched`，只有当前输入的宿主回执唯一匹配且定义仍适用，才可据此说明原调用状态。缺少证据、调用标识重复、版本变化或没有对应公开错误时，不从案例推断业务结果。
2. **区分状态和示例。** 对照[恢复案例测试](../../backend/tests/test_recovery_guide_25.py)。`submission_state` 描述已关联的调用，`example_status=verified` 仅表示有适用的合成示例。网页搜索误传 `q` 时核对实际错误字段、未派发事实和当前参数，保留日期与来源。已停止纠错或次数耗尽时不提供改参例。无匹配示例不代表用户需要重述需求。

   [恢复匹配](../../backend/services/tools/definitions/recovery.py)只从当前已校验的成对示例选择，核对错误字段与原调用顶层字段集合。仅有唯一且适用的最具体示例时返回。文件搜索误传 `query` 应改用 `keyword`，原来没有的目录、格式筛选不能从示例引入。传错 `path` 类型时保留原路径。没有匹配时回到当前参数定义和原错误，不把查例当作重试授权。
3. **对照处理器和业务状态。** [ToolResult.recovery_code](../../backend/services/tools/result.py) 优先取错误标识。部分完成（`partial`）有公开反馈表认可的 `public_error_code` 时才据此提供查询标识。定时任务变更即使处理器成功返回，变更单仍在 `awaiting_approval` 时，面向模型的回执包含 `[TOOL_CONFIRMATION_REQUIRED outcome=confirmation_required]`。聊天在变更卡处停轮，等待原审批，不因此追加模型请求。处理器已运行且[业务事实](TECH_平台架构与职责边界.md#工具结果与业务状态)确认业务未派发时，保留两项事实，不套用派发前的参数修正例。若同时出现图片任务编号和未派发标记，则按未知处理。
4. **核对已有影响。** 受理未知时核实是否接单，最终结果未知时核实执行结果，部分完成时保留已完成项。例如生图调用须在当前会话、组织和操作者范围内唯一对应当前任务已登记的图片任务，且本轮实际提供 `read_conversation_text` 的 `image_task_status` 时，才提示该途径。没有可核实的查单途径就说明限制。查例本身不查询原单、不提交任务，也不提供重发授权。

**复核旧案例**　保留同一输入、主体和错误回执，再分别更换输入、撤回动作或将原本地搜索切为托管。按查例请求编号核对[宿主记录](../../backend/services/handlers/chat/catalog_recovery.py)、页面摘要和当次用法版本。失效页只保留历史标记，不从聊天文本补建原错误，也不触发重发。

<!-- docs:history -->
## 历史投影与设计依据

2026-11-13 · 本地代码基线 cf0c1625。逐项表由现有 ToolSpec、Registry、ToolPolicy 和聊天 prepare_tool_turn 生成。使用隔离的合成账号、显式功能开关和内存参数，未访问生产、未调用模型或业务工具。✓ 表示在该场景的注册工具投影中有真实参数定义。后续主循环仍能因知识直答、任务阶段、Skill 协议及恢复状态缩小投影。本表不代表生产账号的实时清单。

- 个人/组织/频道使用相同测试开关。组织询问与自动的工具名单在此场景相同，实际确认规则分别判断。
- 知识场景为组织上下文，带已引用知识和自动发现标记。知识直答分支仍可将工具置空。
- 主图 Skill 使用仓库 v4 的三个工具声明模拟激活后投影。假设 Skill 上限额外加入视频工具，仅用于证实可注入性。
- ERP 域探索上界通过向现有解析器喂入全部 ERP 工具名，再运行权限投影获得。没有调用 ERP 搜索，也不等同于线上主 ERP Agent 的模型请求或业务权限。当前主 ERP Agent 由主聊天的 erp_agent 进入，模型提取部门和语义参数，部门适配器按 doc_type/action 路由。主聊天模型不接收各部门 ERP 函数定义。
- 预检上界将已登记工具作为输入上限并由 Registry/Policy 过滤。定时示例快照只批准 erp_agent、file_search、code_execute。实际定时名单取决于任务快照、Skill 固定版本和运行时权限。
- 独立图片、视频入口由宿主选择原生生成流程，无通用工具目录供生成模型选择。媒体 Skill 的文本处理调用使用空 tools。电商专用规划入口按已有工作流提供领域结构，单独保留。
- 表外控制工具由执行循环按状态提供。范围见[内部控制的参数与回执](#内部控制的参数与回执)。供应商内置搜索通过模型适配器独立配置。

## 逐项矩阵

| 工具 | 域 / 公开级别 | 个人自动 | 组织自动 | 组织询问 | 组织计划 | 频道 | 知识场景 | 假设 Skill 上限投影 | 主图 Skill 工具投影 | ERP 域探索上界 | 预检上界 | 定时示例 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `agent_reach` | general / public | ✓ | ✓ | ✓ | — | ✓ | ✓ | — | — | — | ✓ | — |
| `code_execute` | shared / public | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | — | — | — | ✓ | ✓ |
| `erp_aftersales_query` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `erp_agent` | general / public | ✓ | ✓ | ✓ | — | ✓ | ✓ | — | — | — | ✓ | ✓ |
| `erp_analyze` | general / public | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | — | — | — | ✓ | — |
| `erp_api_search` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `erp_execute` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `erp_info_query` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `erp_product_query` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `erp_purchase_query` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `erp_taobao_query` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `erp_trade_query` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `erp_warehouse_query` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `fetch_all_pages` | erp / legacy_internal | — | — | — | — | — | — | — | — | — | — | — |
| `file_analyze` | general / public | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | — | — | — | ✓ | — |
| `file_delete` | general / public | ✓ | ✓ | ✓ | — | ✓ | ✓ | — | — | — | — | — |
| `file_search` | general / public | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | — | — | — | ✓ | ✓ |
| `generate_image` | general / public | ✓ | ✓ | ✓ | — | — | ✓ | ✓ | ✓ | — | — | — |
| `generate_video` | general / public | — | — | — | — | — | — | ✓ | — | — | — | — |
| `get_conversation_context` | general / public | — | — | — | — | — | — | ✓ | ✓ | — | — | — |
| `get_personal_skill_for_edit` | general / public | ✓ | ✓ | ✓ | — | — | ✓ | — | — | — | — | — |
| `image_agent` | general / legacy_internal | — | — | — | — | — | — | — | — | — | — | — |
| `knowledge_discover` | general / public | — | — | — | — | — | ✓ | — | — | — | — | — |
| `knowledge_follow_reference` | general / public | — | — | — | — | — | ✓ | — | — | — | — | — |
| `knowledge_outline` | general / public | — | — | — | — | — | ✓ | — | — | — | — | — |
| `knowledge_read` | general / public | — | — | — | — | — | ✓ | — | — | — | — | — |
| `knowledge_search` | general / public | — | — | — | — | — | ✓ | — | — | — | — | — |
| `list_personal_skills_for_edit` | general / public | ✓ | ✓ | ✓ | — | — | ✓ | — | — | — | — | — |
| `local_compare_stats` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `local_data` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `local_platform_map_query` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `local_product_identify` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `local_product_stats` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `local_shop_list` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `local_stock_query` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `local_supplier_list` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `local_warehouse_list` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `manage_scheduled_task` | general / public | — | ✓ | ✓ | ✓ | — | ✓ | — | — | — | — | — |
| `mcp_test_lookup` | general / public | — | — | — | — | — | — | — | — | — | — | — |
| `plan_ecommerce_images` | general / public | — | — | — | — | — | — | ✓ | ✓ | — | — | — |
| `prepare_skill_draft` | general / public | ✓ | ✓ | ✓ | — | — | ✓ | — | — | — | — | — |
| `restore_file` | general / public | ✓ | ✓ | ✓ | — | ✓ | ✓ | — | — | — | — | — |
| `search_knowledge` | general / legacy_internal | — | — | — | — | — | — | — | — | — | — | — |
| `social_crawler` | general / public | ✓ | ✓ | ✓ | — | ✓ | ✓ | — | — | — | ✓ | — |
| `trigger_erp_sync` | erp / public | — | — | — | — | — | — | — | — | ✓ | — | — |
| `web_search` | general / public | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | — | — | — | ✓ | — |

## 走查与缺口

| 场景 | 实际本地路径 | 结论 |
|---|---|---|
| 按刚改的第二项做文件 | 文件搜索、分析和沙盒代码已在组织自动场景提供。目录没有专用 Word 导出工具。 | 补通用来源后可评估使用现有沙盒的文档交付能力。工具发现不能生成尚未注册的能力。 |
| 上传参考图，请求普通出图或明确选服务器主图策划 | 普通聊天看到 generate_image。仓库主图 Skill 的上限投影提供 generate_image、get_conversation_context、plan_ecommerce_images。 | 服务器策划已有 Skill 路径。保留方法与业务前置条件，单独显示 schema 也不能替代它。 |
| 把上一轮的第二项做成视频 | generate_video 注册且在合成组织自动上下文通过名字级权限，基础聊天没有其定义。假设 Skill 上限可披露它。现有 ERP 搜索解析也不会返回它。 | 无 Skill 的通用聊天存在明确的发现缺口。独立视频入口仍有自身执行路径。 |
| 读取旧回复或原参考图 | get_conversation_context 在异步图片开关打开时是公开定义。已有主图/图片编排 Skill 可带入。该工具已有按固定历史边界查找、text_exact 精确选择和 source_prompt 绑定。 | 一般聊天缺少通用发现路径。复用精确读取逻辑时需把通用消息引用与图片专用资源定位、字段和开关拆开核对。 |
| 查询 ERP 订单 | 主模型看到 erp_agent、erp_analyze。ERP 直接工具在主模型域过滤，合成 ERP 搜索结果在 general 域解析为空。 | 域隔离按现有架构工作。保留业务查询的部门和能力路由。 |
| 创建定时任务、再执行 | 组织交互可见 manage_scheduled_task。运行时只展示批准快照中的工具，示例得出三个。 | 自然语言可提出任务，定时执行沿已确认范围。 |

知识工具有引用或场景注入路径。Skill 创作工具有功能开关和交互入口路径。内部兼容工具、未开启的 MCP 测试能力及被现有规则拒绝的工具按各自边界处理。ERP 域探索上界出现 erp_execute 只证明名字级投影，写操作仍由调用级策略约束。

本地定向回归 603 项通过，覆盖工具政策、主图路由与定时 Skill 快照。上述场景是代码投影模拟。生产开关、实际分配的 Skill、供应商最终请求及真实模型选法待后续核验。

## 对架构的补充

先把 generate_video 和旧内容读取作为通用发现验收样本。前者验证能力查找与执行，后者验证准确回读来源。再用现有文件能力验证同一来源跨域复用。发现入口从当前策略可见的候选集取数，再应用最终主循环的阶段约束。成功匹配后按轮披露原始完整定义。业务适配器、审批与恢复仍走原链。普通聊天可以在发现层直接回答无可用能力，模型无需猜测函数名。主图策划需沿现有方法路径核实，定时和预检保持快照边界。
