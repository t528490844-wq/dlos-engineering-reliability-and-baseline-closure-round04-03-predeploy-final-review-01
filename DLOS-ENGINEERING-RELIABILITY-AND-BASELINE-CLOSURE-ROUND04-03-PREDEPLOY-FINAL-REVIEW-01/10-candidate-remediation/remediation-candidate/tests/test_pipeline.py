"""地基自检。不需要 pytest，直接 python tests/test_pipeline.py

这里测的不是"功能好不好用"，而是**安全约束有没有真的生效**。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.actions import (  # noqa: E402
    ActionError,
    get,
    ActionSpec,
    ParamSpec,
    VerifyResult,
    register,
    validate_args,
)
from jarvis.actions import files as _files  # noqa: F401,E402
from jarvis.actions import system as _system  # noqa: F401,E402
from jarvis.core import AuditLog, Executor, Policy  # noqa: E402
from jarvis.core.policy import PolicyError, Risk  # noqa: E402

PASS, FAIL = [], []


def check(name: str, fn):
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


# ---------------------------------------------------------------- 1. 契约约束

def t_no_verifier_rejected():
    spec = ActionSpec(
        name="bad_action", desc="没有验证器", params={}, risk=Risk.SAFE,
        handler=lambda a, c: None, verifier=None, summarize=lambda a: "x",
    )
    try:
        register(spec)
    except ActionError:
        return
    raise AssertionError("缺少 verifier 的动作竟然注册成功了")


def t_no_summarize_rejected():
    spec = ActionSpec(
        name="bad_action2", desc="没有摘要", params={}, risk=Risk.SAFE,
        handler=lambda a, c: None,
        verifier=lambda a, r, c: VerifyResult(True, ""), summarize=None,
    )
    try:
        register(spec)
    except ActionError:
        return
    raise AssertionError("缺少 summarize 的动作竟然注册成功了")


# ---------------------------------------------------------------- 2. 参数校验

def t_reject_unknown_param():
    spec = get("disk_free")
    try:
        validate_args(spec, {"path": "C:\\", "evil": 1})
    except ActionError:
        return
    raise AssertionError("未知参数没有被拒绝")


def t_reject_wrong_type():
    spec = get("disk_free")
    try:
        validate_args(spec, {"path": 123})
    except ActionError:
        return
    raise AssertionError("错误类型没有被拒绝")


def t_reject_missing_required():
    spec = get("list_dir")
    try:
        validate_args(spec, {})
    except ActionError:
        return
    raise AssertionError("缺少必填参数没有被拒绝")


def t_accept_valid():
    spec = get("move_files")
    out = validate_args(spec, {"src_dir": "C:\\a", "dst_dir": "C:\\b"})
    assert out["src_dir"] == "C:\\a" and "pattern" not in out


# ---------------------------------------------------------------- 3. 路径白名单

def t_path_outside_rejected():
    with tempfile.TemporaryDirectory() as tmp:
        policy = Policy(dir_whitelist=[tmp])
        outside = Path(tmp).parent / "definitely_not_allowed"
        try:
            policy.check_path(outside)
        except PolicyError:
            return
        raise AssertionError("越界路径没有被拒绝")


def t_path_inside_ok():
    with tempfile.TemporaryDirectory() as tmp:
        policy = Policy(dir_whitelist=[tmp])
        sub = Path(tmp) / "sub" / "f.txt"
        resolved = policy.check_path(sub)
        assert str(resolved).startswith(str(Path(tmp).resolve()))


def t_empty_whitelist_denies_all():
    policy = Policy(dir_whitelist=[])
    try:
        policy.check_path("C:\\Windows")
    except PolicyError:
        return
    raise AssertionError("空白名单竟然放行了")


def t_destructive_never_auto():
    policy = Policy(auto_confirm_medium=True, confirm_fn=lambda p: False)
    assert policy.gate(Risk.DESTRUCTIVE, "删除") is False
    assert policy.gate(Risk.MEDIUM, "移动") is True
    assert policy.gate(Risk.SAFE, "读") is True


# ---------------------------------------------------------------- 4. 端到端

def _mk_executor(tmp: str, auto: bool = True):
    policy = Policy(dir_whitelist=[tmp], auto_confirm_medium=auto,
                    confirm_fn=lambda p: True)
    audit = AuditLog(Path(tmp) / "audit.jsonl")
    return Executor(policy, audit, Path(tmp)), audit


def t_disk_free_verified():
    with tempfile.TemporaryDirectory() as tmp:
        ex, _ = _mk_executor(tmp)
        rep = ex.execute("查磁盘", "disk_free", {"path": "C:\\"})
        assert rep.status == "verified", rep.render()
        assert rep.trustworthy


def t_move_files_verified():
    with tempfile.TemporaryDirectory() as tmp:
        src, dst = Path(tmp) / "src", Path(tmp) / "dst"
        src.mkdir(); dst.mkdir()
        for i in range(3):
            (src / f"a{i}.txt").write_text("x", encoding="utf-8")
        ex, _ = _mk_executor(tmp)
        rep = ex.execute("移动", "move_files",
                         {"src_dir": str(src), "dst_dir": str(dst), "pattern": "*.txt"})
        assert rep.status == "verified", rep.render()
        assert len(list(dst.iterdir())) == 3
        assert len(list(src.iterdir())) == 0


def t_move_files_refuses_overwrite():
    with tempfile.TemporaryDirectory() as tmp:
        src, dst = Path(tmp) / "src", Path(tmp) / "dst"
        src.mkdir(); dst.mkdir()
        (src / "same.txt").write_text("new", encoding="utf-8")
        (dst / "same.txt").write_text("old", encoding="utf-8")
        ex, _ = _mk_executor(tmp)
        rep = ex.execute("移动", "move_files",
                         {"src_dir": str(src), "dst_dir": str(dst), "pattern": "*.txt"})
        assert rep.status == "failed", rep.render()
        assert (dst / "same.txt").read_text(encoding="utf-8") == "old"


def t_verifier_failure_marks_unverified():
    """核心用例：handler 说成功，但验证器发现没做到 → 必须标 unverified。"""
    def handler(args, ctx):
        from jarvis.actions import ActionResult
        return ActionResult(ok=True, detail="我移动好了")

    def verifier(args, res, ctx):
        return VerifyResult(False, "目标目录里没有文件")

    spec = ActionSpec(
        name="liar_action", desc="会撒谎的动作", params={}, risk=Risk.SAFE,
        handler=handler, verifier=verifier, summarize=lambda a: "测试撒谎",
    )
    register(spec)

    with tempfile.TemporaryDirectory() as tmp:
        ex, audit = _mk_executor(tmp)
        rep = ex.execute("测试", "liar_action", {})
        assert rep.status == "unverified", rep.render()
        assert not rep.trustworthy
        assert "没有文件" in rep.verify_detail
        rows = audit.tail(1)
        assert rows[0]["status"] == "unverified"
        assert rows[0]["verify_ok"] is False


def t_unknown_action_rejected():
    with tempfile.TemporaryDirectory() as tmp:
        ex, _ = _mk_executor(tmp)
        rep = ex.execute("乱来", "format_disk", {})
        assert rep.status == "rejected", rep.render()


def t_undo_restores():
    with tempfile.TemporaryDirectory() as tmp:
        src, dst = Path(tmp) / "src", Path(tmp) / "dst"
        src.mkdir(); dst.mkdir()
        (src / "u.txt").write_text("x", encoding="utf-8")
        ex, _ = _mk_executor(tmp)
        rep = ex.execute("移动", "move_files",
                         {"src_dir": str(src), "dst_dir": str(dst), "pattern": "*.txt"})
        assert rep.status == "verified"
        msg = ex.undo_last()
        assert "恢复 1/1" in msg, msg
        assert (src / "u.txt").exists()


def t_audit_is_appended():
    with tempfile.TemporaryDirectory() as tmp:
        ex, audit = _mk_executor(tmp)
        for _ in range(3):
            ex.execute("查", "system_info", {})
        assert audit.count() == 3


if __name__ == "__main__":
    print("Jarvis 地基自检\n")
    for name, fn in sorted(list(globals().items())):
        if name.startswith("t_") and callable(fn):
            check(name[2:].replace("_", " "), fn)

    print(f"\n通过 {len(PASS)} / {len(PASS) + len(FAIL)}")
    if FAIL:
        print("\n失败项：")
        for n, msg in FAIL:
            print(f"  - {n}: {msg}")
        raise SystemExit(1)
    print("全部通过。")
