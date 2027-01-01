# WP03 部署候选依赖关系（整改后候选）

生成时间（UTC）：2027-01-01T11:09:15Z

| 文件 | 直接 import（jarvis 内部） | 第三方 | 未解析本地模块 |
|---|---|---|---|
| `.uishot/gate_on_verify.py` | jarvis, jarvis.config, jarvis.isolation, jarvis.server.app | - | - |
| `app.py` | jarvis.entry | - | - |
| `core_main.py` | jarvis.entry | - | - |
| `inference_main.py` | jarvis, jarvis.config, jarvis.inference.backends, jarvis.inference.service, jarvis.isolation | - | - |
| `jarvis/cli.py` | jarvis.actions, jarvis.config, jarvis.core, jarvis.core.checkpoint, jarvis.core.flags, jarvis.core.idempotency, jarvis.core.policy, jarvis.isolation, jarvis.llm.client, jarvis.llm.router, jarvis.memory | - | - |
| `jarvis/config.py` | jarvis.isolation | - | - |
| `jarvis/entry.py` | jarvis., jarvis.config, jarvis.desktop, jarvis.inference.backends, jarvis.inference.gateway, jarvis.isolation, jarvis.server.app | - | - |
| `jarvis/isolation.py` | - | - | - |
| `jarvis/supervisor.py` | jarvis.config | - | - |
| `launch.pyw` | jarvis.config, jarvis.isolation | - | - |
