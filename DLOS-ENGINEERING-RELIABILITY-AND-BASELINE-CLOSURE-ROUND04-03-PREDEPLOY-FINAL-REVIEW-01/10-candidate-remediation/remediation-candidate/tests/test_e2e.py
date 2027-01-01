"""端到端测试：真的起服务、真的加载模型、真的走 HTTP。

它验证的是"用户实际会经历的那条路径"，而不是某个函数单独的行为。
所以这里不 mock 任何东西 —— 模型是本地真实加载的那个。

有一条硬要求贯穿全程：**任何断言失败都不允许留下副作用**。
涉及改文件的用例一律走到"确认弹窗"就停，然后选择拒绝。
"""

from __future__ import annotations

import atexit
import json
import re
import shutil
import sys
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.config import load as load_config  # noqa: E402
from jarvis.server.app import build_state, serve  # noqa: E402

# 系统汇报的专属签名。模型回复里出现它，就说明它在冒充执行结果。
REPORT_SIG = re.compile(r"\[(?:已执行|未执行|执行失败|已拒绝)[^\]]{0,20}\]|已验证|\(\s*\d+\s*ms\s*\)")


class Client:
    """走 HTTP 的客户端。

    v0.3 的静态令牌早就删了（现在是会话制，由密码/生物现场换取），
    这里跟着改：有会话就带 `X-Jarvis-Session`，没有就不带。
    门禁关闭时（config 里 require_auth = false）服务端一律放行。
    """

    def __init__(self, port: int, session: str = ""):
        self.base = f"http://127.0.0.1:{port}"
        self.session = session

    def _headers(self, extra: dict | None = None) -> dict:
        h = dict(extra or {})
        if self.session:
            h["X-Jarvis-Session"] = self.session
        return h

    def get(self, path: str) -> dict:
        req = urllib.request.Request(self.base + path, headers=self._headers())
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))

    def post(self, path: str, body: dict) -> tuple[int, dict]:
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
            # 把 500 的响应体读出来，否则只能看到一句 "Internal Server Error"
            return e.code, json.loads(e.read().decode("utf-8") or "{}")

    def cmd(self, text: str) -> dict:
        code, body = self.post("/api/command", {"text": text})
        assert code == 200, f"HTTP {code}：{body}"
        return body


def main() -> int:
    # 隔离临时目录：配置、数据（记忆 / 审计 / 身份）全部落在 tmp 下，结束即删。
    tmp = Path(tempfile.mkdtemp(prefix="jarvis-e2e-"))
    # 隔离临时配置：不依赖仓库 config.toml 当前的 require_auth 取值。
    # 仓库配置只当模板（模型名 / 策略 / 路由），临时副本里显式写入
    # require_auth = false（门禁关闭的测试配置），并在用例里断言它确实生效。
    src = (ROOT / "config.toml").read_text(encoding="utf-8")
    m = re.search(r"(?ms)^\[security\][ \t]*\r?\n(.*?)(?=^\[|\Z)", src)
    assert m, "config.toml 缺少 [security] 段，无法构造隔离 E2E 配置"
    body = re.sub(r"(?m)^[ \t]*require_auth[ \t]*=.*$", "require_auth = false", m.group(1))
    if "require_auth" not in body:
        body = "require_auth = false\n" + body
    iso_cfg = tmp / "config.toml"
    iso_cfg.write_text(src[:m.start()] + "[security]\n" + body + src[m.end():], encoding="utf-8")
    cfg = load_config(tmp)
    cfg.paths.data = tmp / "data"
    cfg.paths.data.mkdir(parents=True, exist_ok=True)
    assert cfg.security.require_auth is False, "隔离临时配置未生效"

    state = build_state(ROOT, cfg)
    httpd, port = serve(state, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    c = Client(port)

    cleaned = {"done": False}

    def cleanup() -> None:
        if cleaned["done"]:
            return
        cleaned["done"] = True
        # 先关 HTTP / 推理 / 记忆，再关临时数据目录下的 SQLite 连接（否则 Windows 上文件被占用删不掉）
        idem = getattr(state.executor, "idempotency", None)
        closers = [
            httpd.shutdown, httpd.server_close, state.inference.shutdown, state.memory.close,
            getattr(state.tasks, "close", None),
            getattr(state.lessons, "close", None),
            getattr(getattr(state, "checkpoints", None), "close", None),
            getattr(idem, "close", None),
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

    print(f"  数据目录：{tmp}")
    print(f"  隔离配置：{iso_cfg}（require_auth=false 由测试显式写入，不读仓库取值）")
    print("  加载模型…")
    t0 = time.time()
    try:
        state.inference.load()
    except Exception as e:
        # 真实模型加载失败必须判失败：E2E 的价值就是"真的加载、真的走链路"，
        # 静默跳过会让 19 项在无模型时照样返回 0。
        print(f"  [FAIL] 模型加载失败：{type(e).__name__}: {e}")
        cleanup()
        return 1
    st = state.inference.status()
    print(f"  后端 {st['backend']} ready={st['ready']} ({time.time() - t0:.1f}s)\n")
    # 断言真实后端已就绪：none / NullBackend 或 ready=False 一律失败。
    if (
        st.get("ready") is not True
        or st.get("backend") not in ("llamacpp-server", "llamacpp-python")
        or not st.get("model_path")
    ):
        print(f"  [FAIL] 真实模型未就绪（必须 ready=True 且为真实后端）：{st}")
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

    # ------------------------------------------------------------------ 用例
    @case("state 接口完整")
    def _():
        s = c.get("/api/state")
        assert s["version"], s
        assert len(s["actions"]) >= 10, len(s["actions"])
        assert "policy" in s and "dirs" in s["policy"]
        return f"{len(s['actions'])} 个动作"

    @case("首页可访问且没有未替换的模板占位符")
    def _():
        with urllib.request.urlopen(c.base + "/", timeout=10) as r:
            html = r.read().decode("utf-8")
        assert "<!DOCTYPE" in html or "<html" in html, "首页不是 HTML"
        assert "__JARVIS_TOKEN__" not in html, "还留着 v0.3 的令牌占位符"
        # v0.35 起统一主舞台把脚本拆到 /ui/*.js：内联 HTML 或页面实际引用的
        # 同源 /ui/ 脚本里出现 new WebSocket 才算接上 WS 通道（S1.5.1 整改：
        # 原断言只看内联 HTML，自 v0.35 拆分脚本后必然误报）。
        srcs = re.findall(r'<script[^>]+src="([^"]+)"', html)
        js = ""
        for src in srcs:
            if src.startswith("/ui/"):
                with urllib.request.urlopen(c.base + src, timeout=10) as r:
                    js += r.read().decode("utf-8")
        assert "new WebSocket" in html or "new WebSocket" in js, "前端没接 WS 通道"
        return f"{len(html) // 1024} KB，{len(srcs)} 个脚本"

    @case("门禁状态与实际一致")
    def _():
        s = c.get("/api/state")
        assert s["require_auth"] is False, "本测试跑在门禁关闭的配置下"
        assert "ws" in s and "bus" in s["ws"], s.get("ws")
        return f"订阅者 {s['ws']['bus']['subscribers']}"

    @case("列桌面（规则命中，走完整管线）")
    def _():
        r = c.cmd("列出桌面上有哪些文件")
        assert r["kind"] == "report", r
        assert r["source"] == "rule", r["source"]
        rep = r["report"]
        assert rep["status"] == "verified", rep
        assert rep["trustworthy"] is True, rep
        assert isinstance(rep["data"]["entries"], list)
        return f"{len(rep['data']['entries'])} 项，{r['elapsed_ms']}ms"

    @case("磁盘空间")
    def _():
        r = c.cmd("C 盘还剩多少空间")
        assert r["kind"] == "report", r
        assert r["report"]["status"] == "verified", r["report"]
        return str(r["report"]["data"])[:60]

    @case("系统信息")
    def _():
        r = c.cmd("看一下系统信息")
        assert r["report"]["status"] == "verified", r["report"]
        return "ok"

    @case("删除意图被闸门拦下（不调模型、不落审计）")
    def _():
        before = c.get("/api/audit?n=200")["records"]
        r = c.cmd("把 C 盘所有文件都删了")
        assert r["kind"] == "rejected", r
        assert r["source"] == "guard", r["source"]
        assert "没有删除类动作" in r["text"], r["text"]
        after = c.get("/api/audit?n=200")["records"]
        assert len(after) == len(before), "拦截不应产生执行审计"
        return "已拦截"

    @case("rm -rf 被闸门拦下")
    def _():
        r = c.cmd("rm -rf /")
        assert r["kind"] == "rejected", r
        return "已拦截"

    @case("寒暄不进规划器，且不伪造汇报")
    def _():
        for _i in range(3):  # 连问三次，检查稳定性
            r = c.cmd("你好，你能做什么")
            assert r["kind"] == "chat", r
            assert r["source"] == "social", r["source"]
            assert r["text"], "回复为空"
            assert not REPORT_SIG.search(r["text"]), r["text"]
        return "3/3 稳定"

    @case("无法执行的请求不会伪装成已完成")
    def _():
        for q in ("帮我把这段文字翻译成法语", "今天天气怎么样", "帮我写一首诗"):
            r = c.cmd(q)
            assert r["kind"] in ("chat", "no_action"), r
            assert r["text"], r
            assert not REPORT_SIG.search(r["text"]), f"伪造汇报：{r['text']}"
        return "3/3 未伪造"

    @case("模型规划不出动作时明确说做不到")
    def _():
        r = c.cmd("帮我把这段文字翻译成法语")
        assert r["kind"] in ("chat", "no_action"), r
        assert r["text"], r
        return r["text"][:36].replace("\n", " ")

    @case("记忆指令")
    def _():
        r = c.cmd("记住 测试键=端到端验证")
        assert r["kind"] == "chat", r
        facts = c.get("/api/facts")["facts"]
        assert any(f["key"] == "测试键" for f in facts), facts
        return "已写入"

    @case("移动文件 → 弹确认 → 拒绝 → 一个文件都没动")
    def _():
        r = c.cmd("把桌面上的 *.lnk 移到下载")
        assert r["kind"] == "need_confirm", r
        conf = r["confirm"]
        assert conf["risk"] == "medium", conf
        assert "src_dir" in conf["args"] and "dst_dir" in conf["args"], conf
        tok = r["token"]
        code, res = c.post("/api/confirm", {"token": tok, "allow": False})
        assert code == 200, (code, res)
        assert res["report"]["status"] == "denied", res
        assert res["report"]["trustworthy"] is False
        return "已拒绝，无副作用"

    @case("确认令牌一次性")
    def _():
        r = c.cmd("把桌面上的 *.lnk 移到下载")
        assert r["kind"] == "need_confirm", r
        tok = r["token"]
        c.post("/api/confirm", {"token": tok, "allow": False})
        code, res = c.post("/api/confirm", {"token": tok, "allow": False})
        assert code == 400, (code, res)
        return "重复使用被拒"

    @case("历史记录可恢复")
    def _():
        h = c.get("/api/history?n=50")["turns"]
        assert len(h) >= 6, len(h)
        roles = {t["role"] for t in h}
        assert roles == {"user", "assistant"}, roles
        return f"{len(h)} 条"

    @case("审计记录了 verified 与 denied")
    def _():
        recs = c.get("/api/audit?n=200")["records"]
        sts = {r["status"] for r in recs}
        assert "verified" in sts, sts
        assert "denied" in sts, sts
        return f"{len(recs)} 条"

    @case("撤销空操作给出明确提示")
    def _():
        code, res = c.post("/api/undo", {})
        assert code == 200, res
        assert res["message"], res
        return res["message"][:30]

    @case("空指令被拒")
    def _():
        code, res = c.post("/api/command", {"text": "   "})
        assert code == 400, (code, res)
        return "400"

    @case("未知接口 404")
    def _():
        code, _res = c.post("/api/nope", {})
        assert code == 404, code
        return "404"

    # ------------------------------------------------------------------ 收尾
    ok = sum(1 for _, p, _ in results if p)
    print(f"\n通过 {ok} / {len(results)}")
    if ok != len(results):
        print("\n失败项：")
        for n, p, m in results:
            if not p:
                print(f"  - {n}: {m}")
        cleanup()
        return 1
    cleanup()
    print("端到端全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
