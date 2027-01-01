"""真实推理集成测试。

需要 runtime/llama-server.exe 和 models/*.gguf 都在位，否则自动跳过。
跑法：python tests/test_inference.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.inference.backends import BackendError, ModelManager  # noqa: E402


def main() -> int:
    mm = ModelManager(ROOT / "models", ROOT / "runtime")
    st = mm.status()
    print("推理后端状态")
    print(f"  后端    : {st['backend']}")
    print(f"  就绪    : {st['ready']}")
    print(f"  说明    : {st['detail']}")
    print(f"  候选    : {st['candidates']}")
    print(f"  模型数  : {len(st['models'])}")
    for m in st["models"]:
        print(f"    - {m['name']}  {m['size_gb']} GB")

    if not st["models"]:
        print("\n跳过：models/ 下没有 .gguf")
        return 0
    if st["backend"] == "none":
        print("\n跳过：没有可用的推理后端（先跑 tools/setup.py --runtime）")
        return 0

    print("\n加载模型（首次加载会读盘，可能 10-40 秒）…")
    t0 = time.time()
    try:
        status = mm.load()
    except BackendError as e:
        print(f"加载失败：{e}")
        return 1
    print(f"  完成，耗时 {time.time() - t0:.1f}s  →  {status['backend']} / {status['detail']}")

    print("\n生成测试")
    prompt = [{"role": "user", "content": "用一句话说明你是谁。"}]
    t0 = time.time()
    try:
        out = mm.generate(prompt, max_tokens=80)
    except BackendError as e:
        print(f"生成失败：{e}")
        mm.shutdown()
        return 1
    dt = time.time() - t0
    print(f"  耗时 {dt:.1f}s")
    print(f"  输出：{(out or '').strip()[:200]}")

    mm.shutdown()

    if not out or not out.strip():
        print("\n[FAIL] 模型返回空内容")
        return 1
    print("\n[ok] 真实推理链路打通。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
