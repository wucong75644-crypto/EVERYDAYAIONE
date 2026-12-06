# Skill 入口解析、动作映射和原稿恢复（2026-12-06，未部署）

## 真实问题与范围

生产任务 a82be6fd-4a19-5012-8389-3386ce115edf：用户只要求“写一个提示词”，Skill 明确只写文字，但平台 Current Skill composition 提前标为 execute_prompt。第一份保存因 REQUEST_TARGET_UNRESOLVED 被拒；随后模型选成 write_then_submit_images，协议从工具正文预览切换为 Skill 回复正文，两份 2640 字完全相同、展示编号不同，最终还提交了图片。模型第一份计划明确不执行生图，不能只归因于模型不遵循。

复用现有流程，未增加保存通道、结束协议、数据表或新意图分类器，未修改 Skill 正文及素材/执行引用规则：

- workflow.coordinate 根据现有 intent 映射普通图片动作：write / write_then_submit_images 的创作阶段为 plan，edit/explain 保留含义；未知动作为 other。真实执行仍经过已有派发流程。恢复任务在本轮解析为 write 后也更新为 plan，不重新识别路由或加载另一个 Skill。
- 仅普通图片工作流中、已启用 Skill 且使用 v2 请求目录的未解析入口，先开放现有目标解析、读取及必要控制工具，暂不开放正文保存和业务执行，并停止提前进入 Skill 正文协议。不是所有 Skill 或普通对话的全局过滤。
- 已有正文因目标未解析被拒时，保留现有提案账本的 proposed/control_pending、原文和展示编号；目标未明确时不自动重试。解析后沿 pending_response 重新校验原调用，不调用模型重写。重试有独立调用 ID，原失败回执保留，避免重复 tool_call_id。
- 当前输入版本、原提案摘要、目标、素材、Schema 和原保存事务仍进行原有校验，没有放宽旧稿、图片或其他业务权限。

## 已验证

最终定向后端 424 项通过，无跳过。覆盖 Skill 动作映射、未解析入口、暂停恢复、首次拒绝后保留原文重试、普通创作、原 Skill 流式交付、原图引用、保存修复、数据库稿件结束与请求边界。新增测试从未解析状态进入，不预置 write；有新请求和恢复请求两种入口；保留原文场景只采样一次解析，不采样第二遍正文。原调用与重试调用 ID 均保持唯一。

真实模型使用 Qwen 3.8 Flash，原事故的 Skill 正文、协调元数据、系统说明、用户原话和原图副本，身份映射到隔离 PostgreSQL。初始不设置 request_resolution，也不强制 tool_choice，模型自主调用现有 resolve_request_target。

有效样本：

- 73913627-5801-48be-a6a5-272bd43f0dc5：2 次模型调用，先解析为 write，再输出 1704 字 Skill 稿件；保存和浏览器展示一份正文，原图引用/执行输入编译、保存前断线及保存后刷新一致，业务派发 0。
- 46371df7-f221-4134-8f1b-75b8cd259999：2 次模型调用，2256 字稿件，同样只保存/显示一份。另走真实 commit_generation_turn SQL 终态事务及 ActorTerminalDelivery 原投递实现，确认数据库任务 completed、浏览器收到 message_done 后 status=completed 且“AI 正在输出”消失。

真实样本的模型所见 Skill composition 最终为 plan，image.prompting owner 为原 reference-image-prompts；不存在同时残留 execute_prompt 的系统动作消息。未调用 generate_image 等业务工具。

## 失败尝试与限制

共 5 次真实采样，不全部计作验收通过：

- c052a380-0875-471f-8a1a-1cba73dd3d8c：解析经历一次纠正，最终 write，只有一份保存和展示、无派发，但生成内容为重复的通用提示词模板，不符合该 Skill 的具体交付要求。原先流程断言通过，不代表内容验收通过，不能算完整成功样本；本轮未扩修内容质量规则。
- 1181d333-b67b-4062-8931-5e30ee92751c：生成及保存完成，测试占位消息漏填 reply_to_message_id，终态 SQL 按原规则拒绝 ACTOR_COMMIT_OUTPUT_MISMATCH。只补测试夹具的真实输入关联，没有修改或绕过生产校验。
- 69085906-05e2-4f52-93e0-3336f795a290：SQL 已完成，但采集器错误地要求终态通知对应事件仍在表中；实际完成触发器会清理事件。采集器按原终态协议核对 completed 和会话 next_seq 后重测通过，未改生产清理规则。

证据只在本机私有 /tmp/skill-unresolved-real-evidence/；日志 /tmp/skill-flow-final-regression.log、/tmp/skill-unresolved-real-browser.log、/tmp/skill-unresolved-real-browser-second.log、/tmp/skill-unresolved-terminal-real.log、/tmp/skill-unresolved-terminal-real-final.log、/tmp/skill-unresolved-terminal-delivery-final.log。含实际传入适配器的 messages/tools、供应商片段、浏览器接收帧、DOM 变化和截图。

本轮未部署、未生产验收、未真实生图，未运行全量测试及全部供应商。历史私有捕获数据依赖的场景未补齐。真实正向生图派发未执行；相关已有非付费回归通过。有限样本不能保证模型永远正确理解意图或完整遵循 Skill 内容规范，不能用传入模型的动作标签代替用户授权。


## 还原线上 Skill 元数据后重测（2026-12-06）

前述五次样本虽使用线上 Skill 正文和协调信息，但测试候选错误沿用了默认说明“报表摘要”、名称键值和版本 v1，因此只能作为流程证据，不能作为完整线上 Skill 信息的验收依据。这包括生成重复通用模板的 c052a380 样本。不能据此认定线上配置也必然生成同样内容。

本次仅修正本机临时测试夹具，复制原事故快照的全部 catalog_metadata，并还原名称“参考图多方案提示词”、说明“上传一张参考图，按素材图或产品摄影模式生成完整图生图提示词和对应负面提示词；默认一个方案，用户明确指定数量时按指定数量输出。”及版本 v2b2922b208404e559dea538f6d582816。沿用真实手动选择入口，未修改线上 model_selectable=false 配置；逐轮核对实际传给模型的指令头部三项完全一致。正文、原图、用户请求“写一个提示词”和现有应用流程沿用。

Qwen 3.8 Flash 连续三轮真实模型重测：

| 隔离任务 | 模型调用数 | 展示字数 | 结果 |
| --- | --- | --- | --- |
| 5e2fcbbc-a1c4-470c-a8d2-a2388bf3cb9d | 2 | 1838 | 先解析 write，再交付具体参考图提示词 |
| 8fdf37ef-05f2-49fb-bc0e-5cf45ddddc2f | 2 | 2464 | 同上 |
| 89850600-3258-4e67-9e52-aa21ad97bf3c | 2 | 2582 | 同上 |

三轮供应商原始 JSON 均没有此前的通用角色模板，shared_blocks 与 items 没有整块相同正文。均只展示并保存一份稿件；保存前已流式展示，保存只更新状态；刷新、保存前断线恢复、原图引用及执行输入编译均通过；真实 SQL 终态和 Actor 终态通知后浏览器完成、输出指示消失，业务派发为 0。3 passed、3 deselected（未重复执行另一数据库角色组合），未新增生产内容校验或去重逻辑。

三轮未复现重复通用模板，但不足以证明旧样本唯一原因就是错误名称/说明/版本，也不能保证随机模型输出永远不重复。本次是本地隔离完整链路，不是生产重新部署后的在线验收；未真实生图。证据：/tmp/skill-real-metadata-retest.log、/tmp/skill-real-metadata-retest-audit.json，以及上述任务对应的 /tmp/skill-unresolved-real-evidence/ 私有目录。未部署。


## 已有正文被拒后恢复：真实模型验证失败（2026-12-06）

本次不改业务代码、不部署。复用原事故首次保存的 2640 字正文、document 和素材角色，仅映射隔离任务/消息身份，并用现有 ImageReferences.encode 将保存日志里的内部定位转换回模型图片编号；用真实 PromptPreview、stage_response、保存入口重现 REQUEST_TARGET_UNRESOLVED。Skill 名称、说明、版本和完整目录配置仍与线上快照一致。

发现尚未接好的位置：execution_engine._execute_tools_impl 的原稿保留分支直接比较 proposal.calls 中的模型参数与已经过 ModelReferenceBoundary 解码的实际调用参数。proposal 素材是 reference.image_ref，实际调用已变成 reference.message_id/content_index；同一素材的两种合法表示不相等，保留条件未命中，phase 变为 rejected 而非 proposed/control_pending。此前不含素材的自动化恢复用例未覆盖这个差异。应复用现有引用转换入口，在相同参数表示下判断是否同一调用；不应新增正文去重或绕过保存/绑定校验。此处仅记录最小修改方向，尚未实施。

真实 Qwen 3.8 Flash 两次诊断均重新生成了正文。完整终态诊断任务 b4591c5e-7b8d-4c41-9651-e83c8aa6a2cf：一次模型解析 write，第二次再次输出原稿（507 个正文片段），最终页面两个不同 content_delivery_id、各 2640 字，合计 5280 字。原稿恢复验收失败；不能用诊断脚本中已通过的其他断言代替不重复验收。第二次稿件素材编译正常、业务派发 0。真实 commit_generation_turn 及 ActorTerminalDelivery 完成，数据库 completed、浏览器 completed，“AI 正在输出”消失，结束投递验证通过。

第一次诊断任务 53b7889b-b115-4b02-b6a0-bc9fe9d9a632 也生成第二个正文块，但新正文未继承素材引用，执行输入编译检查拒绝；未跑到终态，不计结束验证。这说明重新生成路径还可能丢失原稿元数据，不能靠保留可见文本或前端去重修复。

最终诊断 pytest 明确 1 failed、1 deselected，不计通过。证据 /tmp/skill-rejected-real-diagnostic-terminal.log、/tmp/skill-rejected-real-diagnostic.log 及上述任务对应 /tmp/skill-unresolved-real-evidence/ 私有目录，包含原拒绝提案、真实模型输入、供应商片段、WebSocket、DOM 和完成截图。测试准备阶段还修正了内部定位直接充当模型参数的问题，不是生产代码修改。


## 参数比较最小修复与真实恢复验证通过（2026-12-06，未部署）

在用户确认范围内，仅修改 execution_engine._execute_tools_impl 的 REQUEST_TARGET_UNRESOLVED 原稿保留判断：先核对单次保存、已激活 Skill、提案阶段及调用 ID，再通过已有 ModelReferenceBoundary.arguments 将提案参数解码为内部格式；原生调用沿用 native_call，最后全量比较参数。不是删除素材参数后比较，也没有放宽正文、目标或元数据一致性；保存入口、素材绑定规则和事务未改。

现有无素材恢复用例增加 with_material 参数：使用现有图片目录 encode 生成真实 image_ref 输入，覆盖转换后仍沿原提案恢复的场景。定向回归 156 passed，无跳过，覆盖目标解析、普通/Skill 流式交付、保存参数修复、回复正文来源及带素材原稿恢复。

完整真实模型恢复验收任务 7c34c226-d144-4db4-86c3-e8bf7357f163（本地隔离 PostgreSQL，真实 Qwen 3.8 Flash、Actor、WebSocket 和 Chromium）：

- Skill 名称、说明、版本仍逐项与线上事故快照一致；原稿及素材使用原任务真实保存载荷，任务/消息身份映射本地，通过现有目录转换恢复模型参数。首次保存真实触发 REQUEST_TARGET_UNRESOLVED，提案保留为 proposed/control_pending；未伪造成功回执。
- 恢复模型仅一次调用 resolve_request_target，正文片段 0，不重写原稿；原稿 2640 字、content_delivery_id 不变，最终浏览器文本块 1、保存稿件 1，保存只更新状态，所有调用 ID 唯一。
- 保存前已有原稿可见；保存前断线恢复、保存后刷新、数据库 checkpoint 与浏览器内容一致，原图引用与执行输入编译通过，业务派发 0。
- 通过真实 commit_generation_turn SQL 事务与 ActorTerminalDelivery 完成：数据库 completed、浏览器 completed、“AI 正在输出”消失，浏览器错误 0。最终 1 passed、1 deselected（未重复另一数据库角色组合）。

采集夹具曾错误等待“重新暂存原稿”的 BEFORE_TOOL 点，但正确恢复本就复用已暂存提案；改为在真实目标解析输出时采样已有正文。另一夹具修正是沿 execute_chat 原有行为，以已有 blocks 加全新 StreamTotals 恢复，避免测试自行重复累计正文。这些采集失败不能计为完整通过；上面的最终完整验收通过后才形成结论。未更改业务代码配合夹具。

证据 /tmp/skill-rejected-real-fixed.log、/tmp/skill-material-comparison-regression.log 及 /tmp/skill-unresolved-real-evidence/7c34c226-d144-4db4-86c3-e8bf7357f163/，包含真实模型请求、原拒绝提案、供应商片段、WebSocket、DOM 和结束截图。未部署，未做部署后的生产验收、未真实生图，未扩跑全部模型/Skill 或并发负载；本次有限样本不构成所有模型输出的保证。
