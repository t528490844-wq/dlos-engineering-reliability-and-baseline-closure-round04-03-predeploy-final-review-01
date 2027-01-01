"""B4 · 结果分类与 call_id。

三件事：

1. **八类状态**。原来五类（verified / unverified / failed / denied / rejected），
   补上 `timeout` —— 超时和失败的处理方式不同：失败值得原样重试，
   超时值得改参数。混成"执行失败"的话，用户会一直重试一条永远超时的命令。
   v1.2 再补两个**只占位、前期不写入**的（需求 item 7）：`interrupted`、
   `rolled_back`。

2. **call_id 贯穿**。验收原话："一次调用能用 call_id 串起
   意图 → 权限判定 → 执行 → 结果"。所以这里做的不是"字段存在"，
   而是"同一个 id 在三个地方出现，且能反查回整条链"：
     - NeedsConfirmation.call_id（权限判定那一步）
     - ExecutionReport.call_id（结果那一步）
     - 审计记录里的 call_id（事后反查）
     - /api/audit?call_id= 能把它们拼回来

3. **task_id 贯穿**（需求 item 1/6）。执行器的请求、报告、审计三处都要有，
   且能按 task_id 反查整个任务下的全部调用。

不需要 pytest，直接 python tests/test_callid.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.actions import files as _files  # noqa: F401,E402
from jarvis.actions import shell as _shell  # noqa: F401,E402
from jarvis.actions import system as _system  # noqa: F401,E402
from jarvis.core import AuditLog, Executor, Policy  # noqa: E402
from jarvis.core.executor import STATUSES, NeedsConfirmation  # noqa: E402
from jarvis.core.levels import LevelPolicy, Rule  # noqa: E402
from jarvis.core.levels import Level  # noqa: E402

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


def _exec(tmp: str, levels: LevelPolicy | None = None) -> Executor:
    pol = Policy(dir_whitelist=[tmp], levels=levels, confirm_fn=lambda _: False)
    return Executor(pol, AuditLog(Path(tmp) / "audit.jsonl"), tmp)


# ---------------------------------------------------------------- 1. 八类状态

def t_eight_statuses():
    assert len(STATUSES) == 8, STATUSES
    for s in ("verified", "unverified", "failed", "timeout", "denied", "rejected"):
        assert s in STATUSES, s
    # 需求 item 7：先占枚举位，前期不写入。
    for s in ("interrupted", "rolled_back"):
        assert s in STATUSES, s


def t_placeholder_statuses_never_produced():
    """两个占位状态**前期一行都不写**。

    这条断言不是"检查有没有实现"，是防止有人为了让枚举"看起来有用"
    提前把它们塞进某条分支 —— 那会让统计口径在功能还没做之前就变脏，
    而"这一栏历来没有数据"和"这一栏是新加的"事后分不清。
    """
    with tempfile.TemporaryDirectory() as tmp:
        ex = _exec(tmp)
        seen = set()
        # 走几条典型路径：成功、参数错、降级外的拒绝
        seen.add(ex.execute("查系统", "system_info", {}).status)
        seen.add(ex.execute("x", "system_info", {"nope": 1}).status)
        seen.add(ex.execute("x", "不存在的动作", {}).status)
        assert "interrupted" not in seen, seen
        assert "rolled_back" not in seen, seen


def t_placeholder_statuses_render():
    """万一出现了也要能说人话。掉到 [未知] 会让人以为程序坏了。"""
    from jarvis.core.executor import ExecutionReport
    for st, word in (("interrupted", "中断"), ("rolled_back", "回滚")):
        rep = ExecutionReport(request="x", action="a", args={}, status=st,
                              ok=False, detail="")
        assert word in rep.render(), rep.render()


def t_timeout_is_its_own_status():
    """真跑一条会超时的命令，断言它落到 timeout 而不是 failed。"""
    with tempfile.TemporaryDirectory() as tmp:
        ex = _exec(tmp)
        rep = ex.execute("等它超时", "run_command",
                         {"cmd": "ping -n 20 127.0.0.1", "timeout": 1},
                         confirm_fn=lambda _: True)
        assert rep.status == "timeout", f"{rep.status}: {rep.detail}"
        assert "超时" in rep.render(), rep.render()
        # 超时也要留下被杀之前的输出，否则查不出为什么跑飞
        assert rep.data.get("output") is not None, rep.data


def t_timeout_recorded_in_audit():
    with tempfile.TemporaryDirectory() as tmp:
        ex = _exec(tmp)
        ex.execute("x", "run_command",
                   {"cmd": "ping -n 20 127.0.0.1", "timeout": 1},
                   confirm_fn=lambda _: True)
        rec = ex.audit.tail(1)[0]
        assert rec["status"] == "timeout", rec["status"]


# ---------------------------------------------------------------- 2. call_id

def t_generated_when_missing():
    with tempfile.TemporaryDirectory() as tmp:
        ex = _exec(tmp)
        rep = ex.execute("查系统", "system_info", {})
        assert rep.call_id.startswith("call_"), rep.call_id
        assert len(rep.call_id) > 8


def t_preserved_when_given():
    with tempfile.TemporaryDirectory() as tmp:
        ex = _exec(tmp)
        rep = ex.execute("查系统", "system_info", {}, call_id="call_fixed001")
        assert rep.call_id == "call_fixed001", rep.call_id


def t_same_id_across_confirm():
    """权限判定那一步（NeedsConfirmation）和结果那一步（Report）必须是同一个 id。"""
    with tempfile.TemporaryDirectory() as tmp:
        ex = _exec(tmp, LevelPolicy({"read_file": Rule(level=Level.L2)}))
        Path(tmp, "a.txt").write_text("hi", encoding="utf-8")
        args = {"path": str(Path(tmp, "a.txt"))}
        try:
            ex.execute("读", "read_file", args)
            raise AssertionError("该弹确认却直接执行了")
        except NeedsConfirmation as nc:
            cid = nc.call_id
        assert cid.startswith("call_"), cid
        rep = ex.execute("读", "read_file", args, confirm_fn=lambda _: True,
                         call_id=cid)
        assert rep.call_id == cid, f"{rep.call_id} != {cid}"


def t_chain_by_call_id():
    """一次调用留下两条记录（先拒后执行），能用同一个 call_id 拼回来。"""
    with tempfile.TemporaryDirectory() as tmp:
        ex = _exec(tmp, LevelPolicy({"read_file": Rule(level=Level.L2)}))
        Path(tmp, "a.txt").write_text("hi", encoding="utf-8")
        args = {"path": str(Path(tmp, "a.txt"))}
        try:
            ex.execute("读", "read_file", args)
        except NeedsConfirmation as nc:
            cid = nc.call_id
        # 第一次：用户拒绝
        ex.execute("读", "read_file", args, confirm_fn=lambda _: False, call_id=cid)
        # 第二次：用户允许
        ex.execute("读", "read_file", args, confirm_fn=lambda _: True, call_id=cid)

        chain = ex.audit.by_call(cid)
        assert len(chain) == 2, [r["status"] for r in chain]
        assert [r["status"] for r in chain] == ["denied", "verified"], \
            [r["status"] for r in chain]
        assert all(r["call_id"] == cid for r in chain)


def t_audit_extra_has_call_id():
    """extra 里也留一份 —— 老的审计查看器只读 extra，没有它会看不见这个字段。"""
    with tempfile.TemporaryDirectory() as tmp:
        ex = _exec(tmp)
        rep = ex.execute("查系统", "system_info", {})
        rec = ex.audit.tail(1)[0]
        assert rec["extra"]["call_id"] == rep.call_id


def t_report_dict_shape():
    with tempfile.TemporaryDirectory() as tmp:
        ex = _exec(tmp, LevelPolicy({"read_file": Rule(level=Level.L2)}))
        Path(tmp, "a.txt").write_text("hi", encoding="utf-8")
        rep = ex.execute("读", "read_file", {"path": str(Path(tmp, "a.txt"))},
                         confirm_fn=lambda _: True)
        d = rep.as_dict()
        for k in ("call_id", "level", "confirm_mode", "sandboxed", "status"):
            assert k in d, f"报告里缺 {k}"
        assert d["level"] == 2, d["level"]
        assert d["confirm_mode"] == "prompt", d["confirm_mode"]


def t_sandbox_flag_in_report():
    with tempfile.TemporaryDirectory() as tmp:
        ex = _exec(tmp)
        rep = ex.execute("查", "run_command", {"cmd": "echo hi"}, confirm_fn=lambda _: True)
        assert rep.status == "verified", rep.status
        assert rep.sandboxed is True, "run_command 没走沙箱"
        assert rep.data.get("sandboxed") is True


# ---------------------------------------------------------------- 3. task_id

def t_task_id_reaches_report_and_audit():
    """task_id 要在三处出现：请求（参数）→ 报告 → 审计。

    需求 item 1 的原文是"路由输出、执行器请求、技能调用、子模型派发、
    记忆写入、审计写入，全部透传 call_id"。task_id 是同一条要求里的
    另一个 id，走的是同一条链 —— 它的用途是把"一个任务下的多次调用"
    聚成一条线，而这条线只能在写入的那一刻就记下来。
    """
    with tempfile.TemporaryDirectory() as tmp:
        ex = _exec(tmp)
        rep = ex.execute("查系统", "system_info", {},
                         call_id="call_t1", task_id="task_abc")
        assert rep.task_id == "task_abc", rep.task_id
        assert rep.as_dict()["task_id"] == "task_abc"
        rec = ex.audit.tail(1)[0]
        assert rec["task_id"] == "task_abc", rec["task_id"]


def t_task_id_defaults_empty():
    """没有编排器时 task_id 是空串 —— 不是 None。

    空串让 `if task_id:` 和 `WHERE task_id=''` 两种写法都成立；
    None 会让"按任务查"变成"查所有 task_id 为 NULL 的行"，
    而那个集合在 SQL 里连自己都不等于自己。
    """
    with tempfile.TemporaryDirectory() as tmp:
        ex = _exec(tmp)
        rep = ex.execute("查系统", "system_info", {})
        assert rep.task_id == "", repr(rep.task_id)
        assert ex.audit.tail(1)[0]["task_id"] == ""


def t_audit_by_task_collects_all_calls():
    """同一个 task_id 下的多次调用要能一起捞出来（迭代、重试、子调用）。

    一个任务有多次调用，所以 task_id 和 call_id 是 1:N —— 这条关系
    现在定死，后期不改。查错时要先看任务线，再顺着线看某一次具体调用。
    """
    with tempfile.TemporaryDirectory() as tmp:
        ex = _exec(tmp)
        ex.execute("查系统", "system_info", {}, call_id="call_1", task_id="task_x")
        ex.execute("查系统", "system_info", {}, call_id="call_2", task_id="task_x")
        ex.execute("查系统", "system_info", {}, call_id="call_3", task_id="task_y")
        rows = ex.audit.by_task("task_x")
        assert len(rows) == 2, [r["call_id"] for r in rows]
        assert {r["call_id"] for r in rows} == {"call_1", "call_2"}
        assert len(ex.audit.by_task("")) == 0, "空 task_id 不该返回全部记录"


def t_skill_sees_ids_in_context():
    """动作的 handler 也要拿得到 id（ActionContext）。

    为什么：有副作用的动作自己想在产品里留个溯源标记 ——
    "这个文件是哪一次调用写的"。等编排器要按 id 归档产物时再让 handler
    去问执行器要 id，那条路走不通（handler 拿不到执行器）。
    """
    from jarvis.actions import ActionContext
    from jarvis.core.executor import Executor as Ex

    seen = {}

    def _peek(args, ctx):
        seen["call_id"] = ctx.call_id
        seen["task_id"] = ctx.task_id
        from jarvis.actions import ActionResult
        return ActionResult(ok=True, detail="peek")

    from jarvis.actions import REGISTRY, ActionSpec, ParamSpec, VerifyResult
    from jarvis.core.policy import Risk
    with tempfile.TemporaryDirectory() as tmp:
        ex = _exec(tmp)
        # 直接借用执行器自己那份 ctx 的形状，避免手工拼 Policy
        assert isinstance(ex.ctx, ActionContext)
        spec = ActionSpec(
            name="_peek_ids", desc="", params={}, risk=Risk.SAFE,
            handler=_peek,
            verifier=lambda a, r, c: VerifyResult(True, "ok"),
            summarize=lambda a: "peek",
        )
        REGISTRY[spec.name] = spec
        try:
            rep = ex.execute("看", "_peek_ids", {}, call_id="call_peek",
                             task_id="task_peek")
        finally:
            REGISTRY.pop(spec.name, None)
        assert rep.status == "verified", rep.detail
        assert seen == {"call_id": "call_peek", "task_id": "task_peek"}, seen


def t_shared_ctx_not_mutated():
    """执行器给 handler 的是**副本**。直接改共享的 ctx，两个并发调用
    会互相覆盖对方的 id —— 而这种错只在高并发下偶发，本地永远测不出来。"""
    with tempfile.TemporaryDirectory() as tmp:
        ex = _exec(tmp)
        before = (ex.ctx.call_id, ex.ctx.task_id)
        ex.execute("查系统", "system_info", {}, call_id="call_zz", task_id="task_zz")
        assert (ex.ctx.call_id, ex.ctx.task_id) == before, "共享 ctx 被改了"


def t_report_dict_shape_has_new_fields():
    with tempfile.TemporaryDirectory() as tmp:
        ex = _exec(tmp)
        d = ex.execute("查系统", "system_info", {}).as_dict()
        for k in ("call_id", "task_id", "replayed"):
            assert k in d, f"报告里缺 {k}"
        assert d["replayed"] is False


if __name__ == "__main__":
    print("B4 · 结果分类与 call_id\n")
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
