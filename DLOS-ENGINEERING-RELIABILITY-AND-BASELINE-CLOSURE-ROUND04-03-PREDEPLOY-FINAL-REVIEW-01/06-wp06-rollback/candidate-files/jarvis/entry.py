"""桌面应用的启动逻辑。

被两个入口共用：

    app.py        单进程 —— Core 自己管模型（调试、兜底、老用法）
    core_main.py  分离模式 —— 模型在 Inference 进程里，Core 只经 HTTP 访问

之所以抽出来：这两条路径除了"模型在哪"以外完全一样。
复制一份的话，迟早出现"单进程能开浏览器、分离模式忘了开"这种分叉，
而且这种分叉没人会发现，因为它只在某一种模式下出现。
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

from . import __version__
from .config import load as load_config
from .isolation import IsolationError, active_guard
from .desktop import frame
from .inference.backends import BackendError
from .inference.gateway import make_gateway
from .server.app import build_state, serve

BROWSERS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]

# 主舞台是"全屏深空 + 中央生命体 + 极简 HUD"（v0.35 S1.5 起默认入口）。
# 1280×800 是 16:10 里比较舒服的一档：生命体居中不挤，左右 HUD 留白够，
# 对话面板与汇报卡在右侧都有位置；再大一行字就要靠眼睛来回扫。
WINDOW_W = 1280
WINDOW_H = 800


def work_area() -> tuple[int, int, int, int]:
    """主显示器的工作区（扣掉任务栏）。取不到就退回整个屏幕。"""
    try:
        import ctypes
        from ctypes import wintypes

        r = wintypes.RECT()
        # SPI_GETWORKAREA = 0x0030
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0):
            return (r.left, r.top, r.right - r.left, r.bottom - r.top)
        u = ctypes.windll.user32
        return (0, 0, u.GetSystemMetrics(0), u.GetSystemMetrics(1))
    except Exception:
        return (0, 0, 1920, 1080)


def open_window(url: str, profile_dir: Path,
                origin: tuple[int, int] | None = None) -> bool:
    """用应用模式打开。失败返回 False，由调用方退回默认浏览器。

    **不要最大化，也不要开在左上角。** 界面是一块固定尺寸的工作台，
    最大化时两侧留出大片底色；不指定位置时 Chromium 会把它扔在左上角，
    看起来像"一个没关掉的弹窗"。这里按工作区算正中，人眼会认为它是"主程序"。

    尺寸也要夹一下：1366×768 的笔记本上，720 高的窗口加上标题栏会顶出屏幕，
    底下那排按钮就点不到了。

    `origin` 是**悬浮球的位置**。给了它，窗口就从球那里"长"出来，
    而不是凭空出现在屏幕正中 —— 用户点的是那颗球，界面就该从那里出来。
    没给（命令行、自动化）就还是居中直出，不要动画。
    """
    profile_dir.mkdir(parents=True, exist_ok=True)
    lx, ly, lw, lh = work_area()
    w = min(WINDOW_W, max(760, lw - 60))
    h = min(WINDOW_H, max(560, lh - 60))
    x = lx + (lw - w) // 2
    y = ly + (lh - h) // 2

    # 有原点时，窗口先开在球那里。尺寸写 420×300 是因为 **Chromium 的
    # 顶层窗口有最小尺寸**，写更小也会被它自己弹回去（见 frame 的注释）。
    start_x, start_y, start_w, start_h = x, y, w, h
    if origin is not None:
        start_w, start_h = 420, 300
        start_x = int(origin[0] - start_w / 2)
        start_y = int(origin[1] - start_h / 2)

    for exe in BROWSERS:
        if not Path(exe).exists():
            continue
        try:
            args = [
                exe,
                f"--app={url}",
                f"--window-size={start_w},{start_h}",
                f"--window-position={start_x},{start_y}",
                f"--user-data-dir={profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-features=Translate,MediaRouter",
            ]
            # 自动化验收 / 录屏用：设了 JARVIS_DEBUG_PORT 才开远程调试端口。
            # 默认不设 —— 普通用户启动的窗口不该多一个调试入口。
            dbg_port = os.environ.get("JARVIS_DEBUG_PORT", "").strip()
            if dbg_port.isdigit():
                args.append(f"--remote-debugging-port={dbg_port}")
            subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            # 摘边框要等窗口真的建出来，而那是几百毫秒之后的事。
            # 丢给一个 daemon 线程轮询 —— 主线程不能在这里等，
            # 它还要起服务、起桌面球。拿不到窗口就算了，大不了留一条标题栏。
            if origin is not None:
                threading.Thread(
                    target=frame.expand_from_ball,
                    args=((x, y, w, h), (int(origin[0]), int(origin[1]))),
                    daemon=True).start()
            else:
                threading.Thread(target=frame.wait_and_strip, daemon=True).start()
            return True
        except OSError:
            continue
    return False


def spawn_ball(port: int, root: Path) -> subprocess.Popen | None:
    """把桌面球拉起来 —— 主窗口关掉之后，桌面上得留个东西。

    **必须是独立进程**，不能是同进程里的线程：球要 30fps 重绘，
    而服务在等模型输出时会把线程占很久。混在一起，球会在"思考中"卡住，
    那恰恰是用户最需要看到波纹在动的时刻。

    失败不致命。没装 PyQt5 的机器上主程序必须照常能用，只是少了那颗球 ——
    所以这里吞掉异常，但把 stderr 落到 logs/ball.log，出问题时有据可查。
    """
    if os.environ.get("JARVIS_NO_BALL") == "1":
        return None
    try:
        logdir = root / "logs"
        logdir.mkdir(parents=True, exist_ok=True)
        log = open(logdir / "ball.log", "a", encoding="utf-8", buffering=1)
        return subprocess.Popen(
            [sys.executable, "-m", "jarvis.desktop.ball"],
            cwd=str(root),
            env=dict(os.environ, JARVIS_PORT=str(port)),
            stdout=log, stderr=log,
        )
    except Exception:
        return None


def run(*, port: int = 0, no_browser: bool = False, no_model: bool = False,
        data_dir: str = "", inference_url: str = "", token: str = "",
        endpoint_file: str = "", root: Path | None = None,
        test_root: str | None = None) -> int:
    root = Path(root) if root else Path(__file__).resolve().parent.parent
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    try:
        cfg = load_config(root, test_root=test_root, data_dir=data_dir)
    except IsolationError as e:
        # F-ARG-ENV：预检/边界/来源矛盾都在任何写入前拒绝，给出明确错误。
        print("  [错误] " + str(e))
        return 4
    guard = active_guard()
    if guard is not None:
        ok, problems = guard.verify()
        if not ok:
            raise IsolationError("启动前目录身份复核失败：" + "; ".join(problems))
    print(f"  隔离模式 : {os.environ.get('JARVIS_ISOLATION_MODE', 'production')}")
    print(f"  运行根   : {cfg.paths.root}")

    gateway = make_gateway(cfg, inference_url=inference_url, token=token,
                           endpoint_file=endpoint_file or None)
    state = build_state(root, cfg, gateway=gateway)
    try:
        httpd, port = serve(state, port)
    except OSError as e:
        # 端口被占是启动阶段最常见的失败，必须说人话。
        # 不说的话，用户看到的是"双击了，什么都没发生"。
        print("=" * 62)
        print(f"  [错误] 无法监听端口 {port or '（自动分配）'}：{e}")
        print(f"         端口可能已被占用 —— 是不是已经有一个 Jarvis 在运行？")
        print(f"         换一个端口：--port 8766")
        print("=" * 62)
        state.memory.close()
        return 3
    url = f"http://127.0.0.1:{port}/"

    # 单进程模式才由 Core 自己加载模型；分离模式下这件事归 Inference 进程，
    # Core 插手就会变成两个地方抢同一张显卡。
    if gateway.mode == "local" and cfg.inference.startup_load and not no_model:
        if state.inference.scan():
            try:
                state.inference.load()
            except BackendError as e:
                print(f"  [警告] 模型加载失败：{e}")

    st = state.inference.status()
    auth = state.gate.status()
    ep = gateway.endpoint()

    print("=" * 62)
    print(f"  JARVIS {__version__}  ·  全本地 · 潮汐主题 · 独立复核 · 防篡改审计 · 可撤销")
    print("=" * 62)
    print(f"  界面地址 : {url}")
    if gateway.mode == "remote":
        print(f"  进程模型 : Core + Inference 分离")
        print(f"  推理服务 : {ep.get('url')}  "
              f"({'可达' if ep.get('reachable') else '离线 · ' + str(ep.get('error'))})")
    else:
        print(f"  进程模型 : 单进程（Core 自己管模型）")
    print(f"  推理后端 : {st['backend']}  ({st['detail']})")
    # 角色清单是 A3 之后最该让人看到的一行：配了 code 却没配角色，
    # 表现是"模型都在、就是派不出去"，而这句话能直接说清原因。
    roles = st.get("roles") or []
    if roles:
        print(f"  模型角色 : {' / '.join(roles)}")
    if st.get("registry"):
        for item in st["registry"]:
            mark = "" if item.get("found") else "  [文件没找到]"
            print(f"             · {item['name']:<22} {'/'.join(item['roles'])}{mark}")
    if st["ready"]:
        print(f"  已加载   : {st['model_name']}  ctx={st['n_ctx']}  "
              f"ngl={st['n_gpu_layers']}")
    print(f"  模型目录 : {cfg.paths.models}  ({len(st['models'])} 个)")
    print(f"  数据目录 : {cfg.paths.data}")
    print(f"  身份状态 : {'已初始化' if auth['initialized'] else '未初始化（首次需设置密码）'}")
    if auth["initialized"]:
        print(f"  解锁策略 : {auth['policy']}  ({auth['policy_text']})")
    print(f"  动作数量 : {len(state.brain.actions_doc())}")
    print("=" * 62)
    print("  按 Ctrl+C 退出")

    if not no_browser:
        profile = cfg.paths.browser_profile
        if not open_window(url, profile):
            print("  [提示] 未找到 Edge/Chrome，使用默认浏览器打开")
            import webbrowser

            webbrowser.open(url)

    # 球先起来躲着（界面的心跳会让它保持隐藏），主窗口一关它就浮出来。
    # 只在真正开窗口时拉 —— --no-browser 是调试/自动化路径，
    # 那时候屏幕上不该多出一个没人管的小球。
    ball_root = cfg.paths.root if os.environ.get("JARVIS_ISOLATION_MODE") == "test" else root
    ball = None if no_browser else spawn_ball(port, ball_root)
    if ball is not None:
        print(f"  桌面球   : 已启动（pid {ball.pid}）· 关掉窗口后留在桌面")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n  正在退出…")
    finally:
        httpd.shutdown()
        state.inference.shutdown()
        state.memory.close()
        # 服务没了，球留在桌面上就是个点不动的死球。
        if ball is not None and ball.poll() is None:
            ball.terminate()
            try:
                ball.wait(timeout=3)
            except subprocess.TimeoutExpired:
                ball.kill()
    return 0
