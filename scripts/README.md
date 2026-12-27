# 项目脚本

- 主管新任或续接先运行 `./scripts/task-worktree.sh rules` 和 `./scripts/task-worktree.sh supervisor`。同版复核和 `supervisor-check` 用法见[项目定位](../docs/development/PROJECT_REGISTRY.md)。
- 任务归属、创建和关闭按 [项目规则](../AGENTS.md)。[工作树脚本](task-worktree.sh) 的开发模式跳过生产配置复制。
- [检查与影响分析](../docs/development/PRE_RELEASE_CHECKS.md) 对应 [ci](ci/) 与 [隔离测试](testing/)。本地提交部署与恢复只按 [发布流程](../docs/development/APPROVED_DELIVERY.md)。
- [数据库脚本](database/) 和 [安全脚本](security/) 含早期平台维护工具。生产迁移由受控入口处理，现行迁移目录见 [数据和持久化](../docs/document/TECH_ARCHITECTURE.md#数据和持久化)。不要按旧脚本直接改库、配置或业务记录。

## Codex 云端开发

依赖准备：`bash scripts/cloud/setup.sh`。云端创建任务使用 `task-worktree.sh start <slug> --development-only`，不要求或复制生产部署配置。完整配置、启动和本地接续见 [云端开发指南](../docs/development/CLOUD.md)。

## 仅提交推送（不部署）

仅获明确提交推送授权且不部署时，在独立 `codex/task/*` 工作树内执行。

```bash
./git-push.sh --message "chore: describe task" --file path/to/file --file path/to/another-file
```

只暂存明确的文件（支持删除），拒绝目录、通配路径、符号链接、敏感配置及生成目录；存在已暂存内容时停止并保留现场。只推送当前任务分支，核验 origin 的分支 SHA，不合并、不部署、不清理。路径与凭据特征检查不能替代提交前的 diff 审查。

若提交成功但推送失败，保留提交，核验后使用相同文件清单重试，不创建重复提交：

```bash
./git-push.sh --push-commit <当前HEAD完整SHA> --file path/to/file --file path/to/another-file
```
