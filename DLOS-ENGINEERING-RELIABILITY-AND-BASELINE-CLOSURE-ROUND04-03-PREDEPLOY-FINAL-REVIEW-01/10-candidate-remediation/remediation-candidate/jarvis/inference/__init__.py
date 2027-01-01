"""推理层。

    backends.py   具体后端（进程内 llama-cpp-python / 托管 llama-server / 无）
    registry.py   模型注册表：谁管哪些角色（配置 → 事实）
    pool.py       实例池：按角色派单、显存不够时 LRU 卸（v0.12）
    gateway.py    "模型在哪"的抽象：进程内 或 回环 HTTP（v0.11 拆进程用）
    service.py    Inference 进程的 HTTP 服务端
    mock.py       给测试用的假引擎（不加载任何模型）
"""

from .backends import (
    BackendError,
    BackendStatus,
    LlamaCppPythonBackend,
    LlamaServerBackend,
    ModelManager,
    NullBackend,
)
from .gateway import LocalGateway, RemoteEngine, RemoteGateway, make_gateway
from .pool import ModelPool
from .registry import ModelRegistry, ModelSpec

__all__ = [
    "BackendError",
    "BackendStatus",
    "LlamaCppPythonBackend",
    "LlamaServerBackend",
    "ModelManager",
    "NullBackend",
    "ModelRegistry",
    "ModelSpec",
    "ModelPool",
    "LocalGateway",
    "RemoteGateway",
    "RemoteEngine",
    "make_gateway",
]
