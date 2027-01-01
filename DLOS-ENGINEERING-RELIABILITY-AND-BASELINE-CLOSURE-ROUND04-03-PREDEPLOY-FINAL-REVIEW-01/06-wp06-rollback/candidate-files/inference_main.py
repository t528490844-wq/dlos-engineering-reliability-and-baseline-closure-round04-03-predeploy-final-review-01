"""Inference 进程入口：一个进程管所有模型。

    python inference_main.py --port 0 --token XXX --endpoint-file E:/Jarvis/data/inference.json

它做的事只有三件：
1. 建 `ModelManager`（挑后端、扫模型目录）
2. 起一个只监听 127.0.0.1 的 HTTP 服务
3. 把实际端口写到 stdout（`JARVIS_INFERENCE_PORT=...`）和端点文件，
   让启动器和 Core 知道该连哪儿

**模型在后台加载**，不阻塞启动。加载 5GB 权重要几十秒，这段时间服务必须
能回话 —— 否则 Core 会把它当成"没起来"，用户看到的是"离线"，
而它其实正在读权重。
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from jarvis import __version__  # noqa: E402
from jarvis.config import load as load_config  # noqa: E402
from jarvis.isolation import IsolationError  # noqa: E402
from jarvis.inference.backends import ModelManager  # noqa: E402
from jarvis.inference.service import load_async, serve  # noqa: E402


def _write_endpoint(path: Path, url: str, token: str, port: int) -> None:
    """端点文件要原子写：Core 会随时来读，读到半个 JSON 就当成离线了。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps({
        "url": url, "token": token, "port": port, "pid": os.getpid(),
        "version": __version__, "ts": time.time(),
    }, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def main() -> int:
    ap = argparse.ArgumentParser(description="Jarvis 推理服务")
    ap.add_argument("--port", type=int, default=0, help="端口，0 表示自动分配")
    ap.add_argument("--token", default="", help="访问令牌（留空则自动生成并打印）")
    ap.add_argument("--no-model", action="store_true", help="不自动加载模型")
    ap.add_argument("--endpoint-file", default="", help="把端点信息写到这里")
    ap.add_argument("--data-dir", default="", help="覆盖数据目录")
    ap.add_argument("--test-root", default=None, help="独立测试根目录（激活隔离硬检查）")
    args = ap.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    # 纯预检在 load_config 内完成（测试模式越界或来源矛盾抛 IsolationError，未写入任何文件）
    try:
        cfg = load_config(ROOT, test_root=args.test_root, data_dir=(args.data_dir or None))
    except IsolationError as e:
        print(f"  [错误] {e}", flush=True)
        return 4
    test_root_active = (args.test_root or os.environ.get("JARVIS_TEST_ROOT", "") or "").strip()
    if args.endpoint_file and test_root_active:
        from jarvis.isolation import validate_output_path
        validate_output_path(args.endpoint_file, test_root=test_root_active)

    token = args.token or os.environ.get("JARVIS_INFERENCE_TOKEN") or secrets.token_hex(16)
    manager = ModelManager(cfg.paths.models, cfg.paths.runtime, cfg.inference)
    try:
        httpd, port, state = serve(manager, args.port, token)
    except OSError as e:
        # 端口被占时要明确退出，让 supervisor 知道"这个端口不行，换一个"。
        # 不处理的话退出码也是 1，但日志里只有一段 traceback，
        # 看不出到底是端口问题还是模型问题。
        print(f"  [错误] 无法监听端口 {args.port}：{e}", flush=True)
        print(f"         端口可能已被占用", flush=True)
        manager.shutdown()
        return 3
    url = f"http://127.0.0.1:{port}"

    # 启动器和 Core 都靠这一行找端口。必须 flush —— 被管道接走时 stdout 是块缓冲的，
    # 不 flush 的话父进程要等到进程退出才看得到。
    print(f"JARVIS_INFERENCE_PORT={port}", flush=True)
    print(f"JARVIS_INFERENCE_URL={url}", flush=True)
    print(f"JARVIS_INFERENCE_TOKEN={token}", flush=True)

    if args.endpoint_file:
        _write_endpoint(Path(args.endpoint_file), url, token, port)

    print("=" * 62)
    print(f"  JARVIS INFERENCE {__version__}  ·  127.0.0.1:{port}")
    print("=" * 62)
    st = manager.status()
    print(f"  后端     : {st['backend']}  ({st['detail']})")
    print(f"  模型目录 : {cfg.paths.models}  ({len(st['models'])} 个)")
    roles = st.get("roles") or []
    if roles:
        print(f"  模型角色 : {' / '.join(roles)}")
    for item in (st.get("registry") or []):
        mark = "" if item.get("found") else "  [文件没找到]"
        print(f"             · {item['name']:<22} {'/'.join(item['roles'])}{mark}")

    if not args.no_model and cfg.inference.startup_load and st["models"]:
        print("  正在加载模型（后台，服务已可用）…", flush=True)
        load_async(manager, state)
    print("=" * 62)

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.shutdown()
        manager.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
