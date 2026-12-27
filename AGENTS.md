# EVERYDAYAIONE 协作入口

新对话和旧任务续接先运行 `./scripts/task-worktree.sh rules`，按同一份远端 main 读项目入口、[共同协作规则](docs/development/COLLABORATION.md)和[架构总纲](docs/document/TECH_平台架构与职责边界.md#架构总纲)。本次已核对过就复用，详细机制按需查。版本不同或读取失败见[调查与上下文](docs/development/COLLABORATION.md#调查与上下文)。专业流程按需读本树 [.agents/skills](.agents/skills/)，个人同职责技能仅作兼容。所有任务按[文档复核](docs/development/COLLABORATION.md#文档复核)核对影响，开发任务由文档专家主笔、开发人员核实、独立复审、主管核签。

所有任务执行[行业对照与主管复核](docs/development/COLLABORATION.md#行业对照与主管复核)，实施前审查决策权，交付前复核实际能力。

## 主管自动接手

用户指定主管或要求统筹时，主管在新任、接续、临时代理和派工前主动完成以下核对，无需用户复述制度或另发交接包。先执行上面的 `rules`，再执行 `./scripts/task-worktree.sh supervisor`。按同一个 `stable_main` 核实项目入口与架构总纲，读全四项主管必读资料，即[共同协作规则](docs/development/COLLABORATION.md)、[主管选人与调度规范](docs/development/SUPERVISOR.md)、[岗位与技能索引](docs/development/ROLE_DIRECTORY.md)、[项目定位](docs/development/PROJECT_REGISTRY.md)。其中共同规则由 `rules` 提供，后三份由 `supervisor` 补齐。已读同版可复用。

旧树缺主管命令、两次版本不同或资料不全时，先将 `<stable_main>`（含尖括号）替换为本次 `rules` 核实的完整提交号，运行 `git show <stable_main>:docs/development/PROJECT_REGISTRY.md`，按该版[同版核对](docs/development/PROJECT_REGISTRY.md#同版核对)补读其余原件。无交接时先定位原始记录。完成[开工团队检查](docs/development/SUPERVISOR.md#开工团队检查)再实施，主管与主开发默认分开。读取制度不会认领项目、派单或启动下一卡。

## 工作树

只读分析、审查和讨论无需建树。首次修改前核对任务归属、路径、分支和基线。新任务用 `./scripts/task-worktree.sh start <slug>` 从最新 `origin/main` 创建独立 `codex/task/*` 工作树，接续任务复用原树和分支。切换工作树后核对该树的规则差异与实际实现。保护主目录和其他任务的工作，禁止改动、暂存、清理或混入本任务。仅受控验收可将干净的主目录快进到已核实的 main。禁用 AOCI，不接入其 MCP 或索引，发现废弃 Runtime 平台路径必须停止。

## 发布和验收

先读 [本地受控发布与失败恢复](docs/development/APPROVED_DELIVERY.md)。生产发布、验收、故障恢复只走本地 `deploy/release.sh`，禁止直接运行 `deploy/deploy.sh`。GitHub 只托管与可选检查，不创建 production/accept/verification 请求标签。

- “提交部署”授权提交推送本任务、合入最新 main 到任务分支、验证最终候选并默认完整发布供测试，禁止合入 main 或清理。部分发布须明确授权，无完整验收资格。失败或状态不明时停下保留现场，禁止绕过锁、测试、迁移与健康检查或覆盖其他未验收任务。
- 仅明确“清理工作树”才按 [验收关闭](docs/development/APPROVED_DELIVERY.md#验收关闭) 核验已发布任务并合并关闭。单说“清理”“完成”“测试好了”、询问或引用命令均不构成授权。取消空任务须明确取消且核实独立取消入口、创建记录和空任务证据，否则保留，禁止用验收或强删代替。

## 云端

按 [云端开发](docs/development/CLOUD.md) 加 `--development-only`。仅开发、测试，获授权后推送任务分支，交付完整 SHA、验证与未完成项，由本地接续。禁止读取生产凭据、直连生产或上传敏感配置、私钥和生产数据。禁止自动迁移、导入或播种，完整原生模式仅按 [开发 bootstrap](docs/development/CLOUD_SCHEMA_BOOTSTRAP.md) 初始化本任务已核验的全新 loopback 开发库。
