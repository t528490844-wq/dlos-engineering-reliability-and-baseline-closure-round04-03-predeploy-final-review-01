"""真权重验证：两个模型按角色派单，max_loaded=1 时切换要真的卸掉前一个。

这不是单元测试（太慢、依赖本机有没有两个 gguf），是一次性验证脚本。
跑完就能回答："多模型派单在真显存上到底成立不成立"。
"""
import sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.config import load
from jarvis.inference.pool import ModelPool
from jarvis.inference.registry import ModelRegistry

c = load(ROOT)
print(f"模型目录 {c.paths.models}")

reg = ModelRegistry(c.paths.models, [
    {"name": "bonsai", "match": "Bonsai", "roles": ["chat"], "n_ctx": 8192},
    {"name": "qwen", "match": "Qwen3", "roles": ["code"], "n_ctx": 8192},
], default_n_ctx=c.inference.n_ctx)
print("注册表:", [(s.name, s.roles, Path(s.path).name if s.path else None) for s in reg.specs])

pool = ModelPool(c.paths.models, c.paths.runtime, c.inference,
                 registry=reg, max_loaded=1)

def show(tag):
    st = pool.status()
    print(f"  [{tag}] loaded={[x['name'] for x in st['loaded']]} "
          f"model={st['model_name'] or '-'} ready={st['ready']}")

try:
    t = time.time()
    e1 = pool.engine_for("chat")
    print(f"chat 加载 {time.time() - t:.1f}s")
    show("chat")
    out1 = e1.complete([{"role": "user", "content": "回答两个字：你好"}], max_tokens=24)
    print("  chat 输出:", repr(out1[:60]))

    t = time.time()
    e2 = pool.engine_for("code")
    print(f"code 加载 {time.time() - t:.1f}s（应当先卸掉 chat）")
    show("code")
    if [x["name"] for x in pool.status()["loaded"]] != ["qwen"]:
        print("  !! LRU 没有卸掉 chat")
    out2 = e2.complete([{"role": "user", "content": "print(1+1) 的输出是什么？"}],
                       max_tokens=24)
    print("  code 输出:", repr(out2[:60]))

    t = time.time()
    pool.engine_for("chat")
    print(f"切回 chat {time.time() - t:.1f}s")
    show("chat again")
    print("最终角色:", pool.effective_roles())
finally:
    pool.shutdown()
    print("已卸载")
