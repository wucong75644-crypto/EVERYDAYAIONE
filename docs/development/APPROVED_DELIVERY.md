# 本地受控发布与失败恢复

生产只有一个执行入口：本地任务工作树的 `deploy/release.sh`。用户说“提交部署”授权本次提交、推送和生产测试；说“清理工作树”才授权验收合并和关闭任务。GitHub 用于代码托管和可选 CI 检查，不执行生产发布。历史 GitHub 生产开关设为 false，新的 delivery 工作流不再接收生产/验收标签或注入生产凭据；旧标签、脚本和历史工作流不构成当前授权。

## 正常发布

```bash
bash deploy/release.sh --message 'fix: description' --file path/to/task-file
# 无新修改时
bash deploy/release.sh --deploy-task <完整HEAD>
```

入口只提交显式任务文件；合入最新 origin/main 并推送确定提交，从隔离检出执行测试、构建和生产发布。冲突保留现场，理解双方修改后解决并重新验证。默认前后端完整发布；仅明确授权部分发布时使用 --frontend-only/--backend-only，部分发布不建立完整验收候选。

生产锁防止同时发布或验收；当前生产必须是候选祖先，未验收候选只能由原任务继续修复。生产状态未知时不直接覆盖，必须先恢复。迁移前核对独立生产数据库身份和实际迁移执行实例，按路径和摘要记录事务结果，已执行且摘要相同的迁移跳过；不重写历史迁移。只有测试/构建、同步、迁移、服务和 /api/health 全部成功，才记录当前完整提交并释放锁。

默认执行本地测试和构建。只有同一最终代码与环境已经完成相关验证时才显式 --skip-test 复用测试；它仍保留构建、身份、迁移和 readiness，合入 main 改变 SHA 后会拒绝复用。GitHub CI 可继续作为补充，但不需要标签审批链或生产凭据。兼容 `task_delivery.py deploy/accept` 命令只转到本地入口，不能把它用于云端部署。

## 失败与恢复

一次发布的完整私有日志位于 Git 公共目录的 release-logs/，权限仅当前用户可读；日志以时间、完整提交和进程编号区分。DEPLOY_STAGE 标识测试构建、同步、迁移和服务就绪等阶段。不要把原始日志上传到 GitHub 或聊天。

确认未开始远端写入的失败可以安全释放自己的锁；写入开始后结果不确定则保留原锁。不能因 SSH 断开或流水线结束就认定远端已停止，也不能只删除锁或伪造成功标记。

先只读核对错误、执行进程、生产文件、迁移账本及应用健康，修复根因；再显式调用：

```bash
bash deploy/release.sh --recover-lock <精确原owner> --failed-commit <完整失败SHA>
```

该入口要求失败提交属于当前任务，核对服务器记录的原提交/分支（旧锁缺少记录时，使用已识别失败提交的变更文件摘要核对），检查没有发布进程和活动迁移、数据库身份正确、服务及健康正常。它归档文件、迁移账本摘要和旧锁到服务器 .incident-evidence/，不删除证据。恢复记录绑定原任务与失败提交，不是成功候选。只有包含失败提交的原任务可以接续；后续成功发布才清除恢复记录并写成功标记。进程、文件、身份或健康不符均保留锁，先处理实际问题。

若失败发生在本地 preflight/tests_and_build 且尚未进入 remote_mutation，入口会使用当前用户私有发布日志核对原进程已结束、阶段序列和日志摘要；原生产提交必须仍存在于 origin/main 且为失败候选祖先。服务器还会核对锁内原 attempt、未变化的生产版本、受影响文件的原版本摘要、新文件尚不存在、候选迁移未执行，以及进程、数据库身份和健康状态。证据缺失或任一不符继续保留锁；它不允许用“发布前失败”的口头判断替代校验。

恢复本身不执行迁移或重启服务，不回滚已成功迁移；按账本核验后由正常入口继续。若已有迁移 checksum 不匹配，停止并新增前向修复迁移，不能修改已应用历史。

## 验收关闭

```bash
bash deploy/release.sh --accept-and-close
```

确认生产完整候选就是当前干净且已推送的任务，合并到 main 后代码树必须与已测试候选一致，再同步其他任务稳定基座元数据和关闭本任务。不同则保留任务，重新提交部署并测试最终版本。验收阶段不部署，不改其他任务工作文件。

## 历史云端发布

旧 GitHub SSH 网关和脚本保留作历史诊断材料，非日常生产路径。历史生产总开关保持 false，生产/验收工作流已移除；不要同时启用本地和 GitHub 两条生产路径。生产环境 secrets 不再由新工作流引用，不复制到开发环境。

### 知识整理依赖与启用

用户明确授权启用自动整理及历史回填时，在正常发布入口追加 `--enable-knowledge`。
受控锁内安装 FFmpeg/FFprobe、Poppler；Alibaba Cloud Linux 3 使用校验 SHA256 的 RPM Fusion EL8 仓库包，后续 RPM 保留软件源签名校验。解析程序逐一检查通过、模型及知识画布已配置后，仅更新 `KNOWLEDGE_DERIVATION_ENABLED`、`KNOWLEDGE_MEDIA_ENABLED`、`KNOWLEDGE_SEMANTIC_ENABLED` 三个键，保留私有备份及其他配置。随后按正常流程重启并检查 readiness。失败停止且不宣称启用成功。

历史回填由持久化 worker 按现有 actor/org 及实时写权限处理，无需批量修改正文或权限。关闭时仅通过受控配置入口将 `KNOWLEDGE_DERIVATION_ENABLED=false` 并正常发布重启；已生成内容及人工内容不删除。

### 新编排入口的明确启用

用户明确授权启用新编排供验收时，在原正常发布入口追加 `--enable-agent-task-execution`。仅用于包含后端的正常发布，不允许与前端单发、回滚、锁恢复或验收关闭混用。入口沿原受控锁在依赖准备后、四服务重启前调用已有env-patch.py，原子设置`AGENT_TASK_EXECUTION_ENABLED=true`、`AGENT_TASK_MODEL_DIRECTED_ENABLED=true`和`AGENT_TASK_ERP_WRITE_ENABLED=false`；保留私有原配置备份及所有其他键。配置失败停止，不继续重启。未传此参数的发布不改这三个键，不自动关闭已经启用的入口。编排入口默认仍false；模型主导策略默认true，仅在原编排准入启用后生效。显式启用不改变既有个人会话受理边界、原任务/上下文恢复或原ERP Agent权限。

启用后的检查只读核实运行配置、服务和健康状态，不自动发送模型请求。业务验收由已获授权的实际任务另行完成，付费验收仍先报价确认。

### 官方聊天图片编排 Skill 下线

平台版聊天图片编排由服务端目录和运行时拒绝新发现、选择与启用。正常发布按代码启用通用图片执行。已发布 Skill 字节、分配、历史固定版本及原任务受理记录保留供恢复核验；个人和组织自有方法沿原目录规则。旧选项 `--publish-chat-image-platform-skill` 在取发布锁之前拒绝。

### 参考图提示词 Skill 新版的明确启用

用户明确授权新版一起启用时，在本任务正常发布命令追加 `--publish-reference-prompts-skill`。该选项仅用于包含后端的任务发布，不与前端单发、main 发布、回滚、锁恢复或验收关闭混用。应用部署成功后、完整候选建立前，在同一受控锁内校验固定 v5 源文件哈希，经现有 SkillAuthoring 保存、提交、审核和发布不可变版本（平台生成版本号，源文件版本为 v5），仅更新原蓝创组织的已有分配并保留优先级；不新增全局授权、不改其他组织、不删除旧版本。原分配必须仍是已核对旧版本或同一已审核的新正文与协议，否则停止。

发布使用应用数据库角色及原只读 Skill 根对应的运维写入口，保存私有前态。事务内逐个核对原组织活跃成员的目录发现、新版本哈希与旧版本恢复；失败回滚数据库并保留锁和文件证据，不建立成功候选。没有自动模型调用或付费生图。该选项未传入时，不自动发布或切换新版。

### OSS 内网上传

已获准的杭州 bucket 网络修复通过正常任务发布追加 `--enable-oss-internal`。
锁内只为 bucket 内网 DNS 返回的 IPv4 /32 放行 eth0 的 TCP 80/443 ESTABLISHED 回包，
规则置于 Tailscale 防伪造检查之前，不允许新入站连接，也不开放整个 CGNAT 网段。
先用不继承代理的 OSS 客户端验证 bucket 读取权限，再备份并原子更新
OSS_INTERNAL_ENDPOINT、NO_PROXY、no_proxy。外网端点/CDN 地址保留。
独立 systemd timer 每分钟补齐 DNS 轮换 IP；tailscaled ExecStartPost 同步重建规则。
重跑只补缺失规则。旧解析 IP 保留以容纳在途连接，均只接受已建立连接的回应。

回退在同一受控维护锁下恢复本次私有 .env 备份中的三个配置键，停用
`everydayai-oss-internal.timer`，移除对应 service/timer、
`tailscaled.service.d/60-everydayai-oss-internal.conf` 和
`/usr/local/libexec/everydayai-oss-internal.py`；仅删除 comment 为
`everydayai-oss-internal-replies` 的 INPUT 规则，保留已有 DNS 与 Tailscale 规则。
恢复配置后通过正常发布入口重启并核验，不运行底层 deploy.sh。
