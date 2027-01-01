# -*- coding: utf-8 -*-
"""V4 · require_auth=true 正式门禁验证（启动 / 未解锁拦截 / 建档 / 解锁 / 基本链路 / 锁定 / 重解锁）。

隔离临时目录 + 隔离临时配置：以仓库 config.toml 为模板，仅把 [security] require_auth 显式改为 true，
其余（模型 / 策略 / 路由）保持一致；不修改仓库 config.toml。

    python .uishot/gate_on_verify.py
"""
from __future__ import annotations

import atexit
import json
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import jarvis  # noqa: E402
from jarvis.config import load as load_config  # noqa: E402
from jarvis.server.app import build_state, serve  # noqa: E402

PASSWORD = "Jarvis#Gate2026"
FINAL_TAG = "v0.35.8"


def _git(*args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=30).stdout.strip()
    except Exception as e:  # pragma: no cover
        return f"<git error: {e}>"


def print_run_header() -> None:
    """把 commit / tag / 版本 / 时间写进日志，保证日志与最终版本可对应。"""
    now = datetime.now().astimezone()
    code_commit = _git("rev-parse", f"{FINAL_TAG}^{{commit}}")
    diff_code = _git("diff", FINAL_TAG, "--", "jarvis", "tests", "config.toml")
    print("  ===== 运行元数据 =====")
    print(f"  时间：{now.strftime('%Y-%m-%d %H:%M:%S %z')}（UTC {now.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}）")
    print(f"  最终 tag：{FINAL_TAG} → 代码 commit：{code_commit}")
    print(f"  jarvis.__version__：{jarvis.__version__}")
    print(f"  工作树与 {FINAL_TAG} 的代码差异（jarvis/tests/config.toml）：{'无' if diff_code == '' else '存在差异！'}")
    print("  ======================")


class Client:
    def __init__(self, port: int, session: str = ""):
        self.base = f"http://127.0.0.1:{port}"
        self.port = port
        self.session = session

    def _headers(self, extra: dict | None = None) -> dict:
        h = dict(extra or {})
        if self.session:
            h["X-Jarvis-Session"] = self.session
        return h

    def get(self, path: str, session: str | None = None) -> tuple[int, dict]:
        old = self.session
        if session is not None:
            self.session = session
        try:
            req = urllib.request.Request(self.base + path, headers=self._headers())
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode("utf-8") or "{}")
        finally:
            self.session = old

    def post(self, path: str, body: dict, session: str | None = None) -> tuple[int, dict]:
        old = self.session
        if session is not None:
            self.session = session
        try:
            req = urllib.request.Request(
                self.base + path,
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers=self._headers({"Content-Type": "application/json"}),
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=180) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode("utf-8") or "{}")
        finally:
            self.session = old

    def ws_upgrade_status(self, query: str = "") -> int:
        """裸 socket 发一次 WebSocket 升级请求，返回 HTTP 状态码（101 = 允许升级）。"""
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        try:
            req = (
                f"GET /ws{query} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n"
            )
            s.sendall(req.encode("ascii"))
            data = s.recv(4096).decode("latin-1", "replace")
            first = data.split("\r\n", 1)[0]
            parts = first.split(" ")
            return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else -1
        finally:
            try:
                s.close()
            except Exception:
                pass


def main() -> int:
    print_run_header()
    tmp = Path(tempfile.mkdtemp(prefix="jarvis-gateon-"))
    src = (ROOT / "config.toml").read_text(encoding="utf-8")
    m = re.search(r"(?ms)^\[security\][ \t]*\r?\n(.*?)(?=^\[|\Z)", src)
    assert m, "config.toml 缺少 [security] 段"
    body = re.sub(r"(?m)^[ \t]*require_auth[ \t]*=.*$", "require_auth = true", m.group(1))
    if "require_auth" not in body:
        body = "require_auth = true\n" + body
    iso_cfg = tmp / "config.toml"
    iso_cfg.write_text(src[:m.start()] + "[security]\n" + body + src[m.end():], encoding="utf-8")
    cfg = load_config(tmp)
    cfg.paths.data = tmp / "data"
    cfg.paths.data.mkdir(parents=True, exist_ok=True)
    print(f"  隔离配置：{iso_cfg}")
    print(f"  仓库 config.toml 的 require_auth = {load_config(ROOT).security.require_auth}（开发期配置，未改动）")
    print(f"  本次验证配置 require_auth = {cfg.security.require_auth}")
    assert cfg.security.require_auth is True, "隔离配置 require_auth 未生效"

    state = build_state(ROOT, cfg)
    httpd, port = serve(state, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    c = Client(port)

    cleaned = {"done": False}

    def cleanup() -> None:
        if cleaned["done"]:
            return
        cleaned["done"] = True
        idem = getattr(state.executor, "idempotency", None)
        closers = [
            httpd.shutdown, httpd.server_close, state.inference.shutdown, state.memory.close,
            getattr(state.tasks, "close", None), getattr(state.lessons, "close", None),
            getattr(getattr(state, "checkpoints", None), "close", None), getattr(idem, "close", None),
        ]
        for fn in closers:
            if fn is None:
                continue
            try:
                fn()
            except Exception:
                pass
        for _ in range(5):
            shutil.rmtree(tmp, ignore_errors=True)
            if not tmp.exists():
                break
            time.sleep(0.2)
        print(f"  已清理临时目录：{tmp}（存在={tmp.exists()}）")

    atexit.register(cleanup)

    print("  加载真实模型…")
    t0 = time.time()
    try:
        state.inference.load()
    except Exception as e:
        print(f"  [FAIL] 模型加载失败：{type(e).__name__}: {e}")
        cleanup()
        return 1
    st = state.inference.status()
    print(f"  后端 {st['backend']} ready={st['ready']} ({time.time() - t0:.1f}s)\n")
    if (st.get("ready") is not True or st.get("backend") not in ("llamacpp-server", "llamacpp-python")
            or not st.get("model_path")):
        print(f"  [FAIL] 真实模型未就绪：{st}")
        cleanup()
        return 1

    results: list[tuple[str, bool, str]] = []

    def case(name: str):
        def deco(fn):
            try:
                note = fn() or ""
                results.append((name, True, note))
                print(f"  [ok]   {name}  {note}")
            except AssertionError as e:
                results.append((name, False, str(e)))
                print(f"  [FAIL] {name}: {e}")
            except Exception as e:
                results.append((name, False, f"{type(e).__name__}: {e}"))
                print(f"  [ERR]  {name}: {type(e).__name__}: {e}")
            return fn
        return deco

    @case("01 启动后公开 auth 状态：require_auth=true、未解锁、未建档")
    def _():
        code, s = c.get("/api/auth/status")
        assert code == 200, (code, s)
        assert s["require_auth"] is True, s
        assert s["unlocked"] is False, s
        assert state.vault.initialized is False, "新数据目录不应已建档"
        return f"require_auth={s['require_auth']} unlocked={s['unlocked']} initialized={state.vault.initialized}"

    @case("02 未带会话访问 /api/state → 401 未解锁")
    def _():
        code, b = c.get("/api/state")
        assert code == 401, (code, b)
        assert b.get("need_unlock") is True, b
        return f"HTTP {code} need_unlock={b.get('need_unlock')}"

    @case("03 伪造会话令牌访问 /api/state → 401")
    def _():
        code, b = c.get("/api/state", session="forged-session-token")
        assert code == 401, (code, b)
        return f"HTTP {code}"

    @case("04 未解锁 POST /api/command → 401 且不执行")
    def _():
        code, b = c.post("/api/command", {"text": "列出桌面上有哪些文件"})
        assert code == 401, (code, b)
        return f"HTTP {code}"

    @case("05 未解锁 WebSocket /ws 升级 → 401")
    def _():
        code = c.ws_upgrade_status()
        assert code == 401, code
        return f"HTTP {code}"

    @case("06 首次建档 /api/auth/setup（仅密码策略）→ 建档并返回会话")
    def _():
        code, b = c.post("/api/auth/setup", {"password": PASSWORD, "policy": "password"})
        assert code == 200 and b.get("ok") is True, (code, b)
        assert b.get("session"), b
        assert state.vault.initialized is True
        c.session = b["session"]
        return f"factors={b.get('factors')} ttl={b.get('ttl')}s"

    @case("07 带会话访问 /api/state → 200 且 require_auth=true；auth/status unlocked=true")
    def _():
        code, s = c.get("/api/state")
        assert code == 200, (code, s)
        assert s["require_auth"] is True, s
        assert s["version"], s
        code, a = c.get("/api/auth/status")
        assert code == 200 and a.get("unlocked") is True and a.get("require_auth") is True, a
        return f"version={s['version']} actions={len(s['actions'])} unlocked={a.get('unlocked')}"

    @case("08 带会话 WebSocket /ws?s=<session> 升级 → 101")
    def _():
        code = c.ws_upgrade_status(f"?s={c.session}")
        assert code == 101, code
        return f"HTTP {code}"

    @case("09 解锁后真实链路：列桌面（规则命中，report verified）")
    def _():
        code, r = c.post("/api/command", {"text": "列出桌面上有哪些文件"})
        assert code == 200, (code, r)
        assert r["kind"] == "report", r
        assert r["report"]["status"] == "verified" and r["report"]["trustworthy"] is True, r["report"]
        return f"{len(r['report']['data']['entries'])} 项，{r['elapsed_ms']}ms"

    @case("10 解锁后记忆写入：/api/facts 可见")
    def _():
        code, r = c.post("/api/command", {"text": "记住 门禁验证=require_auth_true"})
        assert code == 200 and r["kind"] == "chat", (code, r)
        code, f = c.get("/api/facts")
        assert code == 200 and any(x["key"] == "门禁验证" for x in f["facts"]), f
        return "已写入"

    @case("11 解锁后确认路径：移动文件 → need_confirm → 拒绝 → denied + 审计")
    def _():
        code, r = c.post("/api/command", {"text": "把桌面上的 *.lnk 移到下载"})
        assert code == 200 and r["kind"] == "need_confirm", (code, r)
        code, res = c.post("/api/confirm", {"token": r["token"], "allow": False})
        assert code == 200 and res["report"]["status"] == "denied", (code, res)
        code, a = c.get("/api/audit?n=200")
        sts = {x["status"] for x in a["records"]}
        assert "verified" in sts and "denied" in sts, sts
        return f"审计 {len(a['records'])} 条，状态 {sorted(sts)}"

    @case("12 锁定 /api/auth/lock → 旧会话立即 401")
    def _():
        code, r = c.post("/api/auth/lock", {})
        assert code == 200 and r.get("ok") is True, (code, r)
        code, b = c.get("/api/state")
        assert code == 401, (code, b)
        return f"lock ok，旧会话 HTTP {code}"

    @case("13 错误密码解锁被拒（不返回会话）")
    def _():
        code, b = c.post("/api/auth/unlock", {"password": "wrong-password-xyz"})
        assert code == 200 and b.get("ok") is False, (code, b)
        assert not b.get("session"), b
        return f"reason_code={b.get('reason_code')}"

    @case("14 正确密码重新解锁 → 新会话可访问 /api/state")
    def _():
        code, b = c.post("/api/auth/unlock", {"password": PASSWORD})
        assert code == 200 and b.get("ok") is True and b.get("session"), (code, b)
        c.session = b["session"]
        code, s = c.get("/api/state")
        assert code == 200 and s["require_auth"] is True, (code, s)
        code, a = c.get("/api/auth/status")
        assert code == 200 and a.get("unlocked") is True, a
        return f"新会话 ok，unlocked={a.get('unlocked')}"

    ok = sum(1 for _, p, _ in results if p)
    print(f"\n通过 {ok} / {len(results)}")
    cleanup()
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
