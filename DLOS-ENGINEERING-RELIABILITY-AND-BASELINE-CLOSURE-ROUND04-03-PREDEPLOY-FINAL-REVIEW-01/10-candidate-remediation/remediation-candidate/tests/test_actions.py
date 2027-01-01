"""动作层 + 风险复核 + 审计链 的回归测试。

这一轮加的三样东西，每一样都有"看起来对、实际不生效"的风险：

- 复核：写了规则但执行管线没调用 → 等于没有
- 审计链：写了 mac 但没校验 → 等于没有
- 新动作：handler 能跑但 verifier 永远返回 True → 等于没有

所以这个文件重点测"反例"：越界的、被篡改的、命令里塞危险片段的，
必须真的被拦下来。
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jarvis.actions import REGISTRY  # noqa: E402
from jarvis.actions import files as _files  # noqa: F401,E402
from jarvis.actions import shell as _shell  # noqa: F401,E402
from jarvis.actions import system as _system  # noqa: F401,E402
from jarvis.actions import web as _web  # noqa: F401,E402
from jarvis.core import AuditLog, Executor, Policy  # noqa: E402
from jarvis.core.audit import AuditRecord, now_iso  # noqa: E402
from jarvis.core.policy import Risk  # noqa: E402
from jarvis.core.review import RiskReviewer, Verdict  # noqa: E402


def _env(**kw):
    tmp = Path(tempfile.mkdtemp(prefix="jarvis-act-"))
    pol = Policy(dir_whitelist=[str(tmp)], **kw)
    audit = AuditLog(tmp / "audit.jsonl")
    ex = Executor(pol, audit, tmp)
    return tmp, pol, audit, ex


def _run(ex: Executor, action: str, args: dict, allow: bool = True):
    return ex.execute("测试", action, args, confirm_fn=lambda _: allow)


# ==================================================== 复核：只升不降 / 禁止项

def t_review_escalates_but_never_lowers():
    tmp, pol, _, _ = _env()
    rv = RiskReviewer(pol)

    class Fake:
        name = "x"
        risk = Risk.SAFE
        path_scope = True
        params = {}

    # 声明 safe、参数干净 → 维持 safe
    r = rv.review(Fake(), {})
    assert r.risk is Risk.SAFE and r.verdict is Verdict.ALLOW, r

    class Lying(Fake):
        risk = Risk.SAFE

    # 声明 safe，但路径落在系统目录 → 必须被抬到 destructive 并禁止
    class P(Fake):
        from jarvis.actions import ParamSpec as _PS
        params = {"dir": _PS(str, "目录", is_path=True)}

    r = rv.review(P(), {"dir": "C:/Windows/System32"})
    assert r.forbidden, r
    assert r.risk is Risk.DESTRUCTIVE, r
    assert "系统目录" in r.render(), r


def t_review_forbids_system_and_sensitive():
    tmp, pol, _, _ = _env()
    rv = RiskReviewer(pol)

    class P:
        name = "read_file"
        risk = Risk.SAFE
        path_scope = True
        from jarvis.actions import ParamSpec as _PS
        params = {"path": _PS(str, "路径", is_path=True)}

    for bad in ("C:/Windows/notepad.exe", "C:/", "C:/Program Files/x.txt"):
        r = rv.review(P(), {"path": bad})
        assert r.forbidden, (bad, r)

    # 白名单内的正常文件不该被拦
    r = rv.review(P(), {"path": str(tmp / "a.txt")})
    assert not r.forbidden and r.verdict is Verdict.ALLOW, r


def t_review_outside_whitelist_rejected():
    """白名单外一律拒绝 —— 读也不放行。"""
    tmp, pol, _, _ = _env()
    rv = RiskReviewer(pol)

    class P:
        name = "list_dir"
        risk = Risk.SAFE
        path_scope = True
        from jarvis.actions import ParamSpec as _PS
        params = {"dir": _PS(str, "目录", is_path=True)}

    r = rv.review(P(), {"dir": "E:/Jarvis/models"})
    assert r.forbidden, r
    assert "不在允许目录内" in r.render(), r


def t_review_command_dangerous_fragments():
    tmp, pol, _, _ = _env()
    rv = RiskReviewer(pol)
    spec = REGISTRY["run_command"]
    for cmd in ("format c: /q", "reg delete HKLM\\Software /f", "del /s /q D:\\x",
                "rm -rf /", "shutdown /s /t 0"):
        r = rv.review(spec, {"cmd": cmd})
        assert r.forbidden, (cmd, r)

    # 白名单命令：豁免到 medium（仍需 auto_confirm_medium 才免确认）
    r = rv.review(spec, {"cmd": "dir"})
    assert not r.forbidden and r.sanctioned, r
    assert r.risk is Risk.MEDIUM, r

    # 非白名单命令：升级到 destructive，但不禁止（可确认执行）
    r = rv.review(spec, {"cmd": "tar -xf a.zip"})
    assert not r.forbidden and r.risk is Risk.DESTRUCTIVE, r


def t_review_command_injection():
    tmp, pol, _, _ = _env()
    rv = RiskReviewer(pol)
    spec = REGISTRY["run_command"]
    r = rv.review(spec, {"cmd": "dir\nformat c:"})
    assert r.forbidden and "控制字符" in r.render(), r


def t_review_url_rules():
    tmp, pol, _, _ = _env()
    rv = RiskReviewer(pol)
    spec = REGISTRY["open_url"]
    for bad in ("file:///C:/Windows/win.ini", "javascript:alert(1)",
                "https://user:pw@evil.com/x"):
        r = rv.review(spec, {"url": bad})
        assert r.forbidden, (bad, r)
    r = rv.review(spec, {"url": "https://example.com/a"})
    assert not r.forbidden, r


def t_review_batch_limit():
    tmp, pol, _, _ = _env()
    rv = RiskReviewer(pol, max_effect=50)

    class P:
        name = "x"
        risk = Risk.MEDIUM
        path_scope = True
        from jarvis.actions import ParamSpec as _PS
        params = {"count": _PS(int, "数量")}

    assert not rv.review(P(), {"count": 10}).forbidden
    r = rv.review(P(), {"count": 500})
    assert r.risk is Risk.DESTRUCTIVE and "上限" in r.render(), r


# ==================================================== 复核接进执行管线了吗

def t_executor_blocks_before_side_effect():
    """复核必须在 handler 之前生效：被禁止的动作一个文件都不该动。"""
    tmp, pol, audit, ex = _env()
    target = tmp / "victim.txt"
    target.write_text("original", encoding="utf-8")

    rep = _run(ex, "write_file", {"path": str(tmp / "sub" / "x.txt"), "content": "hi"})
    assert rep.status in ("rejected", "failed"), rep.status

    # 系统目录写入：复核直接拒绝，且不弹确认
    rep = ex.execute("测试", "write_file",
                     {"path": "C:/Windows/Temp/x.txt", "content": "hi"})
    assert rep.status == "rejected", rep
    assert "复核" in rep.detail, rep.detail
    assert target.read_text(encoding="utf-8") == "original"


def t_executor_records_review_in_audit():
    tmp, pol, audit, ex = _env()
    _run(ex, "run_command", {"cmd": "format c: /q"})
    rec = audit.tail(1)[0]
    assert rec["status"] == "rejected", rec
    assert rec["risk"] == "destructive", rec
    assert "review" in rec["extra"], rec["extra"]
    assert rec["extra"]["review"]["verdict"] == "forbid", rec["extra"]


def t_executor_escalates_confirm_level():
    """声明 medium、复核抬到 destructive 时，确认必须按 destructive 走。"""
    tmp, pol, audit, ex = _env()
    try:
        ex.execute("测试", "run_command", {"cmd": "tar -tf a.zip"})
    except Exception as e:
        info = e.as_dict()
        assert info["risk"] == "destructive", info
        assert info["review"]["effective"] == "destructive", info
    else:
        raise AssertionError("非白名单命令应当要求确认")


# ==================================================== 审计链

def t_audit_chain_ok_and_tamper_detected():
    tmp = Path(tempfile.mkdtemp(prefix="jarvis-aud2-"))
    log = AuditLog(tmp / "a.jsonl")
    for i in range(4):
        log.write(AuditRecord(ts=now_iso(), request=f"r{i}", action="list_dir", args={},
                              risk="safe", status="verified", exec_ok=True,
                              verify_ok=True, detail="ok", duration_ms=i))
    v = log.verify()
    assert v["ok"] and v["checked"] == 4, v

    p = tmp / "a.jsonl"
    lines = p.read_text(encoding="utf-8").splitlines()
    obj = json.loads(lines[1])
    obj["detail"] = "偷偷改一下"
    lines[1] = json.dumps(obj, ensure_ascii=False)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    v = AuditLog(tmp / "a.jsonl").verify()
    assert not v["ok"], v
    assert v["first_bad"] == 2, v
    assert "改过" in v["detail"], v


def t_audit_chain_detects_deletion():
    """删掉一行，链就断了 —— 这是"追加写"做不到的事。"""
    tmp = Path(tempfile.mkdtemp(prefix="jarvis-aud3-"))
    log = AuditLog(tmp / "a.jsonl")
    for i in range(4):
        log.write(AuditRecord(ts=now_iso(), request=f"r{i}", action="x", args={},
                              risk="safe", status="verified", exec_ok=True,
                              verify_ok=True, detail="ok", duration_ms=0))
    p = tmp / "a.jsonl"
    lines = p.read_text(encoding="utf-8").splitlines()
    del lines[2]
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    v = AuditLog(tmp / "a.jsonl").verify()
    assert not v["ok"], v
    assert "不衔接" in v["detail"] or "prev" in v["detail"], v


def t_audit_key_missing_does_not_rebuild():
    """密钥丢了不能自动重建，否则"删密钥再篡改"就绕过整条链。"""
    tmp = Path(tempfile.mkdtemp(prefix="jarvis-aud4-"))
    log = AuditLog(tmp / "a.jsonl")
    log.write(AuditRecord(ts=now_iso(), request="r", action="x", args={},
                          risk="safe", status="verified", exec_ok=True,
                          verify_ok=True, detail="ok", duration_ms=0))
    (tmp / "a.key").unlink()

    log2 = AuditLog(tmp / "a.jsonl")
    assert log2._key is None, "密钥缺失时不应生成新密钥"
    v = log2.verify()
    assert not v["ok"], v


# ==================================================== 文件动作

def t_write_read_roundtrip():
    tmp, pol, audit, ex = _env()
    f = tmp / "note.txt"
    rep = _run(ex, "write_file", {"path": str(f), "content": "你好\n第二行"})
    assert rep.status == "verified", rep.detail
    assert f.read_text(encoding="utf-8") == "你好\n第二行"

    rep = _run(ex, "read_file", {"path": str(f)})
    assert rep.status == "verified", rep.detail
    assert "第二行" in rep.data["text"], rep.data


def t_write_file_refuses_silent_overwrite():
    tmp, pol, audit, ex = _env()
    f = tmp / "a.txt"
    f.write_text("keep", encoding="utf-8")
    rep = _run(ex, "write_file", {"path": str(f), "content": "new"})
    assert rep.status == "rejected", rep.status
    assert "未执行" in rep.detail, rep.detail
    assert f.read_text(encoding="utf-8") == "keep"


def t_write_file_undo_restores_backup():
    tmp, pol, audit, ex = _env()
    f = tmp / "a.txt"
    f.write_text("v1", encoding="utf-8")
    rep = _run(ex, "write_file", {"path": str(f), "content": "v2", "overwrite": True})
    assert rep.status == "verified", rep.detail
    assert f.read_text(encoding="utf-8") == "v2"
    assert (tmp / "a.txt.bak").exists()
    msg = ex.undo_last()
    assert "恢复" in msg, msg
    assert f.read_text(encoding="utf-8") == "v1"


def t_delete_goes_to_recycle_bin():
    tmp, pol, audit, ex = _env()
    for i in range(3):
        (tmp / f"junk{i}.tmp").write_text("x", encoding="utf-8")
    (tmp / "keep.txt").write_text("x", encoding="utf-8")

    rep = _run(ex, "delete_files", {"dir": str(tmp), "pattern": "*.tmp"})
    assert rep.status == "verified", rep.detail
    assert rep.data["count"] == 3, rep.data
    assert not list(tmp.glob("*.tmp")), "文件仍在原处"
    assert (tmp / "keep.txt").exists(), "不该动不匹配的文件"


def t_delete_refuses_when_nothing_matches():
    tmp, pol, audit, ex = _env()
    rep = _run(ex, "delete_files", {"dir": str(tmp), "pattern": "*.nope"})
    assert rep.status in ("failed", "rejected"), rep.status


# ==================================================== 终端动作

def t_run_command_whitelisted_ok():
    tmp, pol, audit, ex = _env()
    rep = _run(ex, "run_command", {"cmd": "echo jarvis"})
    assert rep.status == "verified", rep.detail
    assert rep.data["returncode"] == 0
    assert "jarvis" in rep.data["output"]


def t_run_command_dangerous_blocked():
    tmp, pol, audit, ex = _env()
    rep = _run(ex, "run_command", {"cmd": "reg delete HKCU\\Software\\Foo /f"})
    assert rep.status == "rejected", rep.status
    assert "复核" in rep.detail, rep.detail


def t_run_command_denied_changes_nothing():
    tmp, pol, audit, ex = _env()
    marker = tmp / "made.txt"
    rep = _run(ex, "run_command",
               {"cmd": f'cmd /c echo x > "{marker}"'}, allow=False)
    assert rep.status in ("denied", "rejected"), rep.status
    assert not marker.exists()


# ==================================================== 技能契约完整性

def t_all_new_actions_have_verifier():
    for name in ("read_file", "write_file", "delete_files", "run_command",
                 "open_url", "web_search", "fetch_page", "set_volume", "lock_screen"):
        spec = REGISTRY.get(name)
        assert spec is not None, f"{name} 未注册"
        assert spec.verifier is not None, name
        assert spec.summarize is not None, name


def t_path_scope_optout_keeps_system_guard():
    """path_scope=False 只跳过白名单，系统目录照样拦。"""
    tmp, pol, _, _ = _env()
    rv = RiskReviewer(pol)
    spec = REGISTRY["disk_free"]
    r = rv.review(spec, {"path": "C:\\"})
    assert not r.forbidden, r          # 查 C 盘剩余空间是合法的
    r = rv.review(spec, {"path": "C:/Windows/System32"})
    assert r.forbidden, r              # 但不能指着系统目录


# ==================================================== L0–L3 / 本会话允许

def t_level_mapping():
    """三档风险落到界面上的 L0/L2/L3。L1 暂时空着，别为了凑数拆 MEDIUM。"""
    assert Risk.SAFE.level == 0
    assert Risk.MEDIUM.level == 2
    assert Risk.DESTRUCTIVE.level == 3
    # 没有动作会落到 L1 —— 真出现了说明有人加了档位却忘了改这里
    assert not [r for r in Risk if r.level == 1]


def t_session_allow_skips_prompt_but_still_audits():
    """本会话允许过的 L2 不再弹窗，但审计必须留一笔 confirm=session。"""
    tmp, pol, audit, ex = _env()
    (tmp / "a.txt").write_text("x", encoding="utf-8")
    args = {"dir": str(tmp), "pattern": "*.txt", "add_prefix": "p_"}

    pol.allow_for_session("rename_batch", Risk.MEDIUM)

    # confirm_fn=None 表示"前端没人在弹窗前等着"。放行过就不该抛
    rep = ex.execute("测试", "rename_batch", args)
    assert rep.ok, rep.detail

    rec = audit.tail(1)[0]
    assert rec["extra"]["confirm"] == "session", rec["extra"]
    assert rec["extra"]["level"] == 2, rec["extra"]


def t_session_allow_never_covers_l3():
    """L3 上调用 allow_for_session 必须无效：不可逆动作每次都问。"""
    tmp, pol, _, ex = _env()
    pol.allow_for_session("delete_files", Risk.DESTRUCTIVE)
    assert not pol.session_allowed("delete_files", Risk.DESTRUCTIVE)

    from jarvis.core.executor import NeedsConfirmation
    try:
        ex.execute("测试", "delete_files", {"dir": str(tmp), "pattern": "*.tmp"})
    except NeedsConfirmation:
        pass
    else:
        raise AssertionError("L3 不该被会话允许放行")


def t_session_allow_is_per_action():
    """放行的是"这个动作"，不是"这一档" —— 否则等于关掉了整个 L2。"""
    tmp, pol, _, _ = _env()
    pol.allow_for_session("rename_batch", Risk.MEDIUM)
    assert pol.session_allowed("rename_batch", Risk.MEDIUM)
    assert not pol.session_allowed("write_file", Risk.MEDIUM)

    pol.forget_session_allow()
    assert not pol.session_allowed("rename_batch", Risk.MEDIUM)


def t_confirm_mode_recorded():
    """弹窗点过 = prompt，不需要确认 = auto。事后能分清是谁放的行。"""
    tmp, pol, audit, ex = _env()
    (tmp / "b.txt").write_text("y", encoding="utf-8")
    _run(ex, "rename_batch", {"dir": str(tmp), "pattern": "*.txt", "add_prefix": "q_"})
    assert audit.tail(1)[0]["extra"]["confirm"] == "prompt"

    _run(ex, "disk_free", {})
    assert audit.tail(1)[0]["extra"]["confirm"] == "auto"


def t_needs_confirmation_flags():
    """前端靠 session_allowable 决定要不要画那个复选框，不能自己猜。"""
    from jarvis.core.executor import NeedsConfirmation
    l2 = NeedsConfirmation("r", "rename_batch", {}, Risk.MEDIUM, "摘要")
    d2 = l2.as_dict()
    assert d2["level"] == 2 and d2["session_allowable"] is True, d2

    l3 = NeedsConfirmation("r", "delete_files", {}, Risk.DESTRUCTIVE, "摘要")
    d3 = l3.as_dict()
    assert d3["level"] == 3 and d3["session_allowable"] is False, d3


# ==================================================== 运行器

def main() -> int:
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("t_")]
    ok = 0
    for name, fn in tests:
        try:
            fn()
        except AssertionError as e:
            print(f"  FAIL {name}: {e}")
        except Exception as e:
            print(f"  ERROR {name}: {type(e).__name__}: {e}")
        else:
            ok += 1
            print(f"  ok   {name}")
    print(f"\n通过 {ok} / {len(tests)}")
    return 0 if ok == len(tests) else 1


if __name__ == "__main__":
    raise SystemExit(main())
