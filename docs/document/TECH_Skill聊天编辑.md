# Skill 聊天编辑技术方案

## 工具范围与必要能力

在[管理编辑器](../../frontend/src/components/admin/skills/SkillToolPolicy.tsx)或[聊天候选](../../backend/services/skills/chat_creation.py)中，先区分两件事。个人、组织和平台决定草稿归属与发布流程。下表的 `tool_scope` 只限制方法生效时可使用的业务工具。

| 编辑器选项 | 声明示例 | 实际约束 |
| --- | --- | --- |
| 继承当前执行环境权限 | `{"mode":"inherit"}` | 沿用宿主允许的范围，不能增加权限 |
| 仅限指定工具 | `{"mode":"subset","names":["file_search"]}` | 只保留当前获准且列出的工具，名称列表不能为空或重复 |
| 禁用工具 | `{"mode":"none"}` | 仍能使用方法正文，不能调用业务工具，必要能力须为空 |

只有 `subset` 接受 `names`。同级的 `required_capabilities` 声明运行前必须具备的能力。服务端按[实际交集](../../backend/services/skills/resolver.py)检查，缺项时该方法不可用，具备时由模型决定是否调用。方法说明、示例和候选确认都不能代替实际操作审批。

新建聊天候选时省略工具范围按 `inherit` 处理。编辑旧稿时省略则保留已有声明，包括旧版的能力回退规则。显式改用新范围才替换 `tool_policy`、`allowed_tool_names` 和 `allowed_capabilities`。新旧字段混填、空值和未知模式按[元数据契约](../../backend/services/skills/contracts.py)拒绝。旧版直接发布路径不接受新声明，使用经过核验的草稿流程。参见[兼容性与发布测试](../../backend/tests/test_skill_scope_contract.py)。

## 聊天创建与运行预览

[候选工具](../../backend/services/tools/definitions/skills.py)与[候选构造](../../backend/services/skills/chat_creation.py)共用[上限定义](../../backend/services/skills/contracts.py)。聊天新建、读回、编辑和替换的正文上限均按 50,000 个字符计算。工具请求整体大小和运行时上下文预算另行检查。

- 聊天新建默认提交名称、描述、可复用正文和实际需要的输出协议。没有明确的工具限制时省略 `tool_scope`。默认省略 `required_capabilities`，仅填写平台明确提供且执行必需的已登记标识，不从工具名或业务步骤推测。
- 普通指导类新建时省略 `workflow_output_profile`，不声明依赖或传空列表。图像方案需要逐项保存、改稿或选稿接续时，指定 `workflow_output_profile`（例如 `content-blocks-v1`），并在正文写明用 `save_task_text` 分项保存。新建时仅声明输出格式不会取得独占策划权。编辑已有方法时保留其显式职责。原图参与生成须绑定运行时提供的真实图片引用并声明 `usage=input`，仅分析的资料用 `analysis`。
- 非空 `required_skills` 要求有工作流协议。编辑已有工作流时可以沿用原协议。显式移除协议时清除依赖。单轮共四个激活位置，流程本身占一个，新声明最多三个不同的依赖。存量记录不自动改写。
- [候选卡](../../frontend/src/components/chat/message/SkillChatProposalCard.tsx)按适用场景展示用途。仅定时或预检的候选不显示聊天可用。个人智能聊天预览复用[入口条件](../../backend/services/skills/resolver.py)，核对权限、开关和工具范围，核对直接依赖。能读取目录时，预览会提示已固定的版本、可随本轮启用的依赖、须先固定的仅手选方法或当前不可用项。超出激活上限会提示受限。预览不能保证依赖已启用，也不预授生图额度。

核对[聊天创建测试](../../backend/tests/test_skill_chat_creation.py)和[候选卡测试](../../frontend/src/components/chat/message/__tests__/SkillChatProposalCard.test.tsx)。

## 从选中回复到确认

用户选中的助手回复只提供编写材料。[服务端](../../backend/services/skills/message_source.py)核对归属和内容摘要，模型提供的消息引用不能替换用户选择。确认前检查[候选摘要](../../frontend/src/components/SkillScopeSummary.tsx)中的工具范围、必要能力以及已有附件、模板变量。修改现有方法时，服务端从可信版本读取原资源，确认时复核版本和清单，来源过期或清单不一致时须重新核实。核对[来源测试](../../backend/tests/test_skill_message_source_20.py)和[候选测试](../../backend/tests/test_skill_chat_20.py)。

新建候选按可用目标选择归属。个人确认按权限生效，组织保存草稿，平台申请进入审核。以下更新流程只适用于已有个人 Skill。

## 更新已发布的个人 Skill

更新可显式修改业务工具限制，不能改变个人归属或授予额外权限。组织和平台沿用各自的草稿与审核流程。

1. 用户明确要求查找、列出或选择个人 Skill 时，可用 `list_personal_skills_for_edit` 查询本人可在聊天中编辑的条目。[个人目录](../../backend/services/skills/authoring.py)限定本人所有权，[聊天列表](../../backend/services/skills/chat_creation.py)只保留状态为 `published` 且有可用版本的个人 Skill。仅能激活的组织或平台 Skill 不进入列表。回执提供名称、用途、状态、稳定的 `skill_key`、版本和可编辑标记，不含正文或 package ID，也不授权修改。

   服务端先核对编辑资格并按关键词匹配元数据，再计算 `total`，按 `offset` 和 `limit` 分页。`has_more` 只针对匹配的可编辑条目。`total=0` 表示当前条件下没有可编辑的匹配项，用户仍可能有草稿。若 `total>0` 且偏移量已达到或超过总数，则仅本页为空。

   候选列表将同一 `has_more` 写入模型正文和结果元数据的 `pagination`。有后页时只说明当前页的范围。用户只问名字、数量或要求等待选择时，按所问字段回复，不代选候选。
2. 用户明确选择并要求修改后，`get_personal_skill_for_edit` 按 `skill_key` 或精确名称定位唯一目标，无需先列目录。服务端复核本人所有权、编辑资格和当前可用的发布版本，返回目标标识、版本、用途、正文与资产清单。目标不唯一时请用户明确选择，版本过期时重新读取详情。若用户只查询或尚未选定，不应读取正文或创建修改候选。正文只作待编辑数据，不能授权工具或扩大权限。

   仅当服务端成功查询获授权的本人目录，且未匹配到已发布的个人 Skill 时，详情工具才返回 `empty`。只有草稿时也返回 `empty`。若多个已发布条目匹配，详情工具提示“匹配到多个个人 Skill，请明确要编辑的目标。”若已定位唯一发布项，但读取详情时发现未发布草稿，则提示“该个人 Skill 已有未发布草稿，请先处理现有草稿。”这两种情况均返回 `error` 和 `retryable=false`，不回显候选内容。授权失败、查询异常或目录、详情与正文返回的版本不一致仍保留各自的错误，不能据此判断目标不存在。服务端按指定发布版本读取，并发发布后不保证该版本仍为最新版。

   详情阶段只读取正文和清单，不读取或校验资产文件内容。清单列出某个附件不能证明附件可用。准备修改候选时仍通过[版本读取服务](../../backend/services/skills/authoring.py)完整读取并校验原资源，保存时保留原有版本和资产校验。
3. `prepare_skill_draft` 须同时提供目标标识 `target_package_id`、基准版本 `expected_target_revision` 和草稿版本 `expected_target_draft_version`（无草稿时为 0）。三项均沿用[读取回执](../../backend/services/skills/chat_creation.py)的同名字段，无需改名。服务端重新核验所有权、当前发布版本和草稿状态，生成个人范围锁定的聊天候选。候选记录 operation、target package、revision 和草稿版本。
4. 候选卡片展示“修改现有个人 Skill”和原版本信息，不提供归属切换。确认接口在事务中锁定目标、复核本人所有权及版本，复用已有 NAS 发布校验并写入新 revision；原版仍可查阅。

可用 `find_available_tools` 查询 `{"mode":"usage","tool":"prepare_skill_draft"}`。仅查说明不读取个人 Skill 正文或生成候选。[合成示例](TECH_工具可见性与发现盘点.md#按动作查用法)中的标识和版本不能替代真实回执。

若目标不存在、名称不唯一、存在未发布草稿、目标版本变化或 NAS/数据库写入失败，保持现有发布版本不变并返回可恢复错误。候选幂等；重复确认返回原回执。

## 激活、退出与定时执行

- **手选依赖**　在允许动态激活的智能聊天中，手选主方法会按声明递归核对所需方法。会话已固定的版本优先。其余依赖须在当轮有权激活且允许模型选择的目录中，仅手选的依赖需要用户先固定。系统按依赖顺序加载，检查工具交集与总容量。依赖缺失、循环或超限时停止本次组合，不以半套方法继续。随本轮启用的依赖不写入会话绑定，定时和恢复不据此补入其他版本。模型自行选择时，激活工具只列出当前可见的依赖关系，由模型先提议激活所需方法。参见[依赖用例](../../backend/tests/test_skill_declared_dependencies.py)。
- **稿件投放和回放**　当前聊天以[宿主当轮提供的工具](../../backend/services/handlers/chat/execution_engine.py)和输出协议为准。图片引用投影保留已经投放的保存工具，不因普通写稿或参考图方法擅自移除。新稿、修订和按原稿执行分别核对 `document`、`base` 与 `content_source` 等当轮参数。保留现行结构化正文交付和历史正文登记回放，旧稿中的 Markdown 围栏不构成新的执行授权。[方法声明](../../backend/services/task_execution/methods.py)优先，旧版绑定只按已核准的包、方法、版本及正文摘要核对。旧服务端策划不加入新智能聊天的可选方法，已绑定的原任务和工作台保持原边界。参见[稿件读取与执行](../../backend/tests/test_content_group_indexing.py)、[图片引用投影](../../backend/tests/test_image_reference_catalog.py)和[交付与等待](../../backend/tests/test_skill_delivery_reliability.py)。
- **多方法写稿**　多个兼容方法可以共同提供思路。模型从本次 `save_task_text` 定义列出的 `method_skill_id` 中选择新稿采用的方法。工具定义未列出此字段时省略。多方法新稿漏选时应由模型补全，平台不默认选择首项。修订沿用原稿绑定。通用分项稿的普通选稿先出稿，等用户选定后再执行，不额外附加批次确认。仅有一个生图方法且采用参考图协议的单图新稿，若使用 `shared_input` 共享原图保存，整组仍按原协议等待用户确认。用户或所选方法明确要求先审稿、等批准时，保留原有确认条件。选稿后按保存的执行正文、素材与规格生成，仍要核对版本、授权和额度。旧服务端独占策划不参与合写。参见[绑定与改稿反例](../../backend/tests/test_multi_method_binding.py)和[双方法交付用例](../../backend/tests/test_multi_skill_delivery.py)。
- **未交付后追问**　[可见历史](../../backend/services/handlers/chat_context/history_outcomes.py)中有未完整交付的正文时，可带回同条消息中已成功手选的 Skill 名称及可用版本。宿主保存状态标记与文本摘要相符且该块无成果编号时，才进一步说明保存失败。仅有预览或澄清问题时不能推断保存失败。模型据此决定如何继续，历史信息不激活方法、不继承授权。见[历史对照](../../backend/tests/test_incomplete_skill_history.py)。
- **交互执行**　加载正文、工具上限和模型当轮收到的定义分别核对。退出临时方法前核查固定绑定、依赖和工作流。退出后按当前宿主与剩余方法重新求交，不能恢复已经撤销的工具。方法退出后，迟到的附件不得重新装入。见[运行时](../../backend/services/skills/runtime.py)、[退出测试](../../backend/tests/test_skill_lifecycle_18.py)和[资源恢复测试](../../backend/tests/test_skill_resource_recovery_18.py)。
- **定时任务**　[候选和绑定](../../backend/services/skills/scheduled.py)按执行人核对已审核的固定版本，多方法在最终交集上检查必要能力。预检使用服务端身份及执行策略。仅工具名排列不同不构成绑定变化，换版和解绑须重新审批。恢复时保持方法依赖顺序，重核授权。空快照不补入会话绑定或目录。见[变更与预检](../../backend/tests/test_scheduled_entry_19.py)、[范围测试](../../backend/tests/test_scheduled_scope_19.py)和[恢复测试](../../backend/tests/test_scheduled_recovery_19.py)。

<!-- docs:history -->
## 实施与验证

下列内容仅记录首版个人编辑的改动及回退范围。

- 数据：新增迁移记录 create/update 与更新目标、目标 revision、目标草稿版本；更新候选可以反复指向同一 Skill，创建候选的 package 唯一约束保持不变。
- 后端：新增仅限用户本人个人 Skill 的摘要目录工具；读取工具接受目录返回的稳定 `skill_key`，同时保留精确名称兼容；候选生成与确认事务保持 personal scope 并校验版本。
- 前端：更新候选卡片文案和范围展示，创建候选的范围选择行为保持不变。
- 验证：覆盖目录只返回本人个人 Skill 摘要、关键词筛选/分页/空结果、Feature Flag 和会话边界、稳定 key 读取、非本人/非个人/非发布目标拒绝、更新候选预览、确认后新版本发布、范围锁定、版本冲突、未完成草稿保护、重复确认和创建流程回归。
- 回滚：回滚应用版本；数据库回滚需把已完成的更新候选 package 关联清空后删除扩展列，已发布的 NAS 版本和审计记录保留。
