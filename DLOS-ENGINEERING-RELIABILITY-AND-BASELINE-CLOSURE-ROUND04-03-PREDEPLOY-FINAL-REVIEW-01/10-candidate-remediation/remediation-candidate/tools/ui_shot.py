"""用 CDP 给界面拍图 / 跑断言。

为什么需要它：Edge 的 `--screenshot` 在这台机器上不产文件（试过 headless=new /
headless=old / 独立 profile，都静默失败）。没有图就等于闭着眼睛改视觉 ——
配色错、布局溢出、暗色模式下文字看不见，全靠猜。

CDP 这条路能走通是因为浏览器只要求"WebSocket 客户端"，而项目里正好有一份手写的
实现（`jarvis/server/ws.py`）。服务端代码当客户端用，只需要 `mask=True`。

用法：
    python tools/ui_shot.py <url> <输出.png> [宽] [高] [--dark] [--eval "js"]
    python tools/ui_shot.py http://127.0.0.1:8765/ /tmp/a.png 1280 800

退出码 1 表示 CDP 连不上或页面报错 —— 别让"没截到图"悄悄变成"看起来没问题"。
"""

from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.server import ws  # noqa: E402

BROWSERS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
]
CDP_PORT = 9333


def _free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def ensure_browser() -> None:
    """没有调试端口的浏览器就起一个。已经在跑就直接用。"""
    if not _free(CDP_PORT):
        return
    exe = next((b for b in BROWSERS if Path(b).exists()), None)
    if exe is None:
        raise SystemExit("找不到 Edge/Chrome")
    profile = Path(os.environ.get("TEMP", "/tmp")) / "jarvis-cdp"
    subprocess.Popen(
        [exe, "--headless=new", "--disable-gpu", "--no-first-run",
         f"--user-data-dir={profile}", f"--remote-debugging-port={CDP_PORT}",
         "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=1)
            return
        except Exception:
            time.sleep(0.25)
    raise SystemExit("浏览器调试端口没起来")


def page_target() -> str:
    with urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/list", timeout=5) as r:
        items = json.loads(r.read().decode())
    for it in items:
        if it.get("type") == "page" and it.get("webSocketDebuggerUrl"):
            return it["webSocketDebuggerUrl"]
    # 没有页面就开一个
    req = urllib.request.Request(
        f"http://127.0.0.1:{CDP_PORT}/json/new?about:blank", method="PUT")
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read().decode())["webSocketDebuggerUrl"]


class CDP:
    """最小 CDP 客户端。只做三件事：发命令、等响应、收事件。"""

    def __init__(self, url: str):
        host_port, path = url.split("/devtools/", 1)
        host, port = host_port.replace("ws://", "").split(":")
        self.sock = socket.create_connection((host, int(port)), timeout=30)
        self.sock.settimeout(30)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET /devtools/{path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
               f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        self.rf = self.sock.makefile("rb")
        status = self.rf.readline().decode("latin-1")
        if "101" not in status:
            raise SystemExit(f"CDP 升级失败：{status.strip()}")
        while self.rf.readline().strip():
            pass
        self._id = 0
        self.events: list[dict] = []

    def call(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        mid = self._id
        self.sock.sendall(ws.encode_json(
            {"id": mid, "method": method, "params": params or {}}, mask=True))
        while True:
            fr = ws.read_frame(self.rf)
            if fr.opcode == ws.OP_PING:
                self.sock.sendall(ws.encode_frame(ws.OP_PONG, fr.payload, mask=True))
                continue
            msg = json.loads(fr.payload.decode("utf-8"))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise SystemExit(f"{method} 失败：{msg['error']}")
                return msg.get("result", {})
            if "method" in msg:
                self.events.append(msg)

    def wait_event(self, name: str, timeout: float = 10.0) -> dict | None:
        end = time.time() + timeout
        while time.time() < end:
            for i, e in enumerate(self.events):
                if e.get("method") == name:
                    return self.events.pop(i)
            try:
                fr = ws.read_frame(self.rf)
            except Exception:
                return None
            if fr.opcode == ws.OP_PING:
                self.sock.sendall(ws.encode_frame(ws.OP_PONG, fr.payload, mask=True))
                continue
            msg = json.loads(fr.payload.decode("utf-8"))
            if msg.get("method"):
                self.events.append(msg)
        return None

    def close(self) -> None:
        try:
            self.sock.sendall(ws.encode_close(1000, ""))
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__)
        return 2
    url, out = argv[1], argv[2]
    width = int(argv[3]) if len(argv) > 3 else 1280
    height = int(argv[4]) if len(argv) > 4 else 800
    dark = "--dark" in argv
    evals = [argv[i + 1] for i, a in enumerate(argv) if a == "--eval"]

    ensure_browser()
    c = CDP(page_target())
    try:
        c.call("Page.enable")
        c.call("Runtime.enable")
        c.call("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 1,
            "mobile": False})
        if dark:
            # 界面按 prefers-color-scheme 跟随系统，这里直接改媒体特性，
            # 不靠 localStorage —— 那测的是"用户手动切过"，不是"系统是暗的"。
            c.call("Emulation.setEmulatedMedia", {
                "features": [{"name": "prefers-color-scheme", "value": "dark"}]})
        c.call("Page.navigate", {"url": url})
        c.wait_event("Page.loadEventFired", timeout=15)
        time.sleep(1.2)                      # 让入场动画落定，不然拍到半透明的中间态

        for expr in evals:
            r = c.call("Runtime.evaluate", {
                "expression": expr, "returnByValue": True, "awaitPromise": True})
            print(json.dumps(r.get("result", {}).get("value"), ensure_ascii=False))
        if evals:
            # --eval 里往往点了按钮，那一刻正是过渡动画的起点。
            # 不额外等一拍就会拍到半透明的中间态 —— 看起来像"面板没显示出来"，
            # 于是去改一个根本没坏的东西。
            time.sleep(1.1)

        # headless=new 下页面可能被判定为"被遮挡"，此时 captureScreenshot
        # 拿到的是**上一帧**：DOM 已经变了（--eval 里能读到新节点），
        # 图却还是旧的。表现是"改了界面但截图没变"，非常容易被误判成
        # "改动没生效"。bringToFront 让它重新合成一帧。
        try:
            c.call("Page.bringToFront")
        except Exception:
            pass
        time.sleep(0.35)

        shot = c.call("Page.captureScreenshot", {"format": "png"})
        data = base64.b64decode(shot["data"])
        Path(out).write_bytes(data)
        print(f"已保存 {out}  {len(data) // 1024} KB  {width}x{height}"
              f"{' 暗色' if dark else ''}")
        return 0
    finally:
        c.close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
