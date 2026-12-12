# KIE MCP 模型推荐与提交前价格估算方案

状态：用户已确认；2026-12-11已在任务工作树实施，未提交部署。外部KIE/OSS使用替身验证，未提交真实生成。实际工具与参数说明见 docs/development/KIE_MCP.md。

## 代码事实与复用边界

- 本任务工作树已实现12个模型接口、中文指南及52个详细案例，尚未发布；线上目录实查仍为6个模型。
- `backend/services/kie_video_models.py` 的 `CATALOG` 是当前MCP实际开放能力的来源，`build_video_input` 负责音频、时长、分辨率、素材互斥、引用等校验和上游映射。
- `backend/services/kie_video_mcp.py` 在校验之后才保留请求键、预留任务、调用KIE；同键恢复、提交不确定和任务等待机制必须保留。
- `kie_mcp_task_flow.py` 已读取 `creditsConsumed`，`kie_mcp_task_store.py` 已存实际扣费；不是提交前报价。
- 网站 `backend/config/kie_models.py` 同时包含KIE成本和网站用户加价积分；旧视频适配器的 `estimate_cost(duration_seconds)` 只覆盖其自有模型/阶梯表。不能拿网站用户积分或旧适配器的时长乘价逻辑给个人MCP报价。
- 桥接只处理本地图片；视频/音频当前需要公网URL，没有本MCP可直接使用的远程视频元数据探测器。知识库存在针对其自有已验证本地文件的ffprobe逻辑，不能直接当成公网URL探测接口。

## KIE公开接口与价格证据

核对官方文档索引、Common API、任务接口、当前模型价格卡及公开网页的SSR数据。公开SSR只用作本次价格核对证据，不是稳定API契约，不计划在生成请求中依赖其内部字段或私有网页接口。

- [官方价格页](https://kie.ai/pricing)：每个模型独立计价，标准美元参考约为每KIE credit $0.005；充值赠送积分影响实际购入成本，不能擅自套用统一折扣。
- [余额接口](https://docs.kie.ai/common-api/get-account-credits)：`GET /api/v1/chat/credit` 返回账户余额，不是模型报价。
- [统一任务查询](https://docs.kie.ai/market/common/get-task-detail)：`GET /api/v1/jobs/recordInfo` 可返回 `creditsConsumed`，是事后实际消耗。
- 本次未在公开文档中查到正式的模型报价/estimate API；这不等于证明供应商不存在未公开接口。本版采用可追溯官方价表估算，不伪造“实时供应商报价”。

本次核对的价格规则（credit；非锁价）：

| MCP模型 | 计价维度与规则 |
| --- | --- |
| Kling 2.6 文生/图生（2个） | 5秒静音63、有声126；10秒静音126、有声252，按任务档位 |
| Kling 3.0（1个） | 720p静音/有声15.1/22.7每秒；1080p为20.2/30.2；4K均75.5 |
| Wan 3.0（1个） | 480/720/1080p为8/16/32每秒；输出+输入参考视频总时长 |
| Wan 3.0 Prime（1个） | 480/720/1080p价卡为12.2/25.2/50.4每秒；输出+输入参考时长。480p同时标$0.0612，与12.2×0.005不完全一致，需记录冲突并进一步核实其精度，不能宣称精确报价 |
| Wan 2.6 Flash 图生（1个） | 720p静音5/10/15秒20/40/60，有声40/80/120；1080p静音30/60/90，有声60/120/180 |
| Kling 4.0 标准（2个） | 无视频输入720/1080/4K为28.5/42.5/99每输出秒；参考视频模式17/25.5/59 × [输出时长+max(输入总时长,输出时长)]。HDR在1080p/4K另加8.5/14 × 输出时长；关键帧接口不能用视频参考单价 |
| Kling 4.0 Flash（2个） | 无视频17×输出时长；参考视频11.3×[输出时长+max(输入总时长,输出时长)]，720p。不是所有Flash任务都用11.3 |
| HappyWan（1个） | 480/720/1080p为10/20/40 × (输出+输入视频时长) |
| HappyWan Prime（1个） | 480/720/1080p输出13.6/28/56每秒，输入8.16/16.8/33.6每秒，分别相乘相加；起价8.16是输入费率，不能拿它给生成输出报价 |

价格来源：[Kling 2.6](https://kie.ai/kling-2-6)、[Kling 3.0](https://kie.ai/kling-3-0)、[Wan 3.0](https://kie.ai/wan3.0-video)、[Wan Prime](https://kie.ai/wan3.0-video-prime)、[Wan Flash](https://kie.ai/wan-2-6-flash)、[Kling 4.0](https://kie.ai/kling-4-0)、[Kling Flash](https://kie.ai/kling-4-0-flash)、[HappyWan及Prime](https://kie.ai/happywan)。HappyWan两档和Flash两接口的差异还核对了公开页面 `__NEXT_DATA__.props.pageProps.pageData.groupData[].pricingDesc`；仅为取证路径。

公开文档未统一明确所有模型的小数秒取整、实际输出时长偏差与扣费取整规则，估算不能标成供应商承诺的exact价格。编辑`duration=-1`没有固定输出时长；不以“-1秒”、默认5秒或猜测的源片时长输出完整总价。

## 推荐实现：两项只读工具

### `recommend_video_model`

输入为用户原始任务说明和结构化约束：`task`、`operation`（text-to-video/image-to-video/reference-to-video/video-edit/video-extend）、`sources`（类型、作用、数量及已知尺寸/时长）、`duration_seconds`、`aspect_ratio`、`resolution`、`audio_mode`（none/native）、`requested_model`、`priority`（balanced/cost/speed）。可选预算只在成本信息完整时用于筛选。

宿主AI负责理解自然语言，服务端以结构化字段为准；不额外调用付费LLM解析或靠关键词猜测重要条件。只有文字但缺少结构化重要约束时返回需补充信息。

处理顺序：

1. 仅从现有 `CATALOG` 取候选，不恢复已移除模型、不自动接入供应商新增模型。
2. 尊重明确指定的模型。先过滤素材角色/数量、首尾/中间帧、时长、分辨率、音频、编辑/续写等硬约束；不通过降低分辨率、缩短时长或自动开启声音强行匹配。
3. 对候选使用同一能力校验规则。实现时从现有校验器抽取适用于素材描述的约束检查，最终真实素材参数继续走 `build_video_input`，不生成假URL骗过校验。
4. 未指定偏好时沿用当前能力路由及普通5/10秒Kling 2.6默认策略，明确这是默认策略而非质量排行。cost偏好比较同一目标条件下完整、未过期的估算。speed只标明供应商的高速定位，没有账户实测时不承诺最快。quality不能伪造质量评分或成功率。
5. 返回 `decision_status`（selected/needs_info/no_match/incompatible_requested_model）、推荐模型、匹配原因、候选与排除原因、`unverified_requirements`、对应教程/案例、`input_contract` 和 `next_call`。

`input_contract` 从共享参数类型和单模型能力生成，包含实际支持字段、默认值、取值范围、必填项和互斥组；不另维护第三份模型参数表。

素材尚未上传时，返回素材准备说明及参数映射，`next_call` 指向上传或补充信息；不能宣称创建参数已可执行。素材与完整参数已齐备时，`next_call` 指向 `estimate_video_cost`。推荐、估算均不能自动触发付费生成。

### `estimate_video_cost`

接收与 `create_video` 同一套创作参数（无需request_key），另接可选 `reference_video_metadata`：每项绑定具体URL/数组位置、时长、来源（客户端实测/用户声明），不得只传一个无关联的总时长。元数据仅用于估算，不转发给KIE。

先复用 `build_video_input` 获取实际规范化请求（包括默认分辨率、时长、声音与模式），再按单个接口的版本价表计算。采用 `Decimal`，维度明确为KIE credits；美元仅标准参考换算，不输出网站用户积分或未经核实的人民币汇率。

返回结构：

- `status`: complete / partial / unavailable / invalid_input。
- `model`、`normalized_input`、`request_fingerprint`（真实上游请求参数摘要，不包含request_key/callback）。
- `estimated_credits`、`estimated_usd`；信息不足时总价为null，并返回已知分项或有正式依据的区间，不把部分费用伪装成总价。
- `breakdown`: 输出秒数/单价/费用、输入秒数/单价/费用、HDR附加费、计费时长公式。
- `confidence`: public_rate_estimate / declared_media_estimate；无exact锁价承诺。
- `pricing_version`、`verified_at`、`expires_at`、`sources`、`missing_inputs`、`warnings`。
- 只在真实创建字段齐备、校验通过时提供完整 `next_call=create_video` 参数草案；参数来自实际输入，request_key由客户端为真实创作生成新键。

没有参考视频时，通常能完成公式估算；有参考视频但缺少时长时返回partial。用户声明的时长可用于条件估算，但必须明确未核验。HappyWan edit(-1)根据可核验计费依据返回条件式/区间或partial，不猜固定长度。

本版不新增服务端任意URL下载或远程ffprobe。已有客户端实际读取/解码的时长可以传入，未知就返回缺失项。若以后需要自动探测，另做有大小、超时、重定向和网络边界的媒体机制，不混入本次报价职责。

## 价表更新与提交衔接

- 新增个人MCP专用的结构化价表，12个接口逐项覆盖，保留来源、原始单位、公式类型、核对时间和冲突状态。作为代码版本管理，使用官方价格页的可追溯核对更新；不在每次生成时解析网页，不把未文档化网页API当正式报价服务。
- 建议初版核对有效期7天，作为可配置的维护策略，不是价格锁定。过期/来源冲突的行返回stale/unavailable，不用于“最低价”确定排序。更新价表须通过公式测试和普通代码发布，不设置未请求的定时任务。
- 典型调用：推荐 → 读匹配案例/上传真实图片 → 估算最终参数 → 用户已有生成授权下创建一次 → 等待 → 展示。估算无需新增统一确认弹窗；存在需求冲突或估算缺失时说明具体缺口。
- `create_video` 在真正付费POST之前用同一估算器再次计算当前参数，避免客户端看过旧价格后改动时长/声音。可选增加 `max_estimated_credits`：超出限制、价表过期或估算不完整时，在预留任务/付费POST之前拒绝。该限制约束本地估算，不是供应商锁价或真实扣费绝对上限；不得宣传成有保证的硬预算。
- 保持旧调用兼容：没传预算的旧客户端不因缺估算数据突然无法创建；返回估算状态/警告，客户端指引要求提交前先读估算。已存在同请求键的任务优先原样恢复，不能因为后来价表变更阻断查询或再次创建。
- 新建回执增加当次估算及价表版本，不把这些本地元数据混入发送KIE的model/input/callback。本版不新增持久估算快照，历史查询继续只展示实际credits_consumed。若以后需要跨端永久对比历史报价，再增加明确的数据迁移；本次无需修改任务存储结构。
- 事后费用继续以KIE `creditsConsumed` 为准；不能用账户余额差推导某一个任务费用，不能自动覆盖价表或按单个样本宣称稳定性/质量排序。

## 实施文件与顺序

1. 新增 `backend/services/kie_video_pricing.py`（价表结构、来源版本、Decimal公式、缺失/过期状态）；价格数据可拆独立同目录数据模块，避免塞入MCP工具函数。
2. 新增 `backend/services/kie_video_recommendations.py`（硬约束过滤、排序、解释、下一步）。
3. 修改 `kie_video_models.py`（共享约束/规范化入口、单模型input_contract）；必要时抽出共享请求类型，保持原模型输入行为及工具扁平参数兼容。
4. 修改 `kie_video_mcp.py`（两项只读工具、创建前同口径重算与可选估算预算限制、初始化说明）；Redis/数据库请求键与真实POST边界不变。
5. 修改 `kie_video_model_guides.py`、`kie_video_tutorials.py`：补充推荐/估价入口和52个案例中的估价步骤；返回值映射、预算缺失处理与版本说明随案例发布。
6. 增加定向测试，更新 `docs/development/KIE_MCP.md`。桥接透传新工具，不新增桥接依赖、数据库表或后台服务。

## 验证与失败边界

- 全12接口及全部价格档位：声音切换、各分辨率、时长、HDR及输入视频公式；包含输入短于/等于/长于输出、多视频求和、HappyWan Prime输入输出不同价。
- 已知算例：Wan Flash单图5秒720p静音20 credits；Kling 2.6同条件63；Kling 4.0参考模式720p输出10秒+输入5秒为17×20=340；输入15秒则17×25=425；Flash同条件为11.3×20=226。来源同前，美元均为标准换算参考。
- 小数时长、取整未明确、负数/NaN/无穷、时长数组错位、过期价表、未知价格、edit(-1)均不可误报完整/零费用；无足够依据的估算不能通过预算限制。
- 推荐测试覆盖静音排除Kling4、首尾帧排除Flash、HDR只选标准版、编辑/续写只选HappyWan、指定不兼容模型不暗换、未知质量要求不承诺、移除模型不返回、素材未齐备不返回假可执行调用。
- 52案例接入估价后，验证推荐契约与创建校验一致、最终默认值一致、估算→创建参数指纹一致、改动声音/时长重新估算、同键恢复不二次付费。
- 两新工具经真实MCP stdio→HTTP读取；只读路径无OSS写、数据库任务预留、Redis提交保留或KIE createTask调用。
- 模拟KIE/OSS验证衔接不花额度；若后续要验证报价与真实扣费误差，另按用户明确授权选少量付费样本，本次方案没有声称完成。
- 不运行生产操作。本功能发布仍走本地release入口，回滚代码/价表版本即可；无新表迁移，保留原任务记录可继续查询。

## 实施前仍需核实的价格细节

Wan Prime 480p credit/USD精度差异、小数计费时长与最终扣费取整、HappyWan edit实际输出计费时长依据。先保留这些分支的明确不确定状态，不阻碍其余有证据档位的公式估算与模型能力推荐。若KIE提供正式报价接口，再以相同返回结构替换价表后端，无需改变上层工具流程。
