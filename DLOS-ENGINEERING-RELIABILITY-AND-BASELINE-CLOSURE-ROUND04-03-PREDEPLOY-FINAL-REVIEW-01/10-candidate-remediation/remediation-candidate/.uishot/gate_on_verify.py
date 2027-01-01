# -*- coding: utf-8 -*-
"""V4 · require_auth=true 正式门禁验证（启动 / 未解锁拦截 / 建档 / 解锁 / 基本链路 / 锁定 / 重解锁）。

隔离临时目录 + 隔离临时配置：以仓库 config.toml 为模板，仅把 [security] require_auth 显式改为 true，
其余（模型 / 策略 / 路由）保持一致；不修改仓库 config.toml。

    python .uishot/gate_on_verify.py
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import jarvis  # noqa: E402
from jarvis.config import load as load_config, plan_config  # noqa: E402
from jarvis.isolation import (IsolationError, create_isolated_dir, is_within,  # noqa: E402
                              pure_preflight, release_guards, remove_isolated_tree,
                              validate_output_path)
from jarvis.server.app import build_state, serve  # noqa: E402

PASSWORD = "Jarvis#Gate2026"
FINAL_TAG = "v0.35.8"


def _git_in(root: Path, *args: str):
    """返回 (stdout, error)；error 非空表示无法取得，必须显式标注。"""
    try:
        r = subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30)
        if r.returncode != 0:
            return "", f"git {args[0]} rc={r.returncode}: {r.stderr.strip()[:160]}"
        return r.stdout.strip(), ""
    except Exception as e:  # pragma: no cover
        return "", f"git {args[0]} error: {e}"


def _git(*args: str) -> str:
    out, err = _git_in(ROOT, *args)
    return out if not err else f"<UNAVAILABLE: {err}>"


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def code_snapshot(root: Path) -> dict:
    """实际测试代码快照身份：按字节SHA聚合，不依赖git是否可用。"""
    targets = []
    for sub in ("jarvis", "tests", ".uishot"):
        d = root / sub
        if d.is_dir():
            for p in sorted(d.rglob("*")):
                if p.is_file() and p.suffix.lower() in (".py", ".js", ".css", ".html"):
                    targets.append(p)
    for name in ("config.toml", "app.py", "launch.pyw", "Jarvis.bat"):
        p = root / name
        if p.is_file():
            targets.append(p)
    targets = sorted(set(targets), key=lambda p: p.relative_to(root).as_posix())
    lines = []
    for p in targets:
        lines.append(f"{p.relative_to(root).as_posix()}:{_sha256_file(p)}")
    return {
        "file_count": len(lines),
        "digest_sha256": hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest(),
    }


def capture_engineering_identity(root: Path = ROOT, *, nearest_tag: str = FINAL_TAG) -> dict:
    """测试开始时一次性采集工程身份；结束后不得重新采集覆盖。"""
    unavailable = []
    def val(out, err, field):
        if err:
            unavailable.append(f"{field}: {err}")
            return f"UNAVAILABLE({field}: {err})"
        return out

    head = val(*_git_in(root, "rev-parse", "HEAD"), "head")
    branch = val(*_git_in(root, "rev-parse", "--abbrev-ref", "HEAD"), "branch")
    tracked_diff, e_td = _git_in(root, "diff", "--numstat")
    staged_diff, e_sd = _git_in(root, "diff", "--cached", "--numstat")
    if e_td:
        unavailable.append(f"tracked_diff: {e_td}")
    if e_sd:
        unavailable.append(f"staged_diff: {e_sd}")
    untracked_raw, e_ut = _git_in(root, "ls-files", "--others", "--exclude-standard")
    untracked = [x for x in untracked_raw.splitlines() if x] if not e_ut else []
    if e_ut:
        unavailable.append(f"untracked: {e_ut}")
    ignored_raw, e_ig = _git_in(root, "ls-files", "--others", "--ignored", "--exclude-standard")
    ignored = [x for x in ignored_raw.splitlines() if x] if not e_ig else []
    if e_ig:
        unavailable.append(f"ignored_untracked: {e_ig}")
    tag_commit = val(*_git_in(root, "rev-parse", f"{nearest_tag}^{{commit}}"), "tag_commit")
    ahead = val(*_git_in(root, "rev-list", "--count", f"{nearest_tag}..HEAD"), "head_ahead_of_tag")
    desc_out, desc_err = _git_in(root, "describe", "--tags", "--abbrev=0")
    nearest = desc_out if not desc_err else nearest_tag
    if desc_err:
        unavailable.append(f"describe: {desc_err}")

    git_ok = not any(x.startswith(("head:", "branch:", "tracked_diff:", "staged_diff:", "untracked:"))
                     for x in unavailable)
    clean = git_ok and tracked_diff == "" and staged_diff == "" and (not e_ut) and len(untracked) == 0
    init_p = root / "jarvis/__init__.py"
    version = "UNAVAILABLE(jarvis/__init__.py missing)"
    if init_p.is_file():
        for line in init_p.read_text(encoding="utf-8").splitlines():
            if line.startswith("__version__"):
                version = line.split("=", 1)[1].strip().strip('"').strip("'")

    snap = code_snapshot(root)
    now = datetime.now().astimezone()
    return {
        "schema": "dlos.gate.engineering-identity.v1",
        "start_time_local": now.strftime("%Y-%m-%d %H:%M:%S %z"),
        "start_time_utc": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end_time_local": None,
        "end_time_utc": None,
        "git_head": head,
        "branch": branch,
        "workspace_clean": clean if git_ok else "UNAVAILABLE(git status)",
        "tracked_diff_status": "clean" if (tracked_diff == "" and not e_td) else
                               ("UNAVAILABLE" if e_td else f"dirty({len(tracked_diff.splitlines())} lines)"),
        "tracked_diff_sha256": hashlib.sha256(tracked_diff.encode("utf-8")).hexdigest() if not e_td else None,
        "staged_diff_status": "clean" if (staged_diff == "" and not e_sd) else
                              ("UNAVAILABLE" if e_sd else f"dirty({len(staged_diff.splitlines())} lines)"),
        "untracked_file_count": len(untracked) if not e_ut else "UNAVAILABLE",
        "untracked_list_sha256": hashlib.sha256("\n".join(untracked).encode("utf-8")).hexdigest() if not e_ut else None,
        "untracked_sample": untracked[:20],
        "untracked_ignored_count": len(ignored) if not e_ig else "UNAVAILABLE",
        "untracked_ignored_sample": ignored[:10],
        "version_string": version,
        "version_source_sha256": _sha256_file(init_p) if init_p.is_file() else None,
        "nearest_tag": nearest,
        "nearest_tag_commit": tag_commit,
        "tag_equals_head": head == tag_commit,
        "head_commits_ahead_of_tag": ahead,
        "test_code_snapshot": snap,
        "test_config_identity": None,
        "end_snapshot_match": None,
        "unavailable_fields": unavailable,
    }


def print_identity(ident: dict, iso_cfg: Path | None = None,
                   cfg: object | None = None, template_cfg: Path | None = None) -> None:
    if iso_cfg is not None:
        ident["test_config_identity"] = {
            "isolated_config_path": str(iso_cfg),
            "isolated_config_sha256": _sha256_file(iso_cfg),
            "template_config_path": str(template_cfg) if template_cfg else None,
            "template_config_sha256": _sha256_file(template_cfg) if template_cfg and template_cfg.is_file() else None,
            "require_auth": getattr(getattr(cfg, "security", None), "require_auth", None),
        }
    print("  ===== 正式门禁工程身份（测试开始采集，绑定本次执行） =====")
    for k, v in ident.items():
        if k in ("untracked_sample", "untracked_ignored_sample"):
            print(f"  {k}: {json.dumps(v, ensure_ascii=False)}")
        elif k == "test_code_snapshot":
            print(f"  code_snapshot: files={v['file_count']} sha256={v['digest_sha256']}")
        elif k == "test_config_identity":
            print(f"  config_identity: {json.dumps(v, ensure_ascii=False)}")
        else:
            print(f"  {k}: {v}")
    print("  ========================================================")


def finalize_identity(ident: dict) -> bool:
    """仅补充结束时间与快照一致性；不得重新采集覆盖开始身份。"""
    now = datetime.now().astimezone()
    ident["end_time_local"] = now.strftime("%Y-%m-%d %H:%M:%S %z")
    ident["end_time_utc"] = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    end_snap = code_snapshot(ROOT)
    ident["end_snapshot_match"] = (end_snap == ident["test_code_snapshot"])
    print(f"  身份收口：结束时间 {ident['end_time_utc']}，代码快照一致={ident['end_snapshot_match']}")
    return ident["end_snapshot_match"]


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
    test_root = os.environ.get("JARVIS_TEST_ROOT", "")
    if not test_root.strip():
        print("  [FAIL] 正式门禁必须在隔离测试根下运行：请设置 JARVIS_TEST_ROOT"
              "（预检未执行；未创建任何目录、未写任何配置）")
        return 2

    # ---- 阶段 1：纯预检（不创建目录、不写临时配置、不打开日志） ----
    try:
        raw, paths, report, _cfg_path = plan_config(ROOT, test_root=test_root)
    except Exception as e:
        print(f"  [FAIL] 启动前预检异常，拒绝执行（未创建任何目录/配置）：{type(e).__name__}: {e}")
        return 2
    if report["boundary_check"] != "PASS":
        print("  [FAIL] 隔离预检失败，拒绝执行（未创建任何目录/配置）：\n  - "
              + "\n  - ".join(report["violations"]))
        return 2

    tmp_parent = Path(paths.root) / "tmp"
    tmp = tmp_parent / f"jarvis-gateon-{os.getpid()}-{secrets.token_hex(4)}"
    extra = {
        "tmp_parent": tmp_parent,
        "tmp_dir": tmp,
        "tmp_config": tmp / "config.toml",
        "tmp_data": tmp / "data",
    }
    rep2 = pure_preflight(
        test_root=test_root, planned_paths=paths.writable_paths(),
        data_dir=str(tmp / "data"), config_source=(tmp / "config.toml"),
        extra_paths=extra,
    )
    if rep2["boundary_check"] != "PASS":
        print("  [FAIL] 门禁临时路径预检失败，拒绝执行（未创建任何目录/配置）：\n  - "
              + "\n  - ".join(rep2["violations"]))
        return 2

    # 预检 PASS 之后才采集工程身份（git 读取命令可能刷新工作区 .git 索引缓存）
    ident = capture_engineering_identity(ROOT)

    # ---- 阶段 2：预检 PASS 后才创建隔离临时目录并写入临时配置 ----
    try:
        create_isolated_dir(test_root, tmp_parent)
        create_isolated_dir(test_root, tmp)
    except Exception as e:
        print(f"  [FAIL] 创建隔离临时目录失败：{type(e).__name__}: {e}")
        return 2

    src = (ROOT / "config.toml").read_text(encoding="utf-8")
    m = re.search(r"(?ms)^\[security\][ \t]*\r?\n(.*?)(?=^\[|\Z)", src)
    assert m, "config.toml 缺少 [security] 段"
    body = re.sub(r"(?m)^[ \t]*require_auth[ \t]*=.*$", "require_auth = true", m.group(1))
    if "require_auth" not in body:
        body = "require_auth = true\n" + body
    iso_cfg = tmp / "config.toml"
    iso_cfg.write_text(src[:m.start()] + "[security]\n" + body + src[m.end():], encoding="utf-8")
    # 测试模式下每次运行的数据目录也必须是本次临时目录下的独立目录，
    # 否则重复运行会复用 test_root/data 中上一次的初始化状态。
    cfg = load_config(tmp, test_root=test_root, data_dir=(tmp / "data"))
    tpl_auth = bool(raw.get("security", {}).get("require_auth", True))
    print(f"  隔离配置：{iso_cfg}")
    print(f"  仓库 config.toml 的 require_auth = {tpl_auth}（开发期配置，未改动）")
    print(f"  本次验证配置 require_auth = {cfg.security.require_auth}")
    assert cfg.security.require_auth is True, "隔离配置 require_auth 未生效"
    print_identity(ident, iso_cfg=iso_cfg, cfg=cfg, template_cfg=ROOT / "config.toml")
    ident_out = os.environ.get("JARVIS_GATE_IDENTITY_OUT", "").strip()
    if ident_out:
        out_p = validate_output_path(ident_out, test_root=test_root, allow_outside_test_root=True)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(ident, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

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
        # 精确清理：只允许删除本轮在预检中登记、位于 tmp_parent 下且带固定前缀的目录
        if not (is_within(tmp, tmp_parent) and tmp.name.startswith("jarvis-gateon-")):
            print(f"  [警告] 拒绝清理未登记目录：{tmp}")
            return
        try:
            # 先释放本进程持有的目录固定句柄（load_config 固定了 tmp/data），
            # 否则带打开句柄的目录无法被 RemoveDirectoryW 删除。
            release_guards()
            rem = remove_isolated_tree(tmp, test_root=paths.root, required_prefix="jarvis-gateon-")
            if rem.get("errors"):
                print(f"  [警告] 清理临时目录部分失败：{rem['errors'][:3]}")
        except Exception as e:
            print(f"  [警告] 清理临时目录失败：{type(e).__name__}: {e}")
        for _ in range(5):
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
    snapshot_ok = finalize_identity(ident)
    if ident_out:
        out_p.write_text(json.dumps(ident, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    cleanup()
    return 0 if (ok == len(results) and snapshot_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
