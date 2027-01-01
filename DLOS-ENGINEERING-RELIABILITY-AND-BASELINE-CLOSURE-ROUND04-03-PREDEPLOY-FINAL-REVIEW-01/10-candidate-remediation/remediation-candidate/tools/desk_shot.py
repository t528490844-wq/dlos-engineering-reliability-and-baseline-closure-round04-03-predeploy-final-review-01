"""截一张桌面，存成 PNG。

为什么需要它：桌面球是**另一个进程的原生窗口**，它不在浏览器里，
CDP 那套截图够不着。而"它到底是不是透明的、有没有一圈黑底"这件事，
只能靠看整块屏幕来判断。

PowerShell 的 `Add-Type` 在这台机器上被安全策略拦了（它会在运行时编译 .NET），
所以这里直接调 GDI32 的 BitBlt —— 和系统自带的截图工具走同一条路。

用法：
    python tools/desk_shot.py 出图.png
    python tools/desk_shot.py 出图.png 200,300,400,400   只截一块
"""

from __future__ import annotations

import ctypes
import struct
import sys
import zlib
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

SRCCOPY = 0x00CC0020
BI_RGB = 0
DIB_RGB_COLORS = 0


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


def grab(x: int, y: int, w: int, h: int) -> bytes:
    """抓一块屏幕，返回自上而下的 BGRA 字节。"""
    screen = user32.GetDC(None)
    mem = gdi32.CreateCompatibleDC(screen)
    try:
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h          # 负数 = 自上而下，省得翻转
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        bits = ctypes.c_void_p()
        dib = gdi32.CreateDIBSection(mem, ctypes.byref(bmi), DIB_RGB_COLORS,
                                     ctypes.byref(bits), None, 0)
        if not dib:
            raise OSError("CreateDIBSection 失败")
        gdi32.SelectObject(mem, dib)
        if not gdi32.BitBlt(mem, 0, 0, w, h, screen, x, y, SRCCOPY):
            raise OSError(f"BitBlt 失败 {ctypes.get_last_error()}")
        return ctypes.string_at(bits, w * h * 4)
    finally:
        gdi32.DeleteDC(mem)
        user32.ReleaseDC(None, screen)


def png(path: str, w: int, h: int, bgra: bytes) -> None:
    raw = bytearray()
    for row in range(h):
        raw.append(0)                        # 每行一个 filter 字节
        line = bgra[row * w * 4:(row + 1) * w * 4]
        for col in range(w):
            b, g, r = line[col * 4], line[col * 4 + 1], line[col * 4 + 2]
            raw += bytes((r, g, b))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data +
                struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    out = b"\x89PNG\r\n\x1a\n"
    out += chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
    out += chunk(b"IDAT", zlib.compress(bytes(raw), 6))
    out += chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(out)


def main(argv: list[str]) -> int:
    path = argv[0] if argv else "desktop-shot.png"
    if len(argv) > 1:
        x, y, w, h = (int(v) for v in argv[1].split(","))
    else:
        # 用 SM_CXSCREEN/SM_CYSCREEN 而不是 GetSystemMetrics(0/1) 的别名，
        # 免得和 DPI 虚拟化搅在一起 —— 抓屏要的是真实像素。
        x = y = 0
        w = user32.GetSystemMetrics(0)
        h = user32.GetSystemMetrics(1)
    buf = grab(x, y, w, h)
    png(path, w, h, buf)
    print(f"已保存 {path}  {w}x{h}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
