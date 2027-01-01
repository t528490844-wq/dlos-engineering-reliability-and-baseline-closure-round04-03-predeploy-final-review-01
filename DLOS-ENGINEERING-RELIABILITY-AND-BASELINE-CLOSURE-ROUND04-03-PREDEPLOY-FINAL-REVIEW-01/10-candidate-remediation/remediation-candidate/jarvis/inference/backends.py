"""推理后端。

目标：**不依赖 LM Studio / Ollama 这类外部服务**，模型由应用自己加载。
三种后端，按优先级自动选择：

1. `llamacpp-python`  —— 进程内加载 GGUF，真正意义上的"直接接入"（最优先）
2. `llamacpp-server`  —— 应用自己托管 runtime/llama-server.exe 子进程（AMD Vulkan 走这条）
3. `none`             —— 没有模型，退化为纯规则模式

装哪个都能跑，一个都没有也能跑。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from ..contracts import Caps, Chunk, stream_from_text


class BackendError(Exception):
    pass


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class BackendStatus:
    name: str
    ready: bool
    detail: str
    model_path: str = ""

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "ready": self.ready,
            "detail": self.detail,
            "model_path": self.model_path,
        }


class BaseBackend:
    name = "base"

    def available(self) -> bool:
        return False

    def load(self, model_path: Path, n_ctx: int = 4096, n_gpu_layers: int = -1,
             threads: int = 0) -> None:
        raise BackendError("未实现")

    def generate(self, messages: list[dict], max_tokens: int = 512) -> str:
        raise BackendError("未实现")

    def unload(self) -> None:
        pass

    def status(self) -> BackendStatus:
        return BackendStatus(self.name, False, "不可用")


class LlamaCppPythonBackend(BaseBackend):
    """进程内推理。需要 `pip install llama-cpp-python`。"""

    name = "llamacpp-python"

    def __init__(self):
        self._llm = None
        self._path = ""

    def available(self) -> bool:
        try:
            import llama_cpp  # noqa: F401
        except Exception:
            return False
        return True

    def load(self, model_path: Path, n_ctx: int = 4096, n_gpu_layers: int = -1,
             threads: int = 0) -> None:
        try:
            from llama_cpp import Llama
        except Exception as e:
            raise BackendError(f"llama-cpp-python 导入失败：{e}") from e
        if self._llm is not None:
            self.unload()
        try:
            kw = {}
            if threads > 0:
                kw["n_threads"] = threads
            self._llm = Llama(
                model_path=str(model_path),
                n_ctx=n_ctx,
                n_gpu_layers=n_gpu_layers,
                verbose=False,
                **kw,
            )
        except Exception as e:
            raise BackendError(f"模型加载失败：{type(e).__name__}: {e}") from e
        self._path = str(model_path)

    def generate(self, messages: list[dict], max_tokens: int = 512) -> str:
        if self._llm is None:
            raise BackendError("模型尚未加载")
        try:
            out = self._llm.create_chat_completion(
                messages=messages, max_tokens=max_tokens, temperature=0.2,
                chat_template_kwargs={"enable_thinking": False},
            )
        except TypeError:
            out = self._llm.create_chat_completion(
                messages=messages, max_tokens=max_tokens, temperature=0.2
            )
        msg = out["choices"][0]["message"]
        text = (msg.get("content") or "").strip()
        if not text:
            text = (msg.get("reasoning_content") or "").strip()
        return text

    def unload(self) -> None:
        self._llm = None
        self._path = ""

    def status(self) -> BackendStatus:
        if not self.available():
            return BackendStatus(self.name, False, "未安装 llama-cpp-python")
        if self._llm is None:
            return BackendStatus(self.name, False, "已安装，未加载模型")
        return BackendStatus(self.name, True, "进程内推理", self._path)


class LlamaServerBackend(BaseBackend):
    """应用托管 llama-server 子进程（自带 runtime 目录即可用，支持 AMD Vulkan）。

    ## 为什么有 pid 文件

    `Popen` 句柄只在**创建它的那个进程**里有效。Core 崩一次、或者上一次
    调试脚本退出时没走 `shutdown()`，llama-server 就变成孤儿：它还活着、
    还占着 4.7GB 显存、还锁着模型文件。下一个实例启动时分配不到显存，
    立刻退出 —— 而当时的报错是"请检查模型格式"，把人往完全错的方向带
    （实测踩过：两个 432KB 的僵尸进程，报的却是模型格式问题）。

    所以启动前先读 pid 文件：
      - 进程活着 + 模型路径一致 + `/health` 通 → **直接接管**，不重新加载。
        重启 Core 省掉 28 秒的模型加载，这是顺带的好处。
      - 进程活着但模型不一致 → 杀掉它再起新的。
      - 进程已经没了 → 清掉文件，正常起。

    ## 为什么把 stderr 落盘

    以前是 `DEVNULL`。于是"立即退出"这四个字背后到底是什么，谁都看不见 ——
    显存不够、端口被占、GGUF 版本不兼容，在这行日志里长得一模一样。
    现在写进 `runtime/llama-server.log`，失败时把尾巴贴进异常消息。
    """

    name = "llamacpp-server"

    def __init__(self, runtime_dir: Path):
        self.runtime_dir = Path(runtime_dir)
        self._proc: subprocess.Popen | None = None
        self._port = 0
        self._path = ""
        self._adopted_pid = 0
        self._log = self.runtime_dir / "llama-server.log"
        self._pidfile = self.runtime_dir / "llama-server.json"

    def exe(self) -> Path | None:
        for name in ("llama-server.exe", "llama-server"):
            p = self.runtime_dir / name
            if p.exists():
                return p
        return None

    def available(self) -> bool:
        return self.exe() is not None

    # ------------------------------------------------------------ pid 文件
    @staticmethod
    def _pid_alive(pid: int) -> bool:
        """这个 pid 还活着吗，而且是 llama-server 吗。

        只查存活不够 —— pid 会被系统复用，一个无关进程占着同一个号
        会让这里误判成"模型已经加载好了"，然后去连一个根本不存在的端口。
        所以用 tasklist 连映像名一起对。
        """
        if pid <= 0:
            return False
        try:
            r = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
                capture_output=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            out = (r.stdout or b"").decode("utf-8", "replace").lower()
        except Exception:
            return False
        return "llama-server" in out

    def _read_pidfile(self) -> dict:
        try:
            return json.loads(self._pidfile.read_text("utf-8"))
        except Exception:
            return {}

    def _write_pidfile(self, pid: int) -> None:
        try:
            self._pidfile.write_text(json.dumps({
                "pid": int(pid), "port": int(self._port),
                "model": self._path, "exe": str(self.exe() or ""),
                "at": time.time(),
            }, ensure_ascii=False), "utf-8")
        except Exception:
            pass

    def _drop_pidfile(self) -> None:
        try:
            self._pidfile.unlink()
        except Exception:
            pass

    def _health(self, port: int) -> bool:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{int(port)}/health", timeout=2
            ) as r:
                return r.status == 200
        except Exception:
            return False

    def _log_tail(self, n: int = 900) -> str:
        try:
            raw = self._log.read_bytes()[-n * 3:]
            text = raw.decode("utf-8", "replace")
            # 只留最后几行非空行，中间那些进度条没信息量
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            return " | ".join(lines[-6:])[:n]
        except Exception:
            return ""

    def _reap_stale(self) -> None:
        """处理上一次留下的进程。三种情况，见类文档。"""
        info = self._read_pidfile()
        pid = int(info.get("pid") or 0)
        if not pid:
            return
        # 自己句柄里的那个不用管（同一个进程内重复 load 的情况）
        if self._proc is not None and pid == self._proc.pid:
            return
        if not self._pid_alive(pid):
            self._drop_pidfile()
            return
        # 活着：模型一致且健康就接管
        same = str(info.get("model") or "") == self._path
        port = int(info.get("port") or 0)
        if same and port and self._health(port):
            self._adopted_pid = pid
            self._port = port
            print(f"  [推理] 接管已在运行的 llama-server（pid {pid}，端口 {port}）")
            return
        # 模型不一致或者它已经僵了：杀掉重来
        print(f"  [推理] 清理上一次残留的 llama-server（pid {pid}）")
        try:
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)], capture_output=True, timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
        # 等它真的退掉 —— 不等的话新的那个还是分配不到显存
        for _ in range(20):
            if not self._pid_alive(pid):
                break
            time.sleep(0.5)
        self._drop_pidfile()

    # ------------------------------------------------------------ 加载
    def load(self, model_path: Path, n_ctx: int = 4096, n_gpu_layers: int = -1,
             threads: int = 0) -> None:
        exe = self.exe()
        if exe is None:
            raise BackendError(f"未找到 llama-server，请放入 {self.runtime_dir}")
        self._path = str(model_path)
        # **顺序不能反**：先看 pid 文件，再收自己的句柄。
        # 反过来的话 `unload()` 会把 pid 文件删掉，`_reap_stale()` 永远
        # 读不到它 —— 于是每次都新起一个进程，而旧的还占着显存。
        # （第一版就是反的，实测第二次启动仍然会"立即退出"。）
        self._reap_stale()
        if self._adopted_pid:
            return
        self.unload()

        self._port = _free_port()
        cmd = [
            str(exe),
            "-m", str(model_path),
            "--port", str(self._port),
            "-c", str(n_ctx),
            "-ngl", str(n_gpu_layers),
            "--host", "127.0.0.1",
        ]
        if threads > 0:
            cmd += ["-t", str(threads)]
        creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        # 日志覆盖写：上一次的记录对这一次没有意义，留着只会误导
        try:
            logf = open(self._log, "wb")
        except Exception:
            logf = None
        self._proc = subprocess.Popen(
            cmd, stdout=logf or subprocess.DEVNULL, stderr=logf or subprocess.DEVNULL,
            creationflags=creation,
        )
        if logf is not None:
            logf.close()                          # 子进程自己持有句柄

        deadline = time.time() + 180
        while time.time() < deadline:
            if self._proc.poll() is not None:
                tail = self._log_tail()
                self._drop_pidfile()
                raise BackendError(
                    "llama-server 启动后立即退出"
                    + (f"：{tail}" if tail else "（没有输出，见 runtime/llama-server.log）"))
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{self._port}/health", timeout=2
                ) as r:
                    if r.status == 200:
                        self._write_pidfile(self._proc.pid)
                        return
            except Exception:
                time.sleep(1.0)
        self.unload()
        raise BackendError("llama-server 180 秒内未就绪：" + (self._log_tail() or "无输出"))

    def generate(self, messages: list[dict], max_tokens: int = 512) -> str:
        # 接管的进程不是我们的子进程，`_proc` 是 None 但服务是活的。
        # **这里不去 tasklist 查活** —— 每次推理都查一次太贵（一次 30ms 起）。
        # 真死了的话下面的 HTTP 请求会自己报连接失败，那时候再清标记。
        if self._proc is not None and self._proc.poll() is not None:
            raise BackendError("推理进程未运行")
        if self._proc is None and not self._adopted_pid:
            raise BackendError("推理进程未运行")
        payload = {
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": 0.2,
            "stream": False,
            # Qwen3 等混合推理模型默认会先"思考"，把 token 预算吃光导致正文为空。
            # 管家场景要的是直接回答，所以关掉思考链。
            "chat_template_kwargs": {"enable_thinking": False},
        }
        req = urllib.request.Request(
            f"http://127.0.0.1:{self._port}/v1/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                data = json.loads(r.read().decode("utf-8"))
            msg = data["choices"][0]["message"]
            text = (msg.get("content") or "").strip()
            if not text:
                # 有些模板把内容放在 reasoning_content 里
                text = (msg.get("reasoning_content") or "").strip()
            return text
        except Exception as e:
            # 接管的进程被别人杀了 / 崩了：清掉标记，下次 load 会重新起一个。
            # 不清的话状态会一直显示"已加载"，而每一次推理都失败。
            if self._adopted_pid and not self._health(self._port):
                self._adopted_pid = 0
                self._drop_pidfile()
            raise BackendError(f"推理失败：{type(e).__name__}: {e}") from e

    def unload(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=10)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
        self._proc = None
        # 接管的那个不是我们的子进程，只能按 pid 杀 ——
        # 不杀的话它会活到下次开机，下一次启动又要走一遍"清理残留"。
        if self._adopted_pid:
            pid, self._adopted_pid = self._adopted_pid, 0
            if self._pid_alive(pid):
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/PID", str(pid)], capture_output=True,
                        timeout=15,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except Exception:
                    pass
        self._drop_pidfile()

    def status(self) -> BackendStatus:
        if not self.available():
            return BackendStatus(self.name, False, "runtime/ 下没有 llama-server")
        if self._adopted_pid and self._pid_alive(self._adopted_pid):
            return BackendStatus(self.name, True,
                                 f"接管既有进程 · 端口 {self._port}", self._path)
        if self._proc is None or self._proc.poll() is not None:
            return BackendStatus(self.name, False, "已就绪，未加载模型")
        return BackendStatus(self.name, True, f"子进程托管 · 端口 {self._port}", self._path)


class NullBackend(BaseBackend):
    name = "none"

    def status(self) -> BackendStatus:
        return BackendStatus(self.name, False, "未接入模型，当前为纯规则模式")


class ModelManager:
    """统一入口：扫描模型、挑后端、加载、生成。"""

    def __init__(self, models_dir: Path, runtime_dir: Path, cfg=None):
        self.models_dir = Path(models_dir)
        self.runtime_dir = Path(runtime_dir)
        self.models_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        # cfg: jarvis.config.InferenceCfg，缺省时用保守默认值
        self.n_ctx = int(getattr(cfg, "n_ctx", 4096))
        self.n_gpu_layers = int(getattr(cfg, "n_gpu_layers", 99))
        self.threads = int(getattr(cfg, "threads", 0))
        self.auto_model = str(getattr(cfg, "auto_model", "") or "")
        self._candidates = [
            LlamaCppPythonBackend(),
            LlamaServerBackend(self.runtime_dir),
        ]
        self.backend: BaseBackend = NullBackend()
        self._engine: "BackendEngine | None" = None
        self._refresh()

    @property
    def engine(self) -> "BackendEngine":
        """对外只暴露契约 B 的 Engine，不让上层碰到 BaseBackend 这些细节。"""
        if self._engine is None:
            self._engine = BackendEngine(self)
        return self._engine

    def _refresh(self) -> None:
        for b in self._candidates:
            if b.available():
                self.backend = b
                return
        self.backend = NullBackend()

    def scan(self) -> list[dict]:
        out = []
        for p in sorted(self.models_dir.rglob("*.gguf")):
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            out.append({
                "name": p.name,
                "path": str(p),
                "size_gb": round(size / 1024**3, 2),
                "active": str(p) == self.backend.status().model_path,
                # 单实例只有一种角色。写出来是为了和 ModelPool.scan() 形状一致 ——
                # 两种实现返回的字段不一样的话，界面迟早在一处读到 undefined。
                "roles": ["chat"],
            })
        return out

    def _pick(self) -> str | None:
        """按配置挑模型；没配置就取排序后的第一个（可预测，不按体积猜）。"""
        found = self.scan()
        if not found:
            return None
        if self.auto_model:
            key = self.auto_model.lower()
            for m in found:
                if key in m["name"].lower():
                    return m["path"]
        return found[0]["path"]

    def load(self, model_path: str | Path | None = None, role: str = "chat") -> dict:
        """`role` 只是为了和 ModelPool 对齐签名：单实例只有一种角色，忽略它。

        对齐是为了让 `service.py` 和 `gateway.py` 不必为两种实现写两条分支 ——
        那种分支迟早会有一条没人测。
        """
        self._refresh()
        if self.backend.name == "none":
            raise BackendError(
                "没有可用的推理后端。安装 llama-cpp-python，"
                "或把 llama-server 放进 runtime/ 目录。"
            )
        if model_path is None:
            model_path = self._pick()
            if model_path is None:
                raise BackendError(f"{self.models_dir} 下没有 .gguf 模型文件")
        p = Path(model_path)
        if not p.exists():
            raise BackendError(f"模型文件不存在：{p}")
        self.backend.load(p, n_ctx=self.n_ctx, n_gpu_layers=self.n_gpu_layers,
                          threads=self.threads)
        return self.status()

    def generate(self, messages: list[dict], max_tokens: int = 512,
                 role: str = "chat") -> str | None:
        """同上，`role` 被忽略。"""
        if not self.backend.status().ready:
            return None
        return self.backend.generate(messages, max_tokens)

    @property
    def caps(self) -> Caps:
        """整个管理器的能力 = 当前实例的能力。给 service.py 统一取用。"""
        return self.engine.caps

    def status(self) -> dict:
        st = self.backend.status()
        return {
            "backend": st.name,
            "ready": st.ready,
            "detail": st.detail,
            "model_path": st.model_path,
            "model_name": Path(st.model_path).name if st.model_path else "",
            "n_ctx": self.n_ctx,
            "n_gpu_layers": self.n_gpu_layers,
            "models": self.scan(),
            "candidates": [
                {"name": b.name, "available": b.available()} for b in self._candidates
            ],
            # 单实例只有 chat。写出来是为了和 ModelPool.status() 形状一致 ——
            # 界面和 /health 按同一套字段读，少一个就是 undefined。
            "roles": ["chat"],
        }

    def shutdown(self) -> None:
        try:
            self.backend.unload()
        except Exception:
            pass


class BackendEngine:
    """把 ModelManager 适配成 `contracts.Engine`。

    适配层存在的意义：上层（认知、记忆、客户端）只认 Engine，
    哪天换 vLLM 或双卡，改的是这一层，不是 Brain。

    注意 caps 不调 `status()` —— 那个会扫一遍模型目录，属于 IO。
    能力声明应该是廉价的、随时可问的。
    """

    name = "backend"

    # 角色声明（SU-13）。现在只有一个模型，所以固定是 chat；
    # 视觉与代码模型进 P0 之后，这里改成从注册表按模型读。
    _roles = ("chat",)

    def __init__(self, manager: ModelManager) -> None:
        self._m = manager

    @property
    def caps(self) -> Caps:
        st = self._m.backend.status()
        return Caps(
            ctx=self._m.n_ctx,
            modalities=frozenset({"text"}),
            roles=frozenset(self._roles),
            devices=1,
            max_batch=1,
            model=Path(st.model_path).name if st.model_path else "",
        )

    def ready(self) -> bool:
        return bool(self._m.backend.status().ready)

    def complete(self, messages: list[dict], *, max_tokens: int = 512,
                 task_id: str = "", call_id: str = "",
                 metadata: dict | None = None) -> str:
        # 三个可选字段现在不往下传：本地后端（llama.cpp 的 generate）没有
        # "按调用打标"的入口。收下来是为了守住契约（见 contracts.Engine）。
        out = self._m.generate(messages, max_tokens=max_tokens)
        return out or ""

    def stream(self, messages: list[dict], *, max_tokens: int = 512,
               task_id: str = "", call_id: str = "",
               metadata: dict | None = None) -> Iterator[Chunk]:
        return stream_from_text(self.complete(
            messages, max_tokens=max_tokens,
            task_id=task_id, call_id=call_id, metadata=metadata))
