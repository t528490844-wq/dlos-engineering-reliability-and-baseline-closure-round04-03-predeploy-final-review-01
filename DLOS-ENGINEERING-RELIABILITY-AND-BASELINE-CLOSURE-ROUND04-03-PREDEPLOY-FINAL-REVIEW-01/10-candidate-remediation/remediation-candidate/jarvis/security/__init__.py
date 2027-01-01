"""安全模块：密码学底座 + 身份仓库 + 三因子门禁。

对外只暴露少量入口，避免各处零散地拼装安全逻辑：

    from jarvis.security import Vault, Gate

    vault = Vault(data_dir)
    gate = Gate(vault)
    gate.unlock(password="...", face_from_camera=True)
    gate.check(session_token)

face / voice 依赖 numpy 与 opencv，这里不主动导入，
用到时再 `from . import face` —— 没装依赖也能启动应用。
"""

from __future__ import annotations

from .crypto import CryptoError, file_fingerprint, fingerprint
from .gate import Gate, GateError, Session
from .vault import POLICIES, Vault, VaultError

__all__ = [
    "Vault", "VaultError", "POLICIES",
    "Gate", "GateError", "Session",
    "CryptoError", "fingerprint", "file_fingerprint",
]
