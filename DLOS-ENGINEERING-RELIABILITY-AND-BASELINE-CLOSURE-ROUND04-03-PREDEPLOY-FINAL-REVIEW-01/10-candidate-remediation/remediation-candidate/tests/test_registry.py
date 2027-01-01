"""模型注册表与多实例池（A3）。

两段：

    1. 单模型基线 —— 没配注册表时，行为和 v0.11 一模一样
    2. 多模型派单 —— 按 roles 选模型；显存只够一个时 LRU 卸载重载

第一段是这次改动的护栏：A3 要动模型管理，最容易的翻车方式是
"多模型能用了，单模型反而坏了"。所以先用现有实现把行为钉下来，
改完之后这一段必须原样通过 —— 它不是新功能的测试，是旧行为的证明。

第二段不加载真模型（一台机器上未必有两个 gguf），用可注入的假实例：
派单、LRU、并集 caps 这些逻辑跟"权重是不是真的"无关。
真权重只在 `tests/test_inference.py` 里验，那一个跑通就够了。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.contracts import Caps, Chunk, Engine  # noqa: E402
from jarvis.inference.backends import BackendError, ModelManager  # noqa: E402

ok_all = True


def check(name, cond, extra=""):
    global ok_all
    ok_all = ok_all and bool(cond)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('  ' + str(extra)) if extra else ''}")


# ============================================================ 1. 单模型基线
print("=" * 66)
print("1. 单模型基线（没配注册表时，行为必须和 v0.11 一致）")
print("=" * 66)

empty_models = Path(tempfile.mkdtemp(prefix="jarvis-empty-models-"))
runtime = Path(tempfile.mkdtemp(prefix="jarvis-empty-runtime-"))

m = ModelManager(empty_models, runtime, None)

check("空目录 scan() 返回空列表", m.scan() == [], m.scan())
check("engine 是契约 B 的 Engine（duck typing）",
      isinstance(m.engine, Engine) or hasattr(m.engine, "complete"), type(m.engine).__name__)

st = m.status()
need = {"backend", "ready", "detail", "model_path", "model_name",
        "n_ctx", "n_gpu_layers", "models", "candidates"}
check("status() 字段一个不少", need <= set(st), sorted(need - set(st)))
check("空目录时 ready 为 False", st["ready"] is False, st["ready"])
check("backend 是个非空名字（不硬编码具体后端）",
      isinstance(st["backend"], str) and bool(st["backend"]), st["backend"])
check("candidates 带 name/available",
      all({"name", "available"} <= set(c) for c in st["candidates"]),
      st["candidates"])

caps = m.engine.caps
check("caps 声明 chat 角色", caps.roles == frozenset({"chat"}), sorted(caps.roles))
check("caps 声明 text 模态", caps.modalities == frozenset({"text"}), sorted(caps.modalities))
check("caps.ctx 跟配置一致", caps.ctx == m.n_ctx, f"{caps.ctx} vs {m.n_ctx}")

check("没有模型时 engine.ready() 为 False", m.engine.ready() is False)
check("没有模型时 complete() 返回空串而不是抛异常",
      m.engine.complete([{"role": "user", "content": "hi"}]) == "")

err = ""
try:
    m.load()
except BackendError as e:
    err = str(e)
except Exception as e:                      # noqa: BLE001
    err = f"抛错类型不对：{type(e).__name__}"
check("空目录 load() 抛 BackendError 且说清原因", "没有" in err or ".gguf" in err, err)

m.shutdown()
check("shutdown() 不抛异常（没有模型也要能收摊）", True)


# ============================================================ 2. 多模型派单
print()
print("=" * 66)
print("2. 多模型派单与 LRU（假实例，不依赖真权重）")
print("=" * 66)

from types import SimpleNamespace  # noqa: E402

from jarvis.inference.pool import ModelPool  # noqa: E402
from jarvis.inference.registry import ModelRegistry  # noqa: E402


class FakeEngine:
    """只回答"我是谁"。派单对了，输出里的名字就对了。"""

    def __init__(self, name: str):
        self.name = name

    @property
    def caps(self):
        return Caps(ctx=8192, modalities=frozenset({"text"}),
                    roles=frozenset({"chat"}), devices=1, max_batch=1, model=self.name)

    def ready(self):
        return True

    def complete(self, messages, *, max_tokens=512):
        return f"[{self.name}] ok"

    def stream(self, messages, *, max_tokens=512):
        yield Chunk(delta=self.complete(messages, max_tokens=max_tokens))


class FakeManager:
    """假实例。记下 load / unload 的顺序，用来验 LRU。"""

    def __init__(self, spec, log):
        self.spec = spec
        self.log = log
        self.loaded = False
        self.engine = FakeEngine(spec.name)

    def load(self, path):
        self.loaded = True
        self.log.append(("load", self.spec.name))

    def shutdown(self):
        if self.loaded:
            self.log.append(("unload", self.spec.name))
        self.loaded = False

    @property
    def backend(self):
        loaded = self.loaded
        return SimpleNamespace(status=lambda: SimpleNamespace(ready=loaded))

    def status(self):
        return {"backend": "fake", "ready": self.loaded,
                "detail": "假实例", "model_path": self.spec.path,
                "model_name": self.spec.name, "n_ctx": self.spec.n_ctx,
                "n_gpu_layers": self.spec.n_gpu_layers, "models": [], "candidates": []}


models_dir = Path(tempfile.mkdtemp(prefix="jarvis-multi-"))
for fname in ("Bonsai-27B.gguf", "Qwen2.5-Coder-7B.gguf", "Llama-3.2-3B.gguf"):
    (models_dir / fname).write_bytes(b"")      # 只要存在，假实例不读内容

SPECS = [
    {"name": "chat", "match": "Bonsai", "roles": ["chat"], "n_ctx": 32768},
    {"name": "coder", "match": "Coder", "roles": ["code"], "n_ctx": 16384},
    {"name": "small", "match": "Llama-3.2", "roles": ["chat", "fast"], "n_ctx": 8192},
]
reg = ModelRegistry(models_dir, SPECS, default_n_ctx=4096)
check("注册表解析出三条", len(reg.specs) == 3, len(reg.specs))
check("match 落到了真实文件",
      all(s.found for s in reg.specs), [s.name for s in reg.specs if not s.found])
check("角色是并集且保序", reg.roles == ("chat", "code", "fast"), reg.roles)
check("按角色找模型", reg.for_role("code").name == "coder", reg.for_role("code"))
check("一个模型可以挂多个角色", reg.for_role("fast").name == "small",
      reg.for_role("fast"))
check("逐模型的 n_ctx 覆盖全局", reg.for_role("code").n_ctx == 16384,
      reg.for_role("code").n_ctx)

# 配了但没下载：不能崩，要能说出来
reg_missing = ModelRegistry(models_dir, [
    {"name": "vision", "match": "NoSuchModel", "roles": ["vision"]},
], default_n_ctx=4096)
check("配了但文件不存在时不崩", len(reg_missing.specs) == 1)
check("能找到 spec 但标记为未找到", not reg_missing.for_role("vision").found)
check("missing() 能报出缺哪个", reg_missing.missing() == ["vision"],
      reg_missing.missing())

# ---- 池：max_loaded = 1，切角色必须卸载
log: list[tuple[str, str]] = []
pool = ModelPool(models_dir, Path(tempfile.mkdtemp(prefix="jarvis-rt-")), None,
                 registry=reg, max_loaded=1,
                 manager_factory=lambda spec: FakeManager(spec, log))

e1 = pool.engine_for("chat")
check("chat 派到 chat 模型", e1.complete([]) == "[chat] ok", e1.complete([]))
check("装了一个", log == [("load", "chat")], log)

e2 = pool.engine_for("code")
check("code 派到 code 模型", e2.complete([]) == "[coder] ok", e2.complete([]))
check("max_loaded=1 时先卸再装",
      log[-2:] == [("unload", "chat"), ("load", "coder")], log)
check("卸载后 chat 不在池里", [s for s in pool._loaded] == ["coder"], list(pool._loaded))

e3 = pool.engine_for("chat")
check("切回 chat 又换一次（不是复用旧的）", e3.complete([]) == "[chat] ok")
check("三次切换 = 5 次装卸（load / unload+load / unload+load）",
      len(log) == 5, log)

check("不存在的角色返回 NullEngine（上层降级，不抛）",
      pool.engine_for("vision").name == "none", pool.engine_for("vision").name)
check("NullEngine 不会把已有实例挤掉", list(pool._loaded) == ["chat"], list(pool._loaded))

# ---- 池：max_loaded = 2，验 LRU 顺序
log2: list[tuple[str, str]] = []
pool2 = ModelPool(models_dir, Path(tempfile.mkdtemp(prefix="jarvis-rt2-")), None,
                  registry=reg, max_loaded=2,
                  manager_factory=lambda spec: FakeManager(spec, log2))
pool2.engine_for("chat")       # chat
pool2.engine_for("code")       # coder
check("max_loaded=2 时两个都在", sorted(pool2._loaded) == ["chat", "coder"],
      sorted(pool2._loaded))
pool2.engine_for("chat")       # 摸一下 chat，让它变成"最近用过"
pool2.engine_for("fast")       # 装 small，应该卸 coder（最久没用）
check("LRU 卸的是最久没用的那个", "coder" not in pool2._loaded and "chat" in pool2._loaded,
      sorted(pool2._loaded))
check("新模型装上了", "small" in pool2._loaded, sorted(pool2._loaded))

caps = pool2.caps
check("池的 caps 角色是并集", caps.roles == frozenset({"chat", "code", "fast"}),
      sorted(caps.roles))
check("池的 caps ctx 取最大的那个", caps.ctx == 32768, caps.ctx)

st = pool2.status()
need2 = {"backend", "ready", "detail", "model_path", "model_name",
         "n_ctx", "n_gpu_layers", "models", "candidates"}
check("status() 老字段一个没少（界面不受影响）", need2 <= set(st),
      sorted(need2 - set(st)))
check("status() 能看到角色清单", st["roles"] == ["chat", "code", "fast"], st["roles"])
check("status() 能看到谁在显存里", sorted(x["name"] for x in st["loaded"]) == ["chat", "small"],
      st["loaded"])
check("scan() 标出了已加载和角色",
      any(x["active"] and x["roles"] == ["chat"] for x in st["models"]),
      [(x["name"], x["active"], x["roles"]) for x in st["models"]])

pool2.shutdown()
check("shutdown() 把装着的都卸了", pool2._loaded == {}, pool2._loaded)
check("卸载留下了记录", log2[-1][0] == "unload", log2[-1])

# ---- 退化：没配注册表时，行为和 v0.11 一致
pool3 = ModelPool(models_dir, Path(tempfile.mkdtemp(prefix="jarvis-rt3-")), None,
                  max_loaded=1,
                  manager_factory=lambda spec: FakeManager(spec, []))
auto = pool3.spec_for("chat")
check("没配注册表时自动挑一个（排序第一个）",
      auto is not None and auto.name == "Bonsai-27B.gguf", auto and auto.name)
check("退化模式只有 chat 角色", pool3.caps.roles == frozenset({"chat"}),
      sorted(pool3.caps.roles))
check("退化模式下要 code 角色就说没有",
      pool3.engine_for("code").name == "none", pool3.engine_for("code").name)
# 还没加载任何东西，但磁盘上有模型 —— 界面必须报得出 chat。
# 报空的话，用户会以为"没有可用模型"，然后去翻配置。
check("退化模式下未加载也报得出 chat 角色",
      pool3.status()["roles"] == ["chat"], pool3.status()["roles"])
check("退化模式下 caps 也报 chat",
      pool3.caps.roles == frozenset({"chat"}), sorted(pool3.caps.roles))
pool3.shutdown()


# ---- engine 属性必须无副作用
# build_state() 在启动时就会读 gateway.engine，它只想拿个句柄。
# 如果读一下就加载模型，等于绕过 startup_load 配置、在配置检查之前就把权重读进显存 ——
# 加载失败时整个程序起不来，而且日志上看不出是"配置说不要加载"还是"加载失败了"。
log4: list[tuple[str, str]] = []
pool4 = ModelPool(models_dir, Path(tempfile.mkdtemp(prefix="jarvis-rt4-")), None,
                  registry=reg, max_loaded=1,
                  manager_factory=lambda spec: FakeManager(spec, log4))
_ = pool4.engine
_ = pool4.caps
_ = pool4.status()
check("读 engine / caps / status 都不加载模型", log4 == [], log4)
out = pool4.engine.complete([])
check("真正 complete() 时才加载", out == "[chat] ok" and len(log4) == 1,
      f"{out} / {log4}")
pool4.shutdown()

# ---- 配置文件里的写法（TOML 数组表最容易写错）
cfgdir = Path(tempfile.mkdtemp(prefix="jarvis-cfg-"))
(cfgdir / "config.toml").write_text(f"""
[paths]
root = "{cfgdir.as_posix()}"

[inference]
n_ctx = 8192
max_loaded = 2

[[inference.models]]
name = "chat"
match = "Bonsai"
roles = ["chat"]

[[inference.models]]
name = "coder"
match = "Coder"
roles = ["code", "fast"]
""", encoding="utf-8")

from jarvis.config import load as load_config  # noqa: E402

c = load_config(cfgdir)
check("配置文件里的注册表能读出来", len(c.inference.models) == 2, c.inference.models)
check("max_loaded 能读到", c.inference.max_loaded == 2, c.inference.max_loaded)
check("TOML 数组表写法正确（[[inference.models]]）",
      c.inference.models[1]["roles"] == ["code", "fast"], c.inference.models[1])

reg_cfg = ModelRegistry(models_dir, c.inference.models,
                        default_n_ctx=c.inference.n_ctx)
check("配置里的注册表能直接喂给 ModelRegistry",
      reg_cfg.roles == ("chat", "code", "fast"), reg_cfg.roles)
check("没写 n_ctx 的项沿用全局值", reg_cfg.for_role("code").n_ctx == 8192,
      reg_cfg.for_role("code").n_ctx)


print()
print("=" * 66)
print("  全部通过" if ok_all else "  有失败项")
print("=" * 66)
sys.exit(0 if ok_all else 1)
