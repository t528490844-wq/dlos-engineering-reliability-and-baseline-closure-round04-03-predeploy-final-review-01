"""截图/目检用的临时服务：门禁关闭，直接进主界面。

只在本地调试时用，不参与正式启动路径。
    python tools/shot_server.py 8982
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis import config as config_mod    # noqa: E402
from jarvis.server.app import build_state, serve   # noqa: E402


def main() -> int:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8982
    cfg = config_mod.load(ROOT)
    # 第二个参数写 gate 就强制打开门禁，用来截解锁页。
    # 注意不能只"不覆盖" —— config.toml 里 require_auth 本身就是 false（开发期），
    # 不显式置 True 的话截出来还是主界面。
    cfg.security.require_auth = "gate" in sys.argv
    state = build_state(ROOT, cfg, None)
    httpd, got = serve(state, port)
    print(f"READY http://127.0.0.1:{got}/", flush=True)
    httpd.serve_forever()          # serve() 只建 socket，不跑循环
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
