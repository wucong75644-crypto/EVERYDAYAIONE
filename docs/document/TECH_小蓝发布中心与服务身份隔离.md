# XL-01 小蓝发布中心 · 单一负责人模式

网站管理入口为 `/admin?tab=releases`。保留现有业务服务、服务器 root、NAS、Skill、沙盒、快麦、代理及网站登录配置。同机签名服务使用独立无登录用户，但 root 及以 root 运行的进程仍受信任，系统文件权限不能隔离最高权限。此方案不依赖个人 Mac，不新增服务器。生产没有自动跟随 OpenClaw 的能力。

## 生产存储与验收

网站通过本机 ReleaseStore 读取原登记库和签名输出，负责人从 /etc/xiaolan-update/owner 读取。独立签名仍由 xiaolan-signer.service 和定时器执行。当前安装不提供 xiaolan-store.sock，不能按配置目录路径自动切换到 RemoteStore。

部署后对比部署前后的 `GET /xiaolan/releases/stable.json`，用既有正式公钥验证签名，核对有效期、发布状态和审批标记。未发布时应保持 `withdrawn` 和 `approved=false`。由绑定账号在管理页只读核对访问资格和历史列表。网站部署不授权发布 Windows 0.1.3，不能用发布、撤回、重建登记库或换钥来验证服务。

若回退网站代码，先核对目标版本的存储依赖。仅支持 RemoteStore 的版本在缺少套接字时会再次返回 503。按[受控恢复流程](../development/APPROVED_DELIVERY.md#失败与恢复)处理，保留原登记库、签名服务、密钥和审批记录。

## 负责人操作

1. 用绑定的网站账号登录。只有首次核对后固定的用户 UUID、当前角色 super_admin 且账号 active 三项同时满足才能管理。后端逐次检查。新增超级管理员、修改昵称、复用手机号码均不会转移权限。禁止通过页面换绑。账号停用或降级后不自动选替代者。
2. 创建更高的三段数字版本，每段 0–65535，不带多余前导零，填写纯文本说明。上传 Windows 团队已经签名的 `EverydayAi-{version}-win32-x64.exe`，填入最终文件的 SHA-256。仅 Windows x64，最多 2 GiB。上传中断时刷新后选择同一文件和摘要继续。摘要不符回到草稿，不覆盖已有版本。
3. 本人提交审批后，重新核对公司证书、安装包、版本、大小、说明及签名工具给出的 64 位小写摘要，再单独点击批准。此时员工不可见。后端核实原始文件摘要，不代替 Windows Authenticode 信任检查。
4. 只有本人明确确认发布才切换员工目录。上传、审批、部署、定时任务都不能发布新版本。已发布版本不可覆盖或降级。恢复旧功能需打更高版本号的新包重新审核。
5. 撤回需要本人填写原因并确认。目录转为签名 withdrawn，停止新下载。已开始的传输或安装无法远程收回，客户端安装前应再次确认目录。若操作超时，先刷新查看当前版本和审计，勿重复提交。首轮仅上线发布工具，禁止用真实员工测试发布。

## 管理接口和数据

[后台组件](../../frontend/src/components/admin/ReleasePanel.tsx)使用网站既有登录。管理路径为 /api/admin/xiaolan/releases。GET /access 只返回当前登录者能否管理。GET 基路径返回版本、渠道、过期时间和最近 100 条审计。POST 基路径创建版本。PUT /{version}/upload 通过 X-Filename、X-Sha256、X-Offset 和 X-Total-Bytes 提交不超过 8 MiB 的原始分片，按 uploadedBytes 续传。POST /{version}/{action} 支持 edit、submit、approve、publish、withdraw，分别使用 notes、空对象、sha256、空对象和 reason。拒绝外部签名原文和自定义下载 URL。

[路由](../../backend/api/routes/xl_updates.py)与[单机注册表](../../backend/services/xl_updates.py)只在正式环境且配置完整时启用正式分发。[本地实验](TECH_小蓝自动更新本地联调.md)使用单独的模拟文件、测试密钥和多角色实验凭据，不能导入生产。生产版本、审批、代次和审计保存在 /var/lib/everydayai/xiaolan-updates 的 SQLite WAL 库，安装包在其 files 子目录。不得放进代码同步路径、共享 NFS 或多主机写入。备份使用一致的数据库快照和对应文件，保留审计。监控磁盘，不自动清除旧包。

## 公开 V1

- GET https://everydayai.com.cn/xiaolan/releases/stable.json 无需登录，200、application/json、no-store，无重定向。外层 payload 和 signature 为标准 Base64。客户端固定 SPKI PEM 公钥，对解码后原始 UTF-8 字节验证 Ed25519，不重排 JSON。仅 EverydayAi、stable、布尔 approved=true、published、未过期且高于当前版本才可提示。剩余有效期不能超过七天。初始、暂停和撤回状态均为签名 withdrawn、approved=false，无安装包。
- GET https://everydayai.com.cn/xiaolan/releases/{name} 仅允许当前正式包。返回未压缩的原始字节和长度，未授权文件 404。无可信目录时 503，客户端保留现版。Mac 不在本期范围。公开接口不接受密钥注册、续签写入或外部镜像。
- 正式公钥与 SPKI DER SHA-256 指纹单独经可信渠道交付给客户端团队。公钥为空的旧安装包不会主动升级，需要先交付一次固定正式公钥的可信安装包。正式密钥更换必须协调过渡版本，不允许从接口动态信任新密钥。

## 受控安装和续签

仅通过项目 deploy/release.sh 完整发布。首次显式传入临时环境 XL_INITIAL_OWNER_DIGEST，为已核对手机号归属的目标 UUID 文本的 SHA-256。发布锁内[安装入口](../../deploy/xiaolan/provision.py)要求数据库唯一启用的超级管理员与该摘要一致，初装将内部 UUID 固定在 /etc/xiaolan-update/owner。之后仅明确设置 existing 才更新已有签名单元，普通发布不重新安装、不重选账号。若安装不完整应保留现场，按[发布恢复制度](../development/APPROVED_DELIVERY.md)核对锁、原始文件和服务，禁止重建或覆盖密钥。

[一次性安装](../../deploy/xiaolan/install.sh)仅创建 xiaolan-signer 用户、xiaolan-delivery 组及相关目录。私钥留在服务端专属 0700 目录，文件 0600，严禁写入仓库、日志、聊天或交接包。签名进程通过 systemd 限制写路径和网络，使用现有 Python 环境。定时器每小时检查，已确认状态约每 24 小时续签一次，有效期 72 小时。恢复后补检。运维应监控 timer、service 失败及剩余期限。网站读取时也检查，临近 12 小时记录限频告警。私钥需受控加密备份和独立恢复演练，不自动传出。

[网站交接](../../backend/services/xl_signing.py)用跨进程锁串行处理，原子写入固定格式的待签计划，在独立 systemd 进程完成签名。回执绑定动作、代次、版本、文件摘要和目录原文摘要。网站重新验签、复核文件，事务切换并记录操作者，然后推进已生效授权。提交前失败保留旧状态，提交后异常由下一次读取按登记代次恢复。授权交接与定时器共用短时锁，启动签名进程前释放。禁止人工先删 pending 文件或重置代次。若签名、登记、审计不一致，停止变更，核对备份与实际目录。仅在必要时按受控恢复流程回退本次新增的 Nginx 路由，不覆盖其他站点配置。
