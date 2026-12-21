# 代码定位

从 [平台架构与职责边界](document/TECH_平台架构与职责边界.md) 确认负责层。从 [技术导航](document/TECH_ARCHITECTURE.md) 找入口。旧手工函数表混合规划和实现，已停止维护，可从本文件历史追溯。

在任务树根目录按符号同时查定义、真实调用和测试。例如追踪一次 Web 消息到工具执行的路径，可分段检索。

```bash
rg -n 'sendMessage\(|messages/generate' frontend/src
rg -n 'generate_message\(|start_generation_task\(|execute_chat\(' backend
rg -n 'prepare_tool_turn\(|tool_runtime\.execute\(|ToolRuntime\(' backend
```

动态分派再查 [定义](../backend/services/tools/definitions/)、[注册](../backend/services/tools/registry.py)、[分派](../backend/services/tools/dispatcher.py) 和 [接入测试](../backend/tests/test_tool_production_integration.py)。搜索命中、文档里的名字和测试替身都不足以证明当前请求实际经过该路径。
