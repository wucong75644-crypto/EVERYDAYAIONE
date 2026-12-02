# 正文存储、成果引用与工具执行的公开实践

核验日期：2026-11-29。用途：为当前提示词保存故障的替代设计提供依据。仅为公开资料研究与项目建议，不代表厂商内部架构或正式统一标准，不代表通用方案已实现。

## 官方证据

1. OpenAI 将 conversation 持久化为具有独立 ID 的对象，其 items 可以是消息、工具调用、工具结果等。该机制按消息/条目保存交互，不以某个提示词业务章节为存储接口。
   - https://developers.openai.com/api/docs/guides/conversation-state
2. OpenAI 区分 function calling（连接应用功能）与结构化回复（应用确实需要固定输出结构时使用）。结构化输出适用于明确的机器契约，不意味着所有用户正文都必须采用同一业务 schema。
   - https://developers.openai.com/api/docs/guides/structured-outputs
3. Anthropic 的协议将 text 与 tool_use 区分，工具调用 input 遵循 input_schema，应用执行并返回 tool_result。Define tools 文档同时提醒，不应依赖模型自然语言说明的特定格式。
   - https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls
   - https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools
4. Google ADK 的 ArtifactService 通过名称、作用域与版本管理文件式成果，可读取指定版本。此资料主要描述文件/二进制成果，不能推断每条聊天文本都必须创建 artifact，或所有厂商都采用相同内部实现。
   - https://adk.dev/artifacts/

## 对本项目的工程建议（从资料与项目事实综合推导）

- 正文由 Skill 决定，按通用消息/文档容器原样保存；平台控制 ID、来源、版本、完成状态、素材引用与访问范围。固定的是传输和引用协议，不是“方案内容/视觉设定”等业务章节。
- 当用户进一步要求“第二项生图”时，模型理解自然语言选择；系统核验来源版本并截取原文，维护约束与素材。无法确定范围时澄清。项目已有显式行范围读取能力，可在设计时复用；官方资料不保证自由文本总能准确拆项。
- 真正派发工具时才强校验工具参数、权限、等待条件和执行回执。格式有效不等于语义正确；不能用 JSON Schema 代替用户授权或原文核验。
- 原文保存、引用定位和外部执行分别记状态。索引失败不应损坏或否定已保存原文；原文保存成功也不表示已满足执行条件。
- 隐藏内部自动保存卡片是本项目的产品建议，不是这几份官方文档规定的统一 UI 标准。保留诊断日志，并在真实最终失败时展示用户影响。

## 与前一方案的区别

不能用固定 Markdown 解析或另一套固定 JSON 业务字段，作为所有 Skill 的正文保存前提。也不能只删校验和隐藏卡片：后续选择、完整限制继承、真实素材、版本及确认条件仍需要可验证机制。

当前应优先完成通用原文保存与按需引用设计，暂不发布此前仅针对参考图固定模板的实现。
