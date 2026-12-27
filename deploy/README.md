# 部署目录

发布、验收和本地失败恢复只用 [release.sh](release.sh)，授权、步骤和检查统一查 [受控发布](../docs/development/APPROVED_DELIVERY.md)。禁止直接运行内部部署脚本。个人云端按 [开发指南](../docs/development/CLOUD.md) 加 `--cloud` 发布或验收。

## 身份与配置边界

发布在使候选失效和同步文件之前核对生产数据库名、OID 与独立保护文件
`/var/www/everydayai/.production-database-identity.json`。该文件在核验真实生产数据后建立，
不从待上传 `.env` 自动生成；缺失或不匹配时停止，保留当前候选。
这用于防止当前服务器内旧快照库误接，不是跨服务器物理克隆的唯一身份认证。

环境配置变更需要对应授权。[配置补丁](upload-env.sh) 仅合并指定的键，普通补丁禁止修改 `DATABASE_URL`。配置修改使用同一发布锁并使旧验收候选失效，随后按受控流程发布和复验。数据库目标变更须单独核对真实数据及受保护身份文件。
