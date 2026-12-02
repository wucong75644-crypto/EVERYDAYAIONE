# 完整 Markdown 正文与索引标题分离：全链路适配方案

状态：2026-12-01 已按用户确认方案实施，代码与数据库/前端回归通过，尚未提交部署。手动及自动 Skill 的真实供应商复测因接口超时仍有缺口，不能视为全部线上验收通过。下文保留设计约束，第10节记录实际实现和验证。

## 1. 根因、目标与边界

已确认的回归是：新版将可见标题放在独立 title 字段，text 仅写正文；展示通过独立字段重新构造 Markdown，却依赖模型先返回标题。`content_objects.render` 又使用 `2 if item.title else 1`，将“主标题尚未收到”解释成“最终没有主标题”。已确定复现同一副标题先 H1 后 H2。调整 Schema 字段顺序不能消除当前供应商链路中已实测的乱序。

恢复的约束：可见正文有唯一权威内容；索引字段晚到、修改或省略，不改变正文，不追补标题，不改变已经确定的 Markdown 层级。方案和板块继续分别拥有 ID、版本及独立编辑能力。Skill 决定写什么；平台承载协议不能成为必写章节清单。

两个相关但不同的工作必须配套：

- A：索引 title 与完整可见 text 分离，覆盖保存、编辑、预览、刷新、历史兼容。
- B：已有执行引用支持明确选择板块，覆盖共享块、正文组装、预算、校验和复用。A 本身不会自动识别“参考图判断”不该生图；不完成 B 就不能声称已解决分析内容混入执行的问题。

不新增保存入口，不改 Skill 正文，不增加整理模型，不把结构化成果并回聊天上下文，不改底层图片供应商接口，不按某个 Skill 的章节名称过滤内容。

## 2. 现有链路与确定的适配点

以下路径以仓库根目录为基准，函数均已在当前工作树核查。

| 位置 | 当前事实 | 实施处理 |
| --- | --- | --- |
| `backend/services/task_execution/content_block_contract.py`：GUIDANCE、examples、save_schema、revision_examples | 示例将可见标题放 title，正文放 text；要求标题先输出；新建 Schema 隐藏 body/display_prefix | 改为 title 是可选索引，text 是完整 Markdown；更新新建、共享块、无标题、修订及选择执行示例；删除把字段顺序当展示保证的指令 |
| `backend/services/task_execution/content_objects.py`：ContentDocument、ContentItem、ContentRecord、SaveContent、save、render、catalog、compile_input | v2/v3；v3 展示拼方案标题及块标题；存档在 Artifact.inline_text；执行由 render_plan 生成 | 加服务端确定的文本格式标记；新格式展示只拼 text；保存、目录、回执、执行统一传递格式；旧存档不重写 |
| `backend/services/task_execution/content_blocks.py`：ContentBlock、BlockOperation、assign_document、apply_operations | 后端分配 ID；原子增删改移；replace 省略字段保留 | 改字段职责说明；保留 ID、顺序、原子性；按存档格式渲染；不从 title 自动补写 text |
| 同文件：render_blocks、display_blocks、render_plan、block_hash、item_view、recipe_identity、image_prompt_budget | 展示和执行都给 text 加 title；执行自动带全部 shared_blocks | 引入统一的格式感知组装结果，供正文、选块 ID、哈希及预算共同使用；保留旧格式原算法 |
| `backend/services/handlers/chat/content_stream.py`：PromptPreview.update/update_revision、upsert | partial JSON 经 co.render 展示；修订需完整可校验操作；防旧预览覆盖提交 | 新建预览由当前交付协议指定新格式，不能等标记字段到达才决定格式；忽略索引 title 的展示变化；修订按来源格式；保留节流、防倒退、交付 ID |
| `backend/services/handlers/chat/execution_engine.py`：保存分支、saved_block、commit_projection 后发布 | 最终正文 co.render；完成投影 checkpoint 后发送 saved_block | 与预览调用同一渲染规则；保留先提交后发送最终完成事件，不在保存前宣布完成 |
| `backend/services/task_execution/content_delivery.py`、`model_bridge.py` | proposed/committed/rejected；safe_point 提交投影 | 保持原状态机，补断线、提交失败、重放验证；格式与原文进入同一提交 |
| `backend/services/handlers/chat/content_tools.py`：read_saved_item | 支持 plan_ids/block_ids/all_items；返回 format_contract，当前固定 assembly_version=1 | 返回真实文本格式和组装语义；多块读取保留所属方案信息；旧稿回执必须明确旧模式；读取不等于选择执行 |
| `backend/services/task_execution/content_revision.py`：record_read、selected_format、check_call | 读后修订证明；当前格式回执固定 version=3/profile=None | 保存实际格式，修订跟随来源；保留范围、版本、完整/部分读取限制；不能统一声称所有存档都是新语义 |
| `backend/services/task_execution/content_update_wire.py` | 模型 updates 是扁平字段，内部再包 item；错误路径反投影 | 保持唯一公开格式，全部新示例必须经过最终模型投影验证，禁止重新暴露 updates[].item |
| `backend/services/task_execution/content_reference_catalog.py`、`image_reference_catalog.py`、`reference_boundary.py` | content_ref 映射 Artifact，plan_id 还原 item_index；Schema/回执/纠错均投影 | 同步执行 block_ids 的 Schema、编解码、真实 ID 校验、修复示例；读取选择器和执行选择器保持各自语义；不能投影时丢选块 |
| `backend/services/task_execution/content_objects.py`：ContentReference、ImageContentReference、compile_input | 读取支持块 ID，但执行只选单方案；compile_input 总组装整个方案 | 执行专用引用增加可选 block_ids，含非空/去重/所属方案校验；不直接给通用 base 引用增加无关选择器 |
| `backend/services/task_execution/direct_loop.py`：image_plan_item、绑定与执行检查 | 明确将 prompt 与 render_plan(整个方案) 比较 | 改为按 proof 中相同选择重新组装校验；不能保留整方案比较，否则选块请求必然被拒绝 |
| `backend/services/handlers/chat_image_request.py`：verify_content_object | 根据 source、arguments 重新 compile_input，核验 proof/arguments_sha256 | 选择和格式必须可重算；保留所属用户/会话/工作区校验；供应商参数形状保持不变 |
| `backend/services/task_execution/item_confirmation.py`、`saved_image_revision.py` | 使用 recipe_identity 记录/比较批准与修订信息 | 核对选择是否绑定实际执行配方；旧批准不能被解释为批准另一份选块内容；保持原有等待条件，不增加审批流程 |
| `backend/services/task_execution/image_reuse.py`、`model_directed.py` | 根据归一化配方、材料、参数判断复用与重试 | 格式和选择进入可复算证据，正文/素材/规格仍为实际执行依据；不得仅凭同 plan_id 复用不同正文 |
| `backend/services/task_execution/content_action.py`、`content_source.py` | 跨任务来源解析、读写执行引导与完成条件 | 继续复用；引导生成真实的选块引用，不从上一次读取暗中继承执行选择，不绕过版本/权限 |
| `backend/services/task_execution/inline_image_action.py` | 图片快捷动作也调用 compile_input | 回放原图配方时保留原选择；新增编辑仍按原编辑授权与素材流程；不能无意升级成整方案执行 |
| `backend/services/handlers/chat_image_request.py`、`image_size_requirements.py` | 最终图片 prompt、素材、尺寸等分字段验证 | 不改供应商协议；回归正文透传和已有参数解析。此处 prompt 是原生参数名，不能另加 body 给供应商 |
| `frontend/src/components/chat/message/MessageContentBlocks.tsx`、`MarkdownRenderer.tsx` | 现有 text 块使用 react-markdown；Skill 状态已有本地独立头部修改 | 复用 Markdown；不从存储索引重建标题；验证流中标题和刷新结果一致。Skill 头部修复独立验收，不用 sticky 掩盖排序问题 |
| `frontend/src/contexts/messageStreamProjection.ts`、`stores/slices/streamingSlice.ts` | delivery_id 更新同一文本块，提交后拒绝过期预览 | 原事件协议继续使用；增加新正文样例验证预览→提交→刷新→重放，无双份文本 |
| `docs/development/CONTENT_BLOCKS_PROTOCOL.md`、`docs/CURRENT_ISSUES.md` | 记录旧字段职责、自动拼标题及自动共享组装 | 实施时同步改写为最终行为，区分旧格式，不仅追加一段互相矛盾的说明 |

## 3. 新格式：只改变职责，不取消结构化定位

推荐保留 document.version=3 及 content.object.v3 的容器版本，增加独立、可选的服务端格式标记 `text_format: markdown_complete_v1`。它表示正文语义，不能用 revision（内容修订号）代替。旧存档缺省表示 legacy 模式。此名称是方案建议，不是当前已有字段。

- 新建入口由后端写入标记，模型不负责猜测，也不需要填写。
- 字段可选且序列化省略缺省值，避免仅因升级代码就改变旧存档序列化/哈希。
- 新格式的 title 是索引名称，有实际名称才填；没有仍以 ID 定位。索引可以与可见标题不同。
- text 是完整 Markdown，保留实际标题、列表、表格、空行、代码、负面要求与产品尺寸。不新增固定章节，不按自然语言猜删内容。
- index title 修改/clear_title 只影响目录。可见标题由修改对应 text 改变；“修改显示标题”必须提交实际正文修改，不能仅更新索引后声称改稿。

示例（ID 和格式标记为保存后结果，非模型新建时自填）：

```json
{
  "version": 3,
  "text_format": "markdown_complete_v1",
  "items": [{
    "id": "p_actual",
    "title": "晨林小鹿",
    "blocks": [
      {"id": "b_heading", "title": "方案名称", "text": "# 方案1｜晨林小鹿"},
      {"id": "b_analysis", "title": "参考图判断", "text": "## 参考图判断\n\n- 产品摄影参考图……"},
      {"id": "b_prompt", "title": "画面要求", "text": "## 画面要求\n\n完整视觉提示词……"},
      {"id": "b_negative", "title": "限制", "text": "## 限制\n\n禁止产品变形……"}
    ]
  }]
}
```

主标题不能只留在 item.title，否则主标题仍会晚插入。推荐在原有 blocks 中用一个 heading-only 的普通板块承载方案标题，位于该方案首位，有自己的 ID，可编辑、移动、删除；这不是增加工具或固定业务章节。没有主标题不创建它。它可以很早完整输出后开始下一块，不等待整方案完成。文档总标题同样作为整组前的普通共享展示块承载，不从 document.title 注入。正文内的二三级标题直接按原 Markdown 保留，不用 item.title 推算层级。

上述 heading-only 块只是有标题时的承载约定；无标题单段仍可用顶层 text。标题顺序来自有序板块和板块内部字符串，不能靠对象属性顺序。若模型写错 Markdown，仍属内容质量问题；平台不从索引偷偷补齐。

## 4. 从模型生成到可用内容的时序

1. 注入 Skill 原文及统一平台协议，最终投影后 Schema、示例、字段说明保持一致；手动/自动 Skill 采用同一成果承载规则。
2. 模型在同一次 save_task_text 参数生成中完整写每个板块的 text，包括可见标题。索引字段先到/后到都不影响展示。
3. 后端仅把可读取的 partial text 投影到现有 delivery_id；不执行、不作为已保存回执。不必等 title。
4. 完整工具参数到达后，按原校验和保存路径分配真实 ID，存原文、格式、素材、规格并生成不可变 Artifact。
5. 提交 Artifact、交付正文及 committed 状态的 checkpoint 后，才发送最终 saved_block；前端可展示完成。视觉上最后一个字提前出现不代表已经完成，完成态以提交事件为准。
6. 后续读稿按真实引用和版本取出 text；生图由模型选择内容块 ID，后端确定性组装，原生 prompt 接到最终请求。不调用额外整理模型。

修订保留当前“操作完整且校验通过后更新预览”的策略，不因新建能逐字展示就允许半个 delete/move/replace 修改现有稿件。

## 5. 选块、共享内容与生图对接（B）

复用现有 generate_image.content_source，示意公开输入：

```json
{
  "content_source": {
    "content_ref": "从真实回执复制",
    "plan_id": "p_actual",
    "block_ids": ["b_prompt", "b_negative"]
  }
}
```

规则必须是公开且可验证的：

- 一次执行仍定位一个方案；允许选择该方案内的块及本存档 shared_blocks。禁止混入别的方案、别的存档或别的版本的块。
- block_ids 非空、不重复；不存在或被删 ID、相互冲突的 plan_id/item_index、跨方案选择全部拒绝，返回真实可用目录供模型修正，不能自动改选。
- 有 block_ids 时就是精确集合：不额外补共享块、主标题、分析块或其他板块。共享约束需要模型显式选入。原先“shared_blocks 自动用于每个方案”的说明必须对该模式撤销。
- 顺序以存档为准：被选共享块在前、被选方案块在后，各自保持存档顺序；ID 列表只是选择集合，不负责重排。需要改变内容顺序通过原 move 操作，避免同一集合的排列制造不同配方。
- 新格式模型发起图片执行必须明确选块；缺省不给它猜“参考图判断”是否可执行。旧格式未提供 block_ids 时，保留原整方案及全部共享块行为，确保历史动作/配方可复算。新格式全方案执行也列出全部所需 ID。
- 读取 block_ids 仅证明读过哪些内容，不能把最后一次读取作为执行选择。执行引用必须独立携带选择。
- 多方案批量执行分别产生各自引用和配方，不把方案拼到同一个 prompt；保存本身不派发。
- 模型只负责判断拿哪些，不负责重新抄写、删除分析段或改写 text。后端只按 ID 组装，不按章节名或关键词判断用途。板块内部若混合分析和提示词，不能伪称已能精确排除其中一句；应以合理的可独立编辑板块保存，必要时走用户授权的正常修订，不新增事后整理调用。

统一组装函数返回：实际字符串、所选块的规范顺序、格式/组装版本、正文哈希和字符数。展示与执行复用纯 text 原文规则，但执行带选择，展示展示全部。

`compile_input` 将组装字符串放到当前原生 `prompt`；概念上的 body 不意味着改变现有接口字段。materials、候选原图选择、analysis/input 用途、mode、size_requirement、resolution、aspect_ratio、output_format 和默认参数仍走原链路。产品尺寸/构图是 text 的视觉要求，不通过本次修改删除。后台输出参数继续放对应 options，不从 Markdown 猜参数覆盖现有字段。

必须同步以下证据：

1. ContentReference 的 base 语义不扩张；新增执行选择模型或在执行专用子类中加入 block_ids，视频/文件若接入同样选块也使用明确执行子类，不能让修订 base 意外接受该字段。
2. proof.source 和 binding.assembly 保留选择及组装版本；原生 proof 顶层结构可继续 version=1，新增含义放来源与内部 assembly，旧 proof 按旧算法重算。
3. `direct_loop.image_plan_item` 使用相同选择核对 prompt，不能再调用无选择的整方案 render_plan。
4. `verify_content_object` 重编译同一选择并核验 arguments_sha256；失配拒绝，保留原权限和来源检查。
5. 长度预算针对实际选择计算，旧的整方案预算可作为目录参考，不能据此拒绝长度合法的选块请求。不截断超长提示词，返回超长错误。
6. 确认范围仍沿用现有用户选择的方案和版本，不因引入选块新增审批。原确认保存的整方案配方用于检查已批准来源是否被改写；实际选块的执行哈希另记，不能直接把“整方案哈希不等于子集哈希”当作用户撤销批准。已批准方案内原样选用块且符合用户本轮用途，不要求重复确认；更换方案、加入未批准的新正文或修改用户要求等待的内容，仍由原有范围/修订屏障处理。索引改名时 Artifact 修订及读取证明仍变，但新格式正文哈希不变，不能将索引改名变成图片内容变化。
7. 生成后“再来一张”、快捷重用和断线恢复保留原选择、真实参考图及规格；不能丢字段后回落整方案。

影响其他工具的边界：`compile_input` 同时服务 generate_video 和 code_execute。A 的格式语义必须在它们的整方案组装中一致生效，但 B 的“新格式必须明确选块”首批只约束图片执行引用，不给视频或文件入口增加未规划的必填项。视频继续使用原 prompt 和选项限制；文件继续走 inject_source_code 注入已保存正文，不能把可见标题当 Python 代码或改变原代码执行策略。为这两个共享调用方各补一条新/旧格式回归用例，防止修图片时破坏其他交付。

## 6. 旧稿、迁移与发布回退

不直接替换 render_blocks 的全局行为：旧存档 text 没含标题，直接替换会丢标题并改变历史执行内容。

- 缺少 text_format：按旧格式展示和执行；已有 title 拼接、历史 body/display_prefix、recipe 哈希按旧逻辑保留。
- 有新标记：只使用 text；不识别标题前缀猜模式，不以是否激活 Skill 推断格式。
- 新建使用新格式。基于旧稿修订默认继承旧格式，读取回执明确旧标题/正文职责；不得修一个块就给整个文档打新标记。仅改 options、索引、素材也不能无意升级格式。
- 不做批量在线改稿。旧稿展示和旧稿执行原本就不完全相同（例如方案标题、H1/H2、display_prefix），不能宣称一次机械拼接既保持旧显示又保持旧执行字节一致。显式整体升级旧稿需单独设计和授权，本方案不自动做。
- 预览必须知道是新建还是旧稿修订，最终保存也用同一模式；不能让预览按新格式、提交按旧格式。
- Artifact 仍使用现有 JSON 内联存储，按当前实现预计无需新增表或 SQL 迁移；实施时补实际持久化读写验证，不能仅依靠内存模型测试。
- 发布先加入双格式读取/组装能力，再开启新格式写入；至少保留可停止新写入的配置开关。回退到双格式兼容版本并关新写入，不直接回退到完全不认识新格式的旧程序，否则会重复标题。旧程序能解析新增字段与否也不能代替语义兼容。

## 7. 必须保持与取消的行为

保留：单一 save_task_text，Skill 完整内容，顶层 text/普通无 Skill 回复，多个方案分开保存，块 ID/增删改移，读后修订，版本冲突与权限，分批 delivery_complete，保存不等于执行，素材/尺寸/等待条件，以及提交后才最终完成。

新格式取消：title 参与可见标题拼接；主标题是否到达决定 H1/H2；“必须先返回 title 才能正常展示”的依赖；按整方案比较选块 prompt；精确选块后自动补入全部共享块。旧格式兼容代码不能误删。

此前 `_headings_first` 和 DashScope 保序改动属于另一层的模型请求整理：不作为本方案成功前提。本次实施前审查是否仍有独立用途；若没有，撤销其未提交改动及仅验证排序的测试，避免把无效修复带上发布。不能因此撤销独立有效的 Skill 状态头部修复或用户其他修改。

## 8. 验证与实施顺序

以下是待执行验收，不是本轮结果。

1. **格式/持久化先行**：给 legacy 与新格式各建完整 fixture；验证 JSON 读写、未知/缺省标记、旧 Artifact/recipe/hash 不变，新对象 ID 稳定，部分修订不改变格式。覆盖 `test_content_objects.py`、`test_content_objects_postgres.py`、`test_content_blocks.py`。
2. **统一渲染/预览**：以 title-first、text-first、title-last、无 title、分片转义/换行输入相同正文；标题行完成后即按 Markdown 呈现，索引晚到无补插/变级。覆盖主标题独立块、共享块、多个方案、表格、代码、列表；`test_streamed_content_heading_order.py`、`test_content_delivery_regression.py`。
3. **读取/编辑**：完整读、多个块 ID 读、只读共享块、部分读后 replace、增删移需完整读的限制；索引改名不变正文，显示标题修改必须变 text。覆盖 `test_content_revision_contract.py`、`test_content_source_scope.py`；回执不得把同方案多个块误认成多个独立方案。
4. **执行协议与证据一起改**：Schema→公开投影→handle 解码→编译→proof 重编译→direct_loop 校验→原生图片请求；核对 prompt 恰等于所选 text 的规范拼接，不含未选参考判断/主标题，共享约束只在选中时出现。覆盖空/重复/过期/跨方案/跨文档/伪造 ID。
5. **素材和规格回归**：相同素材与 options 下改变选择只改变 prompt 及对应证据；验证继承原图、显式比例/分辨率、分析图不传、替换参考图、无参考图、长度预算、再生成与复用、用户等待条件。覆盖 `test_saved_image_revision.py`、`test_task_execution_saved_image_reuse.py` 及现有确认边界用例。
6. **前端**：`contentDeliveryChain.test.tsx`、`MarkdownRenderer.test.tsx` 验证预览、提交、刷新、重连结果一致；标题不是整篇完成后才变级；Skill 状态持续在回复头部，原文复制/导出无重复标题；旧预览不能覆盖已提交文本。
7. **真实模型**：用实际最终投影请求分别跑手动 Skill、自动 Skill、无 Skill 单段、随机章节/多方案；保留原始工具参数顺序与预览事件。模型仍可能返回 title-last，但正文显示不应因此改变。核对存档 text 与原始生成 text，不调用整理模型。先使用隔离环境和记录型图片适配器检查最终原生请求，不为验证自动消耗生产生图额度。
8. **失败/恢复**：完整 JSON 到达但校验失败、保存 checkpoint 失败、提交后 WS 发送失败、重试同 call、分批未完成和浏览器刷新；不得未保存却显示已完成、重复建对象或重复派发。实际 Postgres 集成检查后才可报告持久化闭环通过。

A/B作为配套实现一并验收：不能先开启新格式写入，再让旧执行校验/旧刷新渲染处理它。实际进展及未完成验证见第10节；发布仍需另行执行。

## 9. 外部依据及适用限制

- [Claude Streaming messages](https://platform.claude.com/docs/en/build-with-claude/streaming)：分别定义 text_delta、input_json_delta 和内容块生命周期。
- [Vercel AI SDK Stream Protocols](https://ai-sdk.dev/docs/ai-sdk-ui/stream-protocol)：文本使用 ID 与 start/delta/end；工具输入有独立流事件，也支持 partial JSON。证明结构化流和正文流需要明确语义，不证明所有厂商内部都用 Markdown。
- [OpenAI Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs)：特定结构化输出模式明确保证键顺序，不能把该保证推广到当前 DashScope 接口。当前真实测试已出现 text-before-title。

“每个 text 保存完整可见 Markdown、索引只定位”是适配本项目通用 Skill、块编辑与现有 Markdown 展示的推荐选择，不是所有大厂统一强制的协议。选择新格式不会让模型自动具备百分之百的板块用途判断，需用实际请求和保存/执行证据验证，不能靠示例存在就宣称保证。


## 10. 实施与验证记录（2026-12-01，未提交部署）

已完成：宿主text_format标记、完整Markdown原文展示、索引独立编辑、新旧格式读取/修订、预览与提案格式冻结；精确选块与规范排序同时用于原生prompt、proof、派发前重编译校验和预算；新格式真实content_ref在最终模型Schema中要求block_ids；同方案多块读取聚合；重试保留选择；索引改名保留未变配方回执，实际选中正文变化取消继承。内部直接图片draft使用已明确的完整执行块；视频和文件保持原接口。Skill正文、发布包及其哈希未修改，修改的是平台交付说明。撤回标题排序临时措施，保留Skill状态元信息展示修复。未新增SQL迁移。

最终后端受影响范围106个文件：**2435通过、36条件跳过**（`/tmp/markdown-verified-final.log`）。包含实际主循环模拟流、32种种子随机方案/素材/规格/转义边界、版本/来源/确认、原生编译/冻结及真实隔离PostgreSQL保存恢复、跨轮接管和图片请求链。非生产数据库，不以这些结果声称线上供应商生成质量通过。

前端现有Markdown与交付状态链两文件：**55通过**（`/tmp/markdown-frontend-final.log`），包含真实isStreaming状态下先出现H1、再出现H2、随后正文，提交与刷新不变级；`npx tsc -b --pretty false`和`git diff --check`通过。未进行生产页面手工验收。

扩大检查另外包含定时任务的两组测试，共46项环境失败：本机默认`/mnt`只读，以及Python环境缺少`mcp`。两类代表用例在从当前未修改HEAD提取的独立临时副本、相同环境下复现（`/tmp/markdown-unrelated-baseline.log`）；没有为通过本任务修改定时任务或安装全局依赖。最终106文件的通过统计排除了这两组，不能称全仓库所有测试通过。

真实Qwen3.8-Flash模型验证：

- 无Skill、明确要求Markdown的短产品方案：实际应用主循环一次保存两个方案，正文中2个主标题、4个副标题，10次预览；最终完成事件在checkpoint committed之后；原生编译正文与保存text一致。证据在私有`/tmp/live-markdown-cases-20261201-markdown-request/none-result.json`。没有请求图片供应商。
- 初始自动Skill及无Skill的自由排版样本实际完成保存与编译，但采用纯文本标题，未满足实验额外设置的Markdown样式断言。初始请求未明确要求Markdown，不能把该样式断言当作业务存储失败；也不能拿它证明Markdown标题流式验收通过。
- 手动、自动Skill明确Markdown样本及一次重试均遇到供应商请求超时，**真实Skill样本尚未通过本轮复测**。私有证据目录`/tmp/live-markdown-cases-20261201-skill-retry`。原始生产输入快照重放还遇到一次8K输出截断、一次供应商断流，未作成功结论。完整请求、原图签名URL和原始私有Skill快照只保存在私有临时目录，不提交仓库。

当前结论：实现及可执行的确定性链路已验证；手动/自动Skill的真实模型格式表现仍须在接口恢复后补验。尚未提交、推送或部署，不将供应商超时描述为模型已正确输出，也不修改Skill或新增整理调用绕过验证。
