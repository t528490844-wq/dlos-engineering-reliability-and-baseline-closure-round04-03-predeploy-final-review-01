"""Jarvis 桌面应用入口。

默认是**单进程**：Core 自己加载模型，一切在一个进程里。
这是兜底路径 —— 调试、排障、或者机器上只想跑一个进程时用它。

用法：
    python app.py                       单进程启动
    python app.py --no-browser          只起服务（调试 / 自动化测试用）
    python app.py --port 8765           指定端口
    python app.py --inference URL       改用分离模式，连到指定的推理服务

分离模式的正式入口是 `core_main.py`（Core 进程）与 `supervisor.py`（启动器）。
代码在 C 盘，模型/数据/依赖在 E 盘 —— 见 config.toml 的 [paths]。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# 启动器（launch.pyw）会 `import app` 然后调 open_window，所以这个名字
# 必须还能从这里取到 —— 实现搬去了 jarvis/entry.py，这里只是重新导出。
from jarvis.entry import open_window, run  # noqa: E402,F401


def main() -> int:
    ap = argparse.ArgumentParser(description="Jarvis 本地管家")
    ap.add_argument("--port", type=int, default=0, help="端口，0 表示自动分配")
    ap.add_argument("--no-browser", action="store_true", help="不自动打开窗口")
    ap.add_argument("--no-model", action="store_true", help="本次不加载模型")
    ap.add_argument("--data-dir", default="", help="覆盖数据目录（测试/隔离用）")
    ap.add_argument("--test-root", default=None, help="独立测试根目录（激活隔离硬检查）")
    ap.add_argument("--inference", default="", help="推理服务地址（留空=单进程）")
    ap.add_argument("--token", default="", help="推理服务令牌")
    ap.add_argument("--endpoint-file", default="", help="推理服务端点文件")
    args = ap.parse_args()
    return run(port=args.port, no_browser=args.no_browser, no_model=args.no_model,
               data_dir=args.data_dir, inference_url=args.inference,
               token=args.token, endpoint_file=args.endpoint_file, root=ROOT,
               test_root=args.test_root)


if __name__ == "__main__":
    raise SystemExit(main())
