# Skill 正文流式展示与保存交付

## 范围与证据

用户确认复用现有流式展示链路，保存协议保持多个 document.items、每条完整 body，不拆章节、不二次调用模型整理。仅处理 Skill 新稿的 prompt_items_delivery；普通聊天、旧稿修订、Skill 正文、尺寸规则、激活规则和生图协议不在本批修改范围。当前任务工作树中另有已授权的激活衔接修复，保留原修改。

2026-11-30 真实诊断：原请求使用 qwen3.8-flash / dashscope.chat_completions / thinking disabled。沿用真实 save_task_text schema，通过生产同款 Gateway、企业密钥解析和适配器生成虚构参数（未执行工具）。首次参数 1.383s、末片段 16.988s、结束 16.994s，160 个非空参数片段、完整两条 body。确认上游已经流式返回；实际业务路径此前只累积参数，保存后一次性展示。

## 实现

- 新增 content_stream.PromptPreview：在现有 _read_turn_impl 的参数累积后，只投影单个 save_task_text 新 document 中的 title/display_prefix/items[].title/display_prefix/body。复用现有 Pydantic Core 部分 JSON 读取及 content_objects.render，不猜标题边界、不改变原参数。参数上限沿用完整交付记录 1MiB，约100ms合并更新，结束强制刷新；半截 Unicode/转义等待后续数据。
- 仍使用既有 content_block_add 交付事件，新增可选 text.content_delivery_id（后端生成，绑定 Turn）和既有 content_incomplete=true。同一 Turn 的修正生成覆盖同一工作稿，不重复追加。
- ActorWebSink、WebSocketExecutionSink 和 CollectingExecutionSink 复用文本块通道按交付 ID 更新。正文累计使用本地位置记录，避免其他普通文本恰好含同一句时替换错段；恢复后从已有块恢复定位。旧前言替换语义同时保留。
- 最终完整参数仍经现有 schema、材料/规格/等待条件、内容保存及 commit_projection 检查点提交。提交成功后才发送携带真实 content_artifact_id、同一 content_delivery_id 和 content_incomplete=false 的最终块。检查点拒绝时不会发布最终成功块。
- 前端按交付 ID 原位更新，初次替换空占位，最终晋升保留一份正文；普通消息/工具事件走原分支。保留消息类型解析与刷新序列化字段。未完成稿在停止流式后明确提示尚未完整保存、不能用于生图。
- 不完整正文沿用 content_incomplete 执行读取过滤；只有原保存产物可进入现有 content_source 编译。普通正文消息不获得新增工具权限或执行资格。

## 失败、恢复与兼容

截断、取消、参数校验失败保留未完成预览，不设置产物 ID。完整参数已进入持久 proposal 后暂停，可沿用原参数恢复保存，无需模型重新生成。部分参数未形成完整 proposal 时仍按原 Actor 模型重试/恢复机制处理，展示预览不代表半截 JSON 已具备可执行资格。

新字段可选，无数据库迁移、新依赖或模型协议变化；既有有序事件、fencing、快照、重放和终态保留。回滚通过受控发布回退代码，不涉及 Skill 内容或已保存产物转换。内部保存卡继续隐藏。

## 验证依据

模拟真实执行循环：逐段参数（含中文、emoji、引号、换行与反斜线）在模型结束前出现；仅检查点成功后发布最终产物；最终展示等于保存渲染，逐项 generate_image 编译正文/3:4/2K/素材保持一致。覆盖 length 截断、取消、检查点失败、非法规格修正、完整 proposal 暂停恢复、半截 Unicode、内部字段不可见、重复正文定位、参数与普通前言混合后修复。

Actor sink 与前端共享 prompt_streaming_wire.json，验证预览、晋升、事件重放、去重、刷新和未保存提示；不以模拟模型替代在线生成验收。最终检查结果见任务交付，尚未生产部署。

## 实施后验证结果

- 流式/保存/随机多方案/Actor sink 定向回归：73 passed，包含新增的10个流式场景及快照恢复位置校验。
- 扩大回归：2260 passed、83 skipped；另1项 Word 沙盒生成测试失败，日志为 Matplotlib 字体缓存初始化导致内核超过10秒启动时限，单项重跑仍失败。本批未修改沙盒模块，不将该项报告为通过。
- 前端上下文、Store、正文组件及消息协议扩大回归通过；TypeScript 构建检查通过。最终计数以任务交付为准。
- 所有新增流式场景使用可控模型片段，未触发真实生图；已有真实接口诊断只证明参数流能力。尚未提交或生产部署。

## Word 沙盒阻断的对照诊断与恢复（2026-11-30）

用户要求先确认该测试失败是否由本次修改导致，验证通过后提交部署。将未修改的 HEAD 56cae41b4e76a621be6aa5f0508e135b2f3776e1 导出独立目录，以相同 Python 环境运行同一 Word 用例，复现相同 ready 超时；堆栈确认执行的是独立基线代码。kernel_manager.py、sandbox_worker.py、functions.py 与基线逐字一致。

具体本机状态：/tmp/everydayai-matplotlib/fontlist-v390.json 为截断 JSON，解析错误位置41019正好等于文件大小，且遗留 fontlist-v390.json.matplotlib-lock。Matplotlib 缓存读取失败后重建字体，Worker 在 ready 前触发10秒启动边界；被杀的过程又留下缓存/锁，使后续测试重复失败。未发现仍活跃的沙盒 Worker 后，将这两份本机临时缓存保留为私有诊断证据，使用既有 build_sandbox_environment 在独立进程完成预加载。重建耗时9.389秒，版本390、464条TTF记录，JSON有效且锁正常消失。

恢复后相同基线用例1 passed（1.70s），当前 Word + 流式/Actor定向回归21 passed（3.08s）。结论是本机沙盒缓存异常，不是本次 Skill/流式代码回归；仅恢复本机缓存，没有修改沙盒实现、超时、安全策略或生产配置。正式发布仍由受控入口对最终候选执行测试、构建和健康检查。
