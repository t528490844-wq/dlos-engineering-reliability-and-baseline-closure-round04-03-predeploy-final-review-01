"""模型池：一个角色一个实例，显存不够就按 LRU 卸。

它解决的问题很具体：16GB 卡上，chat 模型（27B Q4，约 16GB）和 code 模型
（7B Q4，约 4.5GB）装不进同一张卡。但用户不需要它们同时在线 —— 他这一分钟
在聊天，下一分钟在写代码。所以策略是"按需加载 + 卸最久没用的那个"。

三层结构：

    ModelRegistry   配置说"哪些模型、各管哪些角色"（静态事实）
    ModelPool       运行时"现在谁在显存里"（动态状态）
    ModelManager    一个实例的后端、加载、生成（v0.11 就有的那层）

**为什么不让 ModelPool 直接继承 ModelManager**：两者语义不同。ModelManager
的 `load()` 是"把这个模型装上"，Pool 的 `load(role)` 是"把这个角色变成可用，
必要时先腾地方"。混在一起之后，`load()` 到底卸不卸别人就说不清了 ——
而"卸谁"正是这一层唯一值得存在的理由。

一条硬规矩：**`engine_for()` 会加载，`status()` / `caps` 不会。**
界面每 4 秒刷一次状态，如果查状态就触发加载，那用户还没下指令，
模型已经被装上又卸下好几轮了。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

from ..contracts import Caps, Engine, NullEngine
from .backends import BackendError, ModelManager
from .registry import DEFAULT_ROLE, ModelRegistry, ModelSpec


@dataclass
class _Slot:
    """一个已经装进显存（或者说，已经被 load 过）的实例。"""

    spec: ModelSpec
    manager: ModelManager
    last_used: float = field(default_factory=time.monotonic)

    def touch(self) -> None:
        self.last_used = time.monotonic()

    @property
    def engine(self) -> Engine:
        return self.manager.engine


class _LazyEngine:
    """不加载模型的 Engine 句柄。真正 `complete()` 时才去池里取实例。

    为什么必须有这一层：`build_state()` 在启动时就会读 `gateway.engine`，
    它只是想拿个句柄。如果那个属性触发加载，启动就变成"不管 startup_load
    配的什么，一律加载模型" —— 而且是在配置检查之前，加载失败整个程序起不来。
    v0.11 的 `ModelManager.engine` 是个纯适配器，没有副作用，这里必须保持一样。

    `caps` 也是廉价的：它回答的是"池子里配了什么"，不是"现在装了什么"。
    """

    name = "pool"

    def __init__(self, pool: "ModelPool", role: str = "") -> None:
        self._pool = pool
        # 空 = 默认角色。指定之后 `complete()` 走 `engine_for(role)`，
        # 于是"提纯用的引擎"和"对话用的引擎"可以不是同一个模型 ——
        # 而现在它们恰好是同一个，池子会把第二次请求路由到已加载的那个。
        self._role = role or ""

    @property
    def caps(self) -> Caps:
        return self._pool.caps

    def ready(self) -> bool:
        if self._role:
            # 指定了角色时，"ready" 回答的是**有没有模型能干这件事**，
            # 不是"现在装没装"。惰性句柄第一次 complete() 会去装，
            # 这时候报 false 会让上层误判成"这个功能没配"，
            # 于是提纯永远只走规则那一段。
            return self._pool.has_role(self._role)
        return self._pool.ready()

    def complete(self, messages: list[dict], *, max_tokens: int = 512,
                 task_id: str = "", call_id: str = "",
                 metadata: dict | None = None) -> str:
        # 三个可选字段收下不用：池子选谁、跑多久，都和"这是哪一次调用"无关。
        # 但签名必须收 —— 见 contracts.Engine 的注释。
        if self._role:
            return self._pool.generate(messages, max_tokens=max_tokens,
                                       role=self._role) or ""
        return self._pool.generate(messages, max_tokens=max_tokens) or ""

    def stream(self, messages: list[dict], *, max_tokens: int = 512,
               task_id: str = "", call_id: str = "",
               metadata: dict | None = None):
        from ..contracts import stream_from_text
        return stream_from_text(self.complete(
            messages, max_tokens=max_tokens,
            task_id=task_id, call_id=call_id, metadata=metadata))


class ModelPool:
    """按角色派单的模型池。

    `manager_factory` 是给测试用的注入口：真加载要几十秒、还要几个 gguf，
    但"派单 / LRU / 并集 caps"这些逻辑跟权重没关系。
    """

    def __init__(self, models_dir: Path, runtime_dir: Path, cfg=None, *,
                 registry: ModelRegistry | None = None,
                 max_loaded: int | None = None,
                 manager_factory: Callable[[ModelSpec], ModelManager] | None = None) -> None:
        self.models_dir = Path(models_dir)
        self.runtime_dir = Path(runtime_dir)
        self._cfg = cfg
        self.default_ctx = int(getattr(cfg, "n_ctx", 4096))
        self.default_layers = int(getattr(cfg, "n_gpu_layers", 99))
        self.auto_model = str(getattr(cfg, "auto_model", "") or "")
        self.max_loaded = max(1, int(
            max_loaded if max_loaded is not None
            else getattr(cfg, "max_loaded", 1)))

        self.registry = registry or ModelRegistry(
            self.models_dir, getattr(cfg, "models", []),
            default_n_ctx=self.default_ctx, default_n_gpu_layers=self.default_layers)

        self._factory = manager_factory or self._default_factory
        self._loaded: dict[str, _Slot] = {}          # spec.name -> slot
        self._lock = threading.RLock()
        self._lazy: _LazyEngine | None = None
        self._auto_cache: ModelSpec | None = None
        self._auto_done = False
        # 空壳 manager 只用来探测"哪个后端能用"和拿候选列表，不加载模型。
        # 不这么做的话，Pool 得把后端的探测逻辑再抄一遍 —— 抄的那份迟早和真的不一致。
        self._probe: ModelManager | None = None
        if manager_factory is None:
            self._probe = ModelManager(self.models_dir, self.runtime_dir, cfg)

    # -------------------------------------------------------------- 构造
    def _default_factory(self, spec: ModelSpec) -> ModelManager:
        # 每个实例带自己的 n_ctx / n_gpu_layers：注册表里逐模型覆盖，
        # 全局配置只是默认值。7B 代码模型开 16K 就够，没必要跟着 27B 开 32K。
        local = SimpleNamespace(
            n_ctx=spec.n_ctx,
            n_gpu_layers=spec.n_gpu_layers,
            threads=int(getattr(self._cfg, "threads", 0)),
            temperature=float(getattr(self._cfg, "temperature", 0.2)),
            auto_model=Path(spec.path).name if spec.path else "",
            startup_load=bool(getattr(self._cfg, "startup_load", True)),
        )
        return ModelManager(self.models_dir, self.runtime_dir, local)

    # -------------------------------------------------------------- 注册表
    def _auto_spec(self) -> ModelSpec | None:
        """没配注册表时的退化：models 目录里排序第一个（或 auto_model 命中的），角色 chat。

        这就是 v0.11 的行为，一个字都没变 —— 老配置不改也能跑。
        结果缓存住：`status()` 会间接调到这里，而界面每 4 秒刷一次状态，
        每次去 rglob 一遍模型目录是没必要的 IO。
        """
        if self._auto_done:
            return self._auto_cache
        self._auto_done = True
        if self.registry.specs:
            return None                    # 配了清单就走清单，不做两套逻辑
        try:
            files = sorted(self.models_dir.rglob("*.gguf"))
        except OSError:
            files = []
        if not files:
            return None
        pick = files[0]
        if self.auto_model:
            key = self.auto_model.lower()
            for p in files:
                if key in p.name.lower():
                    pick = p
                    break
        self._auto_cache = ModelSpec(
            name=pick.name, match=pick.name, roles=(DEFAULT_ROLE,),
            n_ctx=self.default_ctx, n_gpu_layers=self.default_layers,
            path=str(pick))
        return self._auto_cache

    def effective_roles(self) -> list[str]:
        """这个池实际能派的角色。

        注意退化模式：注册表是空的，但磁盘上有一个模型 —— 那也算"能聊天"。
        直接读 `registry.roles` 会得到空列表，界面就会显示"没有可用角色"，
        而实际上模型就在那儿，只是还没加载。这种不一致最容易被当成 bug 报上来。
        """
        roles = list(self.registry.roles)
        if roles:
            return roles
        return [DEFAULT_ROLE] if self.spec_for(DEFAULT_ROLE) is not None else []

    def spec_for(self, role: str = DEFAULT_ROLE) -> ModelSpec | None:
        spec = self.registry.for_role(role)
        if spec is not None:
            return spec
        if self.registry.specs:
            return None                    # 配了清单，但没有这个角色
        auto = self._auto_spec()
        # 退化模式只有一个模型、只有 chat 角色。要 code 就该说"没有"，
        # 而不是把 chat 模型硬当成 code 模型用 —— 那会悄悄给出错误质量的输出。
        if auto is not None and str(role or DEFAULT_ROLE) == DEFAULT_ROLE:
            return auto
        return None

    def has_role(self, role: str) -> bool:
        """有没有一个**文件真的在磁盘上**的模型能干这个角色。

        `spec_for()` 只回答"配置里写了没"，`found` 才是"文件在不在"。
        两个都查是因为上层要拿它决定"这个功能算不算可用" ——
        配了但文件被删，算不可用（会退化成规则提取，并留下 last_error）。
        """
        with self._lock:
            spec = self.spec_for(role)
            return bool(spec is not None and spec.found)

    # -------------------------------------------------------------- 加载
    def _ensure_room(self, keep: str = "") -> None:
        """腾地方：卸掉最久没用的，直到装得下新的。

        `keep` 是"别卸它"（正要装的那个）。不排除的话，max_loaded=1 时
        会把刚装上的自己卸掉，然后死循环。
        """
        while len(self._loaded) >= self.max_loaded:
            candidates = [(n, s) for n, s in self._loaded.items() if n != keep]
            if not candidates:
                return
            victim_name, _ = min(candidates, key=lambda kv: kv[1].last_used)
            self._unload(victim_name)

    def _unload(self, name: str) -> None:
        slot = self._loaded.pop(name, None)
        if slot is None:
            return
        try:
            slot.manager.shutdown()
        except Exception:
            # 卸载失败不该让整个池子瘫掉：显存可能没释放干净，
            # 但至少状态上它已经不在了，下次会重新加载。
            pass

    def _load(self, spec: ModelSpec) -> _Slot:
        if not spec.found:
            raise BackendError(
                f"模型 {spec.name} 配置了但磁盘上没有对应文件"
                f"（按 {spec.match!r} 在 {self.models_dir} 下找不到）")
        mgr = self._factory(spec)
        mgr.load(spec.path)
        slot = _Slot(spec=spec, manager=mgr)
        self._loaded[spec.name] = slot
        return slot

    def engine_for(self, role: str = DEFAULT_ROLE) -> Engine:
        """拿到某个角色的引擎。没装就装，装不下就先卸。

        注意：**会加载模型**，是慢操作（几十秒）。只该在真的要生成时调。
        """
        with self._lock:
            spec = self.spec_for(role)
            if spec is None:
                return NullEngine()
            slot = self._loaded.get(spec.name)
            if slot is None:
                self._ensure_room(keep=spec.name)
                slot = self._load(spec)
            slot.touch()
            return slot.engine

    @property
    def engine(self) -> Engine:
        """默认角色的**惰性**句柄。不加载模型 —— 见 `_LazyEngine` 的注释。

        要"现在就装上"用 `engine_for(role)`；要"给我个能调用的东西"用这个。
        """
        if self._lazy is None:
            self._lazy = _LazyEngine(self)
        return self._lazy

    def load(self, model_path: str | Path | None = None,
             role: str = DEFAULT_ROLE) -> dict:
        """显式加载。给 `/v1/load` 用：用户可以点名装某个文件。"""
        with self._lock:
            if model_path:
                spec = ModelSpec(name=Path(model_path).name, match=Path(model_path).name,
                                 roles=(str(role or DEFAULT_ROLE),),
                                 n_ctx=self.default_ctx,
                                 n_gpu_layers=self.default_layers,
                                 path=str(model_path))
            else:
                spec = self.spec_for(role)
                if spec is None:
                    raise BackendError(f"没有配置 {role!r} 角色的模型")
            if not spec.found and not Path(spec.path).exists():
                raise BackendError(f"模型文件不存在：{spec.path or spec.name}")
            self._ensure_room(keep=spec.name)
            slot = self._load(spec)
            slot.touch()
            return self.status()

    # -------------------------------------------------------------- 状态
    def _backend_name(self) -> str:
        if self._probe is not None:
            return self._probe.backend.name
        return self._loaded and "pool" or "none"

    def _candidates(self) -> list[dict]:
        if self._probe is not None:
            return [{"name": b.name, "available": b.available()}
                    for b in self._probe._candidates]
        return []

    def scan(self) -> list[dict]:
        active = {s.spec.path for s in self._loaded.values()}
        by_path = {s.path: s for s in self.registry.specs if s.found}
        if not by_path:
            # 退化模式（没配注册表）：自动挑中的那个文件按 chat 用。
            # 不标的话，界面会显示"这个文件没配角色"，而 status().roles 又说能 chat ——
            # 同一份状态里两个字段互相打脸，用户只能当成 bug 报上来。
            auto = self._auto_spec()
            if auto is not None:
                by_path = {auto.path: auto}
        out = []
        try:
            files = sorted(self.models_dir.rglob("*.gguf"))
        except OSError:
            files = []
        for p in files:
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            spec = by_path.get(str(p))
            out.append({
                "name": p.name,
                "path": str(p),
                "size_gb": round(size / 1024**3, 2),
                "active": str(p) in active,
                "roles": list(spec.roles) if spec else [],
            })
        return out

    @property
    def caps(self) -> Caps:
        """整个池的能力：角色是并集，ctx 取最大的那个。

        为什么是并集而不是"已加载的那些"：角色声明回答的是"你能不能干"，
        不是"现在干得了吗"。池的策略是按需加载，所以"配了 code 模型"就等于
        "能写代码"。真正干不了的时候 `engine_for` 会抛 BackendError，
        让调用方走降级 —— 那比在 caps 上说谎要清楚。
        """
        roles = tuple(self.effective_roles())
        specs = self.registry.specs
        ctx = max((s.n_ctx for s in specs), default=self.default_ctx)
        primary = self._primary()
        return Caps(
            ctx=int(ctx),
            modalities=frozenset({"text"}),
            roles=frozenset(roles),
            devices=1,
            max_batch=1,
            model=Path(primary.spec.path).name if primary and primary.spec.path else "",
        )

    def _primary(self) -> _Slot | None:
        """当前"主"实例：优先默认角色，否则最近用过的那个。"""
        for slot in self._loaded.values():
            if DEFAULT_ROLE in slot.spec.roles:
                return slot
        if not self._loaded:
            return None
        return max(self._loaded.values(), key=lambda s: s.last_used)

    def ready(self) -> bool:
        return any(s.manager.backend.status().ready for s in self._loaded.values())

    def status(self) -> dict:
        primary = self._primary()
        if primary is not None:
            st = primary.manager.status()
            backend, ready, detail = st["backend"], st["ready"], st["detail"]
            model_path = st["model_path"]
            n_ctx, layers = primary.spec.n_ctx, primary.spec.n_gpu_layers
        else:
            backend = self._backend_name()
            ready = False
            missing = self.registry.missing()
            if missing:
                detail = f"配置里的模型文件没找到：{'、'.join(missing)}"
            elif self.registry.specs:
                detail = "模型已配置，尚未加载"
            else:
                detail = "未加载模型"
            model_path = ""
            n_ctx, layers = self.default_ctx, self.default_layers

        return {
            "backend": backend,
            "ready": bool(ready),
            "detail": detail,
            "model_path": model_path,
            "model_name": Path(model_path).name if model_path else "",
            "n_ctx": n_ctx,
            "n_gpu_layers": layers,
            "models": self.scan(),
            "candidates": self._candidates(),
            # 以下三项是 A3 新增，老字段一个没动 —— 界面按老字段渲染不受影响
            "roles": self.effective_roles(),
            "registry": self.registry.as_list(),
            # 写错的角色名。**放在状态里而不是只打日志** —— 日志会被滚掉，
            # 而"我配的 extract 为什么没生效"这个问题可能在几天后才被问起。
            "unknown_roles": [{"model": n, "role": r}
                              for n, r in self.registry.unknown_roles()],
            "loaded": [{"name": s.spec.name, "roles": list(s.spec.roles),
                        "path": s.spec.path} for s in self._loaded.values()],
            "max_loaded": self.max_loaded,
        }

    # -------------------------------------------------------------- 生成
    def generate(self, messages: list[dict], max_tokens: int = 512,
                 role: str = DEFAULT_ROLE) -> str | None:
        """按角色生成。没装就装 —— 这是唯一会阻塞几十秒的路径。

        返回 None 表示"这个角色没有可用模型"（上层降级）；
        模型文件缺失 / 加载失败抛 BackendError（那是配置问题，得说出来）。
        """
        engine = self.engine_for(role)
        if engine.name == "none":
            return None
        out = engine.complete(messages, max_tokens=max_tokens)
        return out or None

    def shutdown(self) -> None:
        with self._lock:
            for name in list(self._loaded):
                self._unload(name)
        if self._probe is not None:
            try:
                self._probe.shutdown()
            except Exception:
                pass
