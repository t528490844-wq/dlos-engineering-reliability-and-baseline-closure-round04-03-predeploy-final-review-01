"""Inference 进程的服务端：一个回环 HTTP 服务，托管所有模型。

为什么是"一个进程管所有模型"而不是"一个进程跑所有模型"：
llama.cpp 一个实例只能跑一个模型，所以这个进程实际是
**一个网关 + N 个后端子进程**。对 Core 而言它只有一个地址，
内部怎么摆是它自己的事（这也是 D-3 的落法）。

接口只有六个，全部走 JSON，全部要求令牌：

    GET  /health        活着吗？模型好了吗？能力是什么？
    GET  /status        完整状态（含模型列表）
    GET  /models        模型目录里有什么
    POST /v1/chat       {messages, max_tokens} -> {text}
    POST /v1/load       {path} -> 状态
    POST /v1/shutdown   收摊

**令牌是必须的**。这个端口只监听 127.0.0.1，但本机上的任何进程都能连；
更麻烦的是浏览器：网页可以 POST 到 127.0.0.1（简单的 text/plain 请求没有预检），
不校验的话，随便一个网页就能让 Jarvis 加载一个指定路径的模型把内存吃光，
或者直接把推理服务关掉。令牌由 supervisor 生成，只经环境变量传给两个子进程。
"""

from __future__ import annotations

import json
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .. import __version__
from ..contracts import Caps
from ..net import LoopbackServer
from .backends import BackendError, ModelManager

MAX_BODY = 8 * 1024 * 1024


class _State:
    """进程内的一次性状态：谁在加载、上次失败为什么。"""

    def __init__(self) -> None:
        self.loading = False
        self.load_error = ""
        self.loaded_at = 0.0
        self.started_at = time.time()
        self.lock = threading.Lock()


def _caps_dict(caps: Caps) -> dict:
    return caps.as_dict()


class InferenceHandler(BaseHTTPRequestHandler):
    server_version = f"Jarvis-Inference/{__version__}"
    manager: ModelManager
    token: str
    state: _State

    def log_message(self, fmt, *args):    # 静默：推理请求很频繁，日志会被刷爆
        pass

    # -------------------------------------------------------------- 基础
    def _send(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _err(self, msg: str, code: int = 400) -> None:
        self._send(code, {"error": msg})

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n or n > MAX_BODY:
            return {}
        try:
            data = json.loads(self.rfile.read(n).decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _authed(self) -> bool:
        if not self.token:
            return True
        return (self.headers.get("X-Jarvis-Inference") or "") == self.token

    # -------------------------------------------------------------- GET
    def do_GET(self):
        if not self._authed():
            return self._err("令牌不正确", 401)
        path = self.path.split("?")[0]
        if path == "/health":
            return self._send(200, self._health())
        if path == "/status":
            return self._send(200, self._status())
        if path == "/models":
            return self._send(200, {"models": self.manager.scan()})
        return self._err("not found", 404)

    def do_POST(self):
        if not self._authed():
            return self._err("令牌不正确", 401)
        path = self.path.split("?")[0]
        body = self._body()
        try:
            if path == "/v1/chat":
                return self._chat(body)
            if path == "/v1/load":
                return self._load(body)
            if path == "/v1/shutdown":
                self._send(200, {"ok": True})
                threading.Thread(target=self._stop_soon, daemon=True).start()
                return
            return self._err("not found", 404)
        except BackendError as e:
            return self._send(200, {"error": str(e)})
        except Exception as e:
            traceback.print_exc()
            return self._send(200, {"error": f"{type(e).__name__}: {e}"})

    # -------------------------------------------------------------- 实现
    def _health(self) -> dict:
        st = self.manager.status()
        with self.state.lock:
            loading = self.state.loading
            load_error = self.state.load_error
        return {
            "ok": True,
            "ready": bool(st.get("ready")),
            "loading": loading,
            "backend": st.get("backend"),
            "model": st.get("model_name") or "",
            "detail": st.get("detail") or "",
            "load_error": load_error,
            # 用 manager.caps 而不是 engine.caps：多实例时前者是角色并集，
            # 后者只是默认角色那个引擎的声明。路由层问的是"你能不能"。
            "caps": _caps_dict(self.manager.caps),
            "roles": list(st.get("roles") or []),
            "version": __version__,
            "uptime_s": int(time.time() - self.state.started_at),
        }

    def _status(self) -> dict:
        st = self.manager.status()
        with self.state.lock:
            st["loading"] = self.state.loading
            st["load_error"] = self.state.load_error
        st["version"] = __version__
        st["uptime_s"] = int(time.time() - self.state.started_at)
        return st

    def _chat(self, body: dict) -> None:
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return self._err("messages 必须是非空数组")
        max_tokens = int(body.get("max_tokens") or 512)
        # role 决定派给哪个模型。缺省 chat —— 老的调用方不用改。
        role = str(body.get("role") or "chat")
        text = self.manager.generate(messages, max_tokens=max_tokens, role=role)
        if text is None:
            return self._send(200, {"error": f"没有可用的 {role} 角色模型"})
        self._send(200, {"text": text, "role": role})

    def _load(self, body: dict) -> None:
        path = str(body.get("path") or "").strip() or None
        role = str(body.get("role") or "chat")
        with self.state.lock:
            if self.state.loading:
                return self._send(200, {"error": "正在加载模型，请稍候"})
            self.state.loading = True
            self.state.load_error = ""
        try:
            st = self.manager.load(path, role=role)
            with self.state.lock:
                self.state.loaded_at = time.time()
            self._send(200, {"ok": True, "status": st})
        except BackendError as e:
            with self.state.lock:
                self.state.load_error = str(e)
            self._send(200, {"error": str(e)})
        finally:
            with self.state.lock:
                self.state.loading = False

    def _stop_soon(self) -> None:
        time.sleep(0.3)
        try:
            self.server.shutdown()
        except Exception:
            pass


def serve(manager: ModelManager, port: int = 0, token: str = ""
          ) -> tuple[ThreadingHTTPServer, int, _State]:
    """起服务。返回 (httpd, 实际端口, 共享状态)。

    状态对象要一起交出去：调用方用它触发后台加载、也用它读"加载到哪一步了"。
    之前想把它挂在 manager 上（用 id() 做键），那是自己给自己找麻烦 ——
    两个状态源必然对不上，界面上就会看到"正在加载"永远不结束。
    """
    state = _State()
    handler = type("BoundInferenceHandler", (InferenceHandler,), {
        "manager": manager, "token": token, "state": state,
    })
    httpd = LoopbackServer(("127.0.0.1", port), handler)
    httpd.daemon_threads = True
    return httpd, httpd.server_address[1], state


def load_async(manager: ModelManager, state: _State,
               path: str | None = None) -> threading.Thread:
    """后台加载模型。

    为什么不阻塞启动：模型加载要几十秒（实测 8B 冷启动 33 秒），
    这段时间 /health 必须能回话 —— 否则 Core 会以为推理服务没起来，
    用户看到的是"离线"，而实际上它只是在读 5GB 的权重。
    界面据此显示"推理恢复中（加载模型）"，这才是真实情况。
    """
    def run() -> None:
        try:
            manager.load(path)
            with state.lock:
                state.loaded_at = time.time()
                state.load_error = ""
        except Exception as e:
            with state.lock:
                state.load_error = f"{type(e).__name__}: {e}"
        finally:
            with state.lock:
                state.loading = False

    with state.lock:
        state.loading = True
        state.load_error = ""
    t = threading.Thread(target=run, name="inference-load", daemon=True)
    t.start()
    return t
