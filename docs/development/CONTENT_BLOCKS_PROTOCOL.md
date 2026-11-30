# 通用方案与板块成果协议

2026-11-30，开发实现；尚未发布。本文取代此前正文快路径与 prompt_items 双入口的设计建议。

## 目标和边界

沿用 `save_task_text`、Artifact、proposal journal 和原提交检查点。模型在一次创作中按 Skill 完整写出多个方案及板块，后台确定性组装；不再按中文标题识别章节，也不再追加模型调用整理。会话上下文、图片供应商 HTTP、媒体队列与计费不迁移。原服务器电商策划的事实、连续性及 `plan_source` 保持原生结构。

存储形态为 document → items（方案）→ blocks（板块）。每个方案及板块有宿主分配的稳定 ID；每个不可变 Artifact 对应一个文档 revision。板块 title/text 是完整内容的唯一权威源；正文不另存第二份。`shared_blocks` 只用于整组共同要求，限制作用范围的要求放各方案自己的 blocks。产品实际尺寸、主体占比、光效、构图和负面限制保留在 text；输出比例、清晰度等工具规格放 options，素材放 materials。不对自由文字做猜测删除。

## 当前模型合同

公开调用保留原工具名；下例 ID 是说明结构的占位符，实际必须使用读取回执。

```json
{
  "document": {
    "title": "产品方案",
    "shared_blocks": [{"title": "共同要求", "text": "保持产品实际20×30cm的比例关系，禁止水印。"}],
    "items": [{
      "title": "方案一",
      "blocks": [
        {"title": "视觉方向", "text": "主体居中，占画面70%，柔和侧光。"},
        {"title": "完整提示词及限制", "text": "按 Skill 写全本方案内容，表格、代码块、换行和限制原样保存。"}
      ],
      "options": {"aspect_ratio": "3:4", "resolution": "1K"}
    }]
  },
  "continue_execution": false
}
```

新建不接受模型分配的 ID，当前公开 schema 不提供 body、display_prefix、notes 或固定章节字段。底层仍能读旧稿和回放旧调用，但当前 authoring schema 只有一套。旧 Skill 的 output_profile 可以继续用于方法职责及阶段限制，不能再决定正文格式；增加 `content-blocks-v1` 声明别名。

读取沿用 `read_conversation_text.content_source`：一个 plan_id、plan_ids 数组、block_ids 数组或 all_items，选择器不混用；也保留原 item_index。多方案按请求顺序返回。整方案读取带共享块；局部块读取标记 partial，不能作为单独生图来源。返回身份、版本、块全文、规格、素材、组装正文 hash 和图片正文容量，不以目录摘要代替读取。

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

replace 可以改 title/text；add 提交 title/text 与可选 before_id；delete/move 指定 block_id，move 可选 before_id。只改规格时只提交 options，并保留原有未改规格。字段省略保留；null 不清空。修改共享板块使用 shared_block_ops，必须明确选择整组。

方案原编号不重排或删除。替换板块保留其 ID；新块宿主生成 ID；锚点只能引用操作开始前存在、且尚未删除的同方案板块。重复冲突、跨方案 ID、未知锚点、删除全部本地块一律整批拒绝。替换允许精确局部读取证明；增删移动必须读取所在方案顺序；共享同理。全部修改在候选副本上完成，成功后才发布。

## 身份、流式与提交

proposal journal 读 v1/v2、写 v2，沿用原 key。记录 logical_delivery_id、proposal_id、调用摘要与提交后的 ID 目录；提案重放核验摘要。新建 ID 由宿主 proposal seed 和所在位置确定，同稿修复及恢复保持身份，同轮不同稿件使用不同交付 ID。原 call binding 仍校验同一 call ID 的参数不可变。修订保留 object_key、方案/块 ID，revision 增加；旧 base 并发写返回版本冲突。

`content_stream.PromptPreview` 把可解码的 blocks title/text 投影到现有 text 内容块，不显示参数与素材引用。修订预览先核实 base、读取证明，再在副本应用已完整可解析操作。预览始终 incomplete，不可执行。候选 Artifact、journal 结果、等待条件和最终消息投影沿用 `commit_projection` / `SafePoint.AFTER_TOOL`；确认提交后才发送 final。提交失败不发布成果引用。最终内容不能被迟到预览降级；Actor、收集器、WebSocket 和前端按原交付事件重放。

保存内部卡片在成功和参数错误分支均不显示；模型仍得到完整工具错误回执，达到纠错上限时用户收到未完整保存的说明。交付完成、继续执行与图片任务受理是三个独立状态。

## 组装与执行

`content_blocks.render_plan` 固定 assembly_version=1：先 shared_blocks，再当前方案 blocks；每块是 `## title\n\ntext`，块间两个换行，不 trim 或改写 text，不加入 ID、版本和 options。整组展示共享块一次。

`compile_input` 使用组装文本填现有 prompt 字段，独立传 materials/options；原 plan_item_id、variant、source_prompt、原生参数校验与供应商冻结逻辑继续工作。`direct_loop.image_plan_item` 同样核验组装文本，避免派发前仍比较空的旧 body。组装版本、方案 ID、正文 hash 和块 ID 留在宿主 binding，不扩展供应商参数。原生 source_prompt 的五字段协议不变。

上游现有动作合同增加 content_change：none 原样执行，options 只改输出规格，body 修改内容。新模型 schema、案例和准入一致；旧持久快照允许缺省以维持回放。none 不要求重新保存，options 禁止夹带改稿，body 不能只保存 options 冒充内容修改。读取不授予执行权限。明确“改后执行”的批准只绑定成功保存的新版本和选定条目；记录方案 ID、组装正文/实际素材/规格的 recipe hash，派发槽另记编译参数 hash；包含默认规格和实际资源的最终请求仍由现有生图冻结协议及其 hash 保证，不把编译前参数摘要冒充最终供应商请求。共享修改影响整组，旧图受理凭据不会被错误继承。

当前返回 affected_plan_ids 和共享块目录。未改方案保留原素材、规格及等待条件；已受理图片使用冻结的旧请求，不重发。

## 历史兼容和容量

读 ContentRecord/Document v2、v3；支持 `content.object.v2` 和 `content.object.v3` 验证标记。旧稿以一个完整兼容块返回，包括其原展示和执行文本，不猜章节。原样执行仍严格使用旧 body；只有实际编辑的方案转换为 blocks，未编辑旧条目保留 legacy 执行语义和原字节/hash。共享修改明确影响全部时才将相关旧条目整体转换。

旧已提交调用依原幂等绑定重放；旧 durable proposed v1 走受控兼容回放，不对新模型开放旧字段。普通历史文字恢复 `message_source` 保留原行范围功能。

每方案组装后上限 32,000 字符，计入共享内容、标题和分隔；Artifact 50,000 字符、任务累计 256,000 UTF-8 字节、proposal 1 MiB 原上限保留。图片正文容量读取当前默认模型配置，目录/读取返回 image_prompt_budget；存储成功不等于可出图。超供应商容量时保留完整稿件并在编译拒绝，不截断、不压缩、不追加模型整理。

## 发布、回退与验证边界

完整发布必须包含 `390_agent_content_block_records.sql`：在现有六个数据库函数中同时接受 v2/v3 成果标记，覆盖原子保存、历史组发现、跨轮接管、批准和生图凭据。迁移先于服务重启，不新增表、不回写历史正文，不放宽所有权、版本、批准或受理校验。禁止只发布 schema 或只发布存储一侧。产生 v3 记录后不能直接回退到仅支持 v2 的旧二进制，回退候选必须保留本协议的兼容读取与编译。已受理图片继续查询原任务；不回写历史记录或重发来“恢复”。

自动化验证覆盖实际主循环的模拟供应商流、生成/预览/原子保存/恢复、单个与多个方案读取、块编辑、共享修改、规格批准、跨方案拒绝、容量与原生生图凭据；前端覆盖实时消息与重放，另做 TypeScript 类型检查。测试调用真实应用函数，但不请求真实模型、不支付生图费用、不代表生产在线验收；原始已发布 Skill 的外部私有数据验收仍需对应输入；PostgreSQL 集成验证在隔离开发数据库执行，不能冒充生产业务验收。


### 本次开发验证记录

最终候选的受影响后端回归：963 通过、2 条件跳过（缺少原发布 Skill 私有输入）；覆盖35个相关测试文件。前端消息展示、内部步骤隐藏及事件重放：154 通过、4 条件跳过。`npx tsc -b --pretty false` 与 `git diff --check` 通过。

新增回归还验证完整 JSON 但 finish_reason=length 不能提交或作为成功提案恢复；新模型不能用旧 XML 标记绕过板块合同；旧 v1 正文标记和 prompt_items 持久提案恢复时不重新采样、不改换格式。修订预览遇到未闭合字符串（含字面量大括号、转义引号）不会应用不完整操作。

上述结果为本地模拟与代码链路验证，不包含生产部署、真实模型质量评测或实际付费图片交付。

发布前全量门禁补齐了数据库 v3 标记准入、历史提案重试保留 v1、没有可执行稿件时从对话范围导入正文的兼容路径，以及旧 v2 尺寸记录不套用新增 v3 创作校验。历史真实回复通过持久化旧提案恢复测试，当前随机创作通过新版板块工具提交，二者不混用。迁移往返测试核对六个函数定义、执行身份和权限完全恢复，并拒绝未知 v4 标记。真实 PostgreSQL 链路同时覆盖旧回复恢复、新 Skill 板块保存、下一轮按编号选稿、原图/比例/清晰度保留，以及实际派发的完整提示词；未调用付费模型或图片供应商。

发布补充定向检查：上述35文件仍为963通过、2跳过；原全量失败所在9文件更新后279通过、18跳过（私有录制资料缺失）。完整发布门禁须对最终提交重新执行，不以此定向结果替代。
