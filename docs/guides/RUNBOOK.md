# 运行维护入口

发布、数据库身份校验、故障恢复和验收查 [本地受控发布与失败恢复](../development/APPROVED_DELIVERY.md)。保留原失败证据，锁归属、迁移或远端结果不明时停止相关操作。旧版手工部署和回滚流程已撤下。

- 服务组成和数据访问见 [技术导航](../document/TECH_ARCHITECTURE.md)。健康接口查 [health](../../backend/api/routes/health.py)，请求链路查 [平台架构与职责边界](../document/TECH_平台架构与职责边界.md)。
- 相似故障查 [问题记录](../CURRENT_ISSUES.md) 和 [专项手册](../runbooks/)。[Redis 故障复盘](../runbooks/redis-streaming-incident-2026-10-14.md) 记录当时现场，重新处置前要核验当前诊断和授权。
