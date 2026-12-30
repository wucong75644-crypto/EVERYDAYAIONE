# 首批工具 RC21 联合验收

任务 39 的隔离候选 RC21 基于冻结的 RC20 源码树 `03c2804451f7ca2f20a5b4c648968a7a34b55838`。本文记录首批 14 项接入的技术边界和验收方法。正式发布、生产权限、数据库结构、直接文生图与直接图生图入口均未调整。候选代码可用性与线上已启用能力分别核对。

## 员工使用与职责

沿用 [RC20 的授权入口与技能读取](TECH_智能聊天单次授权与技能读取.md) 和 [平台架构职责](TECH_平台架构与职责边界.md)。在智能聊天中上传参考图，可手选 Skill 或让模型自行选择。先要求出五稿待审，单独提出只改第三稿，核实最新版后再用「授权生图并发送」指定第 2、4 稿各一张及总积分上限。也可明确委托模型从待确认稿中选择，并设张数和积分上限。普通发送“开始生成”不携带该授权，仍适用原确认流程。

模型决定何时使用工具、如何创作、是否发起执行提议。Skill 提供方法，工具解释参数、返回结果，平台负责身份、来源、权限、费用和恢复。停止重复购买不妨碍模型读回原单。判断重复调用时核对参数、进度和回执，分别计数计划状态更新、同一提议的内部处理、供应商请求及实际订单。

## 14 项实现与用例索引

下表用例名相对于 [backend/tests](../../backend/tests/)。列出核验入口，实际运行版本、结果与跳过项以对应候选的外部联合验收包为准。

| 项 | 功能与处理方式 | 用例定位 |
| --- | --- | --- |
| 41 | 网页搜索正文被截断时返回部分结果和警告。区分工具调用次数、HTTP 尝试、供应商用量。 | `test_rc21_search_files.py` 的 `test_provider_attempts_and_clipped_answer` |
| 42 | 显式选择当前附件时，缺清单或执行前清单变化均停止。未传范围保留旧行为。 | 同文件的 `test_explicit_current_never_widens`、`test_current_manifest_must_survive_until_execution` |
| 43 | 文件列表仅统计可见项。恰好 200 项完整返回，第 201 个可见项触发截断标记。 | 同文件的 `test_list_limit_counts_only_visible_entries` |
| 44 | 当前附件内的目录有无尾斜杠按同一规则处理，关键词按文件名匹配。 | 同文件的 `test_current_directory_forms` |
| 45 | CSV、Excel 复用缓存前核对源指纹、元数据及 Parquet 页脚的行数和字段。锁内原子写元数据后发布快照。中断时按源重建，页脚检查不覆盖每个数据字节。 | 同文件的 CSV 修复、Excel 并发重建、元数据替换失败用例 |
| 48 | 计算回执标注新建、复用或重建。重建后历史变量失效，禁止自动重放。重建识别只保留本进程最近 256 个回收会话，超出范围按新建提示。 | `test_rc21_sandbox_delivery.py` 的 `test_session_receipts_and_no_replay` |
| 49 | 显式导出和自动发现按路径去重，同名异目录分开交付。上传前复核工作区路径与权限。区分已返下载地址、仅有工作区路径和仅有生成记录。 | 同文件的导出匹配、上传前权限、缺失交付用例 |
| 78 | 复用任务归属与输入交接。用户改变目标时重新核对当前输入，旧版本和旧授权不能直接迁入。 | `test_chat_request_updates.py` 的 `test_adopted_choice` 和 `test_authorized_chat_batch.py` |
| 79 | 单图新稿从当前可用目录取引用，激活后读取完整技能正文，整组共用一份原图声明。 | `test_reference_prompts_v7.py` 的 `test_complete_skill_body_before_saving` |
| 80 | 同组多稿一次保存，展示块与执行块分开。修订按原稿版本和条目定位，只变更指定稿件。 | 同文件的第三稿修订、仅补缺失素材、重复素材兼容及冲突拒绝用例 |
| 81 | 读取成果和关联回执沿用原任务与来源校验。交接前后内部分项只向模型呈现一次原提议及逐项回执。 | `test_rc21_selection.py` 的 `test_handoff_has_one_proposal_after_another_turn`、`test_chat_request_updates.py` |
| 82 | 智能生图按已保存的执行正文、绑定原图和规格编译原生参数。展示说明不进入执行。直连入口保留原调用方式。 | `test_reference_prompts_v7.py` 的 `test_v7_applies_only_to_smart_chat`、`test_chat_image_request.py` |
| 83 | 根据本条授权投放简化工具。模型主动提议，平台核对整批稿号、金额、版本与时效，受理事务内消费授权。 | `test_rc21_selection.py` 的委托反例、`test_authorized_chat_batch.py`、`test_batch_admission.py` |
| 84 | 沿用原有子单和已发布结果复用，断线先核实原单。未知、已受理或已复用的条目不得按新购处理。 | `test_task_execution_saved_image_reuse.py`、`test_saved_image_dispatch_postgres.py` |

## 后续接入范围与复验

本节说明 RC21 之后的调用变化。原候选的用例和外部证据只对应其当时版本。

| 项目 | 当前行为与核对位置 |
| --- | --- |
| 41 | [网页搜索定义](../../backend/services/tools/definitions/general.py)提醒模型外部查询仅包含必要公开信息，保留来源、时间和地点等条件。核对[工具定义](../../backend/tests/test_tool_definitions_07.py)。这项提示不能替代数据权限校验。 |
| 42–44 | [文件检索](../../backend/services/tools/definitions/file_schemas.py)按路径列一层，指定 `keyword` 则在范围内递归匹配文件名。[工具用法](../../backend/services/tools/definitions/usage.py)提供路径示例及误用 `query` 的纠正示例。截断时标题只报已展示数量并提示结果不完整。 |
| 45、49 | [请求范围对照](../../backend/tests/test_file_offer_scope_39.py)在 `read` 和 `partial_read` 下分别提议全表分析、通用代码计算普通算术、显式导出与自动发现导出。四种请求均须在派发前被拒绝。无限制对照只检查策略准入。未新增按单元格限定读取或独立纯计算权限。 |
| 79 | 单一生图方法采用 `reference-prompts-v1` 且满足单图新稿条件时，[简化保存定义](../../backend/services/task_execution/content_block_contract.py)按协议提供共享原图。尺寸说明也按协议提供。核对 v6、v7 的手选与自动加载，以及关闭完整 Markdown 时的逐项素材格式。 |
| 80、82、85 | [交互方法选择](TECH_Skill聊天编辑.md#激活退出与定时执行)分别核对当轮依赖与本稿绑定。复验时固定一个方法、手选另一个，上传一图出两稿，选第二稿后检查执行输入、交付回执和保存消息。 |
| 45、48、49 | [错误与交付回执](../../backend/tests/test_tool_feedback_roundtrip.py)核对普通错误建议和混合文件输出。计算完成但部分文件只有工作区路径或生成记录时，检查模型能区分未交付项，不重放计算。 |
| 78–80、85 | 对照[未完整交付历史](../../backend/tests/test_incomplete_skill_history.py)和[新稿参数错层](../development/CONTENT_BLOCKS_PROTOCOL.md)。在隔离环境注入参数错层后，核实下一轮请求带原错误与修正定义，模型自行提交补丁，原文不变且只保存一次。原值冲突时不得代选。另用[块用途对照](../../backend/tests/test_reference_prompts_v7.py)核对同组中只有用途不全的稿件可改标。 |
| 81–84 | [选稿提议](../../backend/tests/test_rc21_selection.py)与[生图参数修正](../../backend/tests/test_chat_tool_argument_repairs.py)分别检查可修正输入、失效选择及工具定义变化。[选稿确认回归](../../backend/tests/test_reference_followup_chain.py)先漏传确认提议，再传过期引用，最后传当前引用。仅请求确认第二稿一次，缺少确认环境或用户拒绝时均不得派发，批准后只派发一次。混合结果按各稿核对，已受理或结果未知时不得重购。 |

[双方法交付测试](../../backend/tests/test_multi_skill_delivery.py)在[聊天验收夹具](../../backend/tests/test_chat_skill_trial.py)中用正式用户消息构造器传入测试图及其消息编号和内容位置。在出稿与选稿两轮核对图片和视觉输入回执，不在请求发出前临时补图。模型未提出工具调用时报告阶段和结束原因。首稿没有提交回执或尚未提交时，报告保存阶段及可用错误码，停止验收，不代填选择或补存。脚本回复只验证接线和断言，不能证明真实模型或线上供应商已完成执行。

## 两处模型交互变化

以下记录 RC21 当时的行为，后续适用范围见[后续接入范围与复验](#后续接入范围与复验)。

**保存稿件。** [简化保存定义](../../backend/services/task_execution/content_block_contract.py)仅用于已激活 `reference-image-prompts` v7 的单张当前参考图新稿，且当前提供内容块写稿能力、无立即执行或分项授权。旧上下文版本 1、多图、改稿等继续走原协议。模型调用 `save_task_text` 填 `shared_input` 与 `document`。每稿用 `display` 说明方案，用 `input` 交付实际正负提示词，要求保留两段标题。保存后全组待确认。平台不猜写负面含义。

真实自动出稿首轮遇到旧指引要求逐稿填写素材，模型同时填写共享图和五份相同素材，保存被拒。[素材解码](../../backend/services/task_execution/reference_prompt_format.py)现只在引用、角色和用途完全等价且单稿仅一条输入素材时去重，保留模型原提议。有冲突时拒绝，禁止静默替换。原响应在隔离环境换成本轮等价图引用后可重放保存。此次重放只证明兼容性，不能替代新一轮真实模型写稿及图片输出。

**授权执行。** [提议转换与合并回执](../../backend/services/task_execution/selection_offer.py)仅适用于当前已提供生图工具且可校验授权来源与稿件的请求。指定稿件时模型单独调用一次 `generate_image`，仅生成时可选择 `{"action":"submit_and_report"}` 委托系统回报进度。还有其他工作时选择 `{"action":"execute_authorized_selection"}` 继续模型处理。委托时另传非空、互异、范围内的 `items`。已完成写稿的匹配技能在执行时不再作为新的自动激活候选，保留手选和原工具权限。没有模型提议不发单。内部子项绑定原提议、输入及稿件，保留[交接证据](../../backend/services/task_execution/pending_batch.py)和原公开定义摘要。既有[授权读取与消费](../../backend/services/task_execution/chat_grant.py)继续生效。

模型选择系统回报时，只有本轮、本版和所有选中项都取得互不重复的受理凭据，且无新输入和其他待办，才回报受理并等待图片。仍须完成原有任务状态复核。其余情况继续模型处理，不退回旧单图结束逻辑。受理与出图完成分别记录。

独立隔离矩阵中，指定 2、4，委托 2、4 及委托子集 2 均按选择受理。无提议、双报、多传字段、重复、超额、越界、布尔、空列表和缺参均零受理。跨后续轮次仍只展示一次提议。模拟受理不证明供应商已扣费或图片已到达用户页面。

## 证据与回退

文件组使用合成数据、模拟 HTTP 及表格裁决。计算组使用真实本地内核，上传检查含替身。真实聊天使用合成参考图，技能、保存、修改、授权和图片供应商各自记录实际完成状态。以外部验收包的逐轮回答、调用参数、费用与回传记录为准。未核实的浏览器显示、刷新下载、线上权限与供应商结果不可由后端用例推定。

本候选无新增迁移。隔离环境若需回退，先停新请求，保留现有授权、快照、消息与子单回执，核清在途订单后恢复冻结的 RC20 源码及对应环境。RC21 未完成的简化提议和交接先由原候选核清，禁止用旧版本重新提交。回退源码不撤销外部订单或已发生费用。正式服务器操作另行授权。
