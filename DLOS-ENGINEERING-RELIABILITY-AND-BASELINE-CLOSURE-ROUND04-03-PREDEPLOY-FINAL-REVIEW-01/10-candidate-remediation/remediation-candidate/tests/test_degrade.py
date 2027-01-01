"""B2 · 降级态。

验收表只写了一句话：**降级后发写文件指令 → 拒绝且理由为"权限已降级"**。
但那句话背后有三条容易被做错的边界，这里一并钉住：

  1. 只有"硬失败"才计数 —— 用户拒绝、参数非法是**正确行为**，不能算故障
  2. 中间任何一次成功都清零 —— 手滑连打错几个命令不该把系统锁住
  3. 恢复要三样：密码对、第二因子对、冷却期过

不需要 pytest，直接 python tests/test_degrade.py
"""

from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.actions import (  # noqa: E402
    ActionError,
    ActionSpec,
    ActionResult,
    ParamSpec,
    VerifyResult,
    register,
)
from jarvis.actions import files as _files  # noqa: F401,E402
from jarvis.core import AuditLog, Executor, Policy  # noqa: E402
from jarvis.core.degrade import ACK_PHRASE, DegradedError, Degrader  # noqa: E402
from jarvis.core.policy import Risk  # noqa: E402

PASS, FAIL = [], []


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


# 一个必然失败的假动作。用来精确控制"失败"这件事，
# 而不是靠某条真命令碰巧报错 —— 那种测试会随环境漂移。
def _boom(args, ctx):
    raise ActionError("故意失败")


def _ok(args, ctx):
    return ActionResult(ok=True, detail="done")


def _always_fail(args, ctx):
    return VerifyResult(False, "验证器说不对")


if "t_fail" not in __import__("jarvis.actions", fromlist=["REGISTRY"]).REGISTRY:
    register(ActionSpec(
        name="t_fail", desc="测试用：必然失败", params={}, risk=Risk.SAFE,
        handler=_boom, verifier=lambda a, r, c: VerifyResult(True, ""),
        summarize=lambda a: "t_fail",
    ))
    register(ActionSpec(
        name="t_ok", desc="测试用：必然成功", params={}, risk=Risk.SAFE,
        handler=_ok, verifier=lambda a, r, c: VerifyResult(True, "ok"),
        summarize=lambda a: "t_ok",
    ))
    register(ActionSpec(
        name="t_unverified", desc="测试用：验证不过", params={}, risk=Risk.SAFE,
        handler=_ok, verifier=_always_fail, summarize=lambda a: "t_unverified",
    ))


def _exec(tmp: str, deg: Degrader) -> Executor:
    pol = Policy(dir_whitelist=[tmp], confirm_fn=lambda _: False)
    return Executor(pol, AuditLog(Path(tmp) / "audit.jsonl"), tmp, degrader=deg)


# ---------------------------------------------------------------- 1. 计数

def t_counts_hard_failures():
    d = Degrader(threshold=3)
    assert d.record("failed", "x") is False
    assert d.record("unverified", "x") is False
    assert d.record("failed", "x") is True, "第 3 次失败应当触发降级"
    assert d.degraded


def t_denied_is_not_failure():
    """用户拒绝是正确行为，不能算故障 —— 否则"多点几次拒绝"就能把系统搞降级。"""
    d = Degrader(threshold=2)
    d.record("denied", "x")
    d.record("rejected", "x")
    assert not d.degraded, "拒绝竟然被当成失败计了数"


def t_success_resets():
    d = Degrader(threshold=3)
    d.record("failed", "x")
    d.record("failed", "x")
    d.record("verified", "x")
    assert d.snapshot()["failures"] == 0
    assert d.record("failed", "x") is False, "清零之后要重新数满 3 次"


def t_window_expires():
    d = Degrader(threshold=2, window_s=10)
    now = time.time()
    d.record("failed", "x", now=now - 100)   # 早就过期了
    assert d.record("failed", "x", now=now) is False, "过期失败不该参与计数"


# ---------------------------------------------------------------- 2. 拒绝口径

def t_degraded_refuses_write_with_reason():
    """验收：降级后发写文件指令 → 拒绝，且理由里必须出现"权限已降级"。"""
    with tempfile.TemporaryDirectory() as tmp:
        d = Degrader(threshold=1)
        ex = _exec(tmp, d)
        ex.execute("弄坏它", "t_fail", {})          # 触发降级
        assert d.degraded

        rep = ex.execute("写个文件", "write_file",
                         {"path": str(Path(tmp, "a.txt")), "content": "x"},
                         confirm_fn=lambda _: True)
        assert rep.status == "rejected", rep.status
        assert "权限已降级" in rep.detail, rep.detail
        assert not Path(tmp, "a.txt").exists(), "降级态下竟然真的写了文件"


def t_degraded_blocks_even_read():
    """"仅对话"就是仅对话。只读也不放 —— 半开的状态最难解释。"""
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, "a.txt").write_text("hi", encoding="utf-8")
        d = Degrader(threshold=1)
        ex = _exec(tmp, d)
        ex.execute("弄坏它", "t_fail", {})
        rep = ex.execute("读", "read_file", {"path": str(Path(tmp, "a.txt"))})
        assert rep.status == "rejected" and "权限已降级" in rep.detail, rep.detail


def t_degraded_audited():
    with tempfile.TemporaryDirectory() as tmp:
        d = Degrader(threshold=1)
        ex = _exec(tmp, d)
        ex.execute("x", "t_fail", {})
        ex.execute("y", "t_ok", {})
        rec = ex.audit.tail(1)[0]
        assert rec["status"] == "rejected", rec["status"]


def t_check_raises():
    d = Degrader(threshold=1)
    d.record("failed", "x")
    try:
        d.check()
    except DegradedError as e:
        assert "权限已降级" in str(e)
        return
    raise AssertionError("降级态下 check() 竟然没抛错")


# ---------------------------------------------------------------- 3. 恢复

def t_recover_needs_cooldown():
    d = Degrader(threshold=1, cooldown_s=30)
    d.record("failed", "x")
    ok, msg = d.recover(password_ok=True, factor="ack", factor_ok=True)
    assert not ok and "冷却" in msg, msg
    assert d.degraded, "冷却期内竟然恢复了"


def t_recover_needs_password():
    d = Degrader(threshold=1, cooldown_s=0)
    d.record("failed", "x")
    ok, msg = d.recover(password_ok=False, factor="ack", factor_ok=True)
    assert not ok and "密码" in msg, msg


def t_recover_needs_second_factor():
    """多因子不是"再点一次确定"。缺第二样东西就不许恢复。"""
    d = Degrader(threshold=1, cooldown_s=0)
    d.record("failed", "x")
    ok, msg = d.recover(password_ok=True, factor="", factor_ok=False)
    assert not ok and "第二因子" in msg, msg
    ok2, _ = d.recover(password_ok=True, factor="ack", factor_ok=False)
    assert not ok2, "第二因子没通过也恢复了"


def t_recover_ok():
    d = Degrader(threshold=1, cooldown_s=0)
    d.record("failed", "x")
    ok, msg = d.recover(password_ok=True, factor="ack", factor_ok=True)
    assert ok, msg
    assert not d.degraded
    assert d.snapshot()["failures"] == 0


def t_ack_phrase_is_not_a_button():
    """确认短语必须是具体的几个字，不能是空串/任意串。"""
    assert ACK_PHRASE.strip()
    d = Degrader(threshold=1, cooldown_s=0)
    d.record("failed", "x")
    ok, _ = d.recover(password_ok=True, factor="ack", factor_ok=("好的" == ACK_PHRASE))
    assert not ok


if __name__ == "__main__":
    print("B2 · 降级态\n")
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
