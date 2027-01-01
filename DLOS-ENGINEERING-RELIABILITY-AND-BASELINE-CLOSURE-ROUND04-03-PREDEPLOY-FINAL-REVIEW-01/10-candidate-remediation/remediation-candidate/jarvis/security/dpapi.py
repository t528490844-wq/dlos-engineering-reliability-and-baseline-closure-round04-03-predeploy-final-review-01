"""Windows DPAPI 封装：让密钥文件绑定到当前 Windows 账户。

作用：`identity.key` 里存着解密生物特征模板的主密钥。
如果只是明文放磁盘，任何能读 E 盘的程序（或把硬盘拆走的人）都能拿到。

DPAPI 的 `CryptProtectData` 会把数据用当前用户登录凭据派生的密钥加密：
- 换一个 Windows 账户 → 解不开；
- 硬盘被拆到别的机器 → 解不开。

这正是"绝对归属"在操作系统层面的落点，不需要我们管理任何长期密钥。

非 Windows 环境返回 None，由上层退化为密码派生密钥。
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

IS_WINDOWS = sys.platform == "win32"


class DpapiError(Exception):
    pass


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _blob(data: bytes) -> _DataBlob:
    buf = ctypes.create_string_buffer(data, len(data))
    return _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))


def _take(blob: _DataBlob) -> bytes:
    try:
        return ctypes.string_at(blob.pbData, blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob.pbData)


def protect(data: bytes, entropy: bytes = b"jarvis-identity-v1") -> bytes | None:
    """加密。失败返回 None（由调用方决定降级策略）。"""
    if not IS_WINDOWS:
        return None
    try:
        out = _DataBlob()
        ok = ctypes.windll.crypt32.CryptProtectData(
            ctypes.byref(_blob(data)),
            "Jarvis identity key",
            ctypes.byref(_blob(entropy)),
            None, None,
            0x1,  # CRYPTPROTECT_UI_FORBIDDEN：不弹任何系统对话框
            ctypes.byref(out),
        )
        if not ok:
            return None
        return _take(out)
    except Exception:
        return None


def unprotect(data: bytes, entropy: bytes = b"jarvis-identity-v1") -> bytes | None:
    """解密。失败返回 None —— 意味着换了账户或文件被改。"""
    if not IS_WINDOWS:
        return None
    try:
        out = _DataBlob()
        ok = ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(_blob(data)),
            None,
            ctypes.byref(_blob(entropy)),
            None, None,
            0x1,
            ctypes.byref(out),
        )
        if not ok:
            return None
        return _take(out)
    except Exception:
        return None


def available() -> bool:
    """探测一次，避免每处都判断平台。"""
    probe = b"jarvis-dpapi-probe"
    enc = protect(probe)
    return enc is not None and unprotect(enc) == probe
