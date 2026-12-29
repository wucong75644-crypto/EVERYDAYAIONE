# 项目文档中心

开发从 [项目入口](../AGENTS.md) 进入。跨模块行为、责任归属和实现状态统一查 [平台架构与职责边界](document/TECH_平台架构与职责边界.md)。按本次问题选读下表，文档维护遵循 [共同协作规则](development/COLLABORATION.md)。

## 按问题找入口

| 要查什么 | 优先读 | 核对依据 |
| --- | --- | --- |
| 服务组成、接口、数据、运行依赖 | [技术导航](document/TECH_ARCHITECTURE.md) | [代码定位](FUNCTION_INDEX.md) 和实际调用方 |
| 如何区分内容、索引和展示 | [内容块协议](development/CONTENT_BLOCKS_PROTOCOL.md) | [内容块实现](../backend/services/task_execution/content_blocks.py) 和前端消费者 |
| 产品能力、模型和页面 | [项目概览](PROJECT_OVERVIEW.md)、[前端入口](../frontend/README.md)、[消息处理](../frontend/src/hooks/handlers/README.md) | [模型接口](../backend/api/routes/models.py)、[页面路由](../frontend/src/App.tsx) |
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
