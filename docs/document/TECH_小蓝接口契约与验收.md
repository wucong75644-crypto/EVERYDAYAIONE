# XL-01 小蓝接口契约与验收

## 小蓝 KIE 聊天建连与预扣恢复（候选）

仅适用于 `POST /api/v1/chat/completions` 的 KIE 四款聊天模型，覆盖普通 JSON 与 SSE。[桌面 KIE 传输](../../backend/services/desktop_kie_provider.py)将连接超时从 5 秒调至 15 秒，连接池等待仍为 5 秒，写入仍为 10 秒，读取沿用原设置。15 秒不能作为整次推理的截止时间。不更改网站、百炼、图片和视频路径，原有模型价格、员工余数、幂等键及查单契约不变。

| 服务端证据 | 原单处理 | 客户端判断 |
|---|---|---|
| 单次请求在发送前已证实未建连、未取得连接池资源，或明确被拒且未执行 | 直接退回预扣 | `refunded`、`actual=0` |
| 可能已发出，仍无可信可结算回执 | 先留原单和预扣，通常为 `unknown`。进程中断时可能停在 `submitting` | `actual=null` 表示待核，禁止重发 |
| 已按可信费用完成结算 | `confirmed`，使用原单费用、整数实扣和余数 | 即使 `actual=0` 也可能已累计小额费用 |
| 符合新策略的未决单自创建满一小时，后台复核通过 | 退回原预扣一次，未核实的供应商成本由公司承担，不追加扣款，不计入员工小额余数 | 查到 `refunded`、`actual=0` 后再刷新余额 |

[聊天入口](../../backend/api/routes/desktop_chat.py)只对原生 KIE 单次无重试路径采信发送前的建连失败证据。一旦可能已发送请求头，写入或读取超时、断流、无首字、客户端关闭、甚至迟到的同名连接异常，都不能单独证明未发送。SSE 已开启时 HTTP 200 仍可能收到错误事件。按原订单终态对账，不能只看 HTTP 状态。

### 后台扫描范围与验收

[账本](../../backend/services/desktop_ledger.py)按原订单 `created_at` 计算满一小时，更新、断线与进入 `unknown` 均不重置时钟。[后台恢复](../../backend/services/desktop_recovery.py)每轮扫描后等待 60 秒，再扫描下一批。满一小时代表开始具备退款资格，队列积压或服务中断可能延后实际到账。

- 新单的原预扣交易须为待处理的 `lock`，`reason` 精确为 `Desktop KIE chat hold v1 1h`，`expires_at` 为空。未携带策略标识的旧单不追溯、不补标，继续原对账流程。客户端不提交该标识。
- 仅处理上述 KIE 聊天路径上 `unknown` 或 `submitting`、尚未实扣、无供应商任务号、用量记录为空的匹配订单。超出预扣上限或不完整的费用回执无法形成可信结算时，同样适用这一小时规则。不能依据异常报价直接向员工扣款。
- 退款与正常结算在原账本锁内复核。已结算、已退款或其他不满足条件的单据不重复处理。退款先完成时，迟到回执不补扣。后台不补发推理请求，也不改用通用积分锁到期清理。
- 隔离验收应覆盖四模型的 JSON 与 SSE、建连失败、可能已发送后的超时、进程中断、异常费用、未满与刚满一小时、旧单排除、重复扫描及结算竞态。分别核对余额、余数、原单终态、查找结果及上游请求次数。

## 聊天容量和并发验收（本地候选）

按[模型目录](xiaolan-openapi.json)每个聊天模型的 `capabilities.max_chat_request_bytes` 和 `capabilities.max_inline_media_request_bytes` 检查最终 UTF-8 JSON。含内联媒体时取两者较小值。以下为字节边界，假定鉴权、格式、Token、媒体及资源检查均通过。

| 输入 | 允许的最大整包 | 再加 1 字节 |
|---|---:|---|
| 文本、工具历史、工作区素材编号，无内联媒体 | 8388608 | 400 invalid_request |
| 当前或历史含内联媒体，包括混合引用 | 4194304 | 400 invalid_request |

**结构预算与字节上限同时适用。** 自 512 KiB（524288 字节，含）起，在解析外层 JSON 前最多允许 100000 个结构分隔符，容器嵌套深度最多 64 层。只计字符串外的 `{`、`}`、`[`、`]`、`,`、`:`。引号内的正文标点、转义引号不计结构数，仍计入整包字节数。Claude 会再次解析历史 `tool_calls[].function.arguments`，全部参数 JSON 的结构分隔符与外层已计数部分共用 100000 的预算。每个参数的嵌套深度单独从零起算。小于 512 KiB 时外层不预扫描，Claude 参数仍累计检查。超结构预算返回 400 `invalid_request`。验收应覆盖 100000 与 100001 个分隔符、深度 64 与 65、正文含大量标点及多个工具参数分别合规但合计超限。

保留原有每个应用工作进程一个媒体或 ≥512 KiB 聊天包的处理名额。可用内存低于 512 MiB 时暂停接收 ≥512 KiB 的新聊天包。**严格大于 4194304 字节**的请求还要满足下表，同员工跨会话最多一个。此处全局并发与生图共享任务限额独立校验，不增加任务名额。

| 可用内存 | 大包全局并发 |
|---|---:|
| ≥2048 MiB | 2 |
| ≥1536 且 <2048 MiB | 1 |
| <1536 MiB | 拒绝 |

容量保护触发时返回 503 `media_capacity` 与 `Retry-After: 3`。其他 503 不保证该头。拒绝不应预扣、调用供应商或遗留名额。隔离测试覆盖同员工不同会话、不同员工、内存临界值、异常断开与正常完成后的名额释放，以及 UTF-8 多字节字符、工具续传、历史内联媒体和旧客户端。

## 2027-01-01 缓存兼容扩展（本地候选）

[小蓝联调交接](TECH_小蓝联调交接.md)与 [OpenAPI](xiaolan-openapi.json)定义聊天接口可选的 `X-Cache-Branch`、输入缓存及输出思考明细。仅复用原订单 usage JSON 保存缓存读写和思考三个可选非负整数，旧单不回填。查单与幂等键找回返回嵌套明细，网站企业 owner/admin 使用 GET /api/org/desktop/usage 查看员工分组汇总。省略分支头仅能参与已审核的企业公共前缀，重复或非法头禁止显式写入。沿用 [XL-01 的用量及费用口径](XL-01_缓存优化交接.md)。下表为普通路径。Haiku 5.5 按样本估算写入 15、读取 1 credits/百万 Token，官方未确认。仅显式写入时按 18 预留（含 20% 安全余量），输出预算 420 时由 13 变为 19 积分，未指定时由 20 变为 26 积分。实际按 credits_consumed 结算。Sonnet 符合显式写入条件时计入每百万 200 的输入预留上限，对应 420 输出预算预留 201 积分，未指定时预留 303 积分。费用仍以实际回执为准。

## v1.10.0-rc.1 小蓝 KIE 聊天与小额结算

本节和[联调样例](TECH_小蓝联调交接.md)补充 v1.9 的聊天目录与订单回执。旧版示例中的模型列表不代表完整目录。仍使用[原有 OpenAPI 路径](xiaolan-openapi.json)，不改网站、千问默认选择、其他渠道的模型计价或生图和视频生成规则。

### 启用与权限

蓝创有效员工可在小蓝选择四款 KIE 聊天模型，无需个人订阅。服务端须启用 DESKTOP_KIE_CHAT_ENABLED（默认 true）、配置 KIE_API_KEY、将 KIE_BASE_URL 设为 https://api.kie.ai 或 https://api.kie.ai/v1，并完成[迁移 413](../../backend/migrations/413_desktop_kie_carry.sql)。配置未就绪时不提供这些模型。目录可见不能证明供应商已允许调用。图片输入还需 Pillow 支持 WebP，工作区引用另需 bootstrap 中的 workspace 和 workspace_chat。服务端检查小蓝会话和企业权限，客户端仅以当前 GET /api/v1/models 为准。供应商会处理发送给所选模型的消息、工具上下文和图片，员工不配置密钥。

### 费用和回执

[服务端价格配置](../../backend/services/desktop_kie_models.py)只用于估算预留。下表按每百万输入和输出 Token 列示积分，预留示例按完整上下文和相应输出预算计算。余额不足以预留时，即使预计只花很少积分，仍可能在调用前被拒绝。

| 模型 | 输入 / 输出参考积分 | max_tokens=420 时预留 | 未传输出上限时预留 |
|---|---:|---:|---:|
| Claude Haiku 5.5 | 12 / 60 | 13 | 20 |
| Claude Sonnet 5.6 | 160 / 800 | 161 | 263 |
| GPT-6.1 Terra | 60 / 300 | 118 | 118 |
| Gemini 4 Hydrogen | 120 / 600 | 159 | 159 |

Terra 的输入预算按每百万 75 分覆盖缓存写入。Terra 和 Hydrogen 按完整输出预算预留。预留仅临时占用额度，成功结算后释放差额。不要将预留当作最低消费。

四款模型按 KIE 回执实际费用 1:1 计入网站积分，不加 1 分、不加 5%、不设 0.05 分最低消费。继续使用整数预扣和余额。每次确认结算时，由服务端累加同一企业、同一员工在这四款模型的费用，不同会话和设备共用。每满 1 分扣 1 分，不足 1 分部分留到下一笔。不合并不同企业或员工的余数。

- GET /api/desktop/requests/{request_id} 和 GET /api/desktop/requests/lookup 继续返回 actual。未结算为 null，结算后为本笔从整数余额实际扣除的分数。确认订单的 actual 可以为 0。
- 确认后的 KIE 聊天订单增加两个可选整数。usage.kie_cost_micros 是本次供应商费用，usage.kie_carry_micros 是本次结算后的未扣余数快照。两者均以 1,000,000 单位代表 1 分，后者在 0 至 999,999 之间。历史快照不能当作当前余额，也不能逐单累加。其他订单或旧服务端可不返回这两个字段。
- 结算关系为 `上笔余数 + 本笔费用 = actual × 1,000,000 + 本笔余数`。按账本结算顺序核算，并发返回顺序可能不同。旧版继续按 actual 对整数余额，支持小数的客户端另展现单笔费用，不得重复扣除余数。聊天响应的 Token 统计不代替订单回执。

KIE 聊天按本文开头的建连及一小时恢复规则处理。已确认的用量按原单结算，不重复推理。GPT 工具选择仅支持 auto 和 none，强制指定工具会在预扣前拒绝。

### 验收与回退

隔离库用同一账号跨模型依次确认 0.02、0.01、0.99 分，预期实扣 0、0、1 分，余数 0.02、0.03、0.02 分。验证并发跨整分、重复终态、失败退款、权限撤销、跨企业隔离、按原幂等键找回及关闭开关后原模型可用。不得用重新发起付费请求查账。

发布前按[受控发布流程](../development/APPROVED_DELIVERY.md)核对最终候选及迁移清单。确认正向迁移包含 `413_desktop_kie_carry.sql`，回滚脚本不在执行清单内。迁移在 `public.desktop_kie_carry` 以企业与员工为联合主键保存余数，强制执行行级权限，不修改原整数余额表。发布后核对迁移记录、原默认模型和授权员工的目录。目录检查无需发起真实推理。

需要暂停新增调用时，将 `DESKTOP_KIE_CHAT_ENABLED` 设为 false，按受控流程使配置生效，确认四款模型已从目录移除。保留既有订单及未扣余数，完成在途订单和 unknown 订单核对。[回滚脚本](../../backend/migrations/rollback/413_desktop_kie_carry_rollback.sql)仅适用于空表，须在事务内执行。表中存在任一账户记录时，即使余数为 0，脚本也会拒绝删除。禁止清空记录强行回滚。

## v1.9.0-rc.1 小蓝聊天媒体能力

[动态上限、两款模型返回样例、错误与联调边界](TECH_小蓝联调交接.md)及[OpenAPI](xiaolan-openapi.json)优先于旧版示例。图片、视频均区分工作区与内联。按全历史出现次数分别比较各自上限，同类合计不能超过两个上限中较大值。数量之外仍受请求大小、上下文、媒体格式和资源保护。接口路径及计费不变。

## v1.8 工作区和异步图片队列 · 隔离联调

本地候选 1.8.0-rc.1 包含工作区、异步排队、实时通知、批量恢复及免费领取。尚未发布。生产未返回能力时按 v1.7 的兼容逻辑降级。

所有接口沿用小蓝 Authorization: Bearer 和 X-Org-Id。只访问当前组织下该员工本人的工作区，不复用网站 Cookie。GET /api/desktop/bootstrap 响应片段如下。

```json
{"capabilities":{"workspace":true,"workspace_chat":true,"workspace_edit":true,"workspace_outputs":true}}
```

字段缺失或非 true 时关闭该功能。workspace 取决于存储配置和工作区根目录。workspace_chat 还要求至少一个允许视觉输入的模型，workspace_edit 要求有权编辑图片，workspace_outputs 要求有权生成或编辑且归档数据库可用。每次调用仍按当前员工与模型校验。继续查询 GET /api/v1/models，分别判断 vision、video_input、edit。

### 工作区接口与客户端样例

以下路径相对 /api/desktop/workspace。所有请求带小蓝 Bearer 和 X-Org-Id，保留响应 X-Request-Id。素材编号由服务端返回，当前为 UUID。客户端按不透明字符串存储，按企业和员工隔离缓存。示例摘要、字节数和编号仅演示格式，联调须换成合成文件实值。

**目录与搜索**　GET /list?path=.&limit=24，GET /search?path=商品素材&q=主图&limit=24。传输时 URL 编码，根为点，目录用斜线。limit 为 1–100，默认 24。搜索在当前目录递归查找文件，额外返回 workspace_path。下一页原样附加 cursor，不能跨目录、关键词和身份复用。游标失效刷新首页。保留网站目录与同内容不同条目，历史文件按需登记，不搬动文件。

```json
{"path":".","items":[{"name":"商品素材","is_dir":true}],"next_cursor":null}
```

```json
{"path":"商品素材","items":[{"name":"主图.png","is_dir":false,"workspace_path":"商品素材/主图.png","asset_id":"4c328dd8-203d-4331-8978-f340abe92fab","mime_type":"image/png","size":87123,"sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","source":"upload"}],"next_cursor":null}
```

**查重与上传**　客户端草稿不上传。发送时 POST /resolve，Content-Type 为 application/json。下列两行分别为自动附件和指定位置上传。前者按本人原始内容查重，后者还要匹配目录和文件名。仅成功响应中的 asset 为 null 时执行上传，查询错误不得当作未命中。

```json
{"sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","size":87123}
```
```json
{"sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","size":87123,"target_dir":"商品素材","name":"主图.png"}
```

POST /upload 使用 multipart/form-data，file 为单个原件，sha256 为小写摘要，手动上传另传 target_dir，根目录传点。带 Content-Length。两种新请求均无需 Idempotency-Key。命中与上传成功共用以下响应。以服务端返回文件名为准，同名不同内容保留双方。

```json
{"asset":{"asset_id":"4c328dd8-203d-4331-8978-f340abe92fab","name":"主图.png","mime":"image/png","size":87123,"sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","source":"upload"}}
```

单文件最多 32,000,000 字节，支持 PNG、JPEG、WebP、MP4，校验原始格式、声明和摘要。面板 16,000,000 字节及 Gateway 更小限制仍由客户端执行。生成素材 source 为 generated。旧版 GET /assets 仍返回 data 和 has_more，旧上传仅 file 加 Idempotency-Key 返回原对象。统一执行本轮上传上限。

**原件与缩略图**　GET /assets/4c328dd8-203d-4331-8978-f340abe92fab/content?offset=0&limit=524288，按解码后长度递增 offset，最终核对 size 和 SHA-256。每块最多 512 KiB，超过 128 MiB 请用网站。下面只示意三个字节。

```json
{"asset_id":"4c328dd8-203d-4331-8978-f340abe92fab","offset":0,"data":"YWJj"}
```

无分块参数沿用二进制 200 或单段 Range 206，不可混用。列表不内联可选 thumbnail，按需 GET /assets/{asset_id}/thumbnail 获取 JPEG 二进制，最多 24 KiB。需要裸 Base64 的客户端自行编码。非媒体文件不参与模型调用。

**异常与资源**　沿用标准 error.code、error.message 和请求编号。400 invalid_request、invalid_media 或旧校验 invalid_asset，404 asset_not_found 可含不可见文件，413 file_too_large，429 按 Retry-After，503 media_capacity 或 workspace_unavailable 退避。每进程上传最多 3、原件和缩略图合计最多 4，媒体校验另限 1，低内存可提前拒绝。优先顺序传输。素材失败不能新建付费单，先查原单。

```json
{"error":{"code":"asset_not_found","message":"素材不可用"}}
```

### 聊天和图片编辑

POST /api/v1/chat/completions，无内联媒体整包最多 8 MiB，含内联媒体最多 4 MiB。每个媒体对象内 asset_id 与 url 二选一。url 只允许旧版 Base64 data URI，不接受网页链接、OSS 地址或签名链接。以下示例需替换为当前用户真实素材 UUID。

```json
{"model":"xl-chat","stream":true,"messages":[{"role":"user","content":[{"type":"text","text":"比较主图与视频中的商品"},{"type":"image_url","image_url":{"asset_id":"4c328dd8-203d-4331-8978-f340abe92fab"}},{"type":"video_url","video_url":{"asset_id":"92b215e2-d5a1-48aa-b223-e94b4e73bbbc"}}]}]}
```

新版本全历史数量见 v1.9 分项规则，单图最多 400 万像素、最长边 8192，视频最长 60 秒、最长边 3840、最多 8,294,400 像素。每条消息 1–64 段。模型请求使用后端短期私有只读签名，最长 900 秒。历史消息保留 ID，不缓存签名。文字、工具续传、SSE 和按实际用量计费沿用原规则。

POST /api/v1/images/edits 新增 application/json，最多 256000 字节。image_asset_ids 按传入顺序使用 1–16 个 JPEG 或 PNG 素材。每张 n=1，原 multipart 的 image[] 保持兼容。两种请求不要混用。

```json
{"model":"everydayai-image-sunburst","prompt":"保留第一张的商品，参考第二张的背景","image_asset_ids":["4c328dd8-203d-4331-8978-f340abe92fab","b3dc5f10-e257-43ad-bf8c-41d014347040"],"n":1,"size":"1024x1024"}
```

当 workspace_edit 和模型的 edit、async_queue 均为 true 时，上述 JSON 可带 Prefer: respond-async。服务端先验证原件，再按 ID、顺序和每份原件的内容摘要登记，返回 202，客户端用原单 UUID 订阅和补查。开工时重新核对权限、文件及订单，生成临时只读地址。排队期间不保存签名链接。即使历史素材未登记摘要，开工前也须与入队时读取的实际内容摘要一致。素材删除、无权限或内容校验失败导致开工被拒时按原单退回预扣。短暂存储不可用或处理繁忙时保留排队，超时按排队规则处理。未带 Prefer 时保留同步响应。

confirmed 且 result_ready=true 即可尝试免费领取。该通知不代表工作区归档已完成。workspace_outputs 开启时后台独立写入，归档失败只补归档。客户端勿将领取文件再自动上传一遍。

推理仍须 Idempotency-Key，同键不得更换素材、顺序或提示词。服务端按原订单结算，归档和读取不额外收取生成费用。指定目录上传保留目标目录。自动上传进入网站“上传/年月”，生成结果进入“下载”，生成文件名由服务端生成。confirmed 表示已结算，归档异步完成。归档未出现时照常领取原结果，禁止重复下单。

## v1.7 图片状态通知与恢复（本地候选）

Windows、Mac、网页共用本协议。HTTP 沿用 Authorization: Bearer 和 X-Org-Id。先看 GET /api/v1/models 中对应图片模型的 capabilities，以下是默认示例。

```json
{"async_queue":true,"realtime_notification":true,"batch_status":true,"max_concurrent_tasks":15,"image_claim_per_minute":30,"image_claim_concurrency":2}
```

缺少能力时逐项降级。无通知用批查，无批查用原单查询，无异步用同步。15 是同员工跨端共享的活跃名额，聊天照常占位。每张提交规则见 v1.6。

### 连接与通知

1. POST /api/desktop/ws-ticket 空请求体，无需幂等键。返回 `{"ticket":"<一次性票据>","expires_in":60}`。仅将 URL 编码后的票据传给 `wss://everydayai.com.cn/api/ws?ticket=<ticket>`。不传其他参数，不记录连接地址。
2. 每条连接订阅 1 至 50 个不同原单 UUID，每次全量替换。收到确认后接收逐张快照及变化。未知和无权访问的订单省略。以下三行为独立消息，首行由客户端发送。
```jsonl
{"type":"desktop.image.subscribe","request_ids":["3e9546bb-75b5-4729-86d5-7ccbc667cab0"]}
{"type":"desktop.image.subscribed","request_ids":["3e9546bb-75b5-4729-86d5-7ccbc667cab0"]}
{"type":"desktop.image.updated","request_id":"3e9546bb-75b5-4729-86d5-7ccbc667cab0","phase":"confirmed","actual":6,"result_ready":true,"sequence":3,"updated_at":"2026-12-30T12:00:00Z"}
```
3. 每单独立存最大 sequence，只应用更大的值。1 queued 排队、2 running 生成、3 confirmed 已结算或 refunded 已退款。允许跳级。前两项 actual=null，退款为 0。取消成功和已退款的失败都沿用 refunded，不从退款推断原因。未确定是否受理时继续等待原单。终态后独立追踪文件保存状态，重复快照不重复入领取队列。
4. 建议每 20–25 秒发送 `{"type":"ping"}`，返回 `{"type":"pong"}`。每连接每分钟最多 60 条入站消息，单条最多 4096 字符。同进程每员工每企业最多 8 条连接。断线指数退避加随机延时，重新取票、全量订阅并批查。4001 重新核实登录，4002 刷新令牌，1008 修正消息，1013 稍后重连。服务端约每 15 秒核对活动订阅。

### 批量补偿和免费领取

POST /api/desktop/images/status，application/json，最多 4096 字节，无需幂等键。按编号查询或恢复二选一。

```json
{"request_ids":["3e9546bb-75b5-4729-86d5-7ccbc667cab0"]}
```
```json
{"recover":true}
```
返回 HTTP 200。按编号查询限 1–50 项，按首次出现顺序去重，仅含本人本企业异步图片，缺项不能当作失败。恢复模式按创建时间倒序返回最近 50 张进行中或已确认但服务端尚未完成发送的图片。更多历史用本地原单编号分批查。
```json
{"data":[{"request_id":"3e9546bb-75b5-4729-86d5-7ccbc667cab0","phase":"confirmed","actual":6,"result_ready":true,"sequence":3,"updated_at":"2026-12-30T12:00:00Z"}]}
```

confirmed 且 result_ready=true 表示可尝试 GET /api/v1/images/{request_id}。成功发送响应后服务端登记交付，无法证明本地保存成功。跨设备或写盘失败仍可凭原单免费重领。账本无固定自动删除期限。临时文件依赖[供应商任务说明](https://docs.kie.ai/market/common/get-task-detail)的 14 天保留期，平台不承诺全期可用，请及时保存。502 image_result_unavailable（含结果为空或过期）、504 upstream_timeout 建议在 5、15、60 秒后各重试领取一次，仍失败则保留原编号供人工找回，不再自动重试。文件失效后禁止自动重新下单。

默认每分钟员工/IP 上限分别为取票 30/180、批查 60/360、领取 30/180。领取每员工最多 2 路，全局 4 路，单进程仍受图片处理资源及低内存保护。429 按 Retry-After 秒等待，窗口限流向上取整，并发忙建议 1 秒后再试。503 image_capacity 降为串行并退避。通知和批查不传图片或签名链接，不扣积分。

## v1.6 异步图片订单

本节优先于历史同步示例。沿用桌面 Bearer、X-Org-Id 和原企业授权。先读 GET /api/v1/models，仅当对应图片模型的 capabilities.async_queue 严格为 true 且 generation 或 edit 允许时使用对应操作。每张独立 n=1。新能力不改变模型、原图尺寸语义、报价和积分算法。

| 请求 | 约定 |
|---|---|
| POST /api/v1/images/generations | JSON，原 model、prompt、size、response_format 等字段不变。增加 Prefer: respond-async |
| POST /api/v1/images/edits | multipart/form-data，按选择顺序重复 image[]，原提示词与参数不变。同样加 Prefer |
| GET /api/desktop/requests/lookup | 使用原 Idempotency-Key 与 X-Original-Path（原 POST 路径），本人找回原单 |
| GET /api/desktop/requests/{request_id} | 轮询原单，actual 未结算时为 null，已结算为整数 |
| POST /api/desktop/requests/{request_id}/cancel | 无请求体，不用另传新键。仅本人未开工图片可取消。开工后 409 task_already_running。终态重试返回原结果，非本人或非队列图片返回 404 |
| GET /api/v1/images/{request_id} | confirmed 后按原编号免费领取临时结果。下载失败重试领取，不重做图片 |

提交前在客户端保存原路径与每张独立的随机幂等键。服务端先校验输入、暂存私有参考图，再在同一数据库事务中创建订单和预扣。返回 HTTP 202 时无需等供应商。

```json
{"request_id":"3e9546bb-75b5-4729-86d5-7ccbc667cab0","phase":"queued","actual":null}
```

- queued 代表等待，running 代表已开工或受理待核，两者均未结算。confirmed 按原价结算。当前系统以 refunded、actual=0 表示取消、未提交释放或确认失败退款，客户端也应识别 released。使用响应体 request_id 作为原订单号。图片 POST 同键重放的 X-Request-Id 也返回原订单号。GET 查询头标识查询本身。
- 同组织、员工、路径、键及相同参数重发，未终结返回 202，终态返回 200 原单。改变提示词或参考图顺序返回 409 idempotency_conflict。不换键处理丢包。提交结果未知先 lookup，不能凭一次 404 认定前一请求已结束。
- 无 Prefer 的旧客户端沿用同步 200 图片回包，内部仍排队。同步等待超时返回 504，可用原路径与键找回。断开客户端不撤销任务。供应商受理结果不明时保留原单核查，不盲目重新生成。
- 名额按组织与真实员工共享，默认 15。网站聊天、小蓝聊天和普通图片共用；聊天满额按网站规则拒绝，小蓝返回 429 task_queue_full。图片满额保留 queued，不消耗活跃位。等待超出网站队列时限（默认 600 秒）未开工按原单退回。运行结束由后台归还名额并调度下一项。无需靠客户端轮询驱动。
- 生产默认限频按 IP 和员工双维度。异步两接口合计员工 50 次/IP 150 次每分钟，同步各 10 次/分钟，订单查询 120、找回 60、取消 60、领取按 v1.7 执行。客户端按所有会话合并限速，429 遵循 Retry-After。503 image_capacity 时保留本地任务，不同时重传整批。

## v1.5 千问附件理解

`GET /api/v1/models` 只向有权访问的员工列出模型。分别读取 capabilities.vision 与 capabilities.video_input，仅布尔 true 可用。两者均开启才允许混合输入。不要从模型名、bootstrap 的生图或视频生成权限推断输入能力。别名、工具、思考模式和原有订阅规则不变。其余模型未新增视觉能力。能力变化后须重新检查整段历史。

`POST /api/v1/chat/completions` 沿用公司登录、组织头、幂等键和 JSON。user 可传 1–64 段多模态内容，system 可传 1–64 段纯文本并按顺序无分隔拼接。以下为结构示意，尖括号替换为完整标准 Base64，无空白、换行或外部 URL。

```json
{
  "model": "xl-chat",
  "stream": true,
  "stream_options": {"include_usage": true},
  "max_tokens": 512,
  "messages": [{"role": "user", "content": [
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,<PNG>"}},
    {"type": "video_url", "video_url": {"url": "data:video/mp4;base64,<MP4>"}},
    {"type": "text", "text": "比较主图和视频中的商品颜色"}
  ]}]
}
```

| 对象 | 单次请求限制（含全部历史） |
|---|---|
| 整包 | UTF-8 序列化后最多 8,388,608 字节，任一内联媒体使整包限制降为 4,194,304 字节，含文本、工具定义、历史、Base64 和 JSON。必须带准确 Content-Length。Base64 长度为 4 × ceil(原字节数 / 3)，净附件总量严格小于 3 MiB |
| 图片 | 旧版最多 8 张静态 image/png、image/jpeg、image/webp。每张至多 4,000,000 像素且长边不超过 8192 像素 |
| 视频 | 至多 1 个 video/mp4，单视频轨，最长 60 秒，长边不超过 3840 像素且不超过 8,294,400 像素。服务端检查 MP4 容器、轨道、包和时长，不保证上游接受任意编码 |
| 并发 | 每个应用工作进程同时处理 1 个附件请求或 ≥512 KiB 的聊天包（含大文本），直到响应结束。≥512 KiB 的请求在可用内存低于 512 MiB 时暂停，超过 4 MiB 时按文首更严格的并发及内存规则执行 |

附件按原顺序转交百炼。仅作理解，不走生成订单。预留沿用下表，结算按上游 prompt_tokens（含视觉输入）和 completion_tokens，不能再加子项或按 Base64 字符收费。工具续传连同原消息、assistant.tool_calls 和匹配的 tool 消息作为新一轮发起，计入该轮上下文。断流先按原请求号或原路径与原键查账，不换键重放。附件参与请求指纹，账务不保存附件原文。

预扣前拒绝包括 400 invalid_request（结构、长度）、400 invalid_media（附件、数量）、400 unsupported_capability（能力不符）、403 model_forbidden（模型不可用）、503 media_capacity（资源繁忙）。读取 X-Request-Id 和 JSON request_id。已开始 SSE 后按流错误和原单终态核对。不得记录原始附件、凭据或含附件的请求正文。

## 千问 4 双模式（本地候选，优先于历史示例）

GET /api/v1/models 以 id 作为调用值，新增可选 display_name 和 capabilities.thinking。生产配置齐备时共七个别名，四款聊天为 xl-chat、qwen4-max、deepseek-v4-pro、kimi-k2.5。文本仍可直接发送，千问附件按 v1.5 能力位开放，普通、SSE 与本地工具沿用同一个接口。网站订阅不新增千问 4，旧客户端继续用 xl-chat。

| 选择 | 百炼模型 | 思考 | 上下文 / 输出上限 | 每百万输入 / 输出积分 | 输出上限设 160 时预留 |
|---|---|---|---|---|---|
| xl-chat 默认快速 | [qwen4-35b-a3b](https://help.aliyun.com/zh/model-studio/qwen4-35b-a3b) | 关闭 | 1,000,000 / 131,072 | 6 / 34 | 6 |
| qwen4-max 手动选择 | [qwen4-max](https://help.aliyun.com/zh/model-studio/qwen4-max) | high | 1,000,000 / 262,144 | 142 / 425 | 142 |

按照服务端上下文和输出上限预留。未指定输出上限时分别预留 10、253 分。结算优先采用有效供应商积分，否则按实际用量分方向截断后相加，思考消耗计入供应商输出用量。不额外加 1 分。快速版不可用时不自动改用 Max。

## DeepSeek V4 Pro（本地候选，优先于下方历史说明）

小蓝目录返回 deepseek-v4-pro，仍使用公司百炼接入，默认模型仍为 xl-chat。旧输入 deepseek-v3.2 仅作兼容，按 V4 权限校验、出站和记账；响应 model 沿用请求名称。已保存的 V3.2 原单沿原编号查询，不重放。上下文 1,000,000，输出最多 65,536 token，非思考模式，支持普通、流式及本地工具。参考[百炼思考参数](https://help.aliyun.com/zh/model-studio/deep-thinking)与[函数调用](https://help.aliyun.com/zh/model-studio/qwen-function-calling)。

员工估价沿用输入 29、输出 113 积分/百万 token，分方向截断。按完整上下文和请求输出上限预留，max_tokens=160 预留 29，默认最大输出预留 36。余额不足返回 402。实际优先采用有效供应商积分，否则按实际 token 计算，结算释放差额。网站计价保持原状。

## v1.4 增量（优先于旧版示例）

[第四轮步骤](TECH_小蓝联调交接.md)和 [OpenAPI](xiaolan-openapi.json) 同步新增 GET /api/desktop/requests/lookup 与 GET /api/v1/images/{request_id}。前者以企业、员工、原路径和幂等键摘要查账；后者只领取本人已确认且仍有权访问的原图，均不发单、不记账。图片 size=1024x1024 对应 1K 方图，实际像素由供应商决定，不做重采样。生成成功即结算，交付失败走原单恢复。客户端应兼容无响应头的网关断线。

原 deepseek-v3.2 见[百炼下线公告](https://help.aliyun.com/zh/model-studio/model-depreciation)。历史 v1.4 桌面上游曾改用百炼 siliconflow/deepseek-v3.2，参考[百炼工具调用](https://help.aliyun.com/zh/model-studio/qwen-function-calling)，客户端别名和定价保持不变。

## v1.3 增量（本地，优先于原 v1.2 示例）

蓝创有效成员可直接使用 xl-chat（qwen3.8-flash）、deepseek-v3.2、kimi-k2.5、everydayai-image-sunburst、everydayai-wan-3、everydayai-kling-4。按实际可用配置返回，禁止未授权模型直调。网站订阅与网站收费保持不变。视频目录项 capabilities.type 为 video，quote_required 为 true。bootstrap 中可选 video_generation 缺失或 false 时禁用新视频。新增三条视频接口，见[完整报文定义](xiaolan-openapi.json)和[视频联调步骤](TECH_小蓝联调交接.md)。验收须复核发单次数、原单余额差、退款、权限撤销及断线恢复。

**成本与有效期**　[Wan 3.0](https://kie.ai/wan3.0-video) 按输入视频总秒数加输出秒数计，480p、720p、1080p 每秒 8、16、32 点。[Kling 4.0](https://kie.ai/kling-4-0) 的 720p、1080p、4k 无视频参考每输出秒 28.5、42.5、99 点，有视频参考按输出秒数加输入总秒数与输出秒数的较大值，每秒 17、25.5、59 点。1080p、4k HDR 每输出秒另计 8.5、14 点。1 KIE 点按 1 员工积分折算，每单只在最后向上取整，无平台加价。报价窗口从北京时间 2026-12-28 至 2027-01-27 零点前，需重新核价才能续开，既有订单可继续查询。

**账务边界**　[402 迁移](../../backend/migrations/402_desktop_video.sql) 扩展原单路由，需已有 video_generation_cost 枚举。[回退](../../backend/migrations/rollback/402_desktop_video_rollback.sql) 遇视频历史会拒绝，保留原单，不删历史。成功、可信成片和有效正费用三者齐全才按 creditsConsumed 结算，释放差额。明确未受理或失败且零费用退回。受理不明、缺费、超额、成功零费、异常链接均不交付、不猜扣，保留原单待核。后台仅查原任务，不重发，无供应商编号须人工核账。

[主管开发方案](TECH_小蓝公司后端接口开发方案.md) · 交接单 v1.2（2026-12-27） · 基线 `eefb7fc6` · 隔离开发版

### 当前实现范围（A–E）

桌面扫码浏览器回调失败时，记录 X-Request-Id 与 X-Error-Code 即可。[第二轮联调说明](TECH_小蓝联调交接.md)列出可重试条件，客户端仍通过原尝试领取授权。

下文保留 v1.2 目标和验收样例。实际字段以[导出契约](xiaolan-openapi.json)和[联调交接](TECH_小蓝联调交接.md)为准。非生产默认关闭，生产由[服务端装配](../../backend/api/routes/desktop.py)。扫码页与复用的网站回调另计。

- [身份服务](../../backend/services/desktop_identity.py) 仅允许受信企业。首次企微自动加入须有公司批准且未被移除的证据，缺证拒绝。手机登录不自动入企。模型按蓝创授权过滤。
- [设备会话](../../backend/services/desktop_sessions.py) 使用 PostgreSQL 和 Redis。尝试最长 300 秒，临时码最长 60 秒。仅原发起方凭密钥区分 cancelled 和 expired。刷新不延长设备最长寿命。
- 纯聊天仅按实际推理费用结算，不另加 1 积分。图片沿用模型定价。未知结果按原请求对账。

- [共享短信](../../backend/services/sms_service.py) 改为按版本激活、原子核销。旧进程无法读取新格式，切换须先验证所有读写端一致，并处理存量验证码或等待有效期结束。回退同样要处理在途短信，不能恢复已消费的验证码。网站开发模拟值不供桌面使用。禁止把调试模式当作实发成功。
- [认证异常](../../backend/main.py) 不记录认证请求校验原文。可选错误追踪、代理层日志和企业环境仍需单独核实。网站忘密仅在 reset-password 时核销验证码，前端首步只校验格式。企微绑定遇受保护的旧账号时，返回 merge_blocked 和恢复提示，不发登录令牌。

**复验入口**　在已配置的隔离测试环境进入 backend，使用 Python 3.12 和临时 Unix socket Redis，禁止加载真实短信或数据库配置。以下为 A 批本地选择集，执行后检查跳过数，缺 redis-server 时不能据跳过宣称通过。

```sh
python -m pytest -q tests/test_auth_service.py tests/test_auth_me_endpoint.py tests/test_auth_refresh_route.py tests/test_security_refresh.py tests/test_error_handlers.py tests/test_wecom_oauth_service.py tests/test_wecom_auth_route.py tests/test_sms_delivery.py tests/test_desktop_identity.py tests/test_desktop_phone.py tests/test_desktop_sessions.py tests/test_dependency_manifest.py
```

## 1. 首期边界

**首版验收目标**　打开小蓝默认显示企业微信登录二维码，首次扫码按准入规则关联或创建公司账号。另支持手机号短信验证码和手机号密码登录。登录后无需填供应商密钥就能对话、调用本机工具、通过文字生成图片、上传参考图生成新图。公司后台能按员工核算用量。禁用成员后停止新调用。原网站登录、聊天和扣费保持可用。

| 组件                      | 本次职责                                                                                |
| ------------------------- | --------------------------------------------------------------------------------------- |
| EverydayAi 后端           | 验证身份和企业资格、签发桌面会话、筛选模型、转发模型请求、限流及结算                    |
| 小蓝本地 Gateway 和客户端 | 发起登录、保护设备凭据、保存会话和记忆、管理个人知识库与 Skills、获取本机授权并执行工具 |
| 模型供应商                | 根据授权请求生成文本、工具调用建议或图片。密钥只保存在公司服务端                        |

Mac、Windows 与本机浏览器共用本机 Gateway 的公司会话。浏览器不持有公司刷新令牌。未来云端版可复用用户和模型权限，另设网页登录回调。首版不建设云端 OpenClaw、同步聊天库、Skills 商店或个人知识库服务。现有网站的这些功能继续保留。模型请求会携带本次必要上下文，不能承诺内容完全不离开电脑。

## 2. 与网站现状的差异

| 已核入口 | 实施约束 | 回归证据 |
| --- | --- | --- |
| [企微路由](../../backend/api/routes/wecom_auth.py) 与 [网站调用](../../frontend/src/services/auth.ts) 使用二维码参数 | 公司页承载扫码，start 默认返回受信扫码页入口，另支持系统浏览器。扩展 [validate_state](../../backend/services/wecom_oauth_service.py) 对应的存储结构，分离身份关联和签发。login_or_create 会登录且可能补成员，禁止直接套用 | 原网站扫码、绑定、取消各跑一遍。桌面回调后查网站 refresh_tokens 无新增 |
| [刷新服务](../../backend/services/auth_service.py) 返回 token 嵌套对象，检测到已撤销记录重用可按用户全撤。[退出](../../backend/api/routes/auth.py) 仅按提交的刷新凭据哈希撤销 | 见 3.5 的桌面专用提案。网站不改回包或撤销范围 | 两设备加网站同时在线，退出一台后用原访问令牌再调须返回 401 session_revoked，另两端仍可用 |
| 网站公开模型、会话 generate、WS 票据和 Agent 执行各有宿主 | 新路由只代理推理。目录、直调共用同一授权判定；禁用后的首次新调用不得到达供应商 | 比较前后网站会话、消息、工作区计数与供应商模拟调用数 |
| [全局校验异常](../../backend/main.py) 通常返回 422 并记录错误详情 | 桌面及 v1 路由在记录前过滤输入并映射为 400。共享企微回调同样保护查询串 | 注入虚构标记到非法输入，扫描响应、代理、应用、追踪，均不得出现原值 |

### 图片链路复用清单

后端相对路径如下。优先提取领域方法，网站整条处理链不可直接当成桌面入口。

| 现有代码 | 直接复用的能力与边界 |
| --- | --- |
| config/kie_models.py、services/adapters/kie/configs.py、services/adapters/factory.py、services/subscription_service.py | 读取已有模型注册、订阅和能力限制。只增加小蓝别名映射，不另建供应商模型表 |
| services/adapters/kie/image_adapter.py、services/adapters/kie/client.py | 复用 generate、参考图 input_urls 转换、单次提交 create_task_once 与 query_task；默认 create_task 重试不能直接沿用。不要重写 Kie 客户端或在桌面端配置 KIE_API_KEY |
| services/handlers/image_request_settings.py、POST /api/tasks/image/estimate | 复用尺寸归一化、费用预估及当前价格来源。后端直接调用共享逻辑，不必让客户端额外请求预估接口 |
| services/handlers/image_handler.py、api/routes/webhook.py、services/handlers/chat_image_lifecycle.py | 核对任务提交、回调、结果提取、冻结和成功扣费或失败退款。已有处理器部分路径要求 conversation_id、消息或父任务，优先复用独立入口，否则仅提取公共步骤。禁止伪造网站会话或触发网站 Agent |
| api/routes/image.py、POST /api/images/upload | 现有上传在工作区开启时会双写网站工作区和 OSS。复用文件校验和受控上传逻辑，避免直接触发网站工作区写入。若需要临时存储，沿用已批准的访问和清理策略 |

### 拟新增路由

| 阶段 | 方法及路径 | 调用方和用途 |
| --- | --- | --- |
| P0 | POST /api/desktop/auth/start | 本地 Gateway 发起桌面登录，默认企微 |
| P0 | POST /api/desktop/auth/exchange | 本地 Gateway 用一次性授权码换取会话 |
| P0 | GET /api/desktop/bootstrap | 初始化员工、组织、余额、能力及默认模型 |
| P0 | GET /api/v1/models | 按员工授权发现模型 |
| P0 | POST /api/v1/chat/completions | 文本、流式输出、工具调用和工具结果续传 |
| P0 | POST /api/v1/images/generations | 文生图 |
| P0 | POST /api/v1/images/edits | 图生图（上传参考图生成新图） |
| P1 | POST /api/v1/embeddings | 本地检索确实需要公司向量模型时接入 |

下列为对七条首期基础路由的补充建议。路径和字段待小蓝确认，交接单要求三种登录可用，未指定必须增加多少条路由。

| 候选 POST 路径（均以 `/api/desktop/auth` 为前缀） | 适用条件 |
| --- | --- |
| `/send-code`、`/login/phone`、`/login/password` | 复用网站认证服务并隔离桌面身份，见 3.4 |
| `/result`、`/cancel` | 默认扫码由事件通知或轮询后通过 result 一次取码，各方式用 cancel 终止旧尝试。若实测可安全直交临时码，须双方改约后才可省略 result |
| `/refresh`、`/logout` | 原网站撤销语义不足以隔离设备，见 3.5 |

## 3. 企业微信扫码、手机验证码与密码登录（均为 P0）

### 3.1 默认展示二维码

小蓝进入登录页立即调用 start，在原登录页加载公司受信页承载的官方组件，不要求先点按钮。禁止把普通授权链接转成二维码、让手机访问电脑回环地址或把加载完成视为登录成功。

**已核**　[WecomQrLogin.tsx](../../frontend/src/components/auth/WecomQrLogin.tsx) 加载 wwLogin-1.2.7.js，以 id、appid、agentid、编码后的 redirect_uri、state 和 lang 初始化 WwLogin。当前调用未注册直接交给小蓝的成功事件。[企微路由](../../backend/api/routes/wecom_auth.py) 提供公司回调，尚未证实存在可供桌面安全取回结果的会话。先用锁定版本实测 Mac、Windows、本机浏览器的来源、窗口层级、嵌入许可、导航与回调。受限时保留兼容入口，默认直扫仍属未通过。

**拟议报文**　所有方式共用 client_id、platform、org_id、client_state 和 PKCE S256。method 可取 wecom_qr（默认）、wecom_browser、sms、password。仅 wecom_browser 带回环 redirect_uri，其余由受信渠道返回。每次新尝试独立生成 verifier、state，服务端使用短期 attempt_id 绑定方法、组织与 challenge，另发仅 Gateway 保管的领取凭据。以下示例依次为默认 start、响应和取回请求。

```json
{"client_id":"everydayai-desktop","platform":"windows","org_id":"org_demo","method":"wecom_qr","client_state":"<随机状态>","code_challenge":"<挑战值>","code_challenge_method":"S256"}
```

```json
{"attempt_id":"attempt_demo","attempt_secret":"<仅原发起端保存>","qr_page_url":"https://login.example.com/desktop/qr/<单次页面票据>","expires_in":300}
```

```json
{"attempt_id":"attempt_demo","attempt_secret":"<仅原发起端保存>"}
```

1. 企微始终回调公司 HTTPS。默认直扫验证成功后，由公司页向已校验来源及窗口发就绪通知，或 Gateway 限频查询 result。事件仅提示状态，无权直接建立会话。领取凭据不得放入页面、URL、日志或浏览器持久存储。
2. 优先复用经验证的扫码会话。取回模式按上例 POST result，等待返回 `{"status":"pending"}` 并遵守服务端重查间隔，成功仅向原发起端一次返回 `{"status":"ready","code":"<临时码>","state":"<原客户端状态>"}`。Gateway 校验 state 后走 3.3。取消和过期分别返回 cancelled、expired，停止轮询。领取响应丢失则重开，不重复签发。
3. 刷新二维码、取消、切换方式时 Gateway 先使旧尝试本地失效，再按取回报文 POST cancel。服务端按尝试原子竞争取消和换码，已取消不可领取或换码。回调在建号前也查有效性。客户端只接纳当前尝试的结果，迟到会话隔离后立即撤销，取消请求失败时仍丢弃旧结果并按过期策略清理。不同设备互不取消。

### 3.1.1 同机系统浏览器兼容入口

客户端先在 127.0.0.1 的随机空闲端口监听固定路径 /oauth/callback，生成独立随机 client_state、code_verifier 和对应的 code_challenge。POST /api/desktop/auth/start 无需登录，按来源限流。下列尖括号均为占位符，域名和 ID 均为示例。

```json
{
  "client_id": "everydayai-desktop",
  "platform": "macos",
  "method": "wecom_browser",
  "org_id": "<企业内部组织ID>",
  "redirect_uri": "http://127.0.0.1:49152/oauth/callback",
  "client_state": "<客户端随机值>",
  "code_challenge": "<BASE64URL(SHA256(code_verifier))>",
  "code_challenge_method": "S256"
}
```

platform 允许 macos、windows，Linux 联调可使用 linux。首版组织由公司发行配置预置或服务端映射，用户无需输入。org_id 仅用于定位企业，不能凭它取得成员身份。校验企业启用状态、企微应用配置和小蓝准入策略。只接受上述回环地址、合法动态端口及固定路径，拒绝其他主机、用户信息、查询串、片段和任意跳转。

```json
{ "attempt_id":"browser_demo", "attempt_secret":"<仅原发起端保存>", "authorization_url": "https://login.example.com/<单次授权入口>", "expires_in": 300 }
```

返回可在系统浏览器打开的地址。若现有 qr-url 返回二维码组件参数，由公司网页承载该组件。服务端把 desktop 类型、企业、回调、客户端状态和 PKCE challenge 关联到独立的一次性企微 state。复用现有 Redis 原子消费逻辑，建议 5 分钟过期。桌面端不接触企微应用 Secret。

### 3.2 修改现有企微回调

1. 先验证并消费服务端 state，仅由服务端保存的流程类型决定走网站登录、账号绑定还是桌面授权。保留原有网站和绑定行为。
2. 按原企业配置换取已验证的企微身份。以企业 CorpID 和成员 UserID 关联内部账号。首次登录依照现有准入规则建号。明确禁用、移除或不在授权范围的人员不能通过自动加入逻辑恢复权限。确认最终返回组织与发起组织一致。若 start 后企业应用配置变更或缺失，拒绝本轮并重新发起，禁止回退到全局凭据。仅在权威准入记录能区分首次加入与移除后重登时允许自动补员，无法区分则拒绝并提示联系管理员。
3. 桌面分支生成随机、一次性、建议 60 秒有效的桌面授权码，绑定用户、组织、客户端、attempt_id 和 challenge，仅系统浏览器入口另绑定精确回环地址。尽量在换码成功时才创建持久会话，避免复用旧流程时额外签发网站刷新令牌。
4. 默认扫码按 3.1 交付。仅系统浏览器兼容入口 302 到已验证的回环地址，例如 `http://127.0.0.1:49152/oauth/callback?code=<临时码>&state=<client_state>`。客户端校验 state。不得将 access_token、refresh_token、用户资料或企微原始授权码传入此地址。失败只返回安全错误码和原客户端状态。无有效 state 时停留在公司错误页。
5. 登录响应禁止缓存，代理、应用和监控日志屏蔽授权回调查询串与请求体。浏览器关闭、用户取消或超时后允许重新发起。

### 3.3 换取会话

POST /api/desktop/auth/exchange。下例为浏览器入口。其余三种方式以 attempt_id 代替 redirect_uri，校验原尝试标识及绑定方法，禁止客户端改选回调。

```json
{
  "client_id": "everydayai-desktop",
  "code": "<桌面一次性授权码>",
  "redirect_uri": "http://127.0.0.1:49152/oauth/callback",
  "code_verifier": "<客户端保存的原始随机值>"
}
```

验证 PKCE、客户端及绑定的返回方式（浏览器精确比对回调地址），原子地一次性兑换。重新确认用户、组织和成员状态。首版设备会话由服务器生成 session_id。示例响应为 200，有效期沿用经确认的公司策略，单位为秒。

```json
{
  "access_token": "<短期访问令牌>",
  "refresh_token": "<仅存于受保护凭据存储>",
  "token_type": "Bearer",
  "expires_in": 900,
  "session_id": "session_demo",
  "user_id": "user_demo",
  "org_id": "org_demo"
}
```

桌面凭据只授权必要的个人信息、模型调用和会话操作。验证既有网站管理接口不会误认桌面令牌为管理员会话。每次新调用复核会话、企业、成员及模型权限。管理员需核对企微 HTTPS 回调域、可信域、应用可见范围、CorpID 映射及离职同步来源。企业侧离职到成员表更新的时延待测，分别记录事件、落库、首次拒绝时间，不能承诺外部事件即时生效。

### 3.4 两种手机登录

[网站路由](../../backend/api/routes/auth.py)、[请求模型](../../backend/schemas/auth.py)、[账号服务](../../backend/services/auth_service.py) 与 [短信服务](../../backend/services/sms_service.py) 在本树的行为如下。所有路径为 POST，前缀 /api/auth。

| 网站路径 | 实际字段 | 桌面处理 |
| --- | --- | --- |
| /send-code | phone、purpose，登录用 login | 复用发送服务，服务端固定用途。基线网站路由未判断 false，缺配置有模拟成功分支；本批已在认证服务拦截 false，桌面不得据此报告真实发送 |
| /verify-code | phone、code、purpose | 原用于忘记密码第一步，尽管注释称不消费，实际经 _verify_code 成功即删除，登录前禁止调用 |
| /login/phone | phone、code | 复用登录验证码核销和已绑定账号查找，不自动注册 |
| /login/password | phone、password | 复用密码校验和账号状态检查，补企业验证 |
| /login/org | org_name、phone、password | 复用企业与成员有效性规则，组织从受信配置确定。原流程写 current_org_id，桌面不得切换网站当前企业 |

**候选桌面调用**　用 3.1 公共字段调用 start，选择 sms 或 password，仅返回 attempt_id、attempt_secret、expires_in。下面依次为短信发送、短信登录和独立的密码登录请求。示例均为占位，phone 按网站大陆手机号格式，code 为 4–6 字符串，普通与企业密码均为 6–32 字符，企业全称在网站模型为 1–100 字符。

```json
{"attempt_id":"sms_demo","attempt_secret":"<原端凭据>","phone":"<已绑定手机号>"}
```

```json
{"attempt_id":"sms_demo","attempt_secret":"<原端凭据>","phone":"<已绑定手机号>","code":"<短信码>"}
```

```json
{"attempt_id":"pwd_demo","attempt_secret":"<原端凭据>","phone":"<已绑定手机号>","password":"<仅本次输入>"}
```

- send-code 仅在短信服务确认受理后返回 `{"message":"验证码已发送"}`，不承诺已送达。Redis 有效期 300 秒。基线成功路径分步读取和删除，本批网站和桌面共享同一原子比较并消费操作，防止并发双用或误删新码。重发覆盖及失败清理要按版本核对。核实来源、手机号、组织、尝试次数和发送成本限制，未核实限额前不启用真实短信。
- 两种登录只复用认证步骤，不执行网站签发、记录网站成功或写入全局组织。拒绝未绑定、成员无效、跨企业和身份冲突，不自动加企或合并。通过后返回与 3.1 ready 同形的一次性码并核对 state。两种方式均如下换码，响应同 3.3。原始密码及短信码只供当次认证，清除输入并屏蔽应用、代理和错误追踪中的手机号、验证码和密码，包括开发调试日志。

```json
{"client_id":"everydayai-desktop","attempt_id":"sms_demo","code":"<桌面临时码>","code_verifier":"<本次原值>"}
```

- 格式不符返回 400 invalid_request，验证码错误、过期或密码不匹配返回 400 invalid_grant，统一文案避免暴露账户是否存在。身份已证实但无准入资格按 403 处理。限流返回 429 rate_limited 和 Retry-After 秒数，客户端倒计时，不自动重发。发送服务不可用返回 503 service_unavailable，结果不明先等待。

### 3.5 设备会话差异提案（待双方确认）

- `POST /api/desktop/auth/refresh` 提交 `{"refresh_token":"<设备当前凭据>"}`，按服务端凭据记录识别设备，原子轮换并返回 3.3 同形对象。保留 session_id、组织和权限上限，重新查实时资格。客户端串行刷新，旧值重放只能影响本设备会话族。
- `POST /api/desktop/auth/logout` 带访问头与组织头，提交同形请求，校验同一设备后撤销整条设备会话，返回 `{"message":"已退出登录"}`。本机清理凭据，网络失败不得显示服务端已撤销。访问已过期时先按策略刷新，刷新失效走重新登录或管理员撤销。
- 服务端每次检查会话撤销状态。刷新与退出并发时，退出后不得残留有效子令牌。桌面凭据不能用于网站管理、WS 票据、网站刷新，网站凭据也不能兑换桌面权限。若决定共用旧路径，须先证明上述隔离并对齐嵌套回包。

## 4. 员工初始化及模型目录

所有公司 API 均走 HTTPS，仅同机兼容回环回调使用 HTTP。除登录前的授权尝试、发码、认证、取回、取消、换码和刷新外，受保护接口使用 HTTPS、`Authorization: Bearer <access_token>` 和 `X-Org-Id: <org_id>`。企业上下文必须与当前会话匹配。用户、角色、可用余额、价格和供应商均从服务端解析。限制请求体大小和并发，不能接受客户端指定供应商密钥、任意上游 URL 或扣费账户。

GET /api/desktop/bootstrap 示例

```json
{
  "user": { "id": "user_demo", "display_name": "测试员工" },
  "org": { "id": "org_demo", "name": "示例企业" },
  "credits": { "balance": 1200, "unit": "积分" },
  "model_base_url": "https://api.example.com/api/v1",
  "default_model": "xl-chat",
  "capabilities": {
    "chat": true,
    "image_generation": true,
    "image_edit": true,
    "embeddings": false
  }
}
```

model_base_url 使用已批准的公司 HTTPS 来源，客户端固定信任范围。无可用聊天模型时 default_model 为 null，chat 为 false，仍可登录查看原因。余额沿用现有计费精度和账户归属。初始化和查询模型不扣费。

**积分展示和刷新**　小蓝复用 OpenClaw 账号菜单、设置、模型选择和对话生图，在会话右上角“会话访问权限”旁展示 credits.balance。后端优先调用 [CreditService.get_balance](../../backend/services/credit_service.py)，不新增余额账本或查询路由。现有锁定会先扣减 users.credits，显示可用余额，冻结变化不能当作最终费用。

登录后首次读取，每轮聊天和图片结算提交后重新读取 bootstrap。断流或超时尚未确认时显示“结算中”，按受限退避重查，恢复前台再同步。余额变化不能证明某一笔已结算，若无法获知终态，先对齐按原请求号返回状态的机制。失败保留最近值并标记待更新，零余额正常显示，退出清空；按会话、组织和请求顺序丢弃迟到响应。联调记录冻结、结算或退款提交时间和首次新值可见时间，覆盖多端并发、断线恢复及切换账号，交接实测时延。

GET /api/v1/models 示例（节选）

```json
{
  "object": "list",
  "data": [
    {
      "id": "xl-chat",
      "object": "model",
      "created": 0,
      "owned_by": "everydayai",
      "capabilities": { "type": "chat", "stream": true, "tools": true, "vision": true, "video_input": true, "thinking": false },
      "context_window": 1000000,
      "max_output_tokens": 131072
    },
    {
      "id": "everydayai-image-sunburst",
      "object": "model",
      "created": 0,
      "owned_by": "everydayai",
      "capabilities": { "type": "image", "generation": true, "edit": true }
    }
  ]
}
```

模型 ID 是稳定的公司别名。用同一份服务端策略计算目录、默认模型与实际授权。仅发布已验证支持的能力和真实限制。企业策略或模型状态改变时，旧客户端绕过列表直接请求也要重新验证。无权限时不能静默改用更贵的模型。

## 5. 模型请求与返回契约

采用 OpenAI Chat Completions 兼容子集。模型基址以 /api/v1 结束，客户端拼接 /models 或 /chat/completions。无需首版实现 Responses API。成功响应直接返回下列结构，不加网站统一业务包裹。

每次生成携带 `Idempotency-Key`（客户端为单次推理生成的唯一值，重试不变）和可选 `X-Task-Id`（关联同一小蓝任务的多次推理）。服务端返回 `X-Request-Id`，用于脱敏排障。小蓝适配器负责注入这些头，不能依赖通用 SDK 默认发送。

**客户端约定**　ID 和令牌均按字符串传递，时间戳和秒数为整数，能力开关为布尔值。文本上限两个字段互斥，temperature 按目标模型范围校验。登录、bootstrap 及 v1 的成功示例均为拟议顶层 JSON；回调走 302，流使用 SSE。服务端拒绝未知的提权参数，网关不得转发任意上游头。

### 5.1 文本及工具调用

POST /api/v1/chat/completions，Content-Type 为 application/json。基础支持 model、messages、stream、temperature、max_tokens 或 max_completion_tokens、tools、tool_choice、stream_options.include_usage。默认 stream 为 false。明确不支持的能力返回可识别的 400，不能悄悄丢弃工具定义。至少验证一个可流式调用工具的模型。

```json
{
  "model": "xl-chat",
  "messages": [
    { "role": "system", "content": "按需使用工具。" },
    { "role": "user", "content": "查询演示设备状态" }
  ],
  "tools": [
    {
      "type": "function",
      "function": {
        "name": "device_status",
        "description": "查询演示状态",
        "parameters": { "type": "object", "properties": {}, "additionalProperties": false }
      }
    }
  ],
  "tool_choice": "auto",
  "stream": false
}
```

普通回答返回 assistant.content 和 finish_reason 为 stop 或 length。工具调用示例

```json
{
  "id": "chatcmpl-demo",
  "object": "chat.completion",
  "created": 1800000000,
  "model": "xl-chat",
  "choices": [
    {
      "index": 0,
      "message": {
        "role": "assistant",
        "content": null,
        "tool_calls": [
          {
            "id": "call_demo",
            "type": "function",
            "function": { "name": "device_status", "arguments": "{}" }
          }
        ]
      },
      "finish_reason": "tool_calls"
    }
  ],
  "usage": { "prompt_tokens": 40, "completion_tokens": 12, "total_tokens": 52 }
}
```

公司服务仅转发结构化工具调用。由本机小蓝批准并执行，拒绝或失败也由本机报告。下一次推理保留原消息、assistant.tool_calls 和对应的 tool_call_id，使用新幂等键。支持多工具时按 ID 准确关联。示例为追加的两条消息。

```json
[
  {
    "role": "assistant",
    "content": null,
    "tool_calls": [
      {
        "id": "call_demo",
        "type": "function",
        "function": { "name": "device_status", "arguments": "{}" }
      }
    ]
  },
  { "role": "tool", "tool_call_id": "call_demo", "content": "在线" }
]
```

### 5.2 流式响应

stream 为 true 时返回 text/event-stream，UTF-8，每个事件以两个换行结束。禁用该路由代理缓冲，验证首条增量在生成结束前抵达。以下为请求 include_usage 时的最小示例。

```text
data: {"id":"chatcmpl-demo","object":"chat.completion.chunk","created":1800000000,"model":"xl-chat","choices":[{"index":0,"delta":{"role":"assistant","content":"你好"},"finish_reason":null}]}

data: {"id":"chatcmpl-demo","object":"chat.completion.chunk","created":1800000000,"model":"xl-chat","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}

data: {"id":"chatcmpl-demo","object":"chat.completion.chunk","created":1800000000,"model":"xl-chat","choices":[],"usage":{"prompt_tokens":8,"completion_tokens":2,"total_tokens":10}}

data: [DONE]

```

工具流通过 choices[].delta.tool_calls[] 传递 index、首次出现的 id、type、function.name 和分段的 function.arguments 字符串。客户端按 index 拼接，结束原因为 tool_calls。不得把工具调用塞进普通文本。流开始后发生错误时发送结构化 error 事件并关闭，不能伪造成功结束或从头重复生成。

工具分片示例（仅展示 choices，完整事件沿用上面的外层字段）。客户端按同一 index 拼出 `{}`，收到结束事件后才交本机审批。

```text
data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_demo","type":"function","function":{"name":"device_status","arguments":"{"}}]},"finish_reason":null}]}

data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"}"}}]},"finish_reason":null}]}

data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}

data: [DONE]

```

### 5.3 文生图与图生图（均为 P0）

客户端只选择公司模型别名。有参考图调用 edits，无参考图调用 generations。服务端先按下表解析现有模型 ID，再校验该具体模型的企业授权、参数和价格。模型列表中的 generation 和 edit 单独计算，bootstrap 对应字段表示至少有一个模型可用。两项都无权使用时隐藏该别名。

| 公司别名 | generations 文生图 | edits 图生图 |
| --- | --- | --- |
| everydayai-image-sunburst | gpt-image-2-5-sunburst-text-to-image | gpt-image-2-5-sunburst-image-to-image |

两个接口都使用第 4、5 节的身份和幂等请求头。首版 n 默认且仅支持 1，表示输出一张，与参考图数量无关。size 支持 auto 和 1024x1024，后者映射到 1:1、1K。其他尺寸和背景参数根据现有适配器及计费能力开放。不能准确映射时返回 400，禁止静默改变计价档位。

#### 文生图

POST /api/v1/images/generations，Content-Type 为 application/json。要求非空 prompt，不接受参考图。

```json
{
  "model": "everydayai-image-sunburst",
  "prompt": "画一只蓝色长耳兔，白色背景",
  "size": "1024x1024",
  "n": 1,
  "response_format": "b64_json"
}
```

#### 图生图

POST /api/v1/images/edits，Content-Type 为 multipart/form-data。按交接单引用的 OpenClaw extensions/openai/image-generation-provider.runtime.ts 格式（待小蓝提供锁定版本抓包复核），文件字段使用重复的 `image[]`，标量字段按字符串解析。以下是表单示意，实际发送时由 HTTP 库生成 boundary。

```text
model=everydayai-image-sunburst
prompt=保留参考图中兔子的轮廓，将背景改成浅蓝色
size=1024x1024
n=1
response_format=b64_json
image[]=@reference.png
```

至少接收一张有效参考图，首版覆盖 PNG 和 JPEG。按已注册模型和服务端现有限制校验数量、真实格式、大小与尺寸，在联调说明中写明上限。按输入顺序将已验证文件转换成供应商可读取的受控短期地址，由现有适配器填充 input_urls。只处理本次获授权上传的文件，不接受任意外部 URL 或本机路径。缺图、超限、无效文件必须在提交及扣费前拒绝，不降级为文生图。首期范围为参考图生成，未验证的 mask 局部重绘返回 400 unsupported_capability。

**基线限制与实现检查**　[适配配置](../../backend/services/adapters/kie/configs.py) 两个编辑模型均列出 16 张、单张 30 MB、提示词 20000 字符。[网站上传](../../backend/api/routes/image.py) 的 100 MiB 不直接继承。联调前确认 MB 换算、总请求字节、解码像素、边长和输出上限，取代理、服务和模型可承受值中最严者。逐项测上限和上限加一，限制解码资源并清理失败残留。

[resolve_image_generation_settings](../../backend/services/handlers/image_request_settings.py) 与 build_image_generate_kwargs 负责归一化入口核对。[图片适配器](../../backend/services/adapters/kie/image_adapter.py) 的 generate 仅在有图时调用 validate_image_urls，故 edits 必须先验非空。复用 _build_input_params、query_task 和 parse_callback 的语义，抽出单次提交边界。检查 [create_task_once](../../backend/services/adapters/kie/client.py) 的调试日志、默认重试和旁路上传路径，禁止发送未批准副本或记录 prompt_preview。Sunburst 两条映射在[注册配置](../../backend/config/kie_models.py)的 1K 用户价均为 6 积分，仅作基线对照，测试按同版本实际定价断言。

#### 两个接口的共同返回与结算

未传 response_format 时默认 b64_json。成功时均返回 HTTP 200 和实际图片，供小蓝本地保存。

```json
{ "created": 1800000000, "data": [{ "b64_json": "<图片内容的Base64占位符>" }] }
```

若支持 url，仅返回短时有效、由公司控制的 HTTPS 下载地址。明确过期时间与大小限制。不得把 Kie 任务 ID 或网站消息 ID 当成图片返回。

- 对外首选同步 HTTP，对内复用 Kie 异步任务。关联公司请求标识、供应商任务和原积分交易。沿用已有回调或查询机制，回调和轮询同时到达时只结算一次。
- 提交结果不确定、客户端断开或网关超时后，先按原任务对账。同一幂等键不能再次创建任务或重复扣费。图生图的请求比对应包含参考图内容和顺序，不依赖随机表单边界或临时 URL。
- 复用现有成功确认、失败退款逻辑。若需绕开网站处理器，须验证提取后的路径仍覆盖授权、结算及异常恢复。不能只调供应商绕过计费，也不能在已有扣费路径外再扣一次。
- 实测生成耗时若超过代理或客户端等待上限，先报告数据并与小蓝项目约定恢复方式。不得擅自把成功响应改成异步任务格式。

### 5.4 向量检索（P1）

向量接口接受 model 与 input，返回带 index 的 embedding 数组。未实现时 embeddings 保持 false。个人知识库和 Skills 不依赖该接口上线。

## 6. 计费、异常和数据边界

1. 明确现有网站按个人还是企业账户结算、模型别名映射、图片单价、文本用量算法。沿用原方案，不另建积分余额。若网站业务包含额外 Agent 费用，先分清哪些适用于纯推理。由服务端记录实际供应商用量，禁止客户端上报价格。
2. 先验授权、余额和请求参数，再进入现有计费流程。按原有预扣或冻结机制结算实际用量，处理差额。确认未产生费用的失败释放冻结，桌面聊天按下述证据判定。已产生用量的取消、断流、上游超时按核实后的原规则结算，无法确认时进入对账流程。避免重试后重复计费或永久冻结。
3. 用现有持久化任务或交易机制保证同一企业、用户、接口、幂等键最多一次有效结算。相同键不同请求返回 409。相同请求处理中返回 409 request_in_progress。已完成可安全重放则返回原结果，否则返回 409 request_already_completed 和原请求标识。不得为重放新增长期聊天内容存储。跨进程并发、进程重启和上游重试均需测试。一个任务内不同模型轮次允许分别计费。
4. 日志保留请求标识、来源应用、模型别名、用量、延迟、结算状态和脱敏错误。排除访问凭据、授权码、原始消息、工具参数及结果、图片和文件内容。检查中间件、代理日志、错误追踪和模型观测链路。不得自动把小蓝请求写入现有网站聊天记录或知识库。
5. 仅以服务端批准的组织和设备会话调用模型。本地文件权限由小蓝控制。撤销公司访问不会自动清除员工电脑的个人文件。禁用公司账号后不允许自动回退到共享密钥。

**桌面聊天单次传输（JSON 与 SSE）**　[聊天入口](../../backend/api/routes/desktop_chat.py)在派发前复核会话、组织和模型授权。通过复核只允许继续。[网关](../../backend/services/model_gateway.py)为本次调用传递独立的[派发记录](../../backend/services/model_dispatch.py)，不交给模型。原生 DashScope 两条流路径在调用 `client.stream` 前标记可能已发。其他适配器或覆盖实现从调用前就按可能已发处理。标记不能证明上游收件。

结算在首次等待前同步尝试封闭发送路径。只有原生网关会话与本次请求持有同一记录，且封闭先于发送标记成功，才可据此认定未发，迟到的发送也会被拦下。可信用量优先按原单结算，金额异常或超出预留转待核。没有用量时，仅首片前明确拒绝或已证未发才释放一次。其余保留预留并查原单。超时、取消、断流、没有首字或未观察到网络请求都不足以单独退款或重发。

此判断限同一事件循环内的单次采样。历史未决单和进程中断后缺证的请求仍须对账。携带本页新策略标识的小蓝 KIE 聊天未决单按文首一小时恢复规则处理。新增传输路径、跨线程或多次采样需另核。隔离传输替身不能证明真实供应商收件或覆盖所有断线时序。

错误响应示例，异常信息不透传供应商内部请求或密钥。

```json
{
  "error": {
    "message": "当前积分不足",
    "type": "billing_error",
    "code": "insufficient_credits",
    "param": null
  },
  "request_id": "req_demo"
}
```

| HTTP | 建议 code | 客户端动作 |
| --- | --- | --- |
| 400 | invalid_grant、invalid_request、unsupported_capability | 授权过期或已使用时重新发起登录，参数错误提示修正 |
| 401 | token_expired、session_revoked | 仅过期时刷新一次，撤销或刷新失败则重新登录 |
| 402 | insufficient_credits | 提示余额不足，停止重试 |
| 403 | org_forbidden、user_disabled、model_forbidden | 停止访问，提示联系管理员 |
| 409 | idempotency_conflict、request_in_progress、request_already_completed | 不自动换新键重发，显示请求标识 |
| 429 | rate_limited | 返回 Retry-After，按等待时间重试 |
| 502 / 503 / 504 | upstream_error、service_unavailable、upstream_timeout | 只在未收到有效输出且可确认重试时沿用原幂等键 |

旧网站路由保持原错误契约。新增路由统一使用上述错误结构，联调说明写明两者差异。

### 6.1 持久化和故障注入

建议以组织、员工、规范化路由、幂等键建立持久唯一约束，记录 request_id、请求摘要、定价版本、交易引用、供应商引用和状态。摘要覆盖规范化参数及有序文件内容摘要，不落原文。先核对现有表能否表达，新增列、索引、保留期和清理任务须单独审定。

| 故障注入点 | 恢复依据 | 必须满足 |
| --- | --- | --- |
| 两进程同时抢占 | 唯一写入获胜方才允许预扣，重复方读取原状态 | 受理一次，原交易唯一，变更图片顺序返回冲突 |
| 冻结后进程退出 | 按原交易核对，有明确未发出证据才允许续跑或释放 | 不二次冻结。提交前持久标记提交中 |
| 提交后丢响应或落库失败 | 已知任务号则查原任务，未知则挂起核账并告警，交账务负责人查供应商记录 | 无依据不重发、不擅自退款，超期未决可定位 |
| 重复回调与轮询竞争 | 核实来源及任务归属，条件更新抢占结算，账本按操作号去重，崩溃后从原流水恢复 | 成功净扣等于核准价格，明确无用量失败净扣零，终态冻结归零 |
| 已计费但响应未送达 | 可安全恢复时仅向原授权主体交付，不能恢复则回原请求号与 409 | 不以客户端超时推定供应商失败，不新建长期内容库 |

## 7. 实施顺序与交付验收

| 批次 | 先交付的可用路径 | 必测场景 |
| --- | --- | --- |
| A | 默认企微扫码、短信、密码 → 换码 → bootstrap → 退出 | 二维码首屏加载和过期刷新、错误验证码和密码、切换后旧扫码迟到、首次建号、老账号、扫码取消、授权码重放、错误 PKCE、回调不匹配、禁用用户、跨企业、刷新及单设备退出 |
| B | 模型目录 → 非流式聊天 → 积分流水 | 授权模型过滤、禁用模型直调、余额不足、正常扣费、重复请求、并发和重启后的账务一致性 |
| C | 流式聊天 → 工具调用 → 本机回传结果 | 普通文本、中文分片、参数分片、多工具 ID、拒绝执行、断流、取消、超时、用量及退款 |
| D | 文生图和图生图 → 本地保存 | Sunburst 跑文生图和图生图，验证两条映射并拒绝 Flare、输入顺序、输出可解码、按模型分别授权、费用与原价格一致 |
| E | 图片异常恢复及网站回归 | 缺图、格式错误、超限、无权限均不提交或扣费。验证超时重试、重复回调、轮询竞态、失败退款。小蓝不新增网站会话或工作区文件，原网站上传与生图保持可用 |

**A 批补充验收**　对同一个已绑定员工，Mac、Windows、本机浏览器分别走三种方式，逐次比对 user_id、org_id、权限、账本归属，固定账本快照时余额一致。另测未绑定、已移除、配置丢失、重复领码、假来源消息、跨设备领取、短信限流、并发核销、取消与换码竞争。旧网站找回密码、扫码绑定、企业登录必须回归。测试仅用模拟短信，真实发送另行授权。B–E 各测右上角余额在确认、退款、断流后与服务端一致。

**核算验收样例**　同一组织下员工甲发起两轮工具对话，第二轮重复一次；乙发起一次 1K 生图。按 org_id、user_id、来源、request_id 关联用量与原流水，甲仅两笔有效推理，乙仅一笔。按使用时价格核对每笔净额和账户总差，汇总不含网站或其他组织记录。先验证现有管理端查询能否按员工归集，缺维度时提交最小扩展评审，不默认新建报表系统。

**隔离回归入口**　在依赖及测试配置就绪的隔离后端执行以下既有用例，先检查旧行为。新增 A–E 套件须另交命令、候选 SHA、失败样本与复验结果。

```sh
cd backend
python -m pytest -q tests/test_auth_service.py tests/test_wecom_oauth_service.py tests/test_kie_image_25.py tests/test_kie_image_fallback.py
```

先用模拟企微和供应商、隔离数据库与 Redis 跑自动化测试。真实企业登录及计费模型联调另行安排获准的测试账号、测试额度与环境。禁止以模拟通过代替真机联调。

D、E 均为首期验收项。实施后由文档负责人整理以下联调包，另获授权再外发。

- 三端扫码录屏与回调证据、组件版本和可信来源、取消与过期事件、原端领取示例、手机字段及限流、同账号比对、积分刷新时延。
- 图片复用清单，标明具体复用函数、必要改动及理由。提供两种 HTTP 请求样例、两条 Sunburst 映射和 Flare 拒绝的测试结果、图像限制、超时和结算说明。

- 实际路由、OpenAPI 文件、字段类型、响应包裹、凭据刷新与注销样例、模型别名及支持能力。全部使用虚构数据。
- 不含密钥的测试环境接入说明、可执行的接口测试命令、SSE 文本和工具调用分片样例、计费前后断言。
- 需要企业管理员配置的回调域名、可信域和应用可见范围，列出已有配置与待办。说明设备撤销和员工离职生效方式。
- 改动文件、测试结果、未覆盖项、兼容性差异、上线和回滚步骤。若需新增表、迁移或改变计费，单独列出待确认事项。不要自行发布。
