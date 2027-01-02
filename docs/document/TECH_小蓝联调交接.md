# XL-01 小蓝联调交接

## Claude 长任务固定示例复验（基于 bf32b866，未发布）

本轮仅调整小蓝个人滚动缓存对 OpenClaw 原生 `system` 固定说明行的识别。客户端继续发送完整提示词、工具定义和真实历史，保留文档网址的句末标点、文件链接占位符和 WebChat 嵌入示例。无需删改文本、添加供应商参数或升级接口。真实文件路径、带签名的网址及凭据仍受保护，企业公共审批规则不变。

离线验证时，在同一聊天分支内连续追加合成的工具调用与结果，保持 `X-Cache-Branch` 稳定，每次新推理使用独立幂等键。对照 100 轮、200 轮中历史增长与缓存读取量的变化。若读取量长期固定，请提供请求编号、模型、客户端及 OpenClaw 版本、轮次、完整输入和读写 Token，标明是否压缩过。不要提供原始提示词、文件路径、链接、令牌或分支原值。后端按[缓存诊断](XL-01_缓存优化交接.md)核对断点是否越过系统块。现场日志未记录具体网址，本轮未做真实付费验证。

## 个人跨对话缓存与聊天积分结转（隔离候选，未发布）

本节优先于下文历史版本的预留、计价及缓存观察说明。本节说明小蓝聊天，网站组织聊天结算参见缓存优化交接，生图和视频不变。三端继续用原鉴权和幂等键。每次推理独立下单，工具续传沿用该会话的可选 `X-Cache-Branch`，不同会话使用不同摘要。无需发送缓存控制参数。相同工具、选择和首段系统文本可能在本人不同分支间复用；历史消息只在当前分支内考虑。压缩或编辑后重新观察。保留原提示词、工具顺序、权限及附件，禁止额外预热。没有该头仍可普通聊天。

### 怎样核对百炼费用

SSE 和普通响应继续返回用量。按 `X-Request-Id` 查询 `GET /api/desktop/requests/{request_id}`，断线时用原键和原路径查询 `GET /api/desktop/requests/lookup`。下面是快速版从零余数开始的一笔合成回执。

```json
{"request_id":"3e9546bb-75b5-4729-86d5-7ccbc667cab0","phase":"confirmed","actual":2,"usage":{"prompt_tokens":100000,"completion_tokens":30000,"total_tokens":130000,"prompt_tokens_details":{"cached_tokens":75000,"cache_creation_input_tokens":0},"bailian_cost_nano_cny":83500000,"bailian_cost_micros":2385714,"bailian_carry_micros":385714}}
```

- `bailian_cost_nano_cny / 10⁹` 为按上游用量和服务端费率计算的人民币成本，本例 0.0835 元。账号实际折扣待账单核对，客户端不要将其标为供应商实扣。读取缺报或出现无适用费率的写入时省略人民币字段，不能补零。
- `bailian_cost_micros / 10⁶` 为本单折算积分 2.385714。与同企业同员工的 KIE 聊天共用余数，满整分扣除。本单 `actual` 实扣 2，`bailian_carry_micros / 10⁶` 结转 0.385714。KIE 仍使用原有 `kie_cost_micros`、`kie_carry_micros`。不要累计余数快照，也不要将本单折算和实扣相加。旧订单字段缺失时按原回执展示。
- 网站企业 owner、admin 可在 `GET /api/org/desktop/usage` 分组核对 `bailian_cost_nano_cny`、`bailian_priced_requests` 和 `bailian_cost_micros`。人民币合计仅覆盖有完整计价依据的订单，应同时显示覆盖笔数。实际扣分看 `credits`。
- 预留上限可能提高。遇到余额不足，核对模型窗口和输出上限，不能把预留当作已花费用。仅查原单，不重发。详见[费率、观察窗口及回退](XL-01_缓存优化交接.md)和[当前接口](xiaolan-openapi.json)。
## Claude 工具参数声明识别

三端继续原样发送 OpenClaw 的工具声明、调用 ID、结果和历史。请勿为了缓存删除或重命名 `gatewayToken`、`pageToken`、`password` 等参数，或改写 `message` 的 `media`、`buffer` 参数说明。保留 `nodes` 的 `requestId` 声明、`pdf` 的密码参数说明、`cron` 的完整原生帮助文本与 `sessions_spawn` 的附件编码枚举，不要删工具、关闭附件或重排工具列表。小蓝个人 Haiku 5.5、Sonnet 5.6 的候选检查区分字段名与实际值，工具定义和选择仍完整参与指纹计算。真实凭据、附件、动态链接及历史调用内容继续检查。不要把真实令牌写进工具默认值或示例。

客户端接口和分支头保持兼容，积分结算按本页新版说明。离线复验时保持工具顺序，使用合成参数检查普通调用、SSE 与结果续传。遇到问题只提供脱敏请求编号、平台版本、模型及现有用量数据。后端按[工具诊断](XL-01_缓存优化交接.md)核对具体工具下标和原因，客户端无需新增日志或上报原始请求。尚未获取 Windows 现场原包，未进行真实付费验证。不要为验证命中而重发或预热。

## KIE 聊天超时后如何恢复（候选）

Windows、Mac 和网页版无需更改接口或增加重试。小蓝四款 KIE 聊天模型到供应商的建连等待由 5 秒改为 15 秒。客户端不能把 15 秒当成整次请求时限，也不能凭本机超时认定后端已退款。图片、视频和百炼不适用本节。

1. 发起前保存本次 `Idempotency-Key`。读取 `X-Request-Id` 或错误事件中的原单编号。SSE 收到错误时即使 HTTP 为 200 也要核对原单。缺少编号时，用 `GET /api/desktop/requests/lookup` 带原幂等键及 `X-Original-Path: /api/v1/chat/completions` 找回。查询本身的请求编号不能替代原订单号。
2. 沿用当前登录与组织头，调用 `GET /api/desktop/requests/{request_id}`。已证实未建连或被明确拒绝且未执行时，后台直接退款。若可能已发送且费用不明，`unknown` 或 `submitting` 且 `actual=null` 显示“费用待核对”，保留已有内容。不要自动重发、换键提交或重跑本地工具。
3. 新策略订单自创建满一小时仍无可信结算回执时，由后台定期扫描复核并退款。超额或不完整的回执无法结算时也适用。后续可能发生的供应商费用由公司承担，不再向员工补扣。建议再次打开会话或到期后低频查原单，不能由客户端倒计时直接判定到账。旧单继续按原流程核对。
4. `refunded` 且 `actual=0` 表示预扣已退回，刷新余额。`confirmed` 按原单展示，小额累计可能导致整数实扣为零。长时间未更新时提供脱敏时间、模型、原单号和状态，不转发密钥、正文或完整请求头。详见[契约及隔离验收](TECH_小蓝接口契约与验收.md)。

## 个人 Claude 静态链接适配（后端候选）

Windows、Mac 和网页版不需要修改请求、响应或计费展示。个人 Claude 滚动缓存评估在保留原 `docs.openclaw.ai` 静态路径规则的基础上，允许原生 `system` 文本中已有的 `https://github.com/openclaw/openclaw` 和 `https://community.openclaw.ai/` 两个精确地址。请保留原始提示词及顺序，不要主动插入、删除、规范化链接或移动工具结果来争取命中。

这两项例外不延伸到用户、助手、工具定义或回执。其他链接、动态内容或敏感信息仍会阻止前缀继续延伸，已通过筛选的部分仍须符合长度、复用与费用保护条件。聊天正文按原语义传递。不要因未命中重发。网站百炼和企业公共审核不变。

排查时仅提供脱敏请求编号、模型、时间和原有用量字段。候选块数、前缀长度、首个拒绝块及原因只在[后端诊断](XL-01_缓存优化交接.md)中使用。无需新增客户端字段、额外权限或真实调用。

## 可直接转给小蓝客户端开发专员

> 请检查 XL-01 Windows、Mac、网页版共用的 OpenClaw 上下文管理及 EverydayAi 请求适配层。目标是减少同一长任务每轮请求开头的无意义变化，保留用户意图、工具权限、完整附件关联及原有压缩行为。先用离线合成会话对比原生消息和网关发送前最终 JSON，仅在定制层修正可证明没有语义差异的序列化抖动。
>
> 1. 对照当前安装版本和 [OpenClaw 原生压缩说明](https://docs.openclaw.ai/concepts/compaction)，沿用原生摘要、近期历史保留与压缩边界。检查同一摘要是否被适配层重复拼入，每次续传是否重写此前的历史或压缩标记。不要另建摘要循环、主动追加模型调用、冻结过期信息或截断上下文。压缩后按原生结果继续，不还原已被替换的旧前缀。
> 2. 原生输入未变时，保持身份及角色、系统段、技能、工具定义和参数顺序、工具选择、历史消息、调用 ID 与对应结果、工作区素材编号及引用位置一致。检查是否由定制层重复注入时间、随机 ID、平台标签或动态链接。保留有业务意义的真实变化，不重排指令，不把用户内容提升为系统消息，不用填充文本凑缓存门槛。图片和视频按原权限引用，不复用过期签名。
> 3. 两款 Claude 使用稳定的个人 `X-Cache-Branch`，建议每分支独立生成 16 字节随机值并编码为 32 位小写十六进制。账号、企业、权限、模型或分支切换、重置时更新。同一任务的正常续传、令牌刷新与断线恢复不任意轮换。压缩若已建立新分支则更新，仍在同一分支时保留原值，不通过换值绕过费用保护。每次新推理独立使用幂等键，同一请求结果不明先查原单。不得重跑本地工具或生成订单。
> 4. 三端都只使用公司网关，不下发 `cache_control`、`prompt_cache_key`、供应商存储或会话关联参数。读取模型目录中的整包上限，按最终 UTF-8 字节检查。超限保留草稿和工具结果，提示使用原生压缩或工作区引用，不偷偷删消息。缺回执保留未知，读写明细不重复加到总输入，不按读取数推算扣费。
> 5. 用模拟网关覆盖普通消息、流式、连续 20 轮聊天及 50、100、200 轮工具续传（每 40 轮模拟原生压缩）、并行结果、图文混用、长任务压缩前后、分支切换、权限撤销、超限与断线找回。用脱敏序号、首个变化位置与类别、字节数、工具次数和模拟订单数说明变化。核对首尾事实、用户目标、工具 ID 对应关系和结果均未丢失。禁止记录正文、原始分支、凭据、素材或签名地址。
>
> 请回传三端共用改动、未修改的原生行为、自动化结果、未验证项和需后端配合的契约差异。先做隔离测试，不发真实付费请求，不发布安装包。

## 聊天请求容量（候选，三端共用）

先读取 `GET /api/v1/models`。每个聊天模型都在 `capabilities` 增加以下两个字段，含义与图片张数、模型上下文和输出 Token 上限相互独立。旧服务缺字段或值非法时，对应值按 4194304 处理。图片和视频生成接口不变。

```json
{"type":"chat","max_chat_request_bytes":8388608,"max_inline_media_request_bytes":4194304}
```

1. `POST /api/v1/chat/completions` 发送前按最终序列化 JSON 的 UTF-8 字节数核对并提供准确的 `Content-Length`。全部历史、工具声明、工具结果、转义字符及 JSON 结构都计入。纯文本或仅引用工作区 `asset_id` 时使用 `max_chat_request_bytes`。
2. 当前或历史出现任一内联图片或视频时，整包取两项较小值。混合 `asset_id` 也按 4 MiB。优先通过现有工作区上传并引用原件。不能静默删除历史、改写工具结果或缩短上下文。
3. 整包超限返回 HTTP 400 `invalid_request`，请提示调整附件传输方式，原样重发无法解决。HTTP 503 `media_capacity` 时保留草稿、工具结果和幂等键，按 `Retry-After: 3` 至少等待 3 秒。断流或状态不明先找回原订单，禁止换键重放或重复执行工具。
4. 超过 4 MiB 的请求另受全局与员工并发限制。建议同一员工串行发送大包。验收字节边界及内存降级见[接口契约](TECH_小蓝接口契约与验收.md)。以下历史轮次的容量说明以本节和[当前目录契约](xiaolan-openapi.json)为准。

## 个人长任务缓存（候选默认策略）

本节是相对 `458186c1` 的后端候选，不要求三端增加请求字段。服务端 `KIE_ROLLING_CACHE_MODELS` 默认 `claude-haiku-5-5,claude-sonnet-5-6`，显式空字符串才关闭两款滚动并恢复静态策略，删除该配置会恢复默认值。保持现有模型别名、工具、消息、附件、SSE 和订单对账。不得通过客户端手动插入缓存标记、增加付费预热或改写历史。

- Claude Haiku 5.5、Sonnet 5.6 默认对合法个人分支评估滚动断点。保留同一分支值，分开每轮幂等键。无头只走原公共审核，公共内容与个人历史不混用。三端的 1449 字符公共首段仍不满足企业门槛。
- 个人分支冷启动可按实际工具声明、系统和安全的连续历史累计 8192 字符，并参考上一轮至少 4096 输入 Token。只有相同或追加历史才能沿用上次边界，初始两次有效观察后，第三次起最多对上轮确认的末块加一个短期标记，第四次起才可能复用第三次新写入的部分。使用模拟供应商核对按轮读写、重复创建暂停、模型与权限切换，以及对话压缩后重新观察。
- 已写入的历史变化后，若后续标记已有健康读取并已回本，服务端会重新观察。变化当轮计入，通常第 3 次、频繁变化时第 5 次才可能再次标记。未回本或缺少有效回读时暂停主动写入。员工继续正常聊天，不需要等满轮次或发送预热消息。
- 保留工具声明顺序、调用 ID、结果和原始附件。不要为了命中移除动态内容。遇到不安全块时服务端只考虑之前的稳定前缀。旧静态策略关于整个系统段的门槛不能直接套用到个人滚动路径。
- 千问 4 快速、Max 和 GPT-6.1 Terra 仍走原有自动缓存。客户端只读取原有 `usage` 和原单回执。无数据不补零，命中不得重复相加。任何模型都不能以缓存状态为由自动重试。真实对照须另行批准，详见[五模型预算、渠道限制及回滚](XL-01_缓存优化交接.md)。

此前非流式合成实测共 10 笔，Haiku 独立校准及新分支 4 轮、Sonnet 新分支 5 轮，合计实耗 8.26 KIE credits。两款第三轮首次标记均已报告读取，但按读写分项估算显著低于实扣。客户端不能把读取数换算成省下的积分，请按原单结算结果展示。该样本不覆盖真实 SSE，后续实测须单独授权。百炼无状态 Responses 继续关闭 Session 显式创建。

### 33 帧压缩回放对客户端的含义

无需新增请求字段、压缩标记、响应字段或订单接口。继续使用原生历史和分支身份。测试用的 A、B、C 标签及轮号不要传给服务端。不得用新分支来尝试重新写入缓存。

- 原样合成占位串触发安全筛选，符合条件的前缀不足，两款 Claude 均未请求显式写入。真实 `xl-chat` 仍使用千问自动缓存。
- 在单独构造的长文本对照中，模拟回读达标且已回本。A 同一分支和 B 切换分支都在第 6、7 帧普通观察，第 8 帧再次允许标记。C 连续两次改写后从第 6 帧重新观察到第 9 帧，第 10 帧才允许标记。这些轮次只说明模拟条件下的资格，客户端不能定时补发、预热或据此承诺缓存命中。
- 同企业、员工、模型和协议下，前一分支的创建成本尚未证实回收时，其他分支仍可聊天，但不能再次主动创建。切换分支不能解锁费用保护。见[测试范围和恢复判定](XL-01_缓存优化交接.md)。

## Windows、Mac 和网页版个人缓存接入（通用约定与静态回退）

本次沿用原聊天接口、认证、幂等、SSE 和查单格式，无需新接口。生产六笔原单中 Haiku、Sonnet 和 Terra 各两笔，读取与创建均为实报零。Claude 未传分支头且没有公共审批，两次普通请求未命中符合当前准入逻辑。三端共用首段 1449 字符不足以单独作为 8192 字符的公共前缀，不降门槛，不填充，不将完整私有上下文送审共享。[费用与证据边界](XL-01_缓存优化交接.md)另列。

### 客户端如何传分支头

1. 仅对希望参加个人前缀观察的 Claude Haiku 5.5、Sonnet 5.6，在同一会话分支的每次自然请求发送一个 `X-Cache-Branch`。建议生成 16 字节安全随机值并编码为 32 位小写十六进制。按当前账号、企业、模型和会话分支保存，不能跨员工复用。格式允许 16–128 位 ASCII 字母、数字、下划线及短横线。
2. 同一分支的普通聊天、流式请求、工具续传沿用同一值。不要按轮次、刷新、令牌轮换或工具调用重新生成。切换账号、企业、模型、分支、权限变化或重置对话时分配新值。同一分支原生压缩后保留原值，后端按实际前缀重新判断。每个新推理继续独立生成 `Idempotency-Key`。原请求断线时查原订单，不能通过新建分支或更换幂等键重发。
3. 无头只允许已审核的企业公共路径。空头、重复头和格式非法时禁止主动写入。有效头也不授予公共权限。没有已批准的公共前缀时才按个人范围观察。网页版沿用同源或现有受控代理，三端不得将原始分支值写入日志。
4. 仅在静态回退时，个人候选按开头连续的 `system` 文本总长度判断，至少 8192 字符。系统文本及与工具、`tool_choice` 一起序列化的前缀均不能超过 256000 字符。工具定义、参数顺序、选择和系统文本变化会改变前缀。时间戳、请求编号、UUID、外部或签名 URL、Base64 和长随机串等动态内容可能使其失去资格。不可为命中删除工具、权限、附件或历史。工具执行结果继续按原结构回传，不拼到系统前缀。
5. 静态回退使用隔离模拟供应商，在同一分支、同一模型、无公共审批且满足上述条件时，前两次自然推理应先获得明确零读且无创建的回执，第三次才有资格请求五分钟写入。若写入成功，第四次才可能读取这次写入。不要把第三次一定写入、第四次一定命中作为线上承诺。不得额外预热、补请求或因未命中重试。真实付费复验须另获授权。

GPT-6.1 Terra 保留自动缓存，客户端不加缓存键、Claude 标记或供应商会话指针。仍发送完整消息、工具和结果。后端兼容供应商 `usage.cached_tokens`，三端仍读取标准 `usage.prompt_tokens_details.cached_tokens`。不要把顶层值与明细相加。实报 0 与未报告继续区分。服务端诊断留在受控内网，客户端只需提供脱敏请求编号、模型和现有用量字段供核对。

## 2027-01-01 缓存用量兼容扩展

Windows、Mac、网页版沿用 [OpenAPI](xiaolan-openapi.json) v1.10.0-rc.1。无需改模型别名、正文或工具历史。**先接可选用量明细即可，旧客户端可不传新请求头。** 详见[缓存优化与费用核对](XL-01_缓存优化交接.md)。

`POST /api/v1/chat/completions` 的 JSON 回复读取 `usage`。流式请求同时传 `stream: true` 与 `stream_options: {"include_usage":true}`，按最后的用量帧统计一次。以下为模拟片段。

```json
{
  "usage": {
    "prompt_tokens": 10000,
    "completion_tokens": 500,
    "total_tokens": 10500,
    "prompt_tokens_details": {"cached_tokens": 9000, "cache_creation_input_tokens": 500},
    "completion_tokens_details": {"reasoning_tokens": 100}
  }
}
```

- 明细及其各字段均可缺失，缺失显示「未上报」，确切 0 显示 0。上例未缓存输入为 500，读取占总输入 90%。输入总数已含上报的读写量，思考量已含在输出内，禁止重复相加。Claude 分列输入与读写，后端已合并。GPT 原有总数不再叠加读取。
- 统计不参与扣费。订单查询仍按原单 `actual` 和 KIE 微积分字段对账，已确认聊天有可信明细时可从原订单恢复数字，不返回聊天正文。断线按原幂等键查单，不因缓存未命中、失效或信息缺失重发。
- 希望 Haiku 5.5 或 Sonnet 5.6 在未匹配公共审核时仍可参与个人前缀观察时，随每次自然请求携带一个可选 `X-Cache-Branch`。为当前分支生成 16–128 位随机 ASCII 标识，只使用字母、数字、下划线和短横线。同一分支连续使用，切换账号、组织、模型、权限、分支或重置对话后更换。同一任务裁剪历史无需换值。每次新推理仍使用独立幂等键。不得以手机号、令牌、原文或带签名的地址作标识。网页版仅使用现有同源入口或已授权代理，不扩大 CORS。
- 旧客户端不传该头时，仅允许已审核的企业公共前缀参与显式写入。重复、空值或非法的头不允许显式写入。开启滚动时合法头优先评估个人分支，即使公共前缀已审核也会继续评估个人历史。关闭滚动时才沿用公共优先的静态策略。静态回退时前导系统文本至少 8192 字符，系统文本、工具和选择须稳定且通过动态内容检查。前两次回执明确读取为零且未观察到创建后，第三次起才有机会写入。不要为了满足条件填充提示词或发起预热。Terra 保留自动缓存。
- Haiku 5.5 按样本估算写入 15、读取 1 credits/百万 Token，官方未确认。仅显式写入时按 18 预留（含 20% 安全余量），输出预算 420 时由 13 变为 19 积分，未指定时由 20 变为 26 积分。实际按 credits_consumed 结算。
- 通过显式准入的 Sonnet 按写入上限预留。例如 `max_tokens=420` 时，预留由 161 变为 201 积分，未指定时为 303 积分。余额不足可能在推理前拒绝。最终仍按 KIE 实扣及现有余数规则结算。旧客户端无分支头也可能因公共前缀增加预留。若不接受该影响，由服务端关闭主动写入。

### 请求兼容与历史保真

新客户端不必发送供应商缓存参数。后端统一决定缓存资格，完整 JSON 按目录的两个字节上限校验，仍校验模型权限、工具历史和附件。

- 请求顶层 `cache_control`、`prompt_cache_key`、`prompt_cache_retention` 及布尔 `store=false` 忽略。`store=true` 和 `previous_response_id` 拒绝。小蓝仍管理并发送完整历史，无需上传供应商响应指针。
- 忽略 `tools[]`、`messages[]`、消息 `content[]` 外层的 `cache_control`。不会递归清除工具 `function.parameters` 里的业务属性、调用参数或工具结果。客户端不要依赖传入的标记指定付费写入。空数组 `tools: []` 按未提供工具处理，此时不要发送 `tool_choice`。
- `system.content` 支持字符串或 1–64 个纯文本段。按顺序原样拼接，不插入空格和换行。若要保留分段间的换行，请显式写在文本中。不要在同一个数组混放公共和私有段并期望后端按数组边界拆分审核。公共 system 与员工私有信息应保持各自独立的消息，只有首条拼接后的完整公共文本和工具组合通过逐项审核才可参加企业共享。图片和视频仍限 `user`。

以下为模拟兼容请求正文。上游的首条系统文本为「保留商品原色。只根据资料回答。」，示例长度不满足显式写入条件。

```json
{
  "model": "claude-haiku-5-5",
  "store": false,
  "prompt_cache_key": "ignored",
  "messages": [
    {"role":"system","content":[
      {"type":"text","text":"保留商品原色。","cache_control":{"type":"ephemeral"}},
      {"type":"text","text":"只根据资料回答。"}
    ]},
    {"role":"user","content":"资料中是否给出商品颜色？"}
  ]
}
```

### 断线找回与企业统计

`GET /api/desktop/requests/{request_id}` 与 `GET /api/desktop/requests/lookup` 均可从本人原单读取用量。查找仍使用原请求幂等键和 `X-Original-Path: /api/v1/chat/completions`。已确认聊天的 `usage` 可含前述三种缓存和思考明细。未知字段按缺失处理，不能根据 `actual=0` 推断免费。以下为模拟回执。

```json
{
  "request_id":"b7d1e2d0-2e21-421f-9477-fc751d36ed89",
  "phase":"confirmed",
  "actual":0,
  "usage":{
    "prompt_tokens":10000,"completion_tokens":500,"total_tokens":10500,
    "prompt_tokens_details":{"cached_tokens":9000,"cache_creation_input_tokens":500},
    "completion_tokens_details":{"reasoning_tokens":100},
    "kie_cost_micros":60000,"kie_carry_micros":60000
  }
}
```

企业查询使用**网站当前企业 owner 或 admin 凭证**和 `X-Org-Id`。小蓝员工凭证不能调用。查询按订单创建时间，包含起点、不含终点。时间必带时区，跨度大于零且不超过 31 天。示例查询北京时间 1 月 1 日全天。

```http
GET /api/org/desktop/usage?since=2027-01-01T00:00:00%2B08:00&until=2027-01-02T00:00:00%2B08:00
```

```json
{"data":[{
  "user_id":"user-example","alias":"claude-haiku-5-5","model_id":"claude-haiku-5-5",
  "phase":"confirmed","requests":2,"credits":0,"tokens":21000,"images":null,"videos":null,
  "prompt_tokens":20000,"completion_tokens":1000,
  "cached_tokens":9000,"cache_creation_input_tokens":500,"reasoning_tokens":100,
  "cache_reported_requests":1,"cache_coverage":0.5,
  "cache_eligible_prompt_tokens":10000,"cache_hit_rate":0.9,
  "kie_cost_micros":210000,"kie_credits":"0.210000"
}]}
```

- 每行按员工、别名、实际模型、状态分组。仅已确认聊天参与新增汇总。输入、输出、缓存读写及思考分别汇总有效数值，量纲为 Token，缺报不补零。历史客户端要允许新字段缺失或为 null。
- 样本两单中仅一单明确读取量且输入为正，`cache_reported_requests=1`，`cache_coverage=1/2`。实报读取为零仍计入可比订单。命中率用 `cached_tokens / cache_eligible_prompt_tokens`，此处为 90%。无可比订单时已确认聊天的覆盖率为 0，命中率为 null。跨组汇总应先合计可比输入和读取，避免平均百分比。
- `kie_credits` 为六位小数的供应商费用字符串，等于 `kie_cost_micros / 1000000`。不要累计余数快照，也不要与员工实扣整数 `credits` 相加。

### 企业公共前缀联调

沿用原鉴权、可选的 `X-Cache-Branch` 和幂等机制，不新增公共数据上传接口或共享开关。各员工独立生成分支标识，禁止为命中共用分支、凭据、幂等键或其他员工的上下文。仅经后台审核的 Haiku 5.5 和 Sonnet 5.6 首个 system 纯文本块及完整工具组合可参与企业级判断。首块至少 8192 字符，内容必须对企业全员公开。账号偏好、部门规则、权限、记忆、私有工具和素材不得拼入公共块。

服务端按实际发给模型的工具定义、工具选择和首块精确匹配。模板或工具变更应保留业务所需的内容和权限，必要时重新送审。两名不同员工的自然请求均明确零读取后才可能从第三次起写入。不会把一名员工的答复或会话返回给另一名员工。命中率和隔离情况不可仅凭客户端回执判断，参见[八笔历史实测及审核步骤](XL-01_缓存优化交接.md)。

隔离验收使用模拟数据核对旧响应、零值、缺失、重复 SSE 事件、工具结果续传、图文混合、模型切换及同一分支并发。为两个合成员工使用相同获批公共段及不同私有后缀，确认只在公共首块出现可选标记，私有后缀仍逐次完整传递，分别核对答案、费用与权限。改变企业、模板、工具或工具选择后不得沿用旧资格。正式付费测试需另获授权。

## v1.10.0-rc.1 小蓝 KIE 聊天（原有契约）

Windows、Mac 和网页版沿用现有小蓝 Bearer 和 X-Org-Id。刷新 GET /api/desktop/bootstrap 和 GET /api/v1/models，按当前组织和员工的目录显示模型。没有返回时隐藏对应入口，保留默认千问。切换账号、企业或模型后刷新权限。无需员工填写供应商密钥。选择以下模型时，聊天内容、工具上下文和相关图片会由 KIE 渠道处理。

| 客户端选择 | 请求 model | 上下文 / 最大输出 Token | 工具 | 思考 |
|---|---|---:|---|---|
| Claude Haiku 5.5 | claude-haiku-5-5 | 1,000,000 / 128,000 | 支持 | 关 |
| Claude Sonnet 5.6 | claude-sonnet-5-6 | 1,000,000 / 128,000 | 支持 | 开 |
| GPT-6.1 Terra | gpt-6-1-terra | 1,050,000 / 128,000 | 支持 | 关 |
| Gemini 4 Hydrogen | gemini-4-hydrogen | 1,000,000 / 64,000 | 关闭 | 关 |

四款均按目录选择普通聊天或 SSE。仅在 vision=true 时接受图片，全历史最多 8 张，混用工作区与 Base64 也合计最多 8 张，视频输入关闭。整包按目录容量校验，保留单条用户消息 1–64 段、图片尺寸与权限校验。优先传本人有权访问的 asset_id。旧会话超限时提示用户选择合适模型，不能静默去掉图片或工具历史。tools=false 时不发送工具定义、调用或续传结果。

### 请求与对账

POST /api/v1/chat/completions 仍使用原格式。以下为示意，实际联调时替换素材编号，每次新推理使用独立的 Idempotency-Key。工具结果续传也属于新推理。

```json
{
  "model": "claude-haiku-5-5",
  "stream": false,
  "max_tokens": 420,
  "messages": [{"role":"user","content":[
    {"type":"image_url","image_url":{"asset_id":"4c328dd8-203d-4331-8978-f340abe92fab"}},
    {"type":"text","text":"识别截图中绿色按钮的文字"}
  ]}]
}
```

从 X-Request-Id 读取原单编号，用 GET /api/desktop/requests/{request_id} 查询。断线未取得编号时，改用 GET /api/desktop/requests/lookup，附原 Idempotency-Key 和 X-Original-Path: /api/v1/chat/completions。不要重新提交推理。以下为从零余数开始、先花 0.02 分后再花 0.01 分的第二笔示例。

```json
{
  "request_id":"b7d1e2d0-2e21-421f-9477-fc751d36ed89",
  "phase":"confirmed",
  "actual":0,
  "usage":{"prompt_tokens":849,"completion_tokens":7,"total_tokens":856,"kie_cost_micros":10000,"kie_carry_micros":30000}
}
```

此笔费用为 0.01 分，整数余额实扣 0 分，结算后有 0.03 分待累计。费用除以 1,000,000 展示，先按整数精度运算，不能逐单向上取整。查历史时仍显示原单快照。若响应中断或供应商费用无法核实，先查询原单。actual=null 表示未结算，不能视为免费或自动重发。字段缺失时仅展示原有整数扣费。详见[结算及回退规则](TECH_小蓝接口契约与验收.md)。

KIE 聊天的失败退款按本文开头的新策略处理。不要重复发起推理。GPT 工具选择仅支持 auto 和 none，强制指定工具会在预扣前拒绝。

联调先用模拟数据覆盖不同账号的目录、图片、SSE、工具调用与续传、无工具模型拒绝、断线找回及跨模型结算。已有 Haiku 5.5 合成素材测试只验证了私有 OSS 短链、识图及工具续传，未覆盖四款模型的小蓝生产端到端链路。新增付费测试需另行确认。

## v1.9.0-rc.1 小蓝多轮视觉输入（千问及旧版兼容）

本节覆盖旧版聊天媒体数量规则。继续使用小蓝 Bearer、X-Org-Id 和每次推理独立 Idempotency-Key。无需改变 OpenClaw 的上下文管理、工具和附件格式。不要为了满足数量限制静默移除、缩放或截断历史。

### 读取模型能力

GET /api/v1/models 的 data 条目示例，展示四项上限均开放时的默认配置，其他字段省略。

```json
{"data":[
  {"id":"xl-chat","context_window":1000000,"capabilities":{"type":"chat","stream":true,"tools":true,"thinking":false,"vision":true,"video_input":true,"max_workspace_images":250,"max_workspace_videos":64,"max_inline_images":250,"max_inline_videos":64}},
  {"id":"qwen4-max","context_window":1000000,"capabilities":{"type":"chat","stream":true,"tools":true,"thinking":true,"vision":true,"video_input":true,"max_workspace_images":2048,"max_workspace_videos":64,"max_inline_images":250,"max_inline_videos":64}}
]}
```

- 先核对模型权限、vision 或 video_input。工作区另需 bootstrap.workspace 和 workspace_chat 为 true。未开放模态返回 0，工作区关闭时只关闭对应工作区配额。切换组织、模型或权限后重新读取。文本模型不启用媒体。
- Windows、Mac、网页均按每个字段独立校验 Number.isSafeInteger(v) && v >= 0。0 禁用，不得用 v || 8。仅在对应模态获准且字段缺失或非法时分别回退到图片 8、视频 1。旧后端未提供分项时，全历史合计仍按 8 和 1。
- 两个新增字段 max_inline_images、max_inline_videos 用于 Base64 data URI。每类先分别检查工作区和内联，再校验该类合计不超过两个上限的较大值。例：快速版 249 个图片引用和 1 张内联图能通过数量检查，250 个引用再加 1 张内联图会超限。深度版 300 个引用加 1 张内联图不退回 8 张。
- 服务端分别读取 DESKTOP_QWEN_FAST_ 和 DESKTOP_QWEN_MAX_ 加 MAX_WORKSPACE_IMAGES、MAX_WORKSPACE_VIDEOS、MAX_INLINE_IMAGES、MAX_INLINE_VIDEOS，可独立调低。无须客户端设置。调整后重启服务并重新读取目录。

### 聊天与恢复

POST /api/v1/chat/completions 示例，跨消息相同素材计两次，校验原件和临时授权只执行一次。替换为本人有效 UUID。示例不构成付费测试授权。

```json
{"model":"xl-chat","stream":true,"max_tokens":512,"messages":[
  {"role":"user","content":[{"type":"image_url","image_url":{"asset_id":"4c328dd8-203d-4331-8978-f340abe92fab"}},{"type":"text","text":"识别按钮"}]},
  {"role":"assistant","content":"在右上角。"},
  {"role":"user","content":[{"type":"image_url","image_url":{"asset_id":"4c328dd8-203d-4331-8978-f340abe92fab"}},{"type":"text","text":"再核对一次"}]}
]}
```

- 全历史按出现次数计算，保留每处位置和顺序。单条用户内容数组仍为 1–64 段，含内联媒体时整包 4 MiB。图片 400 万像素、长边 8192，MP4 最长 60 秒、长边 3840、最多 8,294,400 像素。延续原格式校验，禁止任意外链。模型实际视频时长还受上游规则约束。
- 超数量在读取工作区、签发、预扣及供应商请求前返回 HTTP 400。例如 error.code 为 invalid_media，error.message 为“工作区图片数量 251，允许上限 250”。保留 X-Request-Id。不要用相同请求循环重试。权限关闭可返回 unsupported_capability 或 model_forbidden。请求体超限沿用 invalid_request。资源不足或素材准备超时按 503 media_capacity 退避，订单受理不明时先找回原单。
- 数量检查通过仍需满足输入与输出合计窗口。服务端按历史文本、工具参数、图片尺寸、视频时长和输出预算预估。视频只按时长粗估，无法预测实际抽帧。预估可能偏高或偏低，不等于精确分词。视觉预算检查可能在签发部分原件后拒绝，但在预扣前执行。精确 Token 及最终受理由百炼决定，积分仍按原有上游用量结算。重复引用不免推理费。
- 多轮截图推荐只传 asset_id。工作区原件逐个处理，不长期占用解码资源。素材准备按 300 秒代理等待预留余量，工作区解析时检查 240 秒和签名寿命 80% 的较小值。过期不会继续使用旧地址。工具结果避免附带重复 Base64。保持原 15 个任务名额、16 张 Sunburst 参考图、上传及领取契约不变。

### 选值依据与验收边界

两款均走百炼 OpenAI 兼容调用。[快速模型](https://help.aliyun.com/zh/model-studio/qwen4-35b-a3b) 与[深度模型](https://help.aliyun.com/zh/model-studio/qwen4-max) 均有百万上下文。[视觉输入说明](https://help.aliyun.com/zh/model-studio/vision)列出 Max 的 URL 图片 2048、通用 Base64 图片 250、视频文件 64。快速版 URL 未单列，以通用内联图片数量 250 作为可下调的候选保护值，未证实为服务商硬上限。两款的多视频及混合边界尚未在正式账号验证。项目 MP4 60 秒是本地校验值，官方对未单列模型给出的通用时长为 2–40 秒，先用短片联调。

隔离验收先检查目录及权限降级，再模拟 8、9、16、30、64、100 轮截图、工具续传、超限与退款。用小图验证超长重复引用，不能把重复 ID 测量等同于大量独立原件。真实调用、生产网络和并发承载另行授权。

## v1.8 工作区与异步队列整合联调（本地候选）

参见[素材、聊天和图生图样例](TECH_小蓝接口契约与验收.md)及[整合版 OpenAPI](xiaolan-openapi.json)。尚未发布。本次基于 2f4f9c7a，包含两轮功能，沿用 411 和 412 两个迁移。按编号顺序执行，回退前停止相关写入并核实待处理订单，按相反顺序检查回滚条件。

联调主流程为先查重，未命中再上传，再以 JSON image_asset_ids 和 Prefer: respond-async 提交编辑，按原单订阅或批查，确认后免费领取，并检查网站“下载”目录和小蓝素材列表。模拟网站占满 15 席、排队中取消或删除素材、存储中断、恢复后补位及归档。核对同键同单和最终净扣费。排队记录与日志中不得出现签名地址。只用隔离数据与模拟供应商。

签发多个素材时按张续租，发送前再次验证认领身份。默认单次认领有效期 60 秒，续租不延长默认 600 秒总排队时限。认领过期但未交接时释放占位并以原单再排队。已有新工作进程接管时，旧进程不能再发送、退款或释放接管者名额。开工前超过总时限按未提交退款。

1. 使用隔离的组织及两个员工，先读 bootstrap 和模型能力。模拟工作区未挂载、恢复、撤权、切换组织和删除，确认旧素材不可跨身份使用。
2. 网站上传后从小蓝按摘要查找，反向验证小蓝上传后网站可读。检查 Range、缩略图、同键重放、错误格式和订阅变化。客户端素材缓存按组织和员工隔离。
3. 模拟聊天图文、视频、流式工具续传及有序编辑。不得直传外部 URL、保存模型签名或写入日志。按当前目录测试工作区 8 MiB 和内联 4 MiB。
4. 仅在新建隔离库验证 412 迁移及回滚。归档沿用 desktop_inference 的原订单和既有恢复进程，只处理开启后有归档标记的已确认订单，不扫描导入旧订单。归档失败按 30 秒起指数退避，最长间隔 12 小时，36 次后保留待人工核查。已登记后删除的文件不自动重建。未处理完归档时禁止回滚。
5. 验证图片和视频领取独立于归档。内部视频归档上限 100 MiB，单次桌面上传限额见接口契约。部署前另行核对 NAS 挂载、登记权限、FFmpeg、私有 OSS 读签及 desktop-input/ 生命周期。未授权真实付费测试或部署。

### WebP 查重复测（78aeab7a 后续修复，待发布）

修复生效后先用原员工重新登录，直接按现有原件摘要和大小调用 resolve，预期返回已有素材编号。再次登录后重复查询并核对编号、摘要和大小，不上传第三份原件。已有重复条目保留，指定目录时仍须同时传目标目录和名称。旧目录中误登记为普通文件的 WebP 经原件和权限核验后沿用原编号。查重不依赖主机 MIME 表，上传和查询均校验真实格式。Sunburst 编辑仍只接受 JPEG 和 PNG。本项无需推理或生图。

### 1.8.0-rc.1 联调边界

- 服务端分阶段开关为 DESKTOP_WORKSPACE_ENABLED、DESKTOP_WORKSPACE_CHAT、DESKTOP_WORKSPACE_EDIT 和 DESKTOP_WORKSPACE_OUTPUTS。默认启用，仍须满足网站工作区、设备会话、组织和模型能力条件。客户端仅在 bootstrap 对应值为 true 时启用，收到撤权或切换企业后清空本地引用缓存。前述四项与生图队列能力分开判断。
- 聊天发送前按摘要 resolve，手动上传补 target_dir 和 name。应用以服务端返回的 UUID 为准。列表无内联缩略图时使用独立 JPEG 接口。下载使用 offset 和 limit，按原字节拼接并校验。完整样例见接口契约。
- 上传、查找、签发、下载、归档与重复领取均不加模型费用。多轮素材理解仍计实际输入 Token。批量编辑每图一个独立键、一个原单。网站和小蓝共享员工 15 个活跃名额。异步提交每分钟员工 50、出口 150，订阅与批查每次 50，领取每分钟员工 30，员工并发 2，全局 4。归档与本地保存互不依赖。
- 工作区原件沿用网站存储，本次无新增员工总容量或固定到期日。部署环境实际 NAS 配额、备份、对象清理与离职留存政策仍须核实。离职撤权停止新增读取和签发，不自动清空员工文件。网站删除使引用失效，本机副本由客户端独立管理。不要将已签发的临时链接视为可即时撤销。
- 供应商使用后端短期签名原件，按企业、员工、原文摘要和六小时窗口复用私有副本。授权最长 900 秒，desktop-input/ 需配置至少一天的对象生命周期。本地仅模拟上游取件，真实百炼、KIE、NAS 和 OSS 策略尚未联验。
- 本轮没有新增迁移。整合候选仍包含 411、412，不直接对已有数据库操作。异常记录仅留北京时间、请求编号、接口模板、状态、错误码、原单阶段和实际扣费，禁止记录请求原文、文件名、凭据或签名链接。

## v1.7 第八轮 · 图片逐张通知（本地候选，未部署）

[OpenAPI](xiaolan-openapi.json) 与[接入示例](TECH_小蓝接口契约与验收.md)配套。先用模拟数据验证。生产目录未声明新能力时保持原有路径。

1. 按现有价格展示整批预计费用，由员工一次确认。按张保存占位符、幂等键、路径与订单 UUID。逐张预扣结算，整批不保证全部受理。分散提交，避免一次上传 50 份参考图。
2. 沿用网站 /api/ws 和 Redis 通知通道。桌面专用取票和批查使用小蓝身份，网站 /api/auth/ws-ticket 和 /api/tasks/pending 保持网站登录边界。按订单订阅，逐张下载保存并替换原占位。不要把图片正文带回工具续传。
3. 重启时合并本地未保存清单和 recover 结果，断线补查，在线以推送为主。测试多端同时登录、跨组织隔离、遗漏、重复与乱序。领取失败显示“生成完成，待保存”，只重试领取。
4. 已配置回调时复用网站供应商回调入口，唤醒原单并由后台查验后结算。回调早到或遗漏时由调度约 15 秒后补查。客户端不查询供应商。沿用桌面临时结果领取机制，不向网站会话复制文件。
5. 发布前验证 411 迁移、Redis 持久化、反代 WebSocket 升级、回调地址和领取内存余量。未授权生产部署或付费测试。

## v1.6 第七轮 · 图片异步队列（开发候选，待部署）

[OpenAPI](xiaolan-openapi.json) 在 v1.6 时共 22 条路径。[请求、状态及计费说明](TECH_小蓝接口契约与验收.md) 适用于 Windows、Mac 和网页版。生产目录未声明 async_queue 时继续使用同步模式。

1. 每张先保存随机键和原路径。只在新能力开启时添加 Prefer: respond-async，按张显示排队、生成中、已完成待下载、已退款。子任务等待期间不要长期占用一条聊天流。已完成图片保留回显，汇总轻量工具结果后续传一次。
2. 用模拟供应商验证网站占 2 个名额、两个桌面会话合计投递 17 张时最多运行 13 张，释放后补位。图生图同时验证多张参考图顺序，换序同键须冲突。提交限速与下载限速分开管理。仅在无批查时，17 张轮询建议分散至至少 12 秒一轮，按同 IP 活跃设备数进一步降速。
3. 断网或重启后先恢复本地队列，找回并查询原单。取消与开工竞态以服务端为准。只对 confirmed 发起领取。核对预扣和最终净额，领取失败不再次下单。记录脱敏编号与阶段，不保存令牌、临时签名地址、提示词或图片正文到日志。
4. 未批准真实扣费压测。发布前核对 411 迁移、后台图片调度运行状态、Redis、私有对象生命周期及可用内存。迁移后有队列历史时回滚脚本拒绝删除队列字段。不可直接回退到会把排队预扣当作过期预扣释放的旧工作器。

### 队列运行与恢复边界

- 桌面订单同时作为持久任务，沿用 desktop_inference 与 credit_transactions 的单次预扣。任务与网站图片一起进入 ChatImageLifecycle.scan 和 FairBackgroundJobs，由 TaskLimitService 以组织和员工控制名额。小蓝不生成虚构的网站会话。旧版同步等待与新异步请求共用订单，同键重放返回原 X-Request-Id。
- SQL 认领和开工分开。开工前再次确认成员、模型、价格和认领身份。开工与取消在原单上互斥。参考图在私有对象存储内按序暂存，仅持久化有序摘要及必需参数，后台按原编号重新签读。上传、解码与下载不占用等待期间的进程处理名额。保留低内存保护，压力时暂停开工并继续处理已有回执。
- 进程重启时重新扫描原单，已获供应商编号仅查原单。提交响应丢失且受理未知时保留 running 和原冻结，交由原单对账，不自动退款、不补发。小蓝聊天心跳间隔 45 秒，独立租约 180 秒，异常退出后由下一次名额查询或申请清理过期占位。
- 运行依赖共享 Redis。应用进程重启与 Redis 数据全失须分开验收。Redis 清空后，小蓝新图片需等该员工已有小蓝图片重新登记。网站和聊天可在恢复空窗内先占名额，无法保证全量丢失期间跨端严格上限。生产应保持 Redis 数据持久化和恢复，故障切换先核实共享名额。

## v1.5 第六轮 · 千问图片和视频理解（历史版本）

开发基线 `2e460866`。本节为本地候选，不能作为生产部署回执。见 [OpenAPI](xiaolan-openapi.json) 和 [混合请求示例、错误、计费与容量](TECH_小蓝接口契约与验收.md)。客户端沿用公司域名和原登录流程，Windows、Mac、网页版均不需要供应商密钥。无需调整传输格式。

1. 上线后刷新 GET /api/v1/models。蓝创有效成员在已验证渠道及开关开启时应看到下表。缺字段按关闭处理。切换账号、撤权、切换模型时，重查全部历史附件是否可发，不要悄悄去掉素材。
2. 先用本地模拟检查粘贴截图、1 张 JPEG、多张 PNG/WebP、短 MP4、图文视频同发、超限和错误展示。客户端先按最终 JSON 的 UTF-8 字节数检查 4 MiB。多轮重复带回媒体也计入。不要把 data URI 或登录头写到日志。
3. 收到 503 media_capacity 时保留草稿，稍后再试。大文本同样可能遇到这个限制。遇到断流或未知结果，先用 GET /api/desktop/requests/lookup、原请求路径和幂等键取回原单，再按请求号核查。不可换键重复提交。已完成的工具调用以新一轮续传，不应重复执行本地工具。
4. 本次批准的 6 次真实推理已用完。后续员工端真实验收先确认费用。验证普通与 SSE 输出、工具执行及续传、usage、请求号、账单终态和余额。不要重复生图或生成视频。

| 别名 | vision | video_input | thinking | stream / tools |
|---|---|---|---|---|
| xl-chat | true | true | false | true / true |
| qwen4-max | true | true | true | true / true |

### 服务端启用和回退

仅限已验证的百炼 https://dashscope.aliyuncs.com/compatible-mode/v1 及现有企业授权。DESKTOP_QWEN_FAST_VISION、DESKTOP_QWEN_FAST_VIDEO_INPUT、DESKTOP_QWEN_MAX_VISION、DESKTOP_QWEN_MAX_VIDEO_INPUT 默认开启。缺 WebP 解码能力时关闭图片，缺 ffprobe 时关闭视频。按原环境配置流程将对应变量设为 false 并重启相应应用后，刷新模型目录验证。其他模型、生成接口和员工价格不变。

### 2026-12-29 验证记录

使用项目本机配置的百炼账号，隔离进程调用项目适配器的请求构造方法，向百炼 Chat Completions 发出 6 次流式请求，每次输出上限 512，不重试、不走员工订单。以下为返回的输入 / 输出 Token。未核实本地与线上密钥是否相同，尚未进行正式站点员工端到端验收。

| 合成素材 | xl-chat | qwen4-max | 观察 |
|---|---|---|---|
| PNG、JPEG 与文字 | 166 / 4 | 165 / 40 | 按顺序返回红、黄 |
| MP4 与文字 | 292 / 4 | 321 / 31 | 返回蓝、绿 |
| WebP、MP4 与文字 | 529 / 35 | 528 / 489 | 两款均返回 report 工具调用，Max 参数还含额外颜色词，仅确认调用和素材传输 |

按[快速版](https://help.aliyun.com/zh/model-studio/qwen4-35b-a3b)和[深度版](https://help.aliyun.com/zh/model-studio/qwen4-max)北京公开价估算共 0.027438 元，实际以供应商账单为准。单图、工具续轮、员工扣费与退款采用隔离回归验证。未额外请求真实模型。

### 容量判断

只读快照显示主机约 7480 MiB，可用 1141 MiB，无交换空间。单次本机合成 4,168,805 字节 PNG 聊天请求通过模拟上游，含测试客户端的进程峰值从 136.8 增至 161.4 MiB。该值不是生产并发容量上限。保留 4 MiB，校验按附件顺序进行，MP4 经本地临时文件探测，预扣摘要使用 MIME 和 SHA-256，跳过媒体请求正文遥测。仍有 HTTP、JSON 与解码缓冲区开销。

如需长视频，建议另立上传接口，先由公司后端鉴权和签发短期上传凭证，将分片写入私有存储。服务端校验归属、摘要、格式、时长与配额，聊天只接受绑定员工和组织的短期附件 ID。验证百炼取件方式、过期回收、并发内存及存储费用后再开放。本轮未新增上传或存储费用规则。

## 千问 4 定向复验（本地候选，部署后生效）

默认 xl-chat 替换为 Qwen4-35B-A3B，标为快速；另列 qwen4-max，标为深度思考，仅手动选择。读取 display_name 和 capabilities.thinking，旧版缺字段时兼容。不要在请求体设置 enable_thinking 或 reasoning_effort。收到的正文仅显示最终回答，勿要求或记录内部推理过程。其余 DeepSeek V4 Pro、Kimi、图片与视频按目录显示。

先离线检查目录、普通聊天、SSE 终止与用量、工具调用续轮、撤权和余额不足。新付费测试须先确认费用。按[计费表](TECH_小蓝接口契约与验收.md)核对原单预留、实际扣费和释放差额，保留请求号。下方 v1.3 与 v1.4 模型名仅为历史记录。

## DeepSeek V4 Pro 定向复验（本地候选，待部署）

刷新目录后选 deepseek-v4-pro；旧客户端传 deepseek-v3.2 也只调用 V4 Pro，不接受第三方托管 ID。沿用 v1.4 请求结构。真实测试需先确认费用，再分别试普通、SSE、工具续轮。该版 max_tokens=160 的 29 分预留仅作历史记录，当前按新费率预留，最终以原单 actual 为准。失败记录 HTTP、公司请求编号、错误码和退款状态，不换键重放。模型在目录可见不等于该账号已经能生成。

## v1.4 第四轮定向复验

保留 v1.3 的别名、请求及员工价格。新增两个只读 GET，共 21 条 OpenAPI 路径。二者须带桌面 Bearer 和 X-Org-Id，均按当前企业与员工隔离。客户端先持久化原 POST 的路径和随机幂等键，再发请求；不要将键、授权信息、图片内容或临时链接写入日志。

1. 已知原编号时 GET /api/desktop/requests/{request_id}。若连接中断、代理返回 HTML 502 或缺编号，用 GET /api/desktop/requests/lookup，头 Idempotency-Key 传原键，X-Original-Path 传原 POST 完整路径（如 /api/v1/images/edits，无域名、无参数）。支持图片生成、编辑、聊天和视频生成，限每分钟 60 次。返回 request_id、phase、actual、usage。查单的 X-Request-Id 仅为此次追踪号。404 可能是原单尚未落库，不要自动重发付费请求。
2. 原图片单 confirmed 后 GET /api/v1/images/{request_id}（每分钟 10 次）。只读查询供应商原任务，仍需该图片模型权限。成功返回 created 与 data[0].b64_json，立即解码保存，检查原单 actual 和余额不变。409 image_not_ready 稍后查单，image_refunded 不再领取；502 image_result_unavailable 或 504 upstream_timeout 可稍后按原编号再取，持续失败联系后台，临时文件有保留期限。禁止重发原付费订单。
3. size=1024x1024 表示 1K、1:1，auto 表示 1K 自动比例。以解码后的实际像素为准。1254×1254 PNG 在现有限制内可作编辑参考，不裁切、不缩放、不增加费用。低内存或图片处理槽位用尽时返回 503 image_capacity，拒绝发生在新预扣之前。主机强制终止进程时仍可能没有 JSON，按步骤 1 恢复。
4. 历史 v1.4 方案（V4 候选上线前）仍传 deepseek-v3.2，小蓝通过原百炼账号转交 siliconflow/deepseek-v3.2，网站不变。先模拟普通、SSE、工具续轮及异常退款。新增真实调用先向用户确认费用。不要重复测试已成功的付费项目。
5. 仅回传北京时间、客户端版本、路径、HTTP、错误码、原单及查询追踪号、phase、actual、余额差和图片解码结果。不要附原图。

## v1.3 视频联调（本地候选）

1. 用原 Bearer 和 X-Org-Id 查 bootstrap 与模型目录。仅向有效蓝创员工开放。聊天默认 xl-chat，另有 deepseek-v3.2、kimi-k2.5。图片仅 Sunburst。视频须配置 KIE 和私有存储，参考音视频还需 ffprobe。
2. POST /api/v1/videos/estimate 用 JSON 和唯一 Idempotency-Key。Wan 默认 720p 5 秒，预留 80 分。Kling 用 everydayai-kling-4 且须显式 sound 为 true，默认 1080p 5 秒，预留 213 分。均指无视频参考的普通动态范围。报价不扣费。

```json
{"model":"everydayai-wan-3","prompt":"文具包装正面，镜头缓慢推进","duration_seconds":5,"sound":false}
```

3. 展示 max_credits，经员工确认后，300 秒内以相同键和相同内容加 quote_id、max_credits 两字段 POST /api/v1/videos/generations。202 仅表示受理。quote_invalid 需重新报价。重复提交按 409 返回原单时查原编号，超时不得换键重发。
4. GET /api/v1/videos/{request_id} 查看 phase、actual、max_credits 和 url。仅 confirmed 且有 url 时及时下载。链接临时有效，后续依赖供应商保留结果，不承诺永久可取。refunded 表示退款，unknown 保留原单待核。禁止记录链接和素材。按每分钟报价 20、提交 6、查询 120 次限流。
5. assets 最多 20 个，每项传 kind、mime、data_base64，不传外部 URL。整个 JSON 含 Base64 最多 48 MiB。图片为 JPEG 或 PNG，单张最多 10 MiB。参考视频 MP4 需服务端测得整秒，参考音频 MP3 或 WAV。按模型校验组合。Kling 使用 image、end_image 和最多 8 个 keyframe，或使用 reference_image、reference_video 进入参考模式。Wan 可使用 reference_audio。详见[参数校验](../../backend/services/kie_video_models.py)和[价格及回退](TECH_小蓝接口契约与验收.md)。

本页对应任务树内的隔离开发版本。先看[主管方案与进度](TECH_小蓝公司后端接口开发方案.md)、[报文样例及验收矩阵](TECH_小蓝接口契约与验收.md)和[桌面接口 OpenAPI](xiaolan-openapi.json)。生产启用范围见下文，发布状态另查受控发布回执。

## 生产接入

[生产装配](../../backend/services/desktop_production.py) 仅由 APP_ENV=production 的服务入口加载。仅开放给蓝创组织（发行配置取 COMPANY），沿用员工身份校验，小蓝白名单免个人订阅。平台模型密钥在服务端使用。默认 API 来源为企微回调的 HTTPS 站点，回调不匹配时拒绝扫码。访问令牌 900 秒，设备会话最长 30 天。限流值见 QUOTAS，按 60 秒窗口执行。

登录页优先以顶层窗口打开返回的 qr_page_url，跨源 iframe 未授权。亦可使用 wecom_browser 和本机环回。受控发布重载现有代理，不安装仓库的首次配置模板，实际日志及嵌入策略须独立核查。398 与 399 在迁移事务中临时补齐外键列授权，保留原有授权。真实客户端、供应商计费与企业扫码仍需联调。以下隔离操作约束仅适用于本地复验。

### 2026-12-28 第二轮联调

- 08:52:31 生产数据库记录了 desktop_admit_wecom 对 organizations 的行锁等待超时。已绑定员工不占用新名额，[401](../../backend/migrations/401_desktop_admission_lock.sql) 改为共享锁。首次入企仍独占核验容量、审批、移除记录和有效尝试。组织实际变更期间仍可能安全拒绝。[回退](../../backend/migrations/rollback/401_desktop_admission_lock_rollback.sql) 恢复 399 函数及原权限，不清表。
- 桌面分支复用 GET /api/auth/wecom/callback。回调成功和失败均返回 X-Request-Id。失败保留 HTML 400，新增 X-Error-Code 和页面上的编号。wecom_admission_busy 表示准入锁繁忙，应重新发起扫码。wecom_state_invalid 表示状态已失效或已使用。wecom_admission_denied 需核对企业绑定或准入资格。只反馈时间、编号和错误码。原网站回调和 16 条客户端接口参数不变，该浏览器回调不在桌面 OpenAPI 清单内。
- 回调页显示成功后，原客户端领取结果，校验 state 后换码，核实 bootstrap 员工身份、余额及能力，再查模型目录。重复回调必须拒绝。不要使用旧尝试或把浏览器地址发给后端。

### 2026-12-28 登录复验

- 公司站点的 `wecom_qr` 成功页和已验证的扫码成功回调仅允许 `https://everydayai.com.cn` 和 `http://127.0.0.1:18797` 作为祖先。Windows 固定绑定该回环端口，端口占用时请报错，不换用其他端口或 localhost。使用原始 iframe 地址，保留企微脚本权限和足够显示空间。由原客户端轮询 result 并换码，不依赖 iframe 消息作为授权。刷新先取消旧尝试再 start，过期重新申请，不复用旧票据。外部浏览器方式、网站回调及错误页没有新增放行。
- 旧版 d0344947 的扫码页仅放行 login.work.weixin.qq.com，真实 Chrome 拦截了 SDK 首次加载。修订后桌面页 frame-src 与消息来源均限 HTTPS 的 open.work.weixin.qq.com 和 login.work.weixin.qq.com。消息必须来自本页二维码子窗口。nonce、一次性 state、PKCE 和发起方校验保留。
- 新建尝试并顶层打开一次性页面，核对最终响应头和可识别的二维码。员工确认后原发起端轮询 result，校验 state，使用原 verifier 换码并请求 bootstrap。不能复用旧窗口、页面票据或已取消的尝试。浏览器能识别二维码不代表已完成员工确认。
- Redis 6.2 不支持 PEXPIRE LT。授权码改为在原事务内检查剩余毫秒数并只缩短到最多 60 秒。密码或短信登录验证成功后都经过此步骤。
- 短信发送和登录须沿用同一尝试及密钥，验证码按六位字符串保留前导零。不要预先核销，使用最新发送的登录码。旧日志缺少细分原因，400 不能直接认定输错。复验失败只回传请求号、接口、时间与错误码，后端按请求号查阶段，禁止转发原始 URL、授权码、短信、手机号、密码或令牌。

## 1. 怎样接入隔离环境

[应用工厂](../../backend/main.py) 接受 `create_app(desktop=...)`。由服务端构造 [DesktopServices](../../backend/api/routes/desktop.py)，提供 sessions、identity、sms、wecom、catalog、ledger、enforce_limit、chat 和 images。缺少依赖不能启用。仅在本任务独立测试环境装配，不能由请求头、客户端参数或模型指定供应商、账本及企业授权。

- 先接隔离 Redis、全新本地 PostgreSQL、模拟短信、企微、图片存储和推理供应商。限流器必须有各动作的额度和可信来源，禁止直接信任客户端提供的转发地址。持久会话使用 PersistentDesktopSessions，重新启动后复核撤销和已用刷新凭据。
- 企业管理员须确认企业应用、可见范围、可信域、公司 HTTPS 来源和 `/api/auth/wecom/callback`。企业配置缺失时拒绝。首次自动入企要求批准记录有效、审批后核查过移除历史且无移除。手机只登录已绑定的有效员工。禁用后重新调用必须拒绝，企微离职同步时延仍须实测。
- 主机发起登录，桌面 Gateway 独占领取凭据、PKCE verifier 和刷新令牌。本机浏览器不得持有刷新令牌。所有样例均使用虚构数据，不记录令牌、授权串、手机号、正文及图片。真实短信、模型、对象存储和企业测试需另外落实授权。

## 2. 按调用顺序核对

| 实际入口 | 客户端行为及断言 |
| --- | --- |
| POST `/api/desktop/auth/start` | 默认 wecom_qr，打开返回的公司扫码页。GET `/api/desktop/auth/qr` 是页面，不在 OpenAPI 中。wecom_browser 作为同机浏览器兼容方式。 |
| POST `/api/desktop/auth/result`、`/api/desktop/auth/cancel` | 原端凭尝试标识和独立领取凭据查询。二维码刷新、取消或切换时废弃旧尝试，迟到回执不能覆盖新登录。 |
| POST `/api/desktop/auth/send-code`、`/api/desktop/auth/login/phone`、`/api/desktop/auth/login/password` | 分别使用 sms 或 password 尝试。短信登录直接提交验证码，不预调网站 verify-code。手机号和密码禁止写入日志。 |
| POST `/api/desktop/auth/exchange`、`/api/desktop/auth/refresh`、`/api/desktop/auth/logout` | 核对客户端状态再换码，轮换后替换旧凭据，注销只影响本设备。禁止用网站令牌替代。 |
| GET `/api/desktop/bootstrap`、`/api/v1/models` | 使用 Bearer 和 X-Org-Id。取可用余额、基址、默认模型和能力，按实际目录发起请求。没有聊天权限时不得擅自替换。 |
| POST `/api/v1/chat/completions` | 先验证普通响应，再验证 SSE 中文分片与多工具调用。按 index 拼参数，按工具 ID 关联结果，授权与执行留在小蓝。每次新推理轮次用新键。 |
| POST `/api/v1/images/generations`、`/api/v1/images/edits` | 前者 JSON，后者 multipart 重复 image[]，按上传顺序提交。成功解码 data[0].b64_json 并在本机保存。 |
| GET `/api/desktop/requests/{request_id}` | 生成请求携带 Idempotency-Key，保存返回的 X-Request-Id。状态不明先查原单，禁止自动换键重发。结算或退款后重读 bootstrap，余额变化本身不能证明某笔已完成。 |
| GET `/api/org/desktop/usage` | 使用网站企业 owner 或 admin 身份。since 和 until 必须带时区，时间跨度大于零且不超过 31 天。按企业、员工核对，桌面凭据不得访问。 |

## 3. 模型、限制与费用

[目录](../../backend/services/desktop_catalog.py) 按公司白名单及服务配置过滤，蓝创有效成员无需个人订阅。输出上限看目录，max_tokens 与 max_completion_tokens 不可同时给出。[纯推理收费](../../backend/services/desktop_chat.py) 按本文开头的缓存拆分与小数结转规则执行，**不额外加 1**。网站收费规则保持原样。

| 图片别名 | generations | edits |
| --- | --- | --- |
| everydayai-image-sunburst | gpt-image-2-5-sunburst-text-to-image | gpt-image-2-5-sunburst-image-to-image |

[请求限制](../../backend/api/routes/desktop_images.py)及[媒体处理](../../backend/services/desktop_images.py)按字节计算。提示词 1–20,000 字符，n 仅 1，size 支持 auto 或 1024x1024，仅返回 b64_json，拒绝 mask 和 background。文生图请求体最多 256,000 字节，编辑整个请求含表单边界最多 32,000,000 字节，PNG/JPEG 参考图 1–16 张，每张最多 30,000,000 字节。边长至多 8,192，像素总数至多 16,000,000，结果下载最多 12,000,000 字节。临时签名时长最多 3,600 秒。默认图片等待 120 秒、每 2 秒查询，须核实实际代理超时及下载域名白名单。按当前 1K 配置每张 6 分，执行前以实际模型价格复核。

## 4. 隔离验证命令与回退

在任务树根目录使用已安装 backend 依赖的 Python，确保本地 PostgreSQL 工具可用、测试使用临时集群和隔离 Redis。以下是可复跑入口，不能用跳过项替代通过。

```sh
cd backend
python -m pytest -q tests/test_desktop_{sessions,phone,identity,wecom,admission,persistent_sessions}.py tests/test_sms_delivery.py
python -m pytest -q tests/test_desktop_{chat,images,ledger}.py
python -m pytest -q tests/test_desktop_*.py tests/test_sms_delivery.py
```

阶段自测分别记录为 A 批 97、聊天 20、图片 34、账务 4。各组版本和覆盖不同，不合并计数。独测与复审需对最终同一候选重新核对。检查并发同键、同键异参、掉线、重启、重复回调、失败退款和权限变化时的原交易、供应商提交次数、日志与实际余额。

- 仅批准在全新测试库验证 [398 账务](../../backend/migrations/398_desktop_inference.sql)、[399 准入](../../backend/migrations/399_desktop_admission.sql)、[400 会话](../../backend/migrations/400_desktop_sessions.sql) 与对应[回退定义](../../backend/migrations/rollback/)。不得对已有库执行。夹具验证不能代替完整目标库兼容性。
- 先停止新授权与派发，保留在途对账。[DesktopRecovery](../../backend/services/desktop_recovery.py) 的 notification 只按原供应商号查询，sweep 对明确未提交的预留释放，未知项保留原请求号。确认工作进程、回调入口和周期调度实际接线后再验收，不以类存在推定会自动运行。
- 退出桌面装配，复验默认网站。仅在上述隔离库逆序验证 400 撤销会话并保留凭据历史、399 移除准入函数并保留批准记录、398 遇账务记录拒绝删表。禁止清空流水绕过保护。
- 待 Mac、Windows 和本机浏览器实测扫码、切换、刷新、工具拒绝与续传、两条 Sunburst 图片映射、临时对象清理、余额时延和真实错误链路。另核 Sentry、真实供应商超时与跨进程恢复。以上均不作为上线结论。

## 最终隔离复验与开放前检查

在隔离环境的 backend 目录运行 `python -m services.desktop_contract` 生成契约，运行 `python -m pytest -q tests/test_desktop_*.py` 复验桌面部分。本轮后端选集含网站及网关相关用例，共 718 项通过，阶段次数不累加。

- 推理请求提供 Content-Length 和 1–128 字符可打印幂等键，聊天 JSON 上限按模型目录和内联媒体情况判断。聊天按实际用量和既有精度结算，小额可能为零，不另加分。
- 桌面启用后恢复进程每 60 秒检查超过 300 秒的记录。缺供应商号且无法判断受理状态的交易保留预留，人工核账，不重发。

### 本地复验记录与正式环境前置条件

| 事项 | 本地复验 | 对接时仍需核实 |
| --- | --- | --- |
| 客户端 | [三条流程](../../backend/tests/test_desktop_full_flow.py)使用真实服务装配、全新 Unix socket PostgreSQL 和 Redis，模拟企微响应，验证 macos、windows 参数和浏览器环回，覆盖重复换码、切换企业、订阅变更及禁用 | 实际客户端版本、扫码页面嵌入、环回监听、企微可信域及短信送达，真实模型账单与 OSS 删除凭证 |
| 数据库 | [独立权限测试](../../backend/tests/test_desktop_guardrails.py)验证五表由 everydayai_owner 持有，运行角色 everydayai 不可清表或关闭 RLS。399 仅允许读取并消费有效批准，400 回退先撤销再关闭策略，398 非空拒绝删除 | 核对迁移身份能切换两角色、所有者对外键目标有 REFERENCES 权限，运行身份无超级用户、角色继承提权和 BYPASSRLS。仅批准隔离库，勿在已有库套用 |
| 代理 | [本机代理测试](../../backend/tests/test_desktop_proxy.py)使用 Nginx 1.31.8 与假上游，验证扫码 CSP、同源头、no-referrer、伪造转发头及故障 502。敏感路径禁用原始错误日志，保留脱敏访问状态 | 本地测试不含真实 TLS、CDN、上游追踪或客户端崩溃日志。模板按单层边缘代理取真实来源，多层代理先验证可信代理链 |
| 网站 | [忘密](../../backend/tests/test_desktop_password_recovery.py)只在重置时核销，错误可改，成功不可重放。[并发合并](../../backend/tests/test_desktop_merge_race.py)有旧账全量回滚，保留原账号并提示联系管理员，无旧账仅成功一次 | 禁止绕过外键转移账务。网站原有自动入企逻辑仍单独生效，须核对成员来源和移除同步，桌面准入不替代网站政策 |

- 限流窗口 60 秒，服务端必须明确提供 start、send、verify、result、exchange、refresh、cancel、qr、logout、bootstrap、usage 和模型列表、聊天、图片生成、编辑、回执五个路由模板的正整数额度。测试额度不能直接沿用到正式环境。超限返回 429 和 Retry-After。
- 运维可在已授权的隔离环境调用 PersistentDesktopSessions.expired_counts()，只统计过期未换码尝试、过期会话及其轮换摘要，不公开用户信息。未启用删除。交易、审批、移除和撤销证据保留。
- 开发机复测代理需要 PATH 中有 nginx 并带 HTTP SSL 模块。确认测试结果无跳过。前端在 frontend 执行 `npm run test:run -- src/pages/__tests__/ForgotPassword.test.tsx src/pages/__tests__/wecomCallback.test.ts`，本轮 9 项通过。
- 三端实机回执逐端记录客户端版本、系统版本、脱敏请求号、流程、预期与实测、扣费前后差额、回收结果及复审人。不得附口令、二维码、验证码、原始回调、签名链接或用户内容。真实联调需要单独的测试身份和费用授权。
