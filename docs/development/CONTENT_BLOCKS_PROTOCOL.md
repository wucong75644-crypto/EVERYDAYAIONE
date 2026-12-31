# 通用方案与板块成果协议

本页说明通用成果存储、编辑与执行。先核对 [宿主与任务协议](../document/TECH_平台架构与职责边界.md)，再查 [内容对象](../../backend/services/task_execution/content_objects.py)、[模型参数](../../backend/services/task_execution/content_block_contract.py) 与 [组装规则](../../backend/services/task_execution/content_blocks.py)。旧正文快路径和 prompt_items 双入口已退出当前设计。

## 保存纠错与旧入口

新稿、修改、基于旧稿另创均使用当轮 `save_task_text` 定义。修改沿用可核对的基稿和版本，另创不覆盖原件。模型按实际展示的方案数登记，未绑定明确数量时不能由自然语言猜定数量。保存已提交与用户要求是否全部满足分别核对。

[保存纠错](../../backend/services/task_execution/content_objects.py)将当前输入版本、最近处理的调用编号、失败调用编号和停止状态保存在原检查点 `_content_repair_budget_v1`。普通失败累计三次停止，稿件冲突时累计两次停止。同编号失败不重复计数，成功清除失败状态，输入修订后按新版本重新核对。Web 和企微压缩历史不恢复额度。检查点不重复保存正文或内部异常。参数允许修正时只按当前回执给出的路径修补，回执不明时核原记录。

[聊天执行入口](../../backend/services/handlers/chat/execution_engine.py)不再执行或恢复 `save_task_image_plan`。遇到旧名返回 `CONTENT_SAVE_PATH_RETIRED`，不转为新请求，不自动补存。同批其他新调用未派发，历史恢复中的同批其他操作保持未知，按原单查证，不能重放。原有可读成果与普通历史任务接回不受此项退役影响。

## 目标和边界

沿用 `save_task_text`、Artifact、proposal journal 和原提交检查点。模型在一次创作中按 Skill 完整写出多个方案及板块，后台确定性组装；不再按中文标题识别章节，也不再追加模型调用整理。会话上下文、图片供应商 HTTP、媒体队列与计费不迁移。原服务器电商策划的事实、连续性及 `plan_source` 保持原生结构。

存储形态为 document → items（方案）→ blocks（板块）。每个方案及板块有宿主分配的稳定 ID；每个不可变 Artifact 对应一个文档 revision。新格式以板块 text 为完整可见内容的唯一权威源；可选 title 仅用于索引。旧格式仍按原标题拼接规则读取，正文不另存第二份。`shared_blocks` 只用于整组共同要求，限制作用范围的要求放各方案自己的 blocks。产品实际尺寸、主体占比、光效、构图和负面限制保留在 text；输出比例、清晰度等工具规格放 options，素材放 materials。新建图片稿时，只将用户明确指定的输出比例、像素或清晰度填入各稿的 `options`，不写进展示正文或生图提示词，未指定项留给后台确定默认值。不对自由文字做猜测删除。

## 从提案到登记

排查时先核对实际发给模型的工具、回复格式和保存提案的来源。用户提到“方案”或约定三项，都不足以判断走了哪条路径。

- 普通对话由模型按当轮可用工具自主选择是否使用 `save_task_text`、`read_conversation_text`。例如跨稿修订第二项时，用 `read_conversation_text` 读取目标项。[任务控制器](../../backend/services/task_execution/controller.py)另用 `read_task_text` 按 `artifact_id` 读取已存成果原文，普通对话不默认开放该工具。普通标记正文（MARKUP）中，模型显式提出的保存请求若被拒绝，仍可按[原有修参条件](../../backend/services/task_execution/save_parameter_repair.py)和剩余额度修正参数。
- 专业入口实际选用 `plan_ecommerce_images` 时，沿用原策划工具的输入、结果和版本规则。
- 宿主已绑定正文创作、模型支持结构化回复且无需额外 Skill 工具时，首次创作才可进入[严格正文的澄清与登记](#严格正文的澄清与登记)。续写和修参不切换到此协议。

新建多稿时，若末项结构无效且未展示、其后仅余错误闭合符，前面完整条目通过当轮定义校验且逐字匹配公开预览，可复用续写机制。此时模型仅提交顶层 `continuation`（当轮提案引用）和 `items`（剩余条目数组）。平台只允许追加，冻结条目的正文、版本、素材和规格均不可修改。合并结果须重新通过原校验，保存不等于获准执行。

保存参数有语法错误时，历史中的无效参数仍以 null 表示。能冻结原稿时优先使用既有定向修参。没有冻结修参时，反馈说明原参数不可见。仅同任务、同轮、同输入版本和同次工具交付的公开预览可作为 visible_prefix 返回，必须逐字保留此前缀。无预览的新建可按用户输入和可见素材重新完整提交。修订或要求逐字保留时必须核实来源与版本，缺失时请用户补充，禁止猜写。

同批提案中，原始调用对象、工具名、调用编号和完整参数串均未改变时，可复用[严格参数解码](../../backend/services/tools/argument_validation.py)结果。参数变化或从持久记录恢复时按对应版本重新解析。解码成功不授予保存或执行权限。

**误带工作计划说明。** 新建完整文档只保存、交付已结束（`continue_execution=false`、`delivery_complete=true`），且仅多出一个工作计划可选的非执行字符串说明、去掉后其余参数有效时，[修参机制](../../backend/services/task_execution/save_parameter_repair.py)冻结原稿。模型确认该说明多余后，须用当前 `proposal_ref` 和 `remove` 补丁显式移除回执指定的顶层字段。平台不自动删除，不重写正文，不扩大授权，不接着执行。此规则不适用于修订、从回复取稿、半稿续写或任意未知字段。

**逐稿核对素材。** 两稿都要用当前商品图时，模型应核对两稿的执行输入。若当轮定义允许整组共用原图，可按 `shared_input` 约定提交一次。逐稿指定时，在各自的 `document.items[].materials` 复制当前目录中的真实引用，用于生成的图片标为 `input`。只给第一稿绑定素材不能证明第二稿也有该图。选第二稿时核对该稿及适用的共享输入，不能凭说明文字推定原图。

**新稿参数错层。** 以本轮实际提供的保存定义为准。若顶层声明了 `shared_input` 或 `method_skill_id`，模型却将有效值直接写在 `document` 下或放进 `document.items[i]`，且该层未声明此字段，则[修参机制](../../backend/services/task_execution/save_parameter_repair.py)核对同名值是否一致。原稿可冻结且其余错误均可修正时，回执提供错位路径、目标位置及原值。模型沿用原 `proposal_ref`，对每个错位路径显式提交 `remove`。仅当顶层缺少该字段时，才在同批补丁中用 `set` 写入一次原值。例如将 `/document/shared_input` 移到缺失的 `/shared_input`，需要同时提交这两项操作。平台校验映射和原文，不代填或改选方法。值冲突、引用失效、正文结构损坏时不走这条路径。参见[共享原图错层与反例](../../backend/tests/test_reference_prompts_v7.py)和[多方法绑定](../../backend/tests/test_multi_method_binding.py)。

**补丁错误定位。** 当 `oneOf` 没有分支通过，且必填常量能唯一定位分支时，[参数校验器](../../backend/services/tools/argument_validation.py)返回该分支内的错误位置。例如将 `options` 放在追加补丁外层时，错误指向 `$.continuation.patches[2].options`。补丁只接受当前定义允许的字段，逐稿规格放在相应方案内。无法唯一定位时保留组合错误。诊断不扩大可修改范围。

**修正块用途。** 当新稿定义要求每稿兼有 `display` 和 `input`，且唯一问题是某些稿件的所有块都标成同一种用途时，模型可按 `purpose_items` 的提示，仅对这些稿件中列出的 `purpose` 路径提交修正。稿号从 1 起算，块索引从 0 起算。正文、顺序、已符合要求的稿件及确认条件保持不变。修正后每稿仍须同时具备两种用途。

[暂存](../../backend/services/task_execution/content_delivery.py)按当次实际发给模型的参数定义核验。[登记前](../../backend/services/handlers/chat/execution_engine.py)跨过异步边界后重新核对当前定义。新增必填项未满足时返回当前缺失字段，不登记稿件。若暂存时已经拒绝，之后放宽定义也不能补办原登记。排查时对照[提案复用](../../backend/tests/test_proposal_arguments.py)和[定义切换测试](../../backend/tests/test_structure_boundaries.py)，同时检查公开参数、原生解析和最终成果目录。

## 严格正文的澄清与登记

仅当[聊天宿主](../../backend/services/handlers/chat/execution_engine.py)已选用结构化 Skill 回复时，才由 [SkillDraft](../../backend/services/task_execution/structured_skill_reply.py) 对这次响应作一次终判。流式文字只是预览。这一轮不向模型提供工具，响应必须正常结束（`stop`）且未夹带工具调用。普通文字和只读定时预览沿用原聊天路径。

- **澄清**　合法澄清不能混入正文或已显示的预览。宿主通过原有 `RESPOND` 回复，不登记稿件。
- **完整稿**　按本轮约定检查结构、项数和有效输入，逐字核对生成的 Markdown 与已显示的预览。通过后由宿主按采样时的输入版本生成保存提案，进入[保存流程](../../backend/services/task_execution/content_delivery.py)，以实际保存回执确认登记。修订已存稿时沿用原版本和目标项标识。
- **未完成**　空白、截断、夹带调用、缺项、无效内容或预览不一致时，不登记残稿，也不自动重新采样。已显示的预览保留为未完成内容。检查点记录失败阶段和可定位的项号、字段，不保存这次失败的原始 JSON。例如约定三项只收到两项时，提示缺少第 3 项。

宿主生成的严格保存提案被拒绝后，保留预览并说明未保存，不转入模型修参或重新采样。恢复同一输入时，核对任务、输入版本、预览、原提案和登记记录。仅可继续经核实的原提案。检查点证据冲突或已提交却查不到对应成果时，先停下核对原稿，避免重复保存。详见[终判测试](../../backend/tests/test_strict_outcome_30a.py)和[宿主恢复测试](../../backend/tests/test_host_30a.py)。

## 保存工具的模型合同

下文描述 `save_task_text` 分支。[结构化 Skill 回复](../../backend/services/task_execution/structured_skill_reply.py) 等路径有自己的输入形态，排查时以该轮最终提供的参数和回复格式为准。

**多方法新稿。** 本轮同时激活至少两个可用于生图稿件的方法，且保存定义允许 `text` 或 `document` 新稿时，[保存工具](../../backend/services/task_execution/content_objects.py)提供顶层 `method_skill_id` 枚举。模型可以参考多个方法，但须从枚举中选一个作为整组新稿的执行依据。[聊天入口](../../backend/services/handlers/chat/execution_engine.py)此时不切换到无法携带该选择的纯正文登记。平台按所选方法校验并保存绑定，不按加载顺序选取。单方法仍自动绑定。未提供该字段时省略，修订沿用原绑定，引用已有消息不附加当前创作方法。

**缺稿提示。** 当前目标已核实、需要交付新稿但仍缺稿时，[动作反馈](../../backend/services/task_execution/content_action.py)提示按本轮实发定义提交原稿。单段用 `text`，多稿用 `document.items`，提供方法枚举时同时选定本稿方法。普通选稿不追加批次确认。已有明确审稿或批准要求时保留等待条件，`confirmation` 不能用来批准执行。共享原图简化协议仍按[原有整组等待规则](../document/TECH_Skill聊天编辑.md#激活退出与定时执行)处理。

**修正选择。** 漏选或选到枚举外的方法时，只有[修参定义](../../backend/services/task_execution/save_parameter_repair.py)开放 `/method_skill_id` 才能按当前提案引用用 `set` 补选。除允许续写的情形外，须有正文摘要、展示内容与预览一致且响应未截断。修正其他参数不得更换有效选择。修参后仍须通过登记校验，保存本身不授权生图。见[多方法绑定测试](../../backend/tests/test_multi_method_binding.py)。

**多方法下的素材示例。** 有当前上传图且新稿工具提供 `document` 时，[工具说明](../../backend/services/handlers/chat/content_tools.py)保留单稿 `materials` 示例，即使整稿示例因方法待选而移除。示例不绑定图片或指定方法。选稿后才生图的方案也要在保存时逐稿填写所选原图引用、角色和用途。用于生成填 `input`，仅供分析填 `analysis`，只有已确认的共享素材可以继承。正文提及图片不能代替绑定。

**单张参考图新稿。** 当[本轮保存定义](../../backend/services/task_execution/content_block_contract.py)要求整组绑定原图时，顶层 `shared_input` 仍必填。每份方案保留 `display` 和 `input` 两种用途，保存后整组待确认，用户可按项选择。公共说明有需要才放在 `document.shared_blocks`，已有可见方案后不能通过续写在前面插入公共说明。

公开调用保留原工具名。Skill及用户要求决定内容、顺序和Markdown，JSON字段不是创作清单。未要求选择方法时，单段无分组文字可以直接提交 `{"text":"完整原文"}`，与document/base/message_source互斥；接收器只将它包装为一个无标题方案的一个无标题板块，不解析或拆分正文。新建的文档、方案及板块title均可省略；提供时为有效非空文字，公开输入不使用null。宿主仍分配稳定ID，目录可用“第N项”作为定位标签，但该标签不写回正文、不进入生图提示词。普通问答仍按原聊天路径回复。

shared_blocks、options、materials有实际需要才提交；字段说明明确缺省行为和执行影响。shared_blocks 展示一次，图片执行按下文的用途和选块规则处理。没有共享内容不创建它，不能让第二个方案引用第一个方案的局部板块。options复用实际工具输出规格Schema，拒绝配色、包装盒型等业务内容混入参数；视觉要求必须保留在text。新建与修订使用同一规格约束；文件/视频仍通过原适配器在实际调用时填写其工具参数。

公开调用保留原工具名；下例 ID 是说明结构的占位符，实际必须使用读取回执。

```json
{
  "document": {
    "title": "产品方案",
    "shared_blocks": [{"title": "共同要求", "text": "## 共同要求\n\n保持产品实际20×30cm的比例关系，禁止水印。"}],
    "items": [{
      "title": "方案一",
      "blocks": [
        {"title": "方案名称", "text": "# 方案一"},
        {"title": "视觉方向", "text": "## 视觉方向\n\n主体居中，占画面70%，柔和侧光。"},
        {"title": "完整提示词及限制", "text": "## 完整提示词及限制\n\n按 Skill 写全本方案内容，表格、代码块、换行和限制原样保存。"}
      ],
      "options": {"aspect_ratio": "3:4", "resolution": "1K"}
    }]
  },
  "continue_execution": false
}
```

新建不接受模型分配的 ID，当前公开 schema 不提供 body、display_prefix、notes 或固定章节字段。底层仍能读旧稿和回放旧调用，但当前 authoring schema 只有一套。旧 Skill 的 output_profile 可以继续用于方法职责及阶段限制，不能再决定正文格式；增加 `content-blocks-v1` 声明别名。

读取沿用 `read_conversation_text.content_source`：一个 plan_id、plan_ids 数组、block_ids 数组或 all_items，选择器不混用；也保留原 item_index。多方案按请求顺序返回。整方案读取带共享块；局部块读取标记partial；读取本身不改变执行选择。执行时仍须提供所选方案及block_ids，不能将一条局部读取回执当成完整方案。多个同方案板块合并为一个方案结果返回。返回身份、版本、块全文、规格、素材、组装正文 hash 和图片正文容量，不以目录摘要代替读取。

修订公开 updates 是平铺形式，内部仍通过原 native ItemUpdate 适配：

```json
{
  "base": {"content_ref": "当前读取回执", "revision": 1},
  "updates": [{
    "plan_id": "p_真实ID",
    "block_ops": [{"op": "replace", "block_id": "b_真实ID", "text": "该板块完整新正文"}]
  }],
  "continue_execution": false
}
```

replace 可以改 title/text，或用clear_title=true明确清除标题；不能同时提交title与clear_title。add只要求text，title与before_id可选；delete/move 指定 block_id，move 可选 before_id。只改规格时只提交 options，并保留原有未改规格。字段省略保留；null 不清空。方案标题同样以clear_title=true清除；修改整个方案标题须有完整方案读取证明，局部板块读取只授权修改读过的板块。修改共享板块使用 shared_block_ops，必须明确选择整组。

方案原编号不重排或删除。替换板块保留其 ID；新块宿主生成 ID；锚点只能引用操作开始前存在、且尚未删除的同方案板块。重复冲突、跨方案 ID、未知锚点、删除全部本地块一律整批拒绝。替换允许精确局部读取证明；增删移动必须读取所在方案顺序；共享同理。全部修改在候选副本上完成，成功后才发布。

## 展示与执行的边界

默认开启完整 Markdown 写入时，新稿由宿主标记 `document.text_format=markdown_complete_v1`，模型不填写该字段。新格式直接按共享块、方案及块的存档顺序拼接完整text；主标题用普通首块保存，副标题在对应text中，均由Skill和用户决定，不要求无标题内容新增章节。document/item/block.title不参与显示；索引晚到、改名或clear_title不改变正文和标题层级。可见标题修改必须编辑对应text。

图片执行以 `compile_input` 为准。正常新调用先校验当前版本。若所选方案自身有 `purpose=input`，可省略 `block_ids`，宿主会取该方案和共享区的全部 input 块。显式选择时必须与这组 ID 一致。没有这类方案标记的完整 Markdown 稿仍须显式选块。历史 `allow_old` 路径不套用新调用的自动补齐与集合等值规则。

无需确认的选稿生图只传 `content_source`。对于待确认项，仅当用户本条消息明确要求执行该项且当轮工具提供确认字段时，模型才一并在顶层填写 `confirmation_proposal`。原样复制当轮字段枚举中的唯一字符串，不能拼接消息编号或沿用过期引用。

[生图工具说明](../../backend/services/task_execution/item_confirmation.py)和[参数校验反馈](../../backend/services/tools/model_contracts.py)共用当轮顶层字段示例。独立选稿时，每个可单独选择的方案各占一个 item，同稿内的章节使用 blocks。示例只给出确认引用，调用时还须在同一级填写所选条目的 `content_source`。宿主仍须核对用户事件、稿件版本与待确认项，批次确认和授权限额照常生效。

显式选块只允许所选方案和同存档共享块，必须非空、无重复，不能含 `purpose=display`。按存档顺序组装，引用列表不重排正文。见 [展示块拒绝用例](../../backend/tests/test_structured_skill_reply.py)。普通问答仍走聊天文字路径。

缺少格式标记的v2/v3旧稿继续按原规则展示/执行，不能检测text中有没有“#”猜格式。旧稿修订继承原语义，不自动把全稿升级。旧格式标题仍由 title 生成，没有选块约束时组装全部共享内容；历史存档和执行hash不重写。

## 身份、流式与提交

proposal journal 读 v1/v2、写 v2，沿用原 key。记录 logical_delivery_id、proposal_id、调用摘要与提交后的 ID 目录；提案重放核验摘要。新建 ID 由宿主 proposal seed 和所在位置确定，同稿修复及恢复保持身份，同轮不同稿件使用不同交付 ID。原 call binding 仍校验同一 call ID 的参数不可变。修订保留 object_key、方案/块 ID，revision 增加；旧 base 并发写返回版本冲突。

`content_stream.PromptPreview` 按冻结的新建格式把可解码的完整text投影到现有 text 内容块，不显示参数与素材引用。修订预览先核实 base、读取证明，再在副本应用已完整可解析操作。预览始终 incomplete，不可执行。候选 Artifact、journal 结果、等待条件和最终消息投影沿用 `commit_projection` / `SafePoint.AFTER_TOOL`；确认提交后才发送 final。提交失败不发布成果引用。最终内容不能被迟到预览降级；Actor、收集器、WebSocket 和前端按原交付事件重放。

**半稿续写。** 首次创作仍流式展示。[预览器](../../backend/services/handlers/chat/content_stream.py)在修参期间保留冻结原稿，未校验的补丁不推进可见正文。续写回执用 `issue_scope` 区分初稿（`original_draft`）和当前提交（`current_submission`）。再次截断或补丁无效时，模型按当前错误和允许路径一次重交仍需的补丁，不能只提交相对于失败补丁的差量。后台从冻结原稿组装并核对原协议、可见前缀及授权，提交成功后才交付完整正文。见[连续截断回归](../../backend/tests/test_save_continuation.py)。

**续写进度与补丁。** 将本次 `proposal_ref` 传入 `save_task_text.continuation`，不能当作已保存的 `content_ref` 读取。若回执提供 `remaining_items`，该数已扣除保存项，仍包括已开始的 `frozen_items`。按用户要求核对总量，在同一次续写中依次补齐以下内容。

1. 对截断的 `text` 仅追加缺少的尾文。
2. 若回执标出 `missing_purposes`，按允许路径向本项 `blocks` 追加独立板块。例如已有 `display` 时可以只追加缺少的 `input`。后台按合并后的整项核验用途，不要求增量重复已有板块。
3. 尚未开始的方案用一次 `append` 追加到 `/document/items`。将各稿的 `options` 和 `materials` 放在 `value` 数组对应的方案对象内。已有方案的参数、顶层共享输入和方法编号仅可按本次开放的路径分别 `set`。

保存内部卡片在成功和参数错误分支均不显示；模型仍得到完整工具错误回执，达到纠错上限时用户收到未完整保存的说明。交付完成、继续执行与图片任务受理是三个独立状态。

## 组装与执行

`content_blocks.render_plan` 按存档格式组装。完整 Markdown 使用组装版本 2，仅拼接选中块的 text。旧板块格式使用版本 1，有 title 时拼接生成的标题。两者先共享块后方案块，块间两个换行。没有板块的旧条目返回原 body。

`compile_input` 将规范化选择存入proof.source，使用所选text组装文本填现有prompt字段，独立传 materials/options；原 plan_item_id、variant、source_prompt、原生参数校验与供应商冻结逻辑继续工作。`direct_loop.image_plan_item` 同样核验组装文本，避免派发前仍比较空的旧 body。组装版本、方案 ID、正文 hash 和块 ID 留在宿主 binding，不扩展供应商参数。原生 source_prompt 的五字段协议不变。

上游现有动作合同增加 content_change：none 原样执行，options 只改输出规格，body 修改内容。新模型 schema、案例和准入一致；旧持久快照允许缺省以维持回放。none 不要求重新保存，options 禁止夹带改稿，body 不能只保存 options 冒充内容修改。读取不授予执行权限。明确“改后执行”的批准只绑定成功保存的新版本和选定条目；记录方案 ID、组装正文/实际素材/规格的 recipe hash，派发槽另记编译参数 hash；包含默认规格和实际资源的最终请求仍由现有生图冻结协议及其 hash 保证，不把编译前参数摘要冒充最终供应商请求。共享修改影响整组，旧图受理凭据不会被错误继承。

当前返回 affected_plan_ids、共享块目录及实际 format_contract。图片长度预算按实际所选文本判断，整方案预算只作目录参考。视频和文件复用同一格式渲染，但不增加图片选块必填要求。未改方案保留原素材、规格及等待条件；已受理图片使用冻结的旧请求，不重发。

**图片规格。** 模型将商品外形写入正文，将输出规格放在相应方案的 `options`。[尺寸解析](../../backend/services/handlers/image_size_requirements.py)按本轮结构化意图、已绑定规格和实际参考图确定目标，保留供应商能力校验。提示词中的比例和分辨率不参与二次裁决。例如产品自身比例为 1:1.4，可以输出 3:4 画布。旧稿仍沿用[历史画布适配](../../backend/services/handlers/chat_image_preparation.py)。

## 历史兼容和容量

读 ContentRecord/Document v2、v3；支持 `content.object.v2` 和 `content.object.v3` 验证标记。旧稿以一个完整兼容块返回，包括其原展示和执行文本，不猜章节。原样执行仍严格使用旧 body；只有实际编辑的方案转换为 blocks，未编辑旧条目保留 legacy 执行语义和原字节/hash。共享修改明确影响全部时才将相关旧条目整体转换。

旧已提交调用依原幂等绑定重放；旧 durable proposed v1 走受控兼容回放，不对新模型开放旧字段。普通历史文字恢复 `message_source` 保留原行范围功能。

每方案组装后上限 32,000 字符，计入共享内容、标题和分隔；Artifact 50,000 字符、任务累计 256,000 UTF-8 字节、proposal 1 MiB 原上限保留。图片正文容量读取当前默认模型配置，目录/读取返回 image_prompt_budget；存储成功不等于可出图。超供应商容量时保留完整稿件并在编译拒绝，不截断、不压缩、不追加模型整理。

## 发布、回退与验证边界

v3 依赖 [迁移 390](../../backend/migrations/390_agent_content_block_records.sql)，是否执行按 [发布账本](APPROVED_DELIVERY.md) 核实。该迁移在现有六个数据库函数中同时接受 v2/v3 成果标记，覆盖原子保存、历史组发现、跨轮接管、批准和生图凭据。迁移先于服务重启，不新增表、不回写历史正文，不放宽所有权、版本、批准或受理校验。禁止只发布 schema 或只发布存储一侧。产生 v3 记录后不能直接回退到仅支持 v2 的旧二进制，回退候选必须保留本协议的兼容读取与编译。已受理图片继续查询原任务；不回写历史记录或重发来“恢复”。

## 历史验证记录

以下结论只对应原测试版本。自动化验证覆盖实际主循环的模拟供应商流、生成/预览/原子保存/恢复、单个与多个方案读取、块编辑、共享修改、规格批准、跨方案拒绝、容量与原生生图凭据；前端覆盖实时消息与重放，另做 TypeScript 类型检查。测试调用真实应用函数，但不请求真实模型、不支付生图费用、不代表生产在线验收；原始已发布 Skill 的外部私有数据验收仍需对应输入；PostgreSQL 集成验证在隔离开发数据库执行，不能冒充生产业务验收。


### 原开发验证记录

最终候选的受影响后端回归：963 通过、2 条件跳过（缺少原发布 Skill 私有输入）；覆盖35个相关测试文件。前端消息展示、内部步骤隐藏及事件重放：154 通过、4 条件跳过。`npx tsc -b --pretty false` 与 `git diff --check` 通过。

新增回归还验证完整 JSON 但 finish_reason=length 不能提交或作为成功提案恢复；新模型不能用旧 XML 标记绕过板块合同；旧 v1 正文标记和 prompt_items 持久提案恢复时不重新采样、不改换格式。修订预览遇到未闭合字符串（含字面量大括号、转义引号）不会应用不完整操作。

上述结果为本地模拟与代码链路验证，不包含生产部署、真实模型质量评测或实际付费图片交付。

发布前全量门禁补齐了数据库 v3 标记准入、历史提案重试保留 v1、没有可执行稿件时从对话范围导入正文的兼容路径，以及旧 v2 尺寸记录不套用新增 v3 创作校验。历史真实回复通过持久化旧提案恢复测试，当前随机创作通过新版板块工具提交，二者不混用。迁移往返测试核对六个函数定义、执行身份和权限完全恢复，并拒绝未知 v4 标记。真实 PostgreSQL 链路同时覆盖旧回复恢复、新 Skill 板块保存、下一轮按编号选稿、原图/比例/清晰度保留，以及实际派发的完整提示词；未调用付费模型或图片供应商。

发布补充定向检查：上述35文件仍为963通过、2跳过；原全量失败所在9文件更新后279通过、18跳过（私有录制资料缺失）。完整发布门禁须对最终提交重新执行，不以此定向结果替代。

### 2026-12-01 可选标题补充的兼容边界

沿用v3 Artifact、原数据表和原子检查点，不回写历史内容。新增可选字段的缺省值不进入旧调用摘要；既有ID、旧有标题块执行正文和凭据保持原样。简单text持久提案仍由原journal恢复，无需重新调用模型。回退候选必须保留可选标题读取和简单text提案规范化能力；旧版强制标题二进制不能作为产生无标题记录后的回退目标。

原始发布Skill正文未修改。本轮另做真实模型的小规模评测，单独报告模型与样本，不把代码Mock回归称为真实模型验证；不调用真实图片供应商。

本轮开发验证记录：受影响45个后端文件回归1269通过、20条件跳过（缺少私有录制/原发布Skill输入）。前端Markdown及预览→提交→刷新回放52项通过，使用同一份后端渲染fixture核对列表、表格和标题层级。另以Qwen3.8-Flash真实模型测试手动固定的三种文字Skill：无标题段落、两套列表方案、共同原则加表格方案，均成功保存并核对生图编译输入；最终这一轮每种仅一次save_task_text提交，复杂样本另有一次原有工作计划调用，未增加正文抽取或整理模型。评测使用合成文字资料、隔离运行状态，不请求图片供应商，不代表真实参考图质量或全量Skill都能首轮正确。前期样本曾把视觉内容放进options（已增加真实执行规格Schema约束），也曾混填text与document（保持互斥拒绝及原有有界纠错，不静默猜删字段）。

### 2026-12-01 根因修复与回复元信息（本地，未部署）

取消以Schema键顺序保证展示的临时修改，恢复供应商工具原有稳定化逻辑。新格式完整text包含可见标题，索引不参与排版；旧模式仅用于旧记录、已持久提案恢复和明确关闭新写入的兼容模式。Skill状态作为回复元信息显示在正文上方，保持原事件顺序，不使用CSS sticky。

环境开关 `CONTENT_MARKDOWN_COMPLETE_ENABLED` 默认true，设false并重启可停止新格式写入；运行中预览及持久提案已冻结的格式继续保留，不因开关改变而换语义。关闭后模型说明和新建示例同步使用旧规则；已经保存的新稿仍按其标记读取。回退须使用兼容双格式的程序，不能回退到完全不认识新格式的二进制。

详细实现范围、兼容及验收见[技术方案](../document/TECH_完整Markdown正文与索引标题分离_20261201.md)。
