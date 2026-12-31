# 项目文档中心

开发从 [项目入口](../AGENTS.md) 进入。跨模块行为、责任归属和实现状态统一查 [平台架构与职责边界](document/TECH_平台架构与职责边界.md)。按本次问题选读下表，文档维护遵循 [共同协作规则](development/COLLABORATION.md)。

## 按问题找入口

新主管接手先读[主管选人与调度规范](development/SUPERVISOR.md)，按[岗位与技能索引](development/ROLE_DIRECTORY.md)核对可用能力。

| 要查什么 | 优先读 | 核对依据 |
| --- | --- | --- |
| 服务组成、接口、数据、运行依赖 | [技术导航](document/TECH_ARCHITECTURE.md) | [代码定位](FUNCTION_INDEX.md) 和实际调用方 |
| 如何区分内容、索引和展示 | [内容块协议](development/CONTENT_BLOCKS_PROTOCOL.md) | [内容块实现](../backend/services/task_execution/content_blocks.py) 和前端消费者 |
| 产品能力、模型和页面 | [项目概览](PROJECT_OVERVIEW.md)、[前端入口](../frontend/README.md)、[消息处理](../frontend/src/hooks/handlers/README.md) | [模型接口](../backend/api/routes/models.py)、[页面路由](../frontend/src/App.tsx) |
| Skill 如何限制工具、怎样从回复整理候选 | [Skill 工具范围与编辑](document/TECH_Skill聊天编辑.md#工具范围与必要能力) | [选中回复的来源校验](document/TECH_ARCHITECTURE.md#从聊天回复整理-skill) |
| 选稿生图、重新生成后核对版本、授权入口 | [普通发送与选稿](document/TECH_智能聊天单次授权与技能读取.md#员工如何操作) | [动态参数与请求排查](document/TECH_工具可见性与发现盘点.md#选稿生图与逐轮排查) |
| 新对话里查找已上传文件和图片 | [上传原件与授权范围](document/TECH_工作区资源选择与授权衔接.md#在新对话中查找上传原件) | [文件名候选复核](../backend/tests/test_upload_name_candidates.py) |
| 工具能查到却不能直接调用、目录翻页失效 | [查找与浏览复核](document/TECH_工具可见性与发现盘点.md#查找与浏览复核) | [从能力到真实调用](document/TECH_平台架构与职责边界.md#从能力到真实调用) |
| 控制工具的用法、正反例、稿件修正与旧入口 | [内部控制的参数与回执](document/TECH_工具可见性与发现盘点.md#内部控制的参数与回执) | [保存纠错与旧入口](development/CONTENT_BLOCKS_PROTOCOL.md#保存纠错与旧入口) |
| 单文件分析、撤回与回退 | [单轮四项门槛](document/TECH_有状态代码执行.md#单文件分析的四项门槛) | [迁移 415、417 与回退](document/TECH_有状态代码执行.md#迁移-415-与回退) |
| 文件搜索后读取、大表分块、内核读权 | [文件搜索与复核](document/TECH_文件目标解析与确认闭环.md#当前文件搜索范围与复核) | [表格读取与完整性](document/TECH_有状态代码执行.md#表格读取与完整性) 和 [内核边界](document/TECH_有状态代码执行.md#文件读取与内核边界) |
| 删除定时任务后怎样查看历史 | [删除与只读历史](document/TECH_定时任务可靠投递.md#删除与只读历史) | [已删除列表](../frontend/src/components/scheduled-tasks/ArchivedTaskList.tsx) |
| 定时任务恢复时过期或撤权 | [恢复时刻的最后校验](document/TECH_定时任务可靠投递.md#恢复时刻的最后校验) | [变更提交](../backend/services/scheduler/scheduled_task_change_adapter.py) |
| 工具报错后能否改参、怎样核实原单 | [按公开错误查恢复案例](document/TECH_工具可见性与发现盘点.md#按公开错误查恢复案例) | [回执关联](../backend/services/handlers/chat/catalog_recovery.py) 和 [纠错记录](../backend/services/handlers/chat/tool_argument_repairs.py) |
| 聊天扣费能否追到工具调用 | [工具审计与聊天积分](document/TECH_平台架构与职责边界.md#工具审计与聊天积分) | [审计缺行与扣费排查](FUNCTION_INDEX.md#从界面反查) |
| 工具步骤已结束，怎样判断查空、部分完成、待审批或结果未知 | [工具结果与业务状态](document/TECH_平台架构与职责边界.md#工具结果与业务状态) | [聊天与循环排查](FUNCTION_INDEX.md#从界面反查) 和 [原单拒绝核证](document/TECH_平台架构与职责边界.md#原单拒绝核证) |
| 查单何时停止、超时后能否重发 | [循环进展与两种恢复入口](document/TECH_平台架构与职责边界.md#通用工具循环的局部失败与安全恢复) | [调用与恢复排查](FUNCTION_INDEX.md#从界面反查) |
| 一个工具失败，其他查询能否继续 | [聊天局部失败与停止范围](document/TECH_平台架构与职责边界.md#聊天局部失败与停止范围) | [调用与恢复排查](FUNCTION_INDEX.md#从界面反查) |
| 用户插话或停止后，怎么核对已完成项 | [按原调用核对](document/TECH_平台架构与职责边界.md#用户改口与已执行回执) | [中断与恢复](document/TECH_用户中断与恢复机制.md) |
| 中断后怎样查原结果、恢复接回或回退 398 | [原结果恢复与复用](document/TECH_平台架构与职责边界.md#原结果恢复与复用) | [宿主事件迁移与回退](document/TECH_平台架构与职责边界.md#宿主事件迁移与回退) 和 [聊天排查](FUNCTION_INDEX.md#从界面反查) |
| 本地验证、影响分析 | [测试记录与复用](development/APPROVED_DELIVERY.md#本地测试记录)、[检查与离线回放](development/PRE_RELEASE_CHECKS.md) | [脚本入口](../scripts/README.md)、[前端测试](../frontend/TESTING.md)、[检查脚本](../scripts/ci/) 和 [隔离测试](../scripts/testing/) |
| 云端环境、开发库 | [云端开发](development/CLOUD.md)、[开发库初始化](development/CLOUD_SCHEMA_BOOTSTRAP.md) | [开发环境脚本](../scripts/cloud/) |
| 生产发布、恢复和验收 | [受控发布](development/APPROVED_DELIVERY.md) | [唯一发布入口](../deploy/release.sh) |
| 详情页恢复、暂停与后台内存 | [执行约束与测试](document/TECH_详情页恢复与后台内存治理.md) | [线上止损预案（待审核）](runbooks/detail-execution-containment.md) |
| 特定集成或故障 | [KIE MCP](development/KIE_MCP.md)、[专项手册](runbooks/)、[问题记录](CURRENT_ISSUES.md) | 先对照适用版本、开关和原始复现 |

<!-- docs:history -->
## 按需追溯

[专题目录](document/) 中的需求、设计、评审、测试和交接对应各自基线。除上面明确列作现行入口的说明，均按专题资料查阅。保留原始范围、未决事项和验收证据，不能从标题中的“最终”、提交当时的部署状态或清单数量推定今天的实现。查历史引用先定位记录对应的提交。

- 工具结构迁移查 [01–07 记录](document/TOOL_UNIFICATION_ARCHITECTURE_07.md)，参数边界样本查 [模型工具核查](development/MODEL_TOOL_ARGUMENT_AUDIT.md)。实际可用项由本次请求生成。
- 小蓝桌面接入（隔离验证）查 [联调交接](document/TECH_小蓝联调交接.md)、[OpenAPI](document/xiaolan-openapi.json)、 [开发方案](document/TECH_小蓝公司后端接口开发方案.md) 和 [接口契约与验收](document/TECH_小蓝接口契约与验收.md)。
- 搜索查 [开发方案](document/TECH_搜索工具开发与质量验证方案.md) 与 [评测场景](document/TEST_搜索工具评测场景.md)。知识画布查 [实施方案](document/TECH_统一知识画布实施方案.md) 和 [V3 记录](document/TECH_统一知识画布_V3开发记录.md)，按阶段反查早期契约。
- [开发库基线验证记录](development/CLOUD_SCHEMA_VALIDATION.md)、[早期数据库资料](database/)、[历史测试](testing/)、[安全修复记录](guides/SECURITY_FIXES_2026-01-28.md) 供审计或复现。不要按旧版示例初始化、发布或回退现行系统。
