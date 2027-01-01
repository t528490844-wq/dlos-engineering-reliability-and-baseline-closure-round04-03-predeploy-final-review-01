"""Jarvis 桌面快捷方式的入口。

用 pythonw 运行 —— 没有控制台窗口，所以补了三件事：

1. stdout/stderr 重定向到 `logs/app.log`。没有它，pythonw 下任何异常
   都是"双击没反应"，连错误信息都看不到。
2. 单实例。已经在跑就只把窗口叫到前面，不会再起一个服务去抢同一个
   SQLite 数据目录。
3. 退出靠界面右上角的电源按钮（`/api/shutdown`）—— 没有控制台，
   也就没有 Ctrl+C。

固定端口 8765：单实例检测需要知道去哪敲门，自动分配端口做不到这一点。

CORRECTION-01（P0-A）：严格写入顺序 ——
    读取启动参数与环境 → 纯路径预检（不产生任何文件系统写入）→ 正式目录边界验证
    → 隔离目录权限验证 → 确认允许启动 → 初始化隔离日志 → 启动 app.py。
预检失败时只通过 stderr / MessageBox 反馈，绝不创建目录、绝不打开日志写入。
"""
from __future__ import annotations

import ctypes
import json
import os
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PORT = 8765
# 只用于自动化验证：起服务但不开窗口，省得测试时在桌面上弹一堆 Edge
HEADLESS = os.environ.get("JARVIS_HEADLESS") == "1"


def _emit_error(msg: str) -> None:
    """预检失败反馈：仅 stderr（非文件）与可选 MessageBox，不触碰任何目录。"""
    try:
        if sys.__stderr__ is not None:
            sys.__stderr__.write(msg.rstrip("\n") + "\n")
            sys.__stderr__.flush()
    except Exception:
        pass
    _fail(msg)


def _log_stream(log_dir: Path):
    """打开日志。调用方必须先完成纯预检并确认 log_dir 在允许写入的根内。"""
    d = Path(log_dir)
    d.mkdir(parents=True, exist_ok=True)
    p = d / "app.log"
    try:
        if p.exists() and p.stat().st_size > 2 * 1024 * 1024:
            p.replace(d / "app.old.log")
    except OSError:
        pass
    return open(p, "a", encoding="utf-8", buffering=1)


def _fail(msg: str) -> None:
    # 自动化/headless 模式下禁止模态弹窗阻塞退出。
    if HEADLESS:
        return
    try:
        ctypes.windll.user32.MessageBoxW(None, msg, "Jarvis", 0x10)
    except Exception:
        pass


# 服务身份探测不依赖页面显示标题：/api/auth/status 是公开只读端点，
# 返回 Jarvis 特有的认证状态结构（hardware/thresholds/session_ttl/
# active_sessions/policies/unlocked/require_auth）。页面标题变化不影响检测。
_JARVIS_IDENTITY_KEYS = ("require_auth", "active_sessions", "session_ttl",
                         "policies", "thresholds", "unlocked")


def _is_jarvis_status(obj: object) -> bool:
    if not isinstance(obj, dict):
        return False
    if not all(k in obj for k in _JARVIS_IDENTITY_KEYS):
        return False
    return (isinstance(obj["require_auth"], bool)
            and isinstance(obj["unlocked"], bool)
            and isinstance(obj["active_sessions"], int)
            and isinstance(obj["session_ttl"], int)
            and isinstance(obj["policies"], (list, dict))
            and isinstance(obj["thresholds"], dict))


def _probe(port: int) -> dict:
    """返回 {'status': 'jarvis'|'foreign'|'unreachable', 'detail': ...}。

    - jarvis：端口上确认为 Jarvis 服务；
    - foreign：端口被非 Jarvis 程序占用（拒绝盲目启动第二个服务）；
    - unreachable：端口无监听，可安全启动。
    """
    url = f"http://127.0.0.1:{port}/api/auth/status"
    try:
        with urllib.request.urlopen(url, timeout=1.5) as r:
            body = json.loads(r.read(65536).decode("utf-8", "ignore"))
        if _is_jarvis_status(body):
            return {"status": "jarvis", "detail": "service identity /api/auth/status matched"}
        return {"status": "foreign", "detail": "HTTP response lacked Jarvis service identity"}
    except urllib.error.HTTPError as e:
        return {"status": "foreign", "detail": f"HTTP {e.code} on /api/auth/status"}
    except Exception as e:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return {"status": "foreign", "detail": f"port occupied, non-Jarvis or no identity: {type(e).__name__}"}
        except OSError:
            return {"status": "unreachable", "detail": "no listener"}


def _running(port: int) -> bool:
    """兼容包装：端口上是否确认为 Jarvis 本身。"""
    return _probe(port)["status"] == "jarvis"


def main() -> int:
    # 保留原始值（含尾随空格等），由纯预检统一拒绝；仅纯空白视为未设置
    tr_raw = os.environ.get("JARVIS_TEST_ROOT", "")
    if not tr_raw.strip():
        tr_raw = ""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    # ---- 阶段 1：纯路径预检（不创建目录、不打开日志、不写任何文件） ----
    try:
        from jarvis.config import plan_config
        from jarvis.isolation import initialize_test_paths
    except Exception as e:  # pragma: no cover
        _emit_error(f"启动前预检加载失败：{type(e).__name__}: {e}")
        return 4
    try:
        _raw, paths, report, _cfg_p = plan_config(ROOT, test_root=(tr_raw or None))
    except Exception as e:
        _emit_error(f"启动前预检异常，拒绝启动（未进行任何文件写入）：{type(e).__name__}: {e}")
        return 4
    if report["mode"] == "test" and report["boundary_check"] != "PASS":
        _emit_error("隔离预检失败，拒绝启动（未进行任何文件写入）：\n  - "
                    + "\n  - ".join(report["violations"]))
        return 4

    # ---- 阶段 2：仅在预检通过后建立隔离目录并初始化日志 ----
    if report["mode"] == "test":
        try:
            initialize_test_paths(paths)
        except Exception as e:
            _emit_error(f"隔离目录初始化失败，拒绝启动：{type(e).__name__}: {e}")
            return 4
        log_dir = Path(paths.logs)
    else:
        log_dir = ROOT / "logs"
    try:
        log = _log_stream(log_dir)
    except Exception as e:
        _emit_error(f"日志初始化失败：{type(e).__name__}: {e}")
        return 4
    sys.stdout = log
    sys.stderr = log
    log.write(
        f"[launch] 隔离预检：mode={report['mode']} boundary={report['boundary_check']} "
        f"test_root={report['test_root']} log_dir={log_dir}\n"
    )

    # ---- 阶段 3：服务身份探测与启动 ----
    probe = _probe(PORT)
    log.write(f"[launch] 实例探测：{probe['status']}（{probe['detail']}）\n")
    if probe["status"] == "jarvis":
        log.write("[launch] 已在运行，唤起窗口\n")
        if HEADLESS:
            return 0
        try:
            import app as appmod
            from jarvis.config import load as load_config

            cfg = load_config(ROOT, test_root=(tr_raw or None))
            appmod.open_window(
                f"http://127.0.0.1:{PORT}/", cfg.paths.browser_profile
            )
        except Exception as e:
            _fail(f"Jarvis 已在运行，但唤起窗口失败：\n{type(e).__name__}: {e}")
        return 0
    if probe["status"] == "foreign":
        msg = f"端口 {PORT} 已被非 Jarvis 程序占用，拒绝盲目启动第二个服务实例。\n详情见 logs\\app.log"
        log.write(f"[launch] 拒绝启动：{msg}\n")
        _fail(msg)
        return 2

    sys.argv = ["app.py", "--port", str(PORT)]
    if tr_raw:
        sys.argv.extend(["--test-root", tr_raw])
    if HEADLESS:
        sys.argv.append("--no-browser")
    try:
        import runpy

        runpy.run_path(str(ROOT / "app.py"), run_name="__main__")
    except SystemExit:
        raise
    except Exception as e:
        import traceback

        traceback.print_exc()
        _fail(
            f"启动失败：\n{type(e).__name__}: {e}\n\n"
            f"详情见 logs\\app.log\n"
            f"（如果提示端口被占用，可能已经有一个实例卡住了）"
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
