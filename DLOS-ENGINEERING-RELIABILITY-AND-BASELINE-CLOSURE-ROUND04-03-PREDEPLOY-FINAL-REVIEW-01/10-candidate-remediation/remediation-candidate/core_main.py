"""Core 进程入口：不加载模型，只经契约 B 访问推理服务。

    python core_main.py --port 8765 --endpoint-file E:/Jarvis/data/inference.json

和 `app.py` 的区别只有一处：模型不在这个进程里。
所以它启动很快（不读 5GB 权重），推理服务挂了也只是"模型不可用"，
对话、记忆、审计、执行、界面全都照常 —— 这是 D-1 / D-2 要的效果。

`--inference` 和 `--endpoint-file` 二选一：
- 手动指定地址（调试用）
- 读端点文件（supervisor 托管时用；推理进程重启换端口后，
  Core 会在健康检查失败时自动重读这个文件，不需要重启自己）
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from jarvis.entry import open_window, run  # noqa: E402,F401


def main() -> int:
    ap = argparse.ArgumentParser(description="Jarvis Core（不含模型）")
    ap.add_argument("--port", type=int, default=0, help="界面端口，0 表示自动分配")
    ap.add_argument("--no-browser", action="store_true", help="不自动打开窗口")
    ap.add_argument("--data-dir", default="", help="覆盖数据目录")
    ap.add_argument("--test-root", default=None, help="独立测试根目录（激活隔离硬检查）")
    ap.add_argument("--inference", default="", help="推理服务地址")
    ap.add_argument("--token", default=os.environ.get("JARVIS_INFERENCE_TOKEN", ""),
                    help="推理服务令牌")
    ap.add_argument("--endpoint-file", default="", help="推理服务端点文件")
    args = ap.parse_args()

    if not args.inference and not args.endpoint_file:
        print("  [错误] 必须给 --inference 或 --endpoint-file。")
        print("         想单进程跑（Core 自己管模型）请用：python app.py")
        return 2

    return run(port=args.port, no_browser=args.no_browser, no_model=True,
               data_dir=args.data_dir, inference_url=args.inference,
               token=args.token, endpoint_file=args.endpoint_file, root=ROOT,
               test_root=args.test_root)


if __name__ == "__main__":
    raise SystemExit(main())
