"""无边框窗口。只在 Windows 上生效，其它平台全部 no-op。

为什么不用 CSS 的 ``-webkit-app-region: drag``：那是 Chromium 自己的
窗口拖动协议，只在 Electron / 内嵌浏览器里成立。Edge 的 ``--app`` 模式
是"浏览器开了一个没有地址栏的窗口"，它不认这条属性。

所以只能落到 Win32：先把 ``WS_CAPTION`` 摘掉（这就是那条白边），
再在网页上按下鼠标时，把**这一次按下**借给系统 ——
``ReleaseCapture`` + ``WM_NCLBUTTONDOWN(HTCAPTION)`` 之后，
是 Windows 自己的拖动循环在跟鼠标。拖起来是原生的，不掉帧，
也不会出现"窗口比鼠标慢半拍"那种自绘拖动特有的延迟。

``ctypes`` 是标准库。零依赖这条线不能破。
"""
from __future__ import annotations

import ctypes
import sys
import time

IS_WIN = sys.platform == "win32"

GWL_STYLE = -16
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_MAXIMIZEBOX = 0x00010000
WS_MINIMIZEBOX = 0x00020000
WS_POPUP = 0x80000000

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_FRAMECHANGED = 0x0020

WM_NCLBUTTONDOWN = 0x00A1
HTCAPTION = 2

DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_ROUND = 2

_WINDOW_TITLE = "Jarvis"

if IS_WIN:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    _user32.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    _user32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    _user32.SetWindowPos.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
    ]
    _user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
    _user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    _user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
    _user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    _user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    _user32.IsWindow.argtypes = [ctypes.c_void_p]
    _user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_ssize_t)


def find_app_window(title: str = _WINDOW_TITLE) -> int:
    """找 Edge ``--app`` 开出来的那个窗口。

    认三件事：可见、标题等于页面 title、类名是 ``Chrome_WidgetWin_*``。
    只认标题不够 —— 我们自己的控制台窗口也叫 Jarvis；只认类名也不够 ——
    用户可能同时开着别的 Edge 应用窗口。
    """
    if not IS_WIN:
        return 0
    hits: list[int] = []

    def _cb(hwnd, _lparam):
        try:
            if not _user32.IsWindowVisible(hwnd):
                return True
            n = _user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            _user32.GetWindowTextW(hwnd, buf, n + 1)
            if buf.value.strip() != title:
                return True
            cls = ctypes.create_unicode_buffer(256)
            _user32.GetClassNameW(hwnd, cls, 256)
            if "Chrome_WidgetWin" in cls.value:
                hits.append(int(hwnd))
        except Exception:
            pass
        return True

    _user32.EnumWindows(_EnumProc(_cb), 0)
    return hits[0] if hits else 0


def strip_frame(hwnd: int) -> bool:
    """摘掉标题栏。返回是否真的改过（已经无边框时返回 False）。

    保留 ``WS_MINIMIZEBOX``：没有它窗口就不进任务栏，切走了就找不回来。
    去掉 ``WS_THICKFRAME``：留着的话四周仍会画一圈可拖拽的边框，
    那正是这次要消掉的东西。代价是不能拖边改尺寸 ——
    这块界面本来就是固定尺寸的工作台。
    """
    if not IS_WIN or not hwnd:
        return False
    style = _user32.GetWindowLongPtrW(hwnd, GWL_STYLE)
    if not (style & WS_CAPTION):
        return False
    new = (style & ~(WS_CAPTION | WS_THICKFRAME)) | WS_POPUP | WS_MINIMIZEBOX
    _user32.SetWindowLongPtrW(hwnd, GWL_STYLE, new)
    _user32.SetWindowPos(hwnd, None, 0, 0, 0, 0,
                         SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED)
    _round_corners(hwnd)
    return True


def _round_corners(hwnd: int) -> None:
    """Win11 的圆角是 DWM 按"有标题栏的窗口"给的。
    摘掉标题栏之后它会退回直角，和整块界面的圆角语言对不上，
    所以显式要一次圆角。Win10 上这个属性不存在，失败就算了。"""
    try:
        dwm = ctypes.WinDLL("dwmapi")
        pref = ctypes.c_int(DWMWCP_ROUND)
        dwm.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(DWMWA_WINDOW_CORNER_PREFERENCE),
            ctypes.byref(pref),
            ctypes.sizeof(pref),
        )
    except Exception:
        pass


def begin_drag(hwnd: int = 0) -> bool:
    """把当前这次鼠标按下交给系统的拖动循环。"""
    if not IS_WIN:
        return False
    h = hwnd or find_app_window()
    if not h or not _user32.IsWindow(h):
        return False
    _user32.ReleaseCapture()
    _user32.SendMessageW(h, WM_NCLBUTTONDOWN, HTCAPTION, 0)
    return True


SW_MINIMIZE = 6


def minimize(hwnd: int = 0) -> bool:
    """最小化。摘掉标题栏之后系统不再给最小化按钮，
    窗口就只剩"关掉"一条出路 —— 而它其实该能收进任务栏。
    WS_MINIMIZEBOX 一直留着，所以 ShowWindow 这条路是通的。"""
    if not IS_WIN:
        return False
    h = hwnd or find_app_window()
    if not h or not _user32.IsWindow(h):
        return False
    _user32.ShowWindow(h, SW_MINIMIZE)
    return True


def wait_and_strip(timeout: float = 12.0, interval: float = 0.22) -> bool:
    """等窗口出现再摘边框。给启动线程用。

    Edge 从 Popen 到真正建出窗口有一段延迟（解析 profile、起渲染进程），
    这段时间里 EnumWindows 什么也找不到。轮询比 sleep 一个死数字可靠 ——
    冷启动和热启动差好几秒。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        h = find_app_window()
        if h and strip_frame(h):
            return True
        time.sleep(interval)
    return False


# ------------------------------------------------------------------ 展开
SWP_NOACTIVATE = 0x0010
_user32.SetWindowPos.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
]


def _ease_out(t: float) -> float:
    """减速曲线：起步快、收尾慢。线性插值看起来像"被拽开"，
    减速才像"长出来" —— 而这里要表达的正是后者。"""
    return 1.0 - (1.0 - t) ** 3


def expand_from_ball(target: tuple[int, int, int, int], ball: tuple[int, int],
                     size: int = 420, ms: int = 320, steps: int = 20,
                     timeout: float = 12.0, interval: float = 0.06) -> bool:
    """窗口从球的位置"长"到目标矩形。

    `target` 是 (x, y, w, h)，`ball` 是球心 (x, y)。

    ## 为什么不用 SetWindowPos 之外的办法

    Windows 有 `AnimateWindow`，但它只认整窗淡入/滑入，不能从任意矩形
    变形到另一个矩形。DWM 的缩略图过渡是系统内部的，不对外开放。
    所以只能自己逐帧改几何 —— 20 帧 × 16ms，在 60Hz 屏上就是一次
    正常的过渡动画，代价是 20 次 SetWindowPos（很便宜）。

    ## 为什么先等窗口出现

    窗口是 Chromium 建的，`Popen` 返回时它还不存在。等不到就放弃动画
    （返回 False），**不能因此让窗口打不开** —— 动画是装饰，窗口是功能。

    ## 起点为什么是 420×300 而不是球那么大（56px）

    **Chromium 的顶层窗口有最小尺寸**（实测约 400×300，`--window-size`
    写小了也一样）。SetWindowPos 设成 56×56 之后，下一帧就被它自己弹回
    最小尺寸 —— 表现是"窗口先闪一下小球，然后突然变成一大块"。
    所以起点直接取最小尺寸，只保证**位置**在球那里。
    要真做到"从 56px 长出来"，得换成无边框自绘窗口（Qt/Tauri），
    那是另一件事。
    """
    if not IS_WIN:
        return False
    h = 0
    deadline = time.time() + timeout
    while time.time() < deadline:
        h = find_app_window()
        if h:
            break
        time.sleep(interval)
    if not h:
        return False

    tx, ty, tw, th = target
    bx, by = ball
    # 起点：以球心为中心、边长 size 的方块
    fx = int(bx - size / 2)
    fy = int(by - size / 2)
    fw = int(size)
    fh = int(size * 0.72)                 # 大致按 4:3，比目标窄，放大时才像"展开"

    # 先把窗口挪到起点。**必须在摘边框之前** —— 摘边框会触发一次
    # 重排，先动位置再改样式，视觉上只有一次变化。
    _user32.SetWindowPos(h, None, fx, fy, fw, fh, SWP_NOZORDER | SWP_NOACTIVATE)
    strip_frame(h)

    frame_ms = max(8, int(ms / max(1, steps)))
    for i in range(1, steps + 1):
        t = _ease_out(i / steps)
        x = int(fx + (tx - fx) * t)
        y = int(fy + (ty - fy) * t)
        w = int(fw + (tw - fw) * t)
        hh = int(fh + (th - fh) * t)
        _user32.SetWindowPos(h, None, x, y, w, hh,
                             SWP_NOZORDER | SWP_NOACTIVATE)
        time.sleep(frame_ms / 1000.0)
    # 最后一帧精确落到目标矩形：插值取整可能差一两个像素，
    # 而"差 1px"在圆角和毛玻璃上看得出来。
    _user32.SetWindowPos(h, None, tx, ty, tw, th, SWP_NOZORDER | SWP_NOACTIVATE)
    return True
