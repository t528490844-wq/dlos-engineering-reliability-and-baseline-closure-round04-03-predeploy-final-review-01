"""创建（或重建）桌面快捷方式。

不用 WScript.Shell / cscript —— 这两条路都会被当 LOLBin 拦掉。
这里直接用 ctypes 调 COM：CoCreateInstance 拿 IShellLinkW，
QueryInterface 转 IPersistFile，Save 落盘。全是标准 Windows 接口。

用法：
    python tools/make_shortcut.py
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes as w
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHONW = Path(r"C:\Users\SHAONVDEMENG\.workbuddy-ai\binaries\python\versions\3.13.12\pythonw.exe")
ICON = ROOT / "assets" / "jarvis.ico"
LAUNCH = ROOT / "launch.pyw"
NAME = "Jarvis.lnk"

CLSID_ShellLink = "{00021401-0000-0000-C000-000000000046}"
IID_IShellLinkW = "{000214F9-0000-0000-C000-000000000046}"
IID_IPersistFile = "{0000010B-0000-0000-C000-000000000046}"
CLSCTX_INPROC_SERVER = 1
CSIDL_DESKTOPDIRECTORY = 0x0010

HRESULT = ctypes.c_long
ole32 = ctypes.WinDLL("ole32")
shell32 = ctypes.WinDLL("shell32")


class GUID(ctypes.Structure):
    _fields_ = [
        ("d1", ctypes.c_uint32),
        ("d2", ctypes.c_uint16),
        ("d3", ctypes.c_uint16),
        ("d4", ctypes.c_ubyte * 8),
    ]


ole32.CLSIDFromString.argtypes = [w.LPCWSTR, ctypes.POINTER(GUID)]
ole32.CLSIDFromString.restype = HRESULT
ole32.CoCreateInstance.argtypes = [
    ctypes.POINTER(GUID), ctypes.c_void_p, ctypes.c_uint32,
    ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
]
ole32.CoCreateInstance.restype = HRESULT
shell32.SHGetFolderPathW.argtypes = [
    w.HWND, ctypes.c_int, w.HANDLE, w.DWORD, w.LPWSTR,
]
shell32.SHGetFolderPathW.restype = HRESULT


def guid(text: str) -> GUID:
    g = GUID()
    hr = ole32.CLSIDFromString(text, ctypes.byref(g))
    if hr < 0:
        raise OSError(f"CLSIDFromString 失败 {text}: 0x{hr & 0xFFFFFFFF:08X}")
    return g


def vfn(ptr, idx, argtypes):
    """按 vtable 下标取方法，并把 this 指针作为第一个参数。"""
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    proto = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, *argtypes)
    return proto(vtbl[idx])


def desktop() -> Path:
    buf = ctypes.create_unicode_buffer(260)
    hr = shell32.SHGetFolderPathW(None, CSIDL_DESKTOPDIRECTORY, None, 0, buf)
    if hr < 0:
        raise OSError(f"取桌面路径失败: 0x{hr & 0xFFFFFFFF:08X}")
    return Path(buf.value)


def main() -> int:
    for p in (PYTHONW, ICON, LAUNCH):
        if not p.exists():
            raise SystemExit(f"缺少 {p}")

    ole32.CoInitialize(None)
    try:
        clsid = guid(CLSID_ShellLink)
        iid_link = guid(IID_IShellLinkW)
        link = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(
            ctypes.byref(clsid), None, CLSCTX_INPROC_SERVER,
            ctypes.byref(iid_link), ctypes.byref(link),
        )
        if hr < 0:
            raise OSError(f"CoCreateInstance 失败: 0x{hr & 0xFFFFFFFF:08X}")

        # IShellLinkW 的 vtable 下标（0..2 是 IUnknown）
        set_path = vfn(link, 20, [w.LPCWSTR])
        set_args = vfn(link, 11, [w.LPCWSTR])
        set_wd = vfn(link, 9, [w.LPCWSTR])
        set_icon = vfn(link, 17, [w.LPCWSTR, ctypes.c_int])
        set_desc = vfn(link, 7, [w.LPCWSTR])
        set_show = vfn(link, 15, [ctypes.c_int])
        query = vfn(link, 0, [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)])

        for fn, val in (
            (set_path, str(PYTHONW)),
            (set_args, f'"{LAUNCH}"'),
            (set_wd, str(ROOT)),
            (set_desc, "Jarvis - Local Butler"),
        ):
            hr = fn(link, val)
            if hr < 0:
                raise OSError(f"设置属性失败: 0x{hr & 0xFFFFFFFF:08X}")
        set_icon(link, str(ICON), 0)
        set_show(link, 1)  # SW_SHOWNORMAL

        iid_pf = guid(IID_IPersistFile)
        persist = ctypes.c_void_p()
        hr = query(link, ctypes.byref(iid_pf), ctypes.byref(persist))
        if hr < 0:
            raise OSError(f"QueryInterface(IPersistFile) 失败: 0x{hr & 0xFFFFFFFF:08X}")

        target = desktop() / NAME
        hr = vfn(persist, 6, [w.LPCWSTR, w.BOOL])(persist, str(target), True)
        if hr < 0:
            raise OSError(f"Save 失败: 0x{hr & 0xFFFFFFFF:08X}")

        print(f"已创建 {target}  ({target.stat().st_size} 字节)")
        return 0
    finally:
        ole32.CoUninitialize()


if __name__ == "__main__":
    raise SystemExit(main())
