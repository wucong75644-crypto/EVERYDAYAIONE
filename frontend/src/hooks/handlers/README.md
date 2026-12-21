# 消息处理 Hook

[文本](useTextMessageHandler.ts) 与 [媒体](useMediaMessageHandler.ts) 的实际选项、返回值及回调以各自实现和 [测试](__tests__/messageHandlers.test.tsx) 为准。发出请求后沿 [发送服务](../../services/messageSender.ts)、[后端接口](../../../../backend/api/routes/message.py) 和 [状态存储](../../stores/) 核对消息和任务 ID。见 [跨端职责](../../../../docs/document/TECH_平台架构与职责边界.md) 与 [测试指南](../../../TESTING.md)。
