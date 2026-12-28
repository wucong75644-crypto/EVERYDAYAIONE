# 受管 MCP 连接器

38b–38i 本地候选，未部署。组织管理、连接测试、发现和批准由 38b–38e 提供。38f–38g 增加本人受控只读调用，默认关闭。**仅启用实例不会授予执行权。** 38h–38i 增加逐次确认的受控写入、原单恢复和受限文件交付，写入默认关闭。没有预装厂商服务。原 [test-readonly 样例](mcp-phase3-step2.md)继续使用独立的本地 stdio 测试路径及原开关，不能作为受管配置安装。

## 操作与核对

在组织管理的 **MCP Connector → 受管 MCP 服务** 操作。[页面](../../frontend/src/components/admin/ManagedMcpSection.tsx)按当前组织展示，[服务端](../../backend/services/tools/mcp_management.py)和数据库核对有效用户、组织与成员资格，限本组织 `owner` 或 `admin`。

1. 从平台预置配置中选择并安装。同一组织同一配置只能有一个未卸载实例。地址或版本改变后，旧实例显示配置失效，核实后卸载重装。新实例使用新编号。
2. 在“新凭证”中填入原始令牌，不加 Bearer 前缀。首次点击“保存凭证”，替换已有凭证时点击“轮换凭证”。凭证仅限本人的当前组织、实例、配置和凭证版本。其他管理员可查看管理状态、停用、撤销、卸载或用自己的凭证重新授权，不能读取原凭证或沿用原授权查看工具资料。
3. “测试连接”检查协议握手与工具能力。“发现工具”读取完整列表。两者都会向指定服务发送当前凭证，须先确认目标获准。连接成功不证明任何业务操作获准或执行。
4. 对照原名、说明、输入输出约束、注解和示例，勾选工具后点击“保存批准范围”。保存会替换全部批准，取消全部勾选并保存会停用实例。这些内容来自远端，按不可信资料展示。连接正常、已批准范围非空且无未保存的勾选变化时，才可点击“启用”。成功重新发现时仅完整未变的定义可保留批准。发现失败或被新操作取代后，旧资料仅供比对，须重新发现。
5. 点击“停用”（检查期间显示“停止检查并停用”）后确认，保留凭证并清除审核快照和批准。轮换、撤销和卸载都使旧凭证及批准失效。卸载保留历史。服务配置关闭或不可用时仍可选择“停用”“撤销凭证”或“卸载”。撤销本地授权不会撤销厂商签发的令牌。

[管理接口](../../backend/api/routes/org_mcp.py)位于 `/api/org/{org_id}/mcp-connectors`。用 `GET /installations` 查列表，`POST /changes` 提交动作、请求号和预期修订号。安装以修订 0 传配置标识与版本，其他操作按实例及当前修订提交。批准另核快照和工具摘要。相同组织、操作者和请求号只能对应同一请求。版本冲突刷新后核对，丢回包按“核对原请求”读取 `GET /receipts/{request_id}`。返回 `pending=true` 时继续查原请求，不补发。

**同号重试。** 只有手动核对原请求明确返回空对象 `{}`，且随后列表刷新成功，才可按[原操作条件](../../frontend/src/components/admin/useManagedMcp.ts)手动重试。自动查证、查证失败或超时均不放行。保留原请求号和动作，核对配置版本、实例及修订号。保存或轮换凭证时须重新输入原凭证，页面恢复记录不保存令牌或其摘要。重试保存批准范围时须在同一快照中重新勾选原工具，快照摘要和工具摘要集合都要一致。原条件失效时保留查证入口，不把旧请求套用到新版本。回执证明原操作记录，当前配置仍看列表中的 `profile_current`、`health`、`revision` 和 `enabled`。

## 配置和协议上限

- [服务端配置](../../backend/services/tools/mcp_profiles.py)默认关闭。仅由运维配置 `MCP_MANAGEMENT_ENABLED` 和 `MCP_MANAGEMENT_PROFILES_JSON`。后者是 JSON 数组，每项仅含四个字符串 `profile_id`、`label`、`endpoint`、`version`。配置标识唯一且满足 `[a-z][a-z0-9_-]{0,62}`，保留 `test-readonly`。版本摘要绑定标识、地址和版本。前端只取标识、显示名和摘要。
- 地址仅接受公网 HTTPS 域名，不允许用户信息、查询串或片段。建立连接时校验解析结果与实际对端，不跟随重定向，不继承代理或其他会话。令牌限 1–4096 个无空格可见 ASCII 字符，复用[密钥环](../../backend/services/configuration/envelope.py)的 `CONFIG_KEK_CURRENT_VERSION` 和 `CONFIG_KEK_KEYRING_JSON`。保留解开已有凭证所需的旧密钥版本。凭证不得写入普通配置、日志或工具描述。
- 每个服务使用独立、随机生成的高熵令牌。发现工具时，[防回显检查](../../backend/services/tools/mcp_management.py)逐项检查原始定义和审核结果的字段名及字符串值。极短令牌可能恰好是固定字段名的子串，导致连接测试成功但工具审核失败。遇到这种情况，请更换凭证、轮换授权后重新发现，不要把原令牌贴进报错记录。
- [远程检查](../../backend/services/tools/mcp_remote.py)采用 MCP 2025-11-25 Streamable HTTP，接受 JSON 或 SSE 响应。每次检查独立会话，连接及请求前重核资格。传输预算 5 秒，含授权检查与审核的检查阶段预算 6 秒，另计数据库预占及回写。断连或取消时尽力结束本次会话，无法追回已发送的数据。迟到结果不能覆盖新修订。
- `tools/list` 最多 8 次分页请求。服务声明列表变化且发出变更通知时，允许丢弃旧页重取一次，共用时限与页数。重复游标、缺页、越界、重名或不兼容时不接受部分列表。[数据限制](../../backend/services/tools/mcp_boundary.py)包括响应正文及累计工具列表各不超过 65536 字节，JSON 深度最多 8，每个数组或对象最多 64 项。[审核](../../backend/services/tools/mcp_review.py)仅接受支持的 Schema 子集，按实例和远端名生成稳定名称，批准摘要另绑定组织、操作者、配置、凭证版本与定义内容。

## 只读准入与模型边界

[服务端默认配置](../../backend/core/config.py)如下。无需接入时保持原值。

```dotenv
MCP_CONNECTORS_ENABLED=false
MCP_MANAGEMENT_ENABLED=false
MCP_MANAGEMENT_PROFILES_JSON=[]
MCP_READ_GRANTS_JSON=[]
MCP_WRITE_GRANTS_JSON=[]
```

1. 运维独立核实目标工具、数据范围和凭证权限。纯读取场景使用服务端强制只读的专用凭证。读写共用实例时，服务必须对读取动作强制只读，写权限仅限已核实的操作。远端自报的只读注解、工具名或管理员勾选都不能代替核验。全局开关也影响原样例，变更前核对影响范围。
2. [只读准入列表](../../backend/services/tools/mcp_grants.py)为 JSON 数组。每项严格六个字段，`org_id`、`user_id`、`instance_id` 用规范小写非零 UUID，`credential_version` 用正整数，`profile_version` 和 `digest` 分别取配置版本摘要及单个获批工具摘要（64 位小写十六进制）。不要填配置版本原文、整份快照摘要或令牌。
3. 两个开关均开启、配置有效、实例已启用且连接正常、当前组织的有效管理成员使用本人有效凭证、批准及运维准入全部匹配时，才进入[请求目录](../../backend/services/tools/catalog.py)。仍须通过宿主模式、工具策略和原能力上限。仅允许本人在个人上下文使用，群聊中即使操作者是管理员也不得使用个人凭证。聊天、Skill 与定时任务不得借用其他管理员身份。定时依赖按完整能力 `mcp.read.d<digest>` 核对。轮内复核只缩减已冻结的授权，旧任务不能按同名工具升级。
4. [模型](../../backend/services/tools/mcp_spec.py)按稳定名称和公开参数约束自主决定是否调用及传入哪些业务参数。远端说明、示例和返回内容只作外部资料。身份、服务地址、凭证与远端名称映射由平台控制。[执行器](../../backend/services/tools/mcp_executor.py)按已审快照核对目标完整定义，只有下述目录摘要核验通过才可省略全量发现，每次发送前及返回时复核资格。调用阶段遇列表变化即停止。单次派发至多一次 `tools/call`，超时、断连或取消不自动补发。

[每次向模型发送工具目录前](../../backend/services/handlers/chat/turn_catalog.py)，图片工具在原授权和宿主参数范围内重新读取额度与透明背景开关，重试不能新增透明背景参数。受管工具回执与工具发现返回的远端资料不得带入[旧轮次二次摘要](../../backend/services/handlers/context_compressor/summary.py)。

## 写入准入与原单恢复

写入须沿用上述两个开关、本人身份、实例及定义审核条件。运维先在隔离服务证明同一操作编号只产生一次效果、可按编号核对原单，再单独配置 `MCP_WRITE_GRANTS_JSON`。每项沿用只读列表的六个字段，其中 `digest` 取写动作摘要，另加 `status_digest`（同实例获批的独立查单动作摘要）和 `contract`（固定为 `operation-v1`）。两个动作的名称和摘要必须各自唯一且互异。配对冲突、缺少保护或无法确认服务支持此契约时不开放写入。查单配对不会自动向模型开放独立读取权限。

- [写动作与查单](../../backend/services/tools/mcp_write_remote.py)使用本项目的配对契约。写动作须声明 `readOnlyHint=false` 和 `idempotentHint=true`。平台在 `tools/call` 的 `params._meta.operation_id` 传原操作编号（64 位小写十六进制），业务参数保持原样。查单声明 `readOnlyHint=true`，不得声明破坏性。输入定义须精确为 `{"type":"object","properties":{"operation_id":{"type":"string"}},"required":["operation_id"],"additionalProperties":false}`。服务按相同编号返回 `structuredContent`，仅含 `operation_id` 和 `state`，有输出约束还须符合约束。受理为 `accepted`，完成为 `completed`，明确失败为 `failed`。空回包、错误编号、状态不明均不能证明完成。
- 仅限具备持久确认和原操作记录的本人交互任务。预演、定时和缺少持久确认的入口不得自动写入。[原确认窗口](../../backend/services/handlers/chat/mcp_confirmation.py)显示实例、动作、版本、目标参数、影响与费用提示。敏感联系方式掩码，疑似凭证输入拒绝。用户可拒绝。修改目标、参数、主体、安装或版本后旧批准无效，新意图须另行确认。
- [原操作与恢复](../../backend/services/task_execution/mcp_writes.py)分别记录批准消费和派发。握手取密不占派发资格。连接建立后，在发送首字节前复核批准期限、执行令牌、租约、取消、修订和当前授权，原子认领成功才发送。拒绝、关窗或批准过期均不放行。重复点击不能重复派发。
- 已受理、断线或保存中断后，以原生记录和原单核实，禁止按网络请求号重发。发送后取消只停止等待，不能证明服务已撤销。失权时暂停核单，恢复当前授权后仍须核对原主体、安装、凭证、动作与查单契约。仅安装修订号增长且其余绑定不变时允许继续查原单，不复用原批准写入。

## 目录复用

服务可在 `initialize` 结果的 `capabilities.experimental["everydayai/tools-sha256-v1"].sha256` 声明完整目录的 64 位小写十六进制摘要。[计算方式](../../backend/services/tools/mcp_catalog_proof.py)为将全部原始工具按 `name` 排序，按键排序并用 ASCII 转义、无多余空白的 JSON 序列化，取 UTF-8 字节的 SHA-256。首次仍完整发现，目录内容与声明一致、审核结果和当前快照相等后才可复用。进程内最多缓存 256 组摘要，按协议、配置、组织、本人、安装、凭证版本与快照隔离。无可用摘要、摘要变化或未命中时重新发现，声明与实查内容冲突则拒绝本次调用。每次仍需当前授权和独立会话。

## 结果、纠错与恢复

- [结果](../../backend/services/tools/mcp_read_result.py)优先使用结构化内容，有输出约束时必须符合。无结构数据时可用文本。内容最多 16 项，每条文本最多 8192 字节。有后续分页证据标为部分结果，`rows`、`items` 至少出现一个且出现的集合均为空，无后页也无资源时才可标空。无证据不推断查无数据。资源链接仅生成绑定本次来源的限时引用，最长一小时，不自动取回。
- 参数不合法可在发送前拦截。已派发的 `isError` 仅在 `structuredContent.error` 命中唯一已审错误案例、修正示例通过约束且字段可核对时，向模型提供错误码、字段和可验证的选项。由模型决定如何修正，与发送前参数错误共用[同一输入、同一目标的三次预算](../../backend/services/handlers/chat/tool_argument_repairs.py)。同轮同目标只计一次，耗尽后停止该目标的纠错，保留已派发事实和同批成功项。未知错误、权限、网络和协议故障不转成参数纠错。
- 停用、撤销、轮换、失去成员资格或撤去运维准入后，复核不通过即停止使用，已发请求无法追回。需恢复时按当前版本重新核对凭证、发现、批准、启用和运维准入。
- [定时任务](../../backend/services/scheduler/managed_stream.py)每次向模型发送后续请求前（含总结和重试）都复核本人权限、工具绑定和本次运行中最早到期的资源引用。压缩消息不延长有效期。撤权、过期或复核失败即停止本次运行。结果原文仅用于当次投递，[跨次摘要](../../backend/services/agent/scheduled_task_agent.py)只记录完成状态，下一次运行不沿用上次原文。
- [聊天检查点](../../backend/services/handlers/chat/managed_receipts.py)移除受管结果原文，保留引用和[调用指纹](../../backend/services/tools/mcp_checkpoint.py)。恢复时须查回持久调用记录并通过当前授权、原任务与会话、本人、调用号、参数、版本、定义、结果及引用有效期核验。缺证时不展示原文，也不重新派发。

## 文件与渠道交付

- 一次成功读取可携带一个 [嵌入文件](../../backend/services/tools/mcp_resource.py)。`content` 项为 `{"type":"resource","resource":{"uri":"urn:example:1","mimeType":"text/plain","text":"示例正文","expiresAt":4102444800}}`。有效期用未来 Unix 秒，本地最长一小时。仅支持非空 UTF-8 纯文本，最多 8192 字节，可配普通文字或数据行，不与其他资源或受理状态混用。链接、受理回执和写入成功本身均不产生可下载文件。
- 文件正文随原调用加密保存，模型与消息步骤仅得到文件引用、文件名和有效期。[步骤下载](../../frontend/src/components/chat/message/ResultFileDownload.tsx)通过当前登录身份调用 [文件接口](../../backend/api/routes/file_download.py) `GET /api/files/result/{ref}?conversation_id=…&call_id=…`，核对原组织、用户、任务、会话、调用、版本、权限和有效期后返回 `result.txt`。引用核验失败返回 404，禁止缓存。不自动访问远端链接。
- [企微投递](../../backend/services/wecom/delivery_worker.py)仅支持应用私聊的完成态助手文件。上传前及发送前分别复核收件人和资源。按原目标、原文件独立记账，临时上传不证明消息已送达。明确未发送时只补失败项，不重发已成功正文或重新执行业务。发送后回执不明则停止补投，撤权或过期后拒绝取文件。已下载或已发送的副本无法追回。

## 隔离核对

固定前后端构建，先查询甲，再从管理页安装同名工具的乙，独立审核和授权后核对查询、纠错和写入。拒绝或握手中换执行进程应零派发，双击批准应至多一次生效。模拟服务接单断线、持久化中断、换进程、改参和刷新，核对服务的写入数、效果数和原单查询数。两实例返回同一资源标识，刷新下载并比对字节，停甲不影响乙。用模拟企微验证仅补失败项。比较无关请求、冷发现、热复用和单服务挂起时的调用数、等待、首正文与其他会话续租。仅使用合成凭证、隔离服务与模拟渠道，不能据此认定真实厂商服务、真实模型或生产已验收。

## 迁移与回退

405 迁移 `405_mcp_write.sql` 依赖 404，保留原只读入口。按受控流程先核对正反迁移、保留原库，写准入维持关闭。批准消费与 `conversation_control_events.mcp_consumed_at` 同事务记录，`agent_task_native_writes` 扩展 `mcp` 域并约束批准唯一性。`api_mcp_write_check` 不返回密文，`api_mcp_write_material` 分握手、派发和原单查询核验，`api_mcp_write_response` 与 `reconcile_agent_mcp_operation` 依据原单更新结果和检查点。通用记录接口不得代写。回退前停止新写、核清在途与原单。仅无已消费批准且无 MCP 原生写入记录时才可用 `405_mcp_write_rollback.sql` 恢复 404。已有证据时保留 405 与核单能力，不删历史、不以旧库覆盖新数据。

404 迁移 `404_mcp_read_material.sql` 依赖 403，仅新增 `public.api_mcp_read_material`，运行角色中仅 `everydayai` 可执行。数据库从当前身份取操作者，锁内核对实例、修订、快照、唯一工具与本人凭证，锁后再查过期时间。目录复核只返回凭证版本，执行取材时另返回加密信封。切换前保持准入关闭，核对本人、跨组织拒绝、撤权和旧记录恢复。回退先关闭准入、停用受管调用并核清在途请求，切回兼容 403 的应用，再按受控流程用 `404_mcp_read_material_rollback.sql` 移除该函数，保留实例、凭证和历史审计。

[403](../../backend/migrations/403_mcp_installations.sql)新增 `mcp_installations`、`mcp_installation_requests`，通过受限函数管理并校验审计来源。保留旧样例、历史审计与原凭证存储。切换前停止管理写入并核清在途检查。用隔离实例核对跨组织拒绝、双端修订冲突、超时查证、轮换后旧批准失效，以及卸载重装的新编号。

[403 数据库回退](../../backend/migrations/rollback/403_mcp_installations_rollback.sql)只允许两张新表均为空且可恢复旧审计约束。已有实例或请求历史时会拒绝，卸载也不清除历史。此时保持管理关闭，保留 403、撤销记录和审计数据，按受控流程回退应用。禁止删记录换取降级。
