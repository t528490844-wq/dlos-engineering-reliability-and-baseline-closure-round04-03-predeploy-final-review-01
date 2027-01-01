"""推理网关：把"模型在哪"收成一个接口。

设计约束 D-2 要求 **Core 不加载大模型**。但拆进程这件事不能一步到位 ——
出问题的时候必须能退回单进程跑（比如调试、或者机器上只有一份模型）。
所以这里把"模型在哪"抽象成一个接口，两种实现对上层完全等价：

    LocalGateway   进程内直接持有 ModelManager（v0.9 及之前的形态）
    RemoteGateway  通过回环 HTTP 访问独立的 Inference 进程（v0.11 起）

上层（`jarvis/server/app.py`）只认 `status / scan / load / shutdown / engine`
这五个成员，换实现不改一行。这是"拆分前后行为一致"能成立的前提。

一条硬规矩：**RemoteGateway 的任何方法都不许抛异常给界面**。
推理服务挂了，界面要显示"推理离线"，而不是整页 500 ——
所以这里的每个网络调用都有超时、都吞异常、都留 `last_error` 给人看。
真正需要"抛"的地方只有一个：`chat()` 拿不到结果时抛 `BackendError`，
因为那是"这一轮对话没法继续"，得让 Brain 走它自己的降级分支。
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterator

from ..contracts import Caps, Chunk, Engine, stream_from_text
from .backends import BackendError
from .pool import ModelPool, _LazyEngine

# 离线时 status() 的形状必须和 ModelManager.status() 完全一致，
# 否则界面在"在线/离线"之间切换时会少几个字段、渲染出 undefined。
OFFLINE_STATUS = {
    "backend": "offline",
    "ready": False,
    "detail": "推理服务离线",
    "model_path": "",
    "model_name": "",
    "n_ctx": 0,
    "n_gpu_layers": 0,
    "models": [],
    "candidates": [],
}


class LocalGateway:
    """单进程模式：Core 自己管模型。

    内部是 `ModelPool` 而不是 `ModelManager`。两者在"只有一个模型"时行为完全一样，
    但池子能接注册表 —— 这样单进程模式也支持多模型派单，不必逼用户为了用
    code 模型去起三个进程。
    """

    mode = "local"

    def __init__(self, models_dir: Path, runtime_dir: Path, cfg=None) -> None:
        self._pool = ModelPool(models_dir, runtime_dir, cfg)

    @property
    def engine(self) -> Engine:
        return self._pool.engine

    def engine_for(self, role: str = "chat") -> Engine:
        return self._pool.engine_for(role)

    def lazy_engine_for(self, role: str = "chat") -> Engine:
        """某个角色的**惰性**句柄：拿到手不加载，第一次 `complete()` 才加载。

        `engine_for()` 是"现在就装上"（几十秒），只该在真要生成时调。
        而 `build_state()` 里给提纯管道配引擎这件事，发生在启动路径上 ——
        用 `engine_for("extract")` 会让**每次启动都加载一遍模型**，
        哪怕用户今天只打字不说话。这个坑是加了 extract 角色之后才出现的：
        以前 `spec_for("extract")` 返回 None，直接给 NullEngine，什么都没发生。
        """
        return _LazyEngine(self._pool, role)

    def status(self) -> dict:
        return self._pool.status()

    def scan(self) -> list[dict]:
        return self._pool.scan()

    def load(self, model_path: str | Path | None = None, role: str = "chat") -> dict:
        return self._pool.load(model_path, role=role)

    def shutdown(self) -> None:
        self._pool.shutdown()

    def alive(self) -> bool:
        return True

    def url(self) -> str:
        return ""

    def endpoint(self) -> dict:
        # 键必须和 RemoteGateway.endpoint() 完全一致：界面在两种模式之间
        # 切换时按同一套字段渲染，少一个就是一行 undefined。
        st = self._pool.status()
        return {"mode": "local", "url": "", "reachable": True,
                "ready": bool(st.get("ready")), "loading": False, "error": "",
                # 写错的角色名（v0.24）。它不会变（除非改配置重启），
                # 所以放在状态里成本很低 —— 但少了它，"我配的 extract 为什么
                # 没生效"这个问题就只能靠翻启动日志，而日志会被滚掉。
                "unknown_roles": st.get("unknown_roles") or []}


class RemoteGateway:
    """分离模式：Core 只经回环 HTTP 问 Inference。

    `endpoint_file` 是给"推理进程重启后换了端口"准备的：supervisor 每次重启
    都会把新的 url/token 写进去，这里健康检查失败时顺手重读一次。
    没有它的话，推理进程一崩、端口一变，Core 就永远连不上了。
    """

    mode = "remote"

    def __init__(self, url: str, token: str = "", *, endpoint_file: str | Path | None = None,
                 timeout: float = 180.0, health_timeout: float = 0.8,
                 health_ttl: float = 1.5) -> None:
        self._url = url.rstrip("/")
        self._token = token
        self._endpoint_file = Path(endpoint_file) if endpoint_file else None
        self._timeout = float(timeout)
        self._health_timeout = float(health_timeout)
        self._health_ttl = float(health_ttl)
        self._engine = RemoteEngine(self)
        self._lock = threading.Lock()
        self._health: dict = {}
        self._health_at = 0.0
        self._status: dict = {}
        self._status_at = 0.0
        self.last_error = ""

    # -------------------------------------------------------------- 基础
    @property
    def engine(self) -> Engine:
        return self._engine

    def url(self) -> str:
        return self._url

    def endpoint(self) -> dict:
        h = self.health()
        return {
            "mode": "remote",
            "url": self._url,
            "reachable": bool(h.get("ok")),
            "ready": bool(h.get("ready")),
            "loading": bool(h.get("loading")),
            "error": "" if h.get("ok") else (self.last_error or "未响应"),
            # 注册表在**推理进程**那边，所以这里只能转发它的说法。
            # 推理进程没升级时拿不到这个键 → 空列表，界面显示"没有异常"，
            # 而实际情况是"不知道" —— 这个差别不值得为它加一个三态字段，
            # 因为启动日志里仍然会打印（Core 侧也能自己读配置）。
            "unknown_roles": (self._status.get("unknown_roles") or [])
            if h.get("ok") else [],
        }

    def _headers(self) -> dict:
        h = {"Accept": "application/json"}
        if self._token:
            h["X-Jarvis-Inference"] = self._token
        return h

    def _request(self, path: str, body: dict | None = None, *,
                 timeout: float | None = None) -> dict | None:
        """发一个请求。失败一律返回 None，并把原因记在 last_error。"""
        data = None
        headers = self._headers()
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self._url + path, data=data, headers=headers,
                                     method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout or self._timeout) as r:
                raw = r.read().decode("utf-8")
            self.last_error = ""
            return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            # 4xx/5xx 也得把服务端说的话读出来，否则只剩一句 "HTTP 500"
            try:
                payload = json.loads(e.read().decode("utf-8") or "{}")
            except Exception:
                payload = {}
            self.last_error = str(payload.get("error") or f"HTTP {e.code}")
            return payload or None
        except (urllib.error.URLError, OSError, ValueError) as e:
            self.last_error = f"{type(e).__name__}: {e}"
            self._on_unreachable()
            return None

    def _on_unreachable(self) -> None:
        """连不上时做的两件事：让缓存立刻失效、顺手重读端点文件。"""
        with self._lock:
            self._health_at = 0.0
            self._status_at = 0.0
        self._reload_endpoint()

    def _reload_endpoint(self) -> None:
        if self._endpoint_file is None:
            return
        try:
            data = json.loads(self._endpoint_file.read_text(encoding="utf-8"))
        except Exception:
            return
        url = str(data.get("url") or "").rstrip("/")
        if url and url != self._url:
            self._url = url
        token = str(data.get("token") or "")
        if token:
            self._token = token

    # -------------------------------------------------------------- 健康
    def health(self, force: bool = False) -> dict:
        now = time.monotonic()
        with self._lock:
            if not force and self._health_at and now - self._health_at < self._health_ttl:
                return self._health
        data = self._request("/health", timeout=self._health_timeout)
        with self._lock:
            # 失败也要记时间：否则一个死掉的服务会让每次界面刷新都卡满超时
            self._health = data if isinstance(data, dict) else {}
            self._health_at = time.monotonic()
        return self._health

    def alive(self) -> bool:
        return bool(self.health().get("ok"))

    def caps(self) -> Caps:
        c = self.health().get("caps") or {}
        if not c:
            # 离线时给一个"什么都没有"的能力声明，和 NullEngine 一致。
            # 上层据此降级，而不是假设能然后炸掉。
            # roles 必须显式清空：Caps 的默认值是 {"chat"}，漏掉就等于
            # 离线了还宣称"我能聊天"，路由层会先派单、再在 complete() 上撞墙。
            return Caps(ctx=0, modalities=frozenset(), roles=frozenset(),
                        devices=0, max_batch=0, model="")
        return Caps(
            ctx=int(c.get("ctx") or 0),
            modalities=frozenset(c.get("modalities") or ["text"]),
            roles=frozenset(c.get("roles") or ["chat"]),
            devices=int(c.get("devices") or 1),
            max_batch=int(c.get("max_batch") or 1),
            model=str(c.get("model") or ""),
        )

    # -------------------------------------------------------------- 状态
    def status(self) -> dict:
        h = self.health()
        if not h.get("ok"):
            st = dict(OFFLINE_STATUS)
            st["detail"] = self.last_error or "推理服务未响应"
            st["models"] = list(self._status.get("models") or [])
            st["candidates"] = list(self._status.get("candidates") or [])
            return st

        now = time.monotonic()
        with self._lock:
            fresh = self._status_at and now - self._status_at < 2.0
            cached = dict(self._status)
        if fresh and cached:
            return cached

        data = self._request("/status", timeout=4)
        if isinstance(data, dict) and data.get("backend"):
            with self._lock:
                self._status = data
                self._status_at = time.monotonic()
            return data
        # /status 挂了但 /health 还活着：给一个够用的摘要，别让界面空掉
        st = dict(OFFLINE_STATUS)
        st.update({
            "backend": str(h.get("backend") or "remote"),
            "ready": bool(h.get("ready")),
            "detail": str(h.get("detail") or "推理服务状态读取失败"),
            "model_name": str(h.get("model") or ""),
            "models": list(self._status.get("models") or []),
        })
        return st

    def scan(self) -> list[dict]:
        return list(self.status().get("models") or [])

    def load(self, model_path: str | Path | None = None) -> dict:
        data = self._request("/v1/load", {"path": str(model_path or "")},
                             timeout=self._timeout)
        if data is None:
            raise BackendError(f"推理服务离线：{self.last_error or self._url}")
        if data.get("error"):
            raise BackendError(str(data["error"]))
        with self._lock:
            self._status_at = 0.0
        return self.status()

    def shutdown(self) -> None:
        """尽力而为：通知推理进程收摊。它本来也归 supervisor 管。"""
        self._request("/v1/shutdown", {}, timeout=3)

    # -------------------------------------------------------------- 推理
    def chat(self, messages: list[dict], max_tokens: int = 512,
             role: str = "chat") -> str:
        data = self._request("/v1/chat",
                             {"messages": messages, "max_tokens": max_tokens,
                              "role": role},
                             timeout=self._timeout)
        if data is None:
            raise BackendError(f"推理服务离线：{self.last_error or self._url}")
        if data.get("error"):
            raise BackendError(str(data["error"]))
        return str(data.get("text") or "")

    def engine_for(self, role: str = "chat") -> Engine:
        """远程模式下派单是把角色带给服务端，客户端不做任何调度 ——
        真正"谁在显存里"只有 Inference 进程知道。"""
        return RemoteEngine(self, role)


class RemoteEngine:
    """把 RemoteGateway 适配成 `contracts.Engine`。

    上层（Brain / Router）只认 Engine，不知道对面是进程内还是另一个进程。
    这正是契约 B 存在的理由：换 llama.cpp → vLLM → 双卡，改的是适配器。

    `role` 是 A3 加的：一个 RemoteEngine 实例代表"某个角色的引擎"，
    就像 LocalGateway 的 `engine_for(role)` 返回池里对应实例的引擎。
    契约 B 的四个方法签名一个都没动。
    """

    name = "remote"

    def __init__(self, gateway: RemoteGateway, role: str = "chat") -> None:
        self._gw = gateway
        self.role = role

    @property
    def caps(self) -> Caps:
        return self._gw.caps()

    def ready(self) -> bool:
        return self._gw.alive()

    def complete(self, messages: list[dict], *, max_tokens: int = 512,
                 task_id: str = "", call_id: str = "",
                 metadata: dict | None = None) -> str:
        # 三个可选字段暂不下传：推理进程的 /chat 还没有对应字段。
        # 等那边加了，这里就是唯一要改的地方 —— 这正是把它们收在网关的原因。
        return self._gw.chat(messages, max_tokens=max_tokens, role=self.role)

    def stream(self, messages: list[dict], *, max_tokens: int = 512,
               task_id: str = "", call_id: str = "",
               metadata: dict | None = None) -> Iterator[Chunk]:
        # 推理服务暂时只提供整块返回。流式的价值在语音（首字延迟），
        # 等 D3 接上 ASR 时再在服务端做 SSE，这里先退化成"一次性吐完"。
        return stream_from_text(self.complete(
            messages, max_tokens=max_tokens,
            task_id=task_id, call_id=call_id, metadata=metadata))


def make_gateway(cfg, *, inference_url: str = "", token: str = "",
                 endpoint_file: str | Path | None = None):
    """按配置和命令行参数决定用哪种网关。

    优先级：显式 URL > 端点文件 > 配置里的 [process].split > 单进程。
    这样三种用法都成立：`python app.py`（单进程）、
    `python core_main.py --inference URL`（手动指定）、
    supervisor 托管（读端点文件）。
    """
    url = (inference_url or "").strip()
    if not url and endpoint_file:
        try:
            data = json.loads(Path(endpoint_file).read_text(encoding="utf-8"))
            url = str(data.get("url") or "")
            token = token or str(data.get("token") or "")
        except Exception:
            url = ""
    if url:
        return RemoteGateway(url, token, endpoint_file=endpoint_file)
    return LocalGateway(cfg.paths.models, cfg.paths.runtime, cfg.inference)
