"""软件层端到端测试：真起一个 HTTP 服务，用真请求打它。

v0.3 起认证模型变了：没有静态令牌，所有敏感接口都要求「已解锁的会话」。
所以这里的重点也变了 —— 先验门禁，再验指令链路。

跑法：python tests/test_software.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.config import Config, InferenceCfg, Paths, SecurityCfg  # noqa: E402
from jarvis.server.app import build_state, serve  # noqa: E402

PASS, FAIL = [], []
PW = "test-master-password"


def check(name, fn):
    try:
        fn()
        PASS.append(name)
        print(f"  [ok]   {name}")
    except AssertionError as e:
        FAIL.append((name, str(e)))
        print(f"  [FAIL] {name} -> {e}")
    except Exception as e:
        FAIL.append((name, f"{type(e).__name__}: {e}"))
        print(f"  [FAIL] {name} -> {type(e).__name__}: {e}")


class Client:
    def __init__(self, base: str):
        self.base = base
        self.session = ""

    def get(self, path: str, auth: bool = True) -> tuple[int, str]:
        req = urllib.request.Request(self.base + path)
        if auth and self.session:
            req.add_header("X-Jarvis-Session", self.session)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")

    def post(self, path: str, payload: dict, auth: bool = True) -> tuple[int, dict]:
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        if auth and self.session:
            req.add_header("X-Jarvis-Session", self.session)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode("utf-8"))
            except Exception:
                return e.code, {}


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="jarvis_test_")
    cfg = Config(
        paths=Paths.resolve(tmp),
        inference=InferenceCfg(startup_load=False, auto_model=""),
        security=SecurityCfg(require_auth=True, session_ttl_s=1800),
        policy={
            "app_whitelist": ["notepad.exe"],
            "dir_whitelist": [tmp],
            "auto_confirm_medium": False,
        },
        router={"use_llm": False},
    )
    state = build_state(Path(tmp), cfg)
    httpd, port = serve(state, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    c = Client(f"http://127.0.0.1:{port}")

    print("Jarvis 软件层端到端测试（v0.3 会话制）\n")

    def login() -> str:
        """每个用例自己拿会话。

        用例是按字母序跑的，而「锁定」用例会把会话全清掉 ——
        如果依赖执行顺序，后面的用例会莫名其妙拿到 401。
        让每个用例自备前置条件，顺序就无关了。
        """
        code, res = c.post("/api/auth/unlock", {"password": PW}, auth=False)
        assert code == 200 and res.get("ok"), f"登录失败：{res}"
        c.session = res["session"]
        return c.session

    # 身份必须先建起来：用例按字母序跑，依赖顺序很脆，所以放在用例之外只做一次
    _, setup_res = c.post("/api/auth/setup", {"password": PW}, auth=False)
    assert setup_res.get("ok"), f"初始化失败：{setup_res}"

    # ---------------------------------------------------------------- 门禁
    def t_index_served():
        code, html = c.get("/", auth=False)
        assert code == 200, code
        assert "JARVIS" in html

    def t_api_requires_unlock():
        code, _ = c.get("/api/state", auth=False)
        assert code == 401, f"未解锁竟然返回 {code}"

    def t_forged_session_rejected():
        c.session = "forged-token-abcdef"
        code, _ = c.get("/api/state", auth=False)
        assert code == 401, f"伪造会话返回 {code}"
        c.session = ""

    def t_setup_returns_session():
        # 身份在下面 bootstrap 里已经建好了（setup 只能跑一次），这里断言它的结果
        assert setup_res.get("ok") is True, setup_res
        assert setup_res.get("session"), "初始化后没有直接给会话"
        c.session = setup_res["session"]
        code, _ = c.get("/api/state")
        assert code == 200, f"初始化给的会话不可用：{code}"

    def t_state_ok():
        login()
        code, body = c.get("/api/state")
        assert code == 200
        s = json.loads(body)
        assert s["backend"]["backend"] in ("none", "llamacpp-python", "llamacpp-server")
        assert len(s["actions"]) >= 10, len(s["actions"])
        assert s["auth"]["policy"] == "password", s["auth"]["policy"]
        assert s["auth"]["policy_explicit"] is False, s["auth"]

    def t_lock_invalidates_session():
        old = login()
        code, res = c.post("/api/auth/lock", {})
        assert code == 200 and res["ok"], res
        c.session = old
        code, _ = c.get("/api/state")
        assert code == 401, f"锁定后旧会话仍然可用：{code}"
        c.session = ""

    def t_unlock_wrong_password():
        code, res = c.post("/api/auth/unlock", {"password": "wrong-one"}, auth=False)
        assert code == 200, res
        assert res["ok"] is False, res
        assert res["reason_code"] == "bad_password", res
        assert "password" in res["wrong"], res

    def t_unlock_correct_password():
        code, res = c.post("/api/auth/unlock", {"password": PW}, auth=False)
        assert code == 200 and res["ok"] is True, res
        assert res["passed"] == ["password"], res
        c.session = res["session"]

    def t_public_status():
        code, body = c.get("/api/auth/status", auth=False)
        assert code == 200
        s = json.loads(body)
        assert s["initialized"] is True
        assert "policies" in s

    # ---------------------------------------------------------------- 指令
    def t_command_report():
        login()
        code, turn = c.post("/api/command", {"text": "查一下磁盘空间"})
        assert code == 200, turn
        assert turn["kind"] == "report", turn
        assert turn["report"]["status"] == "verified", turn["report"]
        assert turn["report"]["action"] == "disk_free"

    def t_command_needs_confirm():
        login()
        code, turn = c.post("/api/command", {"text": "关闭 notepad.exe"})
        assert code == 200, turn
        assert turn["kind"] == "need_confirm", turn
        assert turn["confirm"]["risk"] == "destructive"
        assert turn["token"]

    def t_confirm_denied():
        login()
        _, turn = c.post("/api/command", {"text": "关闭 notepad.exe"})
        tok = turn["token"]
        code, res = c.post("/api/confirm", {"token": tok, "allow": False})
        assert code == 200, res
        assert res["report"]["status"] == "denied", res["report"]

    def t_confirm_token_single_use():
        login()
        _, turn = c.post("/api/command", {"text": "关闭 notepad.exe"})
        tok = turn["token"]
        c.post("/api/confirm", {"token": tok, "allow": False})
        code, res = c.post("/api/confirm", {"token": tok, "allow": True})
        assert code == 400, f"令牌被重复使用，返回 {code}"

    def t_facts_roundtrip():
        login()
        code, _ = c.post("/api/facts", {"key": "常用目录", "value": tmp})
        assert code == 200
        code, body = c.get("/api/facts")
        facts = json.loads(body)["facts"]
        assert any(f["key"] == "常用目录" for f in facts), facts

    def t_unknown_command_graceful():
        login()
        code, turn = c.post("/api/command", {"text": "帮我把公司股票全卖了"})
        assert code == 200, turn
        assert turn["kind"] in ("chat", "no_action"), turn

    def t_audit_recorded():
        login()
        c.post("/api/command", {"text": "系统信息"})
        _, t = c.post("/api/command", {"text": "关闭 notepad.exe"})
        c.post("/api/confirm", {"token": t["token"], "allow": False})
        code, body = c.get("/api/audit?n=50")
        recs = json.loads(body)["records"]
        assert len(recs) > 0
        statuses = {r["status"] for r in recs}
        assert "verified" in statuses, statuses
        assert "denied" in statuses, statuses

    def t_path_outside_rejected():
        login()
        outside = str(Path(tmp).parent)
        code, turn = c.post("/api/command", {"text": f"列出 {outside}"})
        assert code == 200, turn
        rep = turn.get("report") or {}
        assert rep.get("status") in ("rejected", "failed"), rep
        assert "白名单" in (rep.get("detail") or "") or "允许" in (rep.get("detail") or ""), rep

    def t_undo_noop():
        login()
        code, body = c.post("/api/undo", {})
        assert code == 200 and "message" in body

    def t_attempts_logged():
        # 自己造一次失败，别指望别的用例先跑过
        c.post("/api/auth/unlock", {"password": "definitely-wrong"}, auth=False)
        login()
        code, body = c.get("/api/auth/attempts")
        assert code == 200
        recs = json.loads(body)["attempts"]
        assert any(r["factor"] == "setup" for r in recs), recs
        assert any(r["factor"] == "password" and r["ok"] is False for r in recs), recs

    for name, fn in sorted(list(locals().items())):
        if name.startswith("t_") and callable(fn):
            check(name[2:].replace("_", " "), fn)

    httpd.shutdown()
    state.memory.close()

    print(f"\n通过 {len(PASS)} / {len(PASS) + len(FAIL)}")
    if FAIL:
        for n, m in FAIL:
            print(f"  - {n}: {m}")
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
