# EVERYDAYAIONE 协作约束

先读取 [共同协作规则](docs/development/COLLABORATION.md)。按需使用当前工作树的 `.agents/skills/`。个人同职责技能仅作兼容，避免重复执行。

## 任务边界

- 只读分析、审查和讨论无需建树。每个开发对话首次修改前建立或复用本任务独立工作树，核对任务归属，分支为 `codex/task/*`。新任务用 `./scripts/task-worktree.sh start <slug>` 从最新 `origin/main` 创建；接续云端任务沿用原分支。
- 主工作树已有修改属于用户，禁止覆盖、暂存、提交、清理或混入其他任务。
- 本项目不再使用 AOCI；不接入 MCP、不维护索引、不恢复历史 Runtime 平台路径。

## 发布与验收

- 用户说“提交部署”即授权提交并推送本任务，将最新 `origin/main` 合入**任务分支**，验证最终候选并部署到生产供测试。此阶段禁止将任务合入 `main`，禁止清理工作树。
- 生产发布、验收和故障恢复统一走**本地** `deploy/release.sh`。GitHub 仅保存代码、运行可选自动检查，不持有或执行生产发布职责；不创建 production/accept/verification 请求标签。
- 有新修改：根据实际 diff 生成提交信息和精确文件清单，执行 `bash deploy/release.sh --message ... --file ...`。没有新修改：`bash deploy/release.sh --deploy-task <完整HEAD>`。
- 默认完整发布前后端。入口同步最新 main、锁定候选，执行测试/构建、生产数据库身份核验、迁移账本检查、服务重启和 readiness。冲突保留现场，在同一授权内理解双方修改并解决、验证，不用 ours/theirs 丢弃任一任务。
- 只有完整发布成功才建立待验收候选。仅明确授权才部分发布，部分成功不具备验收资格。自动验证不得产生业务副作用。
- 测试、构建、迁移或线上检查失败即停止。锁归属或远端结果不明时保留现场，禁止自行删锁或盲目重试。不以旧检查放行新 SHA，不绕过锁、迁移或健康检查。其他未验收任务不得被覆盖。
- 失败恢复：核对流水线/进程已结束、原锁所有者、实际文件/迁移/健康状态。显式执行 `bash deploy/release.sh --recover-lock <原owner> --failed-commit <完整SHA>`。入口保留私有证据、归档原锁，只生成绑定原任务的恢复记录；它不代表发布成功、不执行迁移。再正常提交部署。
- 对已发布任务，只有用户明确要求“清理工作树”，才在本地运行 `bash deploy/release.sh --accept-and-close`。核验当前干净且已推送的任务就是完整生产测试候选，将任务合入 `main`，确认代码树一致后同步其他任务稳定基座元数据并清理。此阶段不重复部署，也不修改其他任务正在开发的代码。
- 单说“清理”“完成”“测试好了”、询问操作方法或引用命令均不授权验收、合并或删除。明确取消未实施的空任务时只读核对独立取消入口和创建记录。缺少任一项或无法证明确为空时保留工作树与分支，禁止改用验收、直接关闭或强制删除。
- 禁止直接运行 `deploy/deploy.sh`。发现废弃 Runtime 平台路径必须停止。详细命令和失败恢复见 [发布流程](docs/development/APPROVED_DELIVERY.md)。

## 云端开发

- 云端只开发和测试，不读取生产凭据、不直连生产；获相应授权后推送任务分支，交付完整 SHA、验证结果与未完成项，由本地接续受控发布。不要上传 deploy/config.env、应用 .env、SSH 私钥或生产数据。
- 新任务运行 `scripts/task-worktree.sh start <slug> --development-only`；接续任务复用原工作树。配置和启动见 [云端开发指南](docs/development/CLOUD.md)。
- 不自动执行生产迁移、导入或种子数据。完整原生模式仅按 [开发 bootstrap](docs/development/CLOUD_SCHEMA_BOOTSTRAP.md) 初始化本任务经核验的全新 loopback 开发库。
