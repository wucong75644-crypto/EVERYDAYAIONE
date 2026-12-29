# EVERYDAYAIONE 协作入口

新对话和旧任务续接先运行 `./scripts/task-worktree.sh rules`，按同一份远端 main 读项目入口、[共同协作规则](docs/development/COLLABORATION.md)和[架构总纲](docs/document/TECH_平台架构与职责边界.md#架构总纲)。本次已核对过就复用，详细机制按需查。版本不同或读取失败见[调查与上下文](docs/development/COLLABORATION.md#调查与上下文)。专业流程按需读本树 [.agents/skills](.agents/skills/)，个人同职责技能仅作兼容。所有任务按[文档复核](docs/development/COLLABORATION.md#文档复核)核对影响，开发任务由文档专家主笔、开发人员核实、独立复审、主管核签。

所有任务执行[行业对照与主管复核](docs/development/COLLABORATION.md#行业对照与主管复核)，实施前审查决策权，交付前复核实际能力。

主管新任、接续或派工前先读[主管选人与调度规范](docs/development/SUPERVISOR.md)和[岗位与技能索引](docs/development/ROLE_DIRECTORY.md)，核实任次、授权、实际可用人员与回避要求。

## 工作树

只读分析、审查和讨论无需建树。首次修改前核对任务归属、路径、分支和基线。新任务用 `./scripts/task-worktree.sh start <slug>` 从最新 `origin/main` 创建独立 `codex/task/*` 工作树，接续任务复用原树和分支。切换工作树后核对该树的规则差异与实际实现。保护主目录和其他任务的工作，禁止改动、暂存、清理或混入本任务。仅受控验收可将干净的主目录快进到已核实的 main。禁用 AOCI，不接入其 MCP 或索引，发现废弃 Runtime 平台路径必须停止。

## 发布和验收

先读 [受控发布与失败恢复](docs/development/APPROVED_DELIVERY.md)。本地和个人云端的生产发布、验收只走 `deploy/release.sh`，禁止直接运行 `deploy/deploy.sh`。GitHub 只托管与可选检查，不创建 production/accept/verification 请求标签。

- “提交部署”授权提交推送本任务、合入最新 main 到任务分支、验证最终候选并默认完整发布供测试，禁止合入 main 或清理。部分发布须明确授权，无完整验收资格。失败或状态不明时停下保留现场，禁止绕过锁、测试、迁移与健康检查或覆盖其他未验收任务。
- 仅明确“清理工作树”才按 [验收关闭](docs/development/APPROVED_DELIVERY.md#验收关闭) 核验已发布任务并合并关闭。单说“清理”“完成”“测试好了”、询问或引用命令均不构成授权。取消空任务须明确取消且核实独立取消入口、创建记录和空任务证据，否则保留，禁止用验收或强删代替。

## 云端

按 [云端开发](docs/development/CLOUD.md) 加 `--development-only`。此参数仅隔离建树配置。受信的个人 EVERYDAYAIONE-dev 任务按上述同等授权执行 `bash deploy/release.sh --cloud` 发布或验收关闭。故障恢复仍由本地受控入口处理。开发、测试、环境启动不得连接生产，不得将私钥、敏感配置或生产数据写入仓库、日志或对话。开发库禁止自动迁移、导入或播种，完整原生模式仅按 [开发 bootstrap](docs/development/CLOUD_SCHEMA_BOOTSTRAP.md) 初始化本任务已核验的全新 loopback 开发库。
