"""Jarvis 桌面快捷方式的入口。

用 pythonw 运行 —— 没有控制台窗口，所以补了三件事：

1. stdout/stderr 重定向到 `logs/app.log`。没有它，pythonw 下任何异常
   都是"双击没反应"，连错误信息都看不到。
2. 单实例。已经在跑就只把窗口叫到前面，不会再起一个服务去抢同一个
   SQLite 数据目录。
3. 退出靠界面右上角的电源按钮（`/api/shutdown`）—— 没有控制台，
   也就没有 Ctrl+C。

固定端口 8765：单实例检测需要知道去哪敲门，自动分配端口做不到这一点。
"""

from __future__ import annotations

import ctypes
import os
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PORT = 8765
# 只用于自动化验证：起服务但不开窗口，省得测试时在桌面上弹一堆 Edge
HEADLESS = os.environ.get("JARVIS_HEADLESS") == "1"


def _log_stream():
    d = ROOT / "logs"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "app.log"
    try:
        if p.exists() and p.stat().st_size > 2 * 1024 * 1024:
            p.replace(d / "app.old.log")
    except OSError:
        pass
    return open(p, "a", encoding="utf-8", buffering=1)


def _fail(msg: str) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(None, msg, "Jarvis", 0x10)
    except Exception:
        pass


def _running(port: int) -> bool:
    """端口上是不是 Jarvis 本身。只看端口占用不够——别的程序也会占 8765。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1.5) as r:
            return "<title>Jarvis</title>" in r.read(4096).decode("utf-8", "ignore")
    except Exception:
        return False


def main() -> int:
    log = _log_stream()
    sys.stdout = log
    sys.stderr = log
    sys.path.insert(0, str(ROOT))

    if _running(PORT):
        log.write("[launch] 已在运行，唤起窗口\n")
        if HEADLESS:
            return 0
        try:
            import app as appmod
            from jarvis.config import load as load_config

            cfg = load_config(ROOT)
            appmod.open_window(
                f"http://127.0.0.1:{PORT}/", cfg.paths.root / "browser-profile"
            )
        except Exception as e:
            _fail(f"Jarvis 已在运行，但唤起窗口失败：\n{type(e).__name__}: {e}")
        return 0

    sys.argv = ["app.py", "--port", str(PORT)]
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
