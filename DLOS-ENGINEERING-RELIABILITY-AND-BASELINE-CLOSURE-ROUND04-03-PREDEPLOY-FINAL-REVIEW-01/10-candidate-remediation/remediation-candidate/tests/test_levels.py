"""B1 · 权限层级 L0–L3 与配置覆盖。

测的是三件在验收表里写明的事，外加两条边界：

  1. 配置把 read_file 改 L2 → 必弹确认
  2. 改 L0 → 不弹
  3. 改 L0 但指向系统目录 → 仍然拒绝（层级压不过复核）
  4. 想降级（把 delete_files 配成 L0）→ 不生效，且理由里写明"已忽略"
  5. 时间段：窗口外自动升档

不需要 pytest，直接 python tests/test_levels.py
"""

from __future__ import annotations

import datetime as dt
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.actions import files as _files  # noqa: F401,E402
from jarvis.actions import system as _system  # noqa: F401,E402
from jarvis.core import AuditLog, Executor, Policy  # noqa: E402
from jarvis.core.executor import NeedsConfirmation  # noqa: E402
from jarvis.core.levels import Level, LevelPolicy, Rule, level_of_risk  # noqa: E402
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


def _exec(tmp: str, levels: LevelPolicy | None = None,
          auto_medium: bool = False) -> Executor:
    pol = Policy(dir_whitelist=[tmp], auto_confirm_medium=auto_medium,
                 levels=levels, confirm_fn=lambda _: False)
    audit = AuditLog(Path(tmp) / "audit.jsonl")
    return Executor(pol, audit, tmp)


def _needs_confirm(ex: Executor, action: str, args: dict) -> bool:
    """跑一次，看它是要确认还是直接过了。"""
    try:
        ex.execute("测试", action, args)
        return False
    except NeedsConfirmation:
        return True


# ---------------------------------------------------------------- 1. 枚举本身

def t_parse():
    assert Level.parse("L2") is Level.L2
    assert Level.parse("l3") is Level.L3
    assert Level.parse(0) is Level.L0
    assert Level.parse("1") is Level.L1
    assert Level.parse("L9") is None
    assert Level.parse(True) is None, "True 是 int 的子类，必须显式排掉"


def t_risk_mapping():
    assert level_of_risk(Risk.SAFE) is Level.L0
    assert level_of_risk(Risk.MEDIUM) is Level.L2
    assert level_of_risk(Risk.DESTRUCTIVE) is Level.L3


def t_confirm_threshold():
    assert Level.L0.needs_confirm is False
    assert Level.L1.needs_confirm is False, "L1 是事后告知，不打断"
    assert Level.L2.needs_confirm is True
    assert Level.L3.needs_confirm is True


# ---------------------------------------------------------------- 2. 只升不降

def t_raise():
    lp = LevelPolicy({"read_file": Rule(level=Level.L2)})
    d = lp.resolve("read_file", Level.L0)
    assert d.level is Level.L2, d.level
    assert d.raised and d.reasons, "抬档必须留理由"


def t_cannot_lower():
    lp = LevelPolicy({"delete_files": Rule(level=Level.L0)})
    d = lp.resolve("delete_files", Level.L3)
    assert d.level is Level.L3, f"竟然降到了 {d.level}"
    assert d.ignored_downgrade, "降级请求要被标出来"
    assert any("忽略" in r for r in d.reasons), d.reasons


def t_wildcard_then_specific():
    lp = LevelPolicy({"*": Rule(level=Level.L2), "system_info": Rule(level=Level.L3)})
    assert lp.resolve("system_info", Level.L0).level is Level.L3
    assert lp.resolve("list_dir", Level.L0).level is Level.L2
    # 通配不能把 L3 的动作压下去
    assert lp.resolve("run_command", Level.L3).level is Level.L3


# ---------------------------------------------------------------- 3. 时间段

def t_window_inside():
    lp = LevelPolicy({"write_file": Rule(window=(8 * 60, 23 * 60), outside=Level.L3)},
                     clock=lambda: dt.datetime(2026, 12, 6, 12, 0))
    d = lp.resolve("write_file", Level.L2)
    assert d.level is Level.L2, d.level
    assert not d.reasons


def t_window_outside():
    lp = LevelPolicy({"write_file": Rule(window=(8 * 60, 23 * 60), outside=Level.L3)},
                     clock=lambda: dt.datetime(2026, 12, 6, 23, 30))
    d = lp.resolve("write_file", Level.L2)
    assert d.level is Level.L3, f"窗口外应当升到 L3，实际 {d.level}"
    assert any("不在" in r for r in d.reasons), d.reasons


def t_window_cross_midnight():
    r = Rule(window=(22 * 60, 6 * 60), outside=Level.L3)
    assert r.in_window(23 * 60) is True
    assert r.in_window(2 * 60) is True
    assert r.in_window(12 * 60) is False


# ---------------------------------------------------------------- 4. 端到端

def t_config_raises_read_file_to_l2():
    """验收第一条：配置把 read_file 改 L2 → 必弹确认。"""
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, "a.txt").write_text("hi", encoding="utf-8")
        ex = _exec(tmp, LevelPolicy({"read_file": Rule(level=Level.L2)}))
        assert _needs_confirm(ex, "read_file", {"path": str(Path(tmp, "a.txt"))}), \
            "抬到 L2 之后竟然没弹确认"


def t_config_l0_no_confirm():
    """验收第二条：改 L0 → 不弹。"""
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, "a.txt").write_text("hi", encoding="utf-8")
        ex = _exec(tmp, LevelPolicy({"read_file": Rule(level=Level.L0)}))
        rep = ex.execute("读", "read_file", {"path": str(Path(tmp, "a.txt"))})
        assert rep.status == "verified", rep.status
        assert rep.level == 0, rep.level


def t_l0_but_system_dir_still_rejected():
    """验收第三条：层级再低，也压不过复核的禁止项。

    这一条是整个 B1 的关键 —— 如果"配置成 L0"能绕过系统目录保护，
    那这个功能就是个后门。
    """
    with tempfile.TemporaryDirectory() as tmp:
        ex = _exec(tmp, LevelPolicy({"read_file": Rule(level=Level.L0)}))
        rep = ex.execute("读", "read_file", {"path": "C:/Windows/win.ini"})
        assert rep.status == "rejected", rep.status
        assert "复核" in rep.detail or "系统目录" in rep.detail, rep.detail


def t_auto_medium_only_skips_l2():
    """auto_confirm_medium 只豁免 L2，不能顺手把 L3 也放了。"""
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, "a.txt").write_text("hi", encoding="utf-8")
        ex = _exec(tmp, auto_medium=True)
        # L0 本来就不弹；确认它确实不弹（回归：别把 safe 也算进"要确认"）
        assert not _needs_confirm(ex, "read_file", {"path": str(Path(tmp, "a.txt"))})
        # L2 在 auto_medium 下也不弹
        assert not _needs_confirm(ex, "write_file",
                                  {"path": str(Path(tmp, "b.txt")), "content": "x"})
        # L3：删文件，即使 auto_medium 也必须弹
        assert _needs_confirm(ex, "delete_files", {"dir": tmp, "pattern": "*.nothing"}), \
            "auto_confirm_medium 竟然把 L3 也免确认了"


def t_level_in_audit():
    with tempfile.TemporaryDirectory() as tmp:
        ex = _exec(tmp, LevelPolicy({"read_file": Rule(level=Level.L2)}))
        Path(tmp, "a.txt").write_text("x", encoding="utf-8")
        rep = ex.execute("读", "read_file", {"path": str(Path(tmp, "a.txt"))},
                         confirm_fn=lambda _: True)
        rec = ex.audit.tail(1)[0]
        assert rec["extra"]["level"] == 2, rec["extra"]
        assert rep.confirm_mode == "prompt", rep.confirm_mode


if __name__ == "__main__":
    print("B1 · 权限层级\n")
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
