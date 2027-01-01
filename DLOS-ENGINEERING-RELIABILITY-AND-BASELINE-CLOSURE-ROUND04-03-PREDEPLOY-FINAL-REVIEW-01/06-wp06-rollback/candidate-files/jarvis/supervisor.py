"""启动器：把 Core 和 Inference 两个进程拉起来，并且盯着 Inference。

为什么需要它：拆进程之后，"推理挂了"变成了一件**随时可能发生**的事 ——
显存不足、驱动重置、用户手动结束进程，都会让那个子进程消失。
Core 设计上不会因此崩溃，但它也不会自己把推理进程重新拉起来。
这个循环就是干这件事的：发现子进程没了，重启它，把新端点写进文件，
Core 下一次健康检查失败时会自动重读，连自己都不用重启。

几条刻意的规则：

1. **端口优先复用**。重启时先试原端口，失败（被占）才换新的。
   换端口要重写端点文件，Core 那边能跟上，但能不变就不变。
2. **重启有上限**。反复崩溃说明是环境问题（显存不够、模型损坏），
   无限重启只会把日志刷满、把 CPU 占满。到上限就停手，让 Core 带着
   "推理离线"继续跑 —— 对话和文件操作还是能用的。
3. **Core 退出 = 整个应用退出**。界面上那个电源按钮打的就是 Core，
   它没了就没界面了，留着推理进程空转没有意义。

关于 RTO：这里保证的是**服务可达性**在 30 秒内恢复（进程重启 + 端口就绪）。
模型本身要重新加载（实测 8B 冷启动 33 秒），那段时间 /health 会回
`ready=false, loading=true`，界面显示"推理恢复中"，不是"离线"。
把这两件事混成一个数字是不诚实的。
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _port_open(port: int, timeout: float = 0.4) -> bool:
    """本机端口上有没有人在听。

    用连接探测而不是 bind 探测：bind 会真的占住端口，探完再放开，
    中间那个窗口里端口可能被别人抢走 —— 探测本身制造了竞态。
    """
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


class Supervisor:
    def __init__(self, root: Path, *, core_port: int = 8765,
                 python: str | None = None,
                 endpoint_file: str | Path | None = None,
                 data_dir: str = "", no_model: bool = False,
                 no_browser: bool = False,
                 restart_limit: int = 5,
                 endpoint_timeout: float = 40.0,
                 core_timeout: float = 20.0,
                 log_path: str | Path | None = None,
                 test_root: str = "") -> None:
        self.root = Path(root)
        self.test_root = str(test_root or "").strip()
        self._effective_root = Path(self.test_root).resolve() if self.test_root else self.root
        self.core_port = int(core_port)
        self.python = python or sys.executable
        self.data_dir = data_dir
        self.no_model = no_model
        self.no_browser = no_browser
        self.restart_limit = int(restart_limit)
        self.endpoint_timeout = float(endpoint_timeout)
        self.core_timeout = float(core_timeout)

        if endpoint_file:
            self.endpoint_file = Path(endpoint_file)
        elif data_dir:
            self.endpoint_file = Path(data_dir) / "inference.json"
        else:
            self.endpoint_file = self._effective_root / "data" / "inference.json"
        self.token = secrets.token_hex(16)
        self._port = 0
        self._inf: subprocess.Popen | None = None
        self._core: subprocess.Popen | None = None
        self._stop = threading.Event()
        self.restarts = 0
        self.last_error = ""
        self._log = self._open_log(log_path)

    # -------------------------------------------------------------- 日志
    def _open_log(self, path):
        # 日志跟数据走：给了 --data-dir 就写在数据目录里；测试模式落在测试根 logs 内。
        if path:
            p = Path(path)
        elif self.data_dir:
            p = Path(self.data_dir) / "supervisor.log"
        elif self.test_root:
            p = self._effective_root / "logs" / "supervisor.log"
        else:
            p = self.root / "logs" / "supervisor.log"
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            return open(p, "a", encoding="utf-8", buffering=1)
        except OSError:
            return None

    def say(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        if self._log:
            try:
                self._log.write(line + "\n")
            except Exception:
                pass
        try:
            print(line, flush=True)
        except Exception:
            pass

    # -------------------------------------------------------------- 子进程
    def _spawn(self, args: list[str]) -> subprocess.Popen:
        # 子进程的 stdout/stderr 直接接到同一个日志句柄上。
        # 这能成立是因为文件用 "a" 打开的（O_APPEND）：父进程和自己的输出
        # 各写各的，不会互相覆盖。换成 "w" 就会互相踩位置、日志错乱。
        out = self._log if self._log else subprocess.DEVNULL
        return subprocess.Popen(
            args, cwd=str(self.root), stdout=out, stderr=out,
            creationflags=CREATE_NO_WINDOW,
        )

    def start_inference(self, port: int | None = None) -> bool:
        """起推理进程。

        端口的三种说法必须分清，混在一起就是 bug：
            port=None  沿用上次用过的端口（重启时优先复用，Core 那边不用改地址）
            port=0     让系统重新分配一个（原端口被占时的退路）
            port=N     就用 N
        之前写成 `port or self._port or _free_port()`，`0` 是假值，
        于是"换个端口重试"这条退路永远原地打转 —— 一次都换不出去。
        """
        port = self._port if port is None else int(port)
        args = [self.python, str(self.root / "inference_main.py"),
                "--port", str(port), "--token", self.token,
                "--endpoint-file", str(self.endpoint_file)]
        if self.no_model:
            args.append("--no-model")
        if self.data_dir:
            args += ["--data-dir", self.data_dir]
        if self.test_root:
            args += ["--test-root", self.test_root]
        self.say(f"启动推理进程 · 端口 {port or '自动'}")
        self._inf = self._spawn(args)
        ep = self._wait_endpoint(self._inf, self.endpoint_timeout)
        if not ep:
            self.last_error = "推理进程未能在规定时间内就绪"
            self.say(f"[警告] {self.last_error}")
            # 端点文件都没写出来 = 这个子进程是废的。留着它只会占端口和显存，
            # 而且监控循环根本不会管它 —— 循环只在 poll() 不为 None 时才重启。
            try:
                self._inf.terminate()
            except Exception:
                pass
            return False
        # --port 0 时真实端口只有子进程知道，以端点文件为准。
        # 不读回来的话 self._port 永远是 0，下次"复用原端口"等于没说。
        self._port = int(ep.get("port") or port)
        self.say(f"推理服务就绪 · {ep.get('url')}")
        return True

    def _wait_endpoint(self, proc: subprocess.Popen, timeout: float) -> dict | None:
        """等端点文件出现，并且确认里面写的是**这个**进程的 pid。

        不校验 pid 的话，上一次运行留下的旧文件会让这里立刻"成功"，
        然后 Core 连到一个已经不存在的端口上 —— 表现为"一开始就是离线"。
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            if proc.poll() is not None:
                self.say(f"[警告] 推理进程启动即退出（代码 {proc.returncode}）")
                return None
            try:
                data = json.loads(self.endpoint_file.read_text(encoding="utf-8"))
                if int(data.get("pid") or 0) == proc.pid and data.get("url"):
                    return data
            except Exception:
                pass
            time.sleep(0.2)
        return None

    def _core_port_ok(self) -> bool:
        """界面端口能不能用。不能用就说清楚为什么。

        单独抽出来是因为它要在**起任何子进程之前**调用：端口冲突时
        先起推理、再发现端口不能用，等于白加载一次模型（几十秒 + 几 GB 显存）。
        """
        if self.core_port <= 0:
            return True
        if not _port_open(self.core_port):
            return True
        self.last_error = (f"端口 {self.core_port} 已被占用 —— "
                           f"可能已经有一个 Jarvis 在运行。"
                           f"先关掉它，或者用 --core-port 换一个端口")
        self.say(f"[警告] {self.last_error}")
        return False

    def start_core(self) -> bool:
        args = [self.python, str(self.root / "core_main.py"),
                "--port", str(self.core_port),
                "--endpoint-file", str(self.endpoint_file),
                "--token", self.token]
        if self.no_browser:
            args.append("--no-browser")
        if self.data_dir:
            args += ["--data-dir", self.data_dir]
        if self.test_root:
            args += ["--test-root", self.test_root]

        # 先看端口有没有人听，再决定要不要起。
        # 反过来（起了再说）会踩一个坑：端口上如果已经有别的程序在听，
        # "端口通了"会被误判成"Core 起来了"，而 Core 其实绑定失败正要退出。
        if not self._core_port_ok():
            return False

        self.say(f"启动 Core · 端口 {self.core_port}")
        self._core = self._spawn(args)

        # 等它真的开始监听。不等的话，"端口被占"会表现成"启动后立刻退出"，
        # 用户只看到窗口闪一下 —— 那是最难排查的一类失败。
        if self.core_port <= 0:
            return True                    # 自动分配的端口，父进程无从知道
        if self._wait_port(self._core, self.core_port, self.core_timeout):
            self.say(f"Core 就绪 · http://127.0.0.1:{self.core_port}")
            return True
        if self._core.poll() is not None:
            self.last_error = (f"Core 启动失败（退出码 {self._core.returncode}）——"
                               f" 端口 {self.core_port} 可能已被占用，"
                               f"或者已经有一个 Jarvis 在运行")
        else:
            self.last_error = f"Core 在 {self.core_timeout:.0f} 秒内没有开始监听端口 {self.core_port}"
        self.say(f"[警告] {self.last_error}")
        return False

    def _wait_port(self, proc: subprocess.Popen, port: int, timeout: float) -> bool:
        """等端口开始监听；进程先退出了就立刻返回 False。

        TCP 握手由内核完成，所以这里连得上只说明"绑定成功了"，不代表 HTTP 已经可用。
        对我们判断成败来说够了 —— 绑定成功是启动阶段唯一会失败的那一步。
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            if proc.poll() is not None:
                return False
            if _port_open(port):
                # 端口通了不代表是我们的进程在听。等一拍再看：
                # 绑定失败的进程会在这段时间里退出。
                time.sleep(0.3)
                return proc.poll() is None
            time.sleep(0.2)
        return False

    # -------------------------------------------------------------- 主循环
    def start(self) -> bool:
        """拉起两个进程。返回值只看 **Core** 有没有起来。

        推理起不来不算失败：Core 照样能跑，只是没有模型。
        Core 起不来才算失败 —— 没有界面，这个程序对用户就不存在了。
        """
        if not self._core_port_ok():
            return False
        if not self.start_inference():
            # 推理起不来不是致命的：Core 照样能跑，只是没有模型。
            self.say("[警告] 推理进程没起来，Core 将以「推理离线」状态启动")
        return self.start_core()

    def run(self) -> int:
        if not self.start():
            # Core 没起来就没有界面，留着一个推理进程空转没有意义。
            self.stop()
            return 3
        return self.watch()

    def watch(self) -> int:
        """只跑监控循环，不再启动任何东西。

        和 start() 拆开有两个实际用途：一是测试可以先 start()、断言初始状态，
        再开监控、断言恢复；二是将来要做"重启 Core 但不重启推理"时，
        这个循环可以原地复用。
        """
        try:
            while not self._stop.is_set():
                time.sleep(1.0)
                if self._core is not None and self._core.poll() is not None:
                    # 先把退出码取出来 —— stop() 会把 _core 置 None，
                    # 之后再去读 returncode 就是 AttributeError。
                    code = self._core.returncode or 0
                    self.say(f"Core 已退出（代码 {code}），收摊")
                    self.stop()
                    return code
                if self._inf is not None and self._inf.poll() is not None:
                    self._restart_inference()
        except KeyboardInterrupt:
            self.say("收到中断，正在退出…")
        finally:
            self.stop()
        return 0

    def _restart_inference(self) -> None:
        code = self._inf.returncode if self._inf else -1
        self.restarts += 1
        self.say(f"推理进程退出（代码 {code}），第 {self.restarts} 次重启")
        if self.restarts > self.restart_limit:
            self.say(f"[警告] 重启已达上限（{self.restart_limit} 次），停止重试。"
                     f"Core 继续运行，模型不可用。")
            self._inf = None
            return
        # 退避：立刻重启往往撞上同一个原因（显存还没释放、端口还没回收）
        time.sleep(min(2 ** (self.restarts - 1), 8))
        if self.start_inference(self._port):
            return
        self.say("原端口不可用，换一个端口重试")
        if self.start_inference(0):
            return
        self.say("[警告] 换端口也没起来，等下一轮")

    def stop(self) -> None:
        self._stop.set()
        for name, proc in (("Core", self._core), ("推理", self._inf)):
            if proc is None or proc.poll() is not None:
                continue
            self.say(f"结束{name}进程 · pid {proc.pid}")
            try:
                proc.terminate()
                proc.wait(timeout=8)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._core = None
        self._inf = None
        if self._log:
            try:
                self._log.flush()
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    import argparse

    root = Path(__file__).resolve().parent.parent
    ap = argparse.ArgumentParser(description="Jarvis 启动器（Core + Inference）")
    ap.add_argument("--core-port", type=int, default=8765)
    ap.add_argument("--no-model", action="store_true")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--data-dir", default="")
    ap.add_argument("--endpoint-file", default="")
    ap.add_argument("--test-root", default=None)
    args = ap.parse_args(argv)

    # 纯预检在任何日志/目录写入之前（测试模式越界或来源矛盾立即拒绝，不创建任何文件）
    from .config import load as load_config, plan_config
    _raw, _paths, report, _cfg_p = plan_config(root, test_root=args.test_root,
                                               data_dir=(args.data_dir or None))
    if report["mode"] == "test" and report["boundary_check"] != "PASS":
        print("  [错误] 隔离预检失败，拒绝启动（未创建任何目录/日志）：\n  - "
              + "\n  - ".join(report["violations"]))
        return 4
    tr = report["test_root"] or ""
    if report["mode"] == "test":
        try:
            load_config(root, test_root=tr, data_dir=(args.data_dir or None))
        except Exception as e:
            print(f"  [错误] 隔离初始化失败，拒绝启动：{type(e).__name__}: {e}")
            return 4

    sup = Supervisor(root, core_port=args.core_port, data_dir=args.data_dir,
                     endpoint_file=args.endpoint_file or None,
                     no_model=args.no_model, no_browser=args.no_browser,
                     test_root=tr)
    return sup.run()


if __name__ == "__main__":
    raise SystemExit(main())
