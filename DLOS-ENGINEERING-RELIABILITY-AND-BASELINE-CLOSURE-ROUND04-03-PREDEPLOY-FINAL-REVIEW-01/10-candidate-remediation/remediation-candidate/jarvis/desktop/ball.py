"""桌面悬浮球 —— 关掉主窗口之后，桌面上留下的那颗球。

**它为什么存在。**
主界面是一个浏览器窗口，关掉就没了。但"关掉窗口"不等于"关掉 Jarvis" ——
后台还在跑、还能听、还有事等确认。球就是那个"我还在"的实体：
窗口开着时它躲起来，窗口一关它就浮出来，点一下把窗口叫回来。

**为什么是 PyQt5 而不是手写 ctypes。**
第一版是纯 ctypes + GDI+ 直接调 user32：零依赖，但四百多行里一半在跟
位图格式、预乘 alpha、消息循环打交道，改一个视觉细节要动三处。
PyQt5 的 `WA_TranslucentBackground` 就是为这种窗口准备的：逐像素透明、
无边框、置顶，`QPainter` 直接画抗锯齿圆环和径向渐变。同样的效果，
代码少一个数量级，而且以后加圆角菜单、托盘图标都是现成的。

**为什么不用 Kivy。**
Kivy 在 Windows 上做逐像素透明要靠 WS_EX_LAYERED 自己接，等于把
ctypes 那套又搬回来一遍；它的强项是触屏应用和跨平台一致性，不是
"桌面上贴一颗透明小球"。PyQt5 这条路是直的。

用法：
    python -m jarvis.desktop.ball            正常跑（由主进程拉起）
    python -m jarvis.desktop.ball --probe    三档状态 × 三个时刻各画一帧存成 PNG
                                             （自检用，不建窗口）
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
import urllib.request
from pathlib import Path

# 第三方包（PyQt5 / numpy / opencv）不在 C 盘 site-packages，统一放在 E 盘的
# 依赖目录里。必须在**本模块任何一次 PyQt5 导入之前**挂好路径 —— 这文件里
# 的 import 全写在函数内部（为了"没装 Qt 也能 import 这个模块"），
# 所以只要在模块顶部挂一次，后面所有 import 都能找到。
try:
    from jarvis.security.deps import ensure_deps as _ensure_deps
    _ensure_deps()
except Exception:
    pass

# ------------------------------------------------------------------ 状态语言
#
# 这一张表必须和 index.html 的 `#ball[data-state]` 一字不差。
# 两边都改才叫一致 —— 只有一边改，用户会看到"界面里是青色、桌面上是灰色"。

# 波纹颜色（CSS 的 --c）
# 青色这四档跟着界面走：界面上主色是 #00A8A2（不是定稿的 #0ABAB5）。
# 原来那颗球用 #0ABAB5，在白色桌面上几乎和白底混成一片 —— 界面里
# 也是同一个毛病，两边一起调深了。改这里必须同步 index.html 的 --tif。
STATE_COLOR = {
    "idle":     "#8B9490",
    "listen":   "#00A8A2",
    "talk":     "#00B49A",
    "think":    "#00706C",
    "confirm":  "#D2803A",
    "degraded": "#C89A22",
}
# 幅度（逻辑像素）：休眠 2 / 聆听 4 / 对话 8 / 思考 6 / 确认 10 / 降级 3
STATE_AMP = {"idle": 2.0, "listen": 4.0, "talk": 8.0,
             "think": 6.0, "confirm": 10.0, "degraded": 3.0}
# 周期（秒）：0.1Hz→10s、0.25→4s、0.6→1.67s、0.4→2.5s、0.8→1.25s、0.2→5s
STATE_PERIOD = {"idle": 10.0, "listen": 4.0, "talk": 1.667,
                "think": 2.5, "confirm": 1.25, "degraded": 5.0}

# 球体渐变。四段 stop，取自 CSS 的 `radial-gradient(120% 120% at 32% 26%, ...)`。
# 换成别的颜色不算"风格不同"，是**换了套语言** —— 橙球必须一眼是橙的，
# 因为它代表"有事等你点头"。
STATE_SKIN = {
    "idle":     [(0.00, "#FFFFFF"), (0.38, "#BFC7C3"), (0.76, "#98A29E"), (1.00, "#78827E")],
    "degraded": [(0.00, "#FFF9E8"), (0.42, "#E8C86A"), (0.80, "#C89A22"), (1.00, "#A87E14")],
    "confirm":  [(0.00, "#FFF4E8"), (0.40, "#EFA85F"), (0.80, "#D2803A"), (1.00, "#A55F20")],
    "l3":       [(0.00, "#FFEDED"), (0.40, "#E87A7C"), (0.80, "#C13A3C"), (1.00, "#8E2225")],
    # listen / talk / think 共用青色皮肤，靠波纹的幅度和周期区分快慢
    "_tif":     [(0.00, "#FFFFFF"), (0.38, "#4FD8CF"), (0.76, "#00A8A2"), (1.00, "#00706C")],
}

# 休眠时球体退成半透明 —— "在，但没在做事"。
#
# 界面里这个值是 0.78，因为球压在浅色的珠光白上，78% 刚好是"淡淡的"。
# 桌面上不行：后面是壁纸和图标，78% 会让图标从球里透出来，
# 看起来像一颗沾了灰的水珠。0.94 —— 还看得出是半透明的材质，
# 但不会再"透出别的东西"。
STATE_CORE_ALPHA = {"idle": 0.94}

# 球本体与画布的比例。
#
# 画布比球大一圈，多出来的边是留给波纹外扩的：球一扩波纹就被窗口边缘
# 切掉，看起来像被裁了一刀。确认态幅度最大（10px），波纹最远到
# `0.5·core·1.035 + 10·core/56·1.8 ≈ 0.84·core`，所以画布至少要 1.68·core。
# 取 1/0.55 = 1.82·core，留 3px 余量。
#
# 代价是球周围有一圈透明的"死区"。所以鼠标判定单独收到球体上 ——
# 否则点空白处也会被当成点球，用户会觉得"点偏了它还动"。
CORE_RATIO = 0.55
RIPPLE_SPREAD = 1.8
POLL_MS = 1200
FPS = 30
# 连续多少次问不到主进程就认为它真的没了。12s —— 够容忍一次卡顿，
# 又不至于让一颗点不动的死球在桌面上挂一整天。
DEAD_AFTER = 10


def _hex(c: str):
    c = c.lstrip("#")
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def _pos_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    d = Path(base) / "Jarvis"
    d.mkdir(parents=True, exist_ok=True)
    return d / "ball.pos"


def _load_pos() -> tuple[int, int] | None:
    try:
        x, y = (int(v) for v in _pos_path().read_text(encoding="utf-8").split(","))
        return x, y
    except Exception:
        return None


def _save_pos(x: int, y: int) -> None:
    try:
        _pos_path().write_text(f"{x},{y}", encoding="utf-8")
    except Exception:
        pass


# ------------------------------------------------------------------ 绘制
#
# 画一帧的函数是**独立的**，不挂在窗口上。这样 --probe 可以脱开窗口
# 直接画进 QImage，自检不需要真的在桌面上弹出一个窗口 ——
# 没有人盯着屏幕的时候也能确认它没画错。

def paint_frame(p, w: float, h: float, state: str, phase: float,
                vis: float = 1.0, t: float = 0.0) -> None:
    """画一帧。

    `phase` 是波纹的周期进度（0..1），`t` 是秒数。
    两者不是一回事：波纹快慢跟着状态走（确认态 1.25s 一圈），
    而呼吸和高光是**固定节拍**（5.2s / 6.8s）—— 让它们跟着状态变速，
    球就会在"确认"时急得像个心跳，那太吵了。
    """
    from PyQt5.QtCore import QPointF, Qt
    from PyQt5.QtGui import QColor, QPainter, QPen, QRadialGradient

    core = h * CORE_RATIO
    cx, cy = w / 2.0, h / 2.0
    col = QColor(STATE_COLOR.get(state, STATE_COLOR["idle"]))
    # 幅度按球的大小等比放大。不缩放的话，大屏上球变大了、波纹还是
    # 那么几个像素，看起来像"球涨了、水波没跟上"。
    amp = STATE_AMP.get(state, 2.0) * (core / 56.0)

    p.setRenderHint(QPainter.Antialiasing, True)

    # 呼吸：球体极慢地胀缩 ±3.5%。这是"它还活着"的唯一线索 ——
    # 休眠态波纹只有 2px，光靠波纹看不出它在动，看起来就是一张贴图。
    breath = 1.0 + 0.035 * math.sin(2 * math.pi * t / 5.2)
    cr = core / 2.0 * breath

    # 波纹最远走多远。休眠态的 2px 幅度乘出来只有 3.6px，
    # 在桌面上等于看不见 —— 留一个 5px 的下限，让"慢"仍然看得见，
    # 而不是变成一张静止的贴图。幅度大的是节奏，不是存在感。
    travel = max(amp * RIPPLE_SPREAD, 5.0)

    # --- 波纹：三圈，相位各差 1/3 周期，外扩的同时淡出
    #
    # **跳过最初 20% 的行程**。不跳的话，总有一圈正好压在球的轮廓上、
    # 还带着接近满值的 alpha —— 那不是水波，那是描边，
    # 三圈叠起来就成了靶环。真实的水波是从球面上"脱开"之后才看得见的。
    p.setBrush(Qt.NoBrush)
    for i in range(3):
        t_i = (phase + i / 3.0) % 1.0
        if t_i < 0.2:
            continue
        u = (t_i - 0.2) / 0.8
        r = cr + travel * u
        # 指数 1.9：旧环要"走得快、淡得干净"。淡得慢的话三圈会同时
        # 挂在外面，又叠成靶环。
        a = 118.0 * (1.0 - u) ** 1.9
        if a <= 2:
            continue
        c = QColor(col)
        c.setAlpha(int(a * vis))
        p.setPen(QPen(c, 1.4))
        p.drawEllipse(QPointF(cx, cy), r, r)

    # --- 球体：左上方为光心的径向渐变，边缘收到深色
    # 光心偏到 (32%, 26%) 而不是正中 —— 正中的渐变看着像"一块塑料圆片"，
    # 偏出去才有"球"的体积感。
    g = QRadialGradient(cx - core * 0.18, cy - core * 0.24, core * 0.78)
    # listen / talk / think 共用青色皮肤，靠波纹的幅度和周期区分快慢；
    # 表里没有的状态一律按青色走，不会画出一颗没颜色的球。
    skin = STATE_SKIN.get(state, STATE_SKIN["_tif"])
    base_a = STATE_CORE_ALPHA.get(state, 1.0) * vis
    for stop, hexcol in skin:
        r, gg, b = _hex(hexcol)
        g.setColorAt(stop, QColor(r, gg, b, int(255 * base_a)))
    p.setPen(Qt.NoPen)
    p.setBrush(g)
    p.drawEllipse(QPointF(cx, cy), cr, cr)

    # --- 高光：左上一小片白，6.8s 漂一个来回
    # 完全不动的水珠看着像贴图。漂 3% 就够，多了就变成"里面有个虫子在爬"。
    hx = cx - core * 0.20 + math.sin(2 * math.pi * t / 6.8) * core * 0.03
    hy = cy - core * 0.26 + math.cos(2 * math.pi * t / 6.8) * core * 0.02
    hg = QRadialGradient(hx, hy, core * 0.20)
    hg.setColorAt(0.0, QColor(255, 255, 255, int(232 * vis)))
    hg.setColorAt(0.68, QColor(255, 255, 255, 0))
    p.setBrush(hg)
    p.drawEllipse(QPointF(hx, hy), core * 0.17, core * 0.13)

    # --- 待确认：紧贴球体一圈细橙环，慢慢呼吸。
    # 不加这圈的话，"有操作等你点头"和"就绪"只有颜色深浅之差，
    # 在灰底桌面上几乎看不出来。
    # **贴着球**而不是推到外面：推出去会和第一圈波纹叠在一起，
    # 看起来像画歪了。贴着球读作"被框住了"，那是另一层意思。
    if state == "confirm":
        ring = QColor(col)
        pulse = 0.4 + 0.5 * (0.5 + 0.5 * math.sin(2 * math.pi * t / 2.6))
        ring.setAlpha(int(190 * pulse * vis))
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(ring, 1.5))
        rr = cr + 2.5 + 0.8 * math.sin(2 * math.pi * t / 2.6)
        p.drawEllipse(QPointF(cx, cy), rr, rr)


# ------------------------------------------------------------------ 轮询
#
# 球是独立进程，它不知道主进程在干嘛、主窗口还在不在。只能问。
# 用一个后台线程问，问到了再回主线程改状态 —— 在 UI 线程里做网络请求，
# 网络一卡球就不动了。

def make_poller(url: str):
    from PyQt5.QtCore import QThread, pyqtSignal

    class Poller(QThread):
        # state, app_alive, ok
        # 三个值而不是两个：问不到和"问到了、窗口开着"必须能分开。
        # 混成一个的话，主进程忙一下（模型加载时常见），
        # 球就会以为窗口关了，在桌面上闪一下又缩回去。
        got = pyqtSignal(str, bool, bool)

        def __init__(self):
            super().__init__()
            self._stop = False
            self.fails = 0

        def run(self):
            while not self._stop:
                try:
                    with urllib.request.urlopen(url, timeout=1.2) as r:
                        d = json.loads(r.read().decode("utf-8"))
                    self.fails = 0
                    self.got.emit(str(d.get("state") or "idle"),
                                  bool(d.get("app_alive")), True)
                except Exception:
                    self.fails += 1
                    self.got.emit("", True, False)
                for _ in range(int(POLL_MS / 100)):
                    if self._stop:
                        return
                    self.msleep(100)

        def stop(self):
            self._stop = True

    return Poller()


# ------------------------------------------------------------------ 窗口

def make_ball_class(port: int, on_open, on_quit):
    from PyQt5.QtCore import QPoint, QTimer, Qt
    from PyQt5.QtGui import QPainter
    from PyQt5.QtWidgets import QApplication, QMenu, QWidget

    class DesktopBall(QWidget):
        """置顶、无边框、逐像素透明的球。"""

        def __init__(self):
            super().__init__()
            # Qt.Tool 让它不出现在任务栏和 Alt+Tab 里 —— 它不是"一个程序窗口"，
            # 是桌面上的一个物件。
            # WindowDoesNotAcceptFocus：点它不该把焦点从用户正在打字的地方抢走。
            self.setWindowFlags(
                Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                | Qt.Tool | Qt.WindowDoesNotAcceptFocus
            )
            self.setAttribute(Qt.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WA_ShowWithoutActivating, True)
            self.setCursor(Qt.OpenHandCursor)
            # 有标题才好排查：EnumWindows 里能一眼认出哪个是球。
            # 它不会显示出来（无边框 + Tool 窗口，没有标题栏）。
            self.setWindowTitle("Jarvis")

            self.state = "idle"
            self.phase = 0.0
            self._vis = 0.0            # 0..1，自己做的淡入淡出
            self._want = False         # 该不该出现在桌面上
            self._press = None
            self._start = None
            self._moved = 0
            self._t = 0.0              # 秒。呼吸和高光的节拍，不跟状态变速
            self._last = time.monotonic()

            self._size = self._pick_size()
            self.resize(self._size, self._size)
            self._restore_pos()

            self._poll = make_poller(f"http://127.0.0.1:{port}/api/ball/state")
            self._poll.got.connect(self._on_poll)
            self._poll.start()

            self._tick = QTimer(self)
            self._tick.timeout.connect(self._frame)
            self._tick.start(int(1000 / FPS))

        # ------------------------------------------------------ 尺寸与位置
        def _pick_size(self) -> int:
            """球的大小跟屏幕走，和界面里那颗用同一套比例。

            CSS 是 `clamp(52px, 6.2vh, 68px)`。这里照抄那个公式 ——
            4K 上球不该小得像颗痣，笔记本上也不该大得像颗纽扣，
            更要紧的是：**桌面上这颗和界面里那颗必须一样大**，
            否则窗口关掉的那一刻球会"跳"一下尺寸，像换了个东西。
            """
            scr = self.screen() or None
            h = scr.availableGeometry().height() if scr else 900
            core = max(52.0, min(68.0, h * 0.062))
            return int(round(core / CORE_RATIO))

        def _restore_pos(self):
            sw = self.screen().availableGeometry()
            pos = _load_pos()
            if pos:
                x, y = pos
                # 位置可能来自另一块已经拔掉的显示器 —— 落在屏幕外就等于
                # 球丢了。夹回可见范围里。
                x = max(sw.left() - 4, min(x, sw.right() - self._size + 4))
                y = max(sw.top() - 4, min(y, sw.bottom() - self._size + 4))
            else:
                x = sw.right() - self._size - 18
                y = sw.top() + (sw.height() - self._size) // 2
            self.move(x, y)

        # ------------------------------------------------------ 状态
        def _on_poll(self, state: str, app_alive: bool, ok: bool):
            # 问不到就什么都不改。保持原样是唯一安全的选择：
            # 当成"窗口开着"会让球消失，当成"关了"会让球乱冒。
            if not ok:
                return
            if state:
                self.state = state if state in STATE_COLOR else "idle"
            # 主窗口开着 → 球躲起来。屏幕上一个球就够了，
            # 界面里那颗才是能点开的入口。
            self._want = not app_alive

        # ------------------------------------------------------ 每帧
        def _frame(self):
            # 先判生死。**必须放在淡出那一段之前** —— 球躲着的时候
            # `_vis` 是 0，后面的代码会提前 return，主进程死了它永远走不到，
            # 结果桌面上留下一个没有窗口、也不退出的僵尸进程。
            if self._poll.fails >= DEAD_AFTER:
                self.close()
                return

            now = time.monotonic()
            dt = min(0.2, now - self._last)      # 卡顿/睡眠回来时别一步跳完
            self._last = now

            period = STATE_PERIOD.get(self.state, 10.0)
            if self._want:
                self.phase = (self.phase + dt / period) % 1.0
                self._t += dt

            # 淡入淡出：自己算 alpha，不用 setWindowOpacity ——
            # 那个在逐像素透明窗口上会和分层窗口的 alpha 通道打架，
            # 表现是边缘突然出现一圈黑边。
            target = 1.0 if self._want else 0.0
            step = dt / 0.26
            if self._vis < target:
                self._vis = min(target, self._vis + step)
            elif self._vis > target:
                self._vis = max(target, self._vis - step)

            if self._vis <= 0.001:
                if self.isVisible():
                    self.hide()
                return
            if not self.isVisible():
                self.show()
            self.update()

        def paintEvent(self, ev):
            p = QPainter(self)
            s = self._size
            paint_frame(p, s, s, self.state, self.phase, self._vis, self._t)
            p.end()

        # ------------------------------------------------------ 鼠标
        def _on_ball(self, pos) -> bool:
            """点是不是落在球体上（而不是画布那圈透明的波纹余量）。

            画布比球大 80%，不判这一下的话，用户点在球旁边 20px 的
            空白处也会拖动球 —— 感觉像"它自己动了"。
            """
            dx = pos.x() - self._size / 2.0
            dy = pos.y() - self._size / 2.0
            r = self._size * CORE_RATIO / 2.0 * 1.12   # 放宽 12%：球在呼吸
            return dx * dx + dy * dy <= r * r

        def mousePressEvent(self, e):
            if e.button() == Qt.LeftButton:
                if not self._on_ball(e.pos()):
                    return
                # 两个都要存：offset 决定"抓住的是球的哪一点"，
                # start 用来算"到底移动了多远"。
                # **不能拿 topLeft 去反推位移** —— 球跟着鼠标走的时候
                # topLeft 每一帧都在变，反推出来永远是 0，
                # 结果每次拖动都被当成点击。
                self._start = e.globalPos()
                self._press = e.globalPos() - self.frameGeometry().topLeft()
                self._moved = 0
                self.setCursor(Qt.ClosedHandCursor)
            elif e.button() == Qt.RightButton:
                self._menu(e.globalPos())

        def mouseMoveEvent(self, e):
            if self._press is None or not (e.buttons() & Qt.LeftButton):
                return
            d = e.globalPos() - self._start
            self._moved = max(self._moved, abs(d.x()) + abs(d.y()))
            self.move(e.globalPos() - self._press)

        def mouseReleaseEvent(self, e):
            if e.button() != Qt.LeftButton or self._press is None:
                return
            self._press = None
            self._start = None
            self.setCursor(Qt.OpenHandCursor)
            if self._moved <= 3:
                # 3px 以内算"点"，不算"拖" —— 手指在鼠标上抖一下是常态，
                # 不设门槛的话每次点击都会变成 1px 的位移，球永远点不动。
                # 把球心传出去：主窗口要**从这里**展开。
                c = self.frameGeometry().center()
                on_open((c.x(), c.y()))
            else:
                _save_pos(self.x(), self.y())

        def _menu(self, at):
            m = QMenu(self)
            a1 = m.addAction("打开主窗口")
            m.addSeparator()
            a2 = m.addAction("退出 Jarvis")
            act = m.exec_(at)
            if act is a1:
                c = self.frameGeometry().center()
                on_open((c.x(), c.y()))
            elif act is a2:
                on_quit()
                self.close()

        def closeEvent(self, ev):
            self._tick.stop()
            self._poll.stop()
            self._poll.wait(800)
            super().closeEvent(ev)
            # 必须显式退出。`setQuitOnLastWindowClosed(False)` 是为了让球
            # 藏起来的时候进程还活着等主窗口 —— 代价是 close() 之后
            # 事件循环不会自己结束，会留下一个没有窗口的僵尸进程。
            app = QApplication.instance()
            if app is not None:
                app.quit()

    return DesktopBall


# ------------------------------------------------------------------ 打开主窗口

def open_main(port: int, origin: tuple[int, int] | None = None) -> None:
    """把主窗口叫回来。失败不吭声 —— 球上没地方显示错误。

    `origin` 是球心在屏幕上的位置。给了它，窗口就从球那里展开 ——
    用户点的是那颗球，界面凭空出现在屏幕正中会让人怀疑"我点的是它吗"。
    """
    try:
        root = Path(__file__).resolve().parents[2]
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from jarvis.config import load as load_config
        from jarvis.entry import open_window

        cfg = load_config(root)
        open_window(f"http://127.0.0.1:{port}/",
                    cfg.paths.root / "browser-profile", origin=origin)
    except Exception:
        pass


def quit_app(port: int) -> None:
    """退出整个 Jarvis。球是"关机键"，主进程和它自己一起走。"""
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/shutdown",
                                     data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=2).read()
    except Exception:
        pass


# ------------------------------------------------------------------ 自检

def probe(out: str = "ball-probe.png") -> int:
    """把三档状态各画一帧存成 PNG。

    不建窗口 —— 没有人盯着屏幕的时候，也要能确认"画得对不对"。
    只在 --probe 时导入 QtGui，正常路径不为自检多付任何代价。
    """
    from PyQt5.QtGui import QGuiApplication, QImage, QPainter

    app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])
    size = 120
    # 三个时刻：呼吸的低点、中点、高点。只看一张图看不出呼吸是不是真的
    # 在动，看三张就能比出来。
    for state in ("idle", "confirm", "degraded"):
        for label, t in (("a", 0.0), ("b", 1.3), ("c", 2.6)):
            img = QImage(size, size, QImage.Format_ARGB32_Premultiplied)
            img.fill(0)
            p = QPainter(img)
            paint_frame(p, size, size, state, 0.35, 1.0, t)
            p.end()
            img.save(out.replace(".png", f"-{state}-{label}.png"))
        print(f"已保存 {out.replace('.png', f'-{state}-[abc].png')}")
    del app
    return 0


def main(argv: list[str]) -> int:
    if "--probe" in argv:
        i = argv.index("--probe")
        # --probe 后面跟一个路径就存到那里，不跟就用默认名。
        tail = argv[i + 1:]
        return probe(tail[0] if tail and not tail[0].startswith("-") else "ball-probe.png")

    port = int(os.environ.get("JARVIS_PORT", "8765"))

    from PyQt5.QtCore import Qt
    from PyQt5.QtWidgets import QApplication

    # 高 DPI 必须在 QApplication 之前打开，之后改就不生效了。
    # 不打开的话，150% 缩放的屏幕上球会被放大成一坨糊的位图。
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    app = QApplication(sys.argv[:1])
    # 关掉"最后一个窗口关了程序就退出" —— 球隐藏的时候窗口是关着的，
    # 但进程必须活着等主窗口回来。
    app.setQuitOnLastWindowClosed(False)

    cls = make_ball_class(port, lambda pos=None: open_main(port, pos),
                          lambda: quit_app(port))
    ball = cls()
    ball._want = False          # 起来先躲着，等第一次轮询再说
    ball.hide()
    return app.exec_()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
