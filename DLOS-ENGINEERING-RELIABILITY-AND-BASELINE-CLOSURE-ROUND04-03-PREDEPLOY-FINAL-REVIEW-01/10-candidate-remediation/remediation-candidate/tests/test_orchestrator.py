"""C 阶段 · 编排器（CA-01 / CA-06 / CA-09）。

这一组要钉住的**不是"有个类叫 TaskManager"**，而是五件容易做错的事：

    1. 依赖没完成，下游**真的不启动**（不是"启动了但报错"）
    2. 上游没成，下游是 **discarded 而不是 failed** —— 它一次都没跑过
    3. 成环在**提交时**就被拦下，而不是运行期转圈
    4. 一步不可逆 → **整条管道**按 L3 走（抬上去，不是只抬那一步）
    5. 等确认时任务落 stopped 而**不是留在 running** ——
       留在 running 的话，一次没人理的弹窗会让它永远显示"执行中"

还有一条是这一阶段的底线：**开关关着时行为和 v0.19 完全一样**。
它由最后两条断言钉住（一个有 queued 事件，一个没有）。

不需要 pytest，直接 python tests/test_orchestrator.py
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.actions import files as _files  # noqa: F401,E402
from jarvis.actions import shell as _shell  # noqa: F401,E402
from jarvis.actions import system as _system  # noqa: F401,E402
from jarvis.brain import Brain  # noqa: E402
from jarvis.contracts import TaskKind, TaskSpec, TaskState  # noqa: E402
from jarvis.core import AuditLog, Executor, Policy  # noqa: E402
from jarvis.core.executor import NeedsConfirmation  # noqa: E402
from jarvis.core.flags import Flags  # noqa: E402
from jarvis.core.idempotency import IdempotencyStore  # noqa: E402
from jarvis.core.levels import LevelPolicy  # noqa: E402
from jarvis.core.orchestrator import TaskManager, pipeline_floor  # noqa: E402
from jarvis.core.tasks import TaskError, TaskStore  # noqa: E402
from jarvis.llm.router import Router  # noqa: E402
from jarvis.memory import Memory  # noqa: E402

PASS, FAIL = [], []

# 开着的库。Windows 上"还开着的 sqlite 文件"删不掉，退出临时目录时抛
# WinError 32，那个异常会把真正的失败盖住。所以在删目录**之前**关。
_OPEN: list = []


@contextmanager
def _tmp():
    d = tempfile.mkdtemp()
    try:
        yield d
    finally:
        while _OPEN:
            try:
                _OPEN.pop().close()
            except Exception:
                pass
        shutil.rmtree(d, ignore_errors=True)


def check(name, fn):
    try:
        fn()
        PASS.append(name)
        print(f"  [ok]   {name}")
    except AssertionError as e:
        FAIL.append((name, str(e) or "断言失败（无消息）"))
        print(f"  [FAIL] {name} -> {e or '断言失败（无消息）'}")
    except Exception as e:
        FAIL.append((name, f"{type(e).__name__}: {e}"))
        print(f"  [FAIL] {name} -> {type(e).__name__}: {e}")
    finally:
        while _OPEN:
            try:
                _OPEN.pop().close()
            except Exception:
                pass


def _store(tmp: str) -> TaskStore:
    st = TaskStore(Path(tmp) / "tasks.db")
    _OPEN.append(st)
    return st


def _exec(tmp: str, *, confirm: bool = True, idem: bool = False,
          levels: dict | None = None) -> Executor:
    pol = Policy(dir_whitelist=[tmp], confirm_fn=(lambda _: True) if confirm else None,
                 levels=LevelPolicy.from_config(levels or {}))
    store = None
    if idem:
        store = IdempotencyStore(Path(tmp) / "idem.db")
        _OPEN.append(store)
    return Executor(pol, AuditLog(Path(tmp) / "audit.jsonl"), tmp, idempotency=store)


def _task(tid: str, **kw) -> TaskSpec:
    kw.setdefault("call_id", f"call_{tid}")
    kw.setdefault("skill", "disk_free")
    kw.setdefault("args", {})
    return TaskSpec(task_id=tid, **kw)


# ------------------------------------------------------------ 1. 档位下限

def t_pipeline_floor_none_when_reversible():
    assert pipeline_floor([_task("a"), _task("b")]) is None


def t_pipeline_floor_l3_when_any_irreversible():
    """**一步不可逆，整条按 L3。** 用户同意的是"这批文件归档"，
    不是"第 3 步覆盖同名文件" —— 按步骤分别问会把一次同意拆成
    四五次点头，而人点到第三次就不看了。"""
    got = pipeline_floor([_task("a"), _task("b", irreversible=True), _task("c")])
    assert int(got) == 3, got


# ------------------------------------------------------------ 2. 提交期校验

def t_cycle_rejected_at_submit():
    """成环必须在提交时拦下。SQLite 不会因为环报错，它只会让每条任务
    都"等一个永远不来的依赖" —— 界面上是一排 queued，看着像在排队，
    实际是死局。"""
    with _tmp() as tmp:
        mgr = TaskManager(_store(tmp), _exec(tmp))
        try:
            mgr.submit([_task("a", depends_on=("b",)),
                        _task("b", depends_on=("a",))])
        except TaskError as e:
            assert "成环" in str(e), e
            return
        raise AssertionError("成环没被拦下")


def t_missing_dep_rejected_at_submit():
    with _tmp() as tmp:
        mgr = TaskManager(_store(tmp), _exec(tmp))
        try:
            mgr.submit([_task("a", depends_on=("nope",))])
        except TaskError as e:
            assert "不存在" in str(e), e
            return
        raise AssertionError("不存在的依赖没被拦下")


def t_duplicate_call_id_rejected():
    """同一批里两条任务共用一个 call_id 会静默出错：TaskStore.create 按
    call_id 判重，第二条会拿回第一条的行 —— 表现为"管道只跑了一个任务"，
    而且不报错。所以要在提交时明说。"""
    with _tmp() as tmp:
        mgr = TaskManager(_store(tmp), _exec(tmp))
        try:
            mgr.submit([_task("a", call_id="same"), _task("b", call_id="same")])
        except TaskError as e:
            assert "call_id" in str(e), e
            return
        raise AssertionError("重复 call_id 没被拦下")


def t_each_task_gets_own_call_id():
    with _tmp() as tmp:
        st = _store(tmp)
        mgr = TaskManager(st, _exec(tmp))
        ids = mgr.submit([_task("a", call_id=""), _task("b", call_id="")])
        cids = [st.get(i)["call_id"] for i in ids]
        assert all(cids), cids
        assert len(set(cids)) == 2, cids


# ------------------------------------------------------------ 3. 串行推进

def t_two_task_pipeline_runs_in_order():
    """CA-01 的验收原话："串行推进一个两任务管道"。"""
    with _tmp() as tmp:
        st = _store(tmp)
        mgr = TaskManager(st, _exec(tmp))
        ids = mgr.submit([_task("a"), _task("b", depends_on=("a",))])
        out = mgr.run(ids)
        assert [r.task_id for r in out] == ["a", "b"], [r.task_id for r in out]
        assert all(r.state == "succeeded" for r in out), [r.state for r in out]
        assert st.stats()["by_state"] == {"succeeded": 2}, st.stats()


def t_dependency_blocks_until_upstream_done():
    """只提交下游、不跑上游 → 下游一步都不动。"""
    with _tmp() as tmp:
        st = _store(tmp)
        mgr = TaskManager(st, _exec(tmp))
        ids = mgr.submit([_task("a"), _task("b", depends_on=("a",))])
        out = mgr.run([ids[1]])          # 只推下游
        assert out == [], out
        assert st.get("b")["state"] == "created", st.get("b")["state"]
        assert st.get("a")["state"] == "created", st.get("a")["state"]


def t_upstream_failure_discards_downstream():
    """上游没成 → 下游 **discarded 不是 failed**。

    下游一次都没跑过。报 failed 会让失败统计里多出一堆根本没执行的条目，
    而"失败率"是要拿来做决策的数。"""
    with _tmp() as tmp:
        st = _store(tmp)
        mgr = TaskManager(st, _exec(tmp))
        ids = mgr.submit([_task("a", skill="no_such_action"),
                          _task("b", depends_on=("a",))])
        mgr.run(ids)
        assert st.get("a")["state"] == "failed", st.get("a")["state"]
        b = st.get("b")
        assert b["state"] == "discarded", b["state"]
        assert "上游" in b["reason"], b["reason"]


def t_state_machine_leaves_events():
    """每次推进都要留一条迁移事件。少了 queued 那一条，
    后期有了真正的队列，"排队时间"就再也算不出来。"""
    with _tmp() as tmp:
        st = _store(tmp)
        mgr = TaskManager(st, _exec(tmp))
        mgr.run(mgr.submit([_task("a")]))
        seq = [e["to_state"] for e in st.events("a")]
        assert seq == ["created", "queued", "running", "succeeded"], seq


def t_stop_before_start_cancels_all():
    with _tmp() as tmp:
        st = _store(tmp)
        mgr = TaskManager(st, _exec(tmp))
        ids = mgr.submit([_task("a"), _task("b", depends_on=("a",))])
        mgr.stop()
        mgr.run(ids)
        assert st.get("a")["state"] == "discarded", st.get("a")["state"]
        assert st.get("b")["state"] == "discarded", st.get("b")["state"]


def t_pipeline_container_completes_after_children():
    with _tmp() as tmp:
        st = _store(tmp)
        mgr = TaskManager(st, _exec(tmp))
        ids = mgr.submit([
            _task("a1"),
            TaskSpec(task_id="p1", call_id="call_p1", kind=TaskKind.PIPELINE,
                     depends_on=("a1",)),
        ])
        mgr.run(ids)
        assert st.get("a1")["state"] == "succeeded", st.get("a1")["state"]
        assert st.get("p1")["state"] == "succeeded", st.get("p1")["state"]


def t_no_executor_still_schedules():
    """不传执行器时只调度、不动系统。这条口子是给测试用的 ——
    想验证调度逻辑而不想真的碰文件时，把执行层摘掉。"""
    with _tmp() as tmp:
        st = _store(tmp)
        mgr = TaskManager(st, None)
        mgr.run(mgr.submit([_task("a")]))
        assert st.get("a")["state"] == "succeeded", st.get("a")["state"]


# ------------------------------------------------------------ 4. 不可逆标记

def t_irreversible_raises_whole_pipeline():
    with _tmp() as tmp:
        st = _store(tmp)
        mgr = TaskManager(st, _exec(tmp))
        ids = mgr.submit([_task("a"),
                          _task("b", skill="write_file", irreversible=True,
                                args={"path": str(Path(tmp) / "x.txt"),
                                      "content": "1", "overwrite": True}),
                          _task("c", depends_on=("b",))])
        levels = [st.get(i)["level_hint"] for i in ids]
        assert levels == [3, 3, 3], levels


def t_irreversible_forces_confirmation():
    """`disk_free` 本来是 L0（只读，从不弹窗）。挂上不可逆标记之后
    **必须弹确认** —— 这就是"整体按 L3 走"的实际效果。"""
    with _tmp() as tmp:
        st = _store(tmp)
        mgr = TaskManager(st, _exec(tmp, confirm=False))
        spec = _task("a", irreversible=True)
        mgr.submit([spec])
        try:
            mgr.run(["a"])
        except NeedsConfirmation as nc:
            assert int(nc.level) == 3, nc.level
            assert st.get("a")["state"] == "stopped", st.get("a")["state"]
            return
        raise AssertionError("不可逆任务没有要求确认")


def t_irreversible_reason_in_audit():
    """抬升的理由要落进审计 —— 事后问"为什么这条只读命令弹了确认"，
    答案必须能在记录里找到，而不是靠人回忆当时的配置。"""
    with _tmp() as tmp:
        ex = _exec(tmp, confirm=False)
        mgr = TaskManager(_store(tmp), ex)
        try:
            mgr.run_action("查一下", "disk_free", {}, call_id="call_irr",
                           irreversible=True)
        except NeedsConfirmation as nc:
            assert int(nc.level) == 3, nc.level
            assert "不可逆" in nc.summary, nc.summary
            mgr.resume(nc.task_id, "查一下", "disk_free", {}, allow=True,
                       call_id="call_irr")
        else:
            raise AssertionError("不可逆任务没有要求确认")
        recs = ex.audit.by_call("call_irr")
        reasons = " ".join(recs[-1]["extra"].get("level_reasons") or [])
        assert "不可逆" in reasons, reasons


# ------------------------------------------------------------ 5. 确认与恢复

def t_confirmation_parks_task_then_resume():
    """等确认时落 stopped，**不是留在 running**。

    留在 running 的话，一次没人理的弹窗会让这条任务永远显示"执行中"，
    而界面上没有任何东西能把它推走。"""
    with _tmp() as tmp:
        st = _store(tmp)
        p = Path(tmp) / "a.txt"
        args = {"path": str(p), "content": "hi", "overwrite": True}
        mgr = TaskManager(st, _exec(tmp, confirm=False))
        mgr.submit([_task("a", skill="write_file", args=args)])
        try:
            mgr.run(["a"])
        except NeedsConfirmation:
            pass
        assert st.get("a")["state"] == "stopped", st.get("a")["state"]

        rep = mgr.resume("a", "写文件", "write_file", args, allow=True, call_id="call_a")
        assert rep.status == "verified", rep.status
        assert st.get("a")["state"] == "succeeded", st.get("a")["state"]
        assert p.read_text(encoding="utf-8") == "hi"


def t_resume_denied_marks_failed():
    with _tmp() as tmp:
        st = _store(tmp)
        args = {"path": str(Path(tmp) / "a.txt"), "content": "hi", "overwrite": True}
        mgr = TaskManager(st, _exec(tmp, confirm=False))
        mgr.submit([_task("a", skill="write_file", args=args)])
        try:
            mgr.run(["a"])
        except NeedsConfirmation:
            pass
        rep = mgr.resume("a", "写文件", "write_file", args, allow=False, call_id="call_a")
        assert rep.status == "denied", rep.status
        assert st.get("a")["state"] == "failed", st.get("a")["state"]


def t_reap_stale_marks_interrupted_without_redo():
    """进程重启后把 running 标成 interrupted，**且绝不重做** ——
    interrupted 的含义是"不知道它做到哪了"，有副作用的操作重做一次
    就是两次。"""
    with _tmp() as tmp:
        st = _store(tmp)
        mgr = TaskManager(st, _exec(tmp))
        mgr.submit([_task("a")])
        st.mark_running("a", "假装跑到一半进程没了")
        n = mgr.reap_stale()
        assert n == 1, n
        assert st.get("a")["state"] == "interrupted", st.get("a")["state"]
        # 再跑一次也不会把它捡起来
        assert mgr.run(["a"]) == []
        assert st.get("a")["state"] == "interrupted", st.get("a")["state"]


def t_same_call_id_returns_same_task():
    with _tmp() as tmp:
        st = _store(tmp)
        mgr = TaskManager(st, _exec(tmp, idem=True))
        _rep1, t1 = mgr.run_action("查", "disk_free", {}, call_id="call_x")
        _rep2, t2 = mgr.run_action("查", "disk_free", {}, call_id="call_x")
        assert t1 == t2, (t1, t2)
        assert st.stats()["tasks"] == 1, st.stats()


# ------------------------------------------------------------ 6. 开关接线

def _brain(tmp: str, st: TaskStore, *, on: bool, levels: dict | None = None):
    ex = _exec(tmp, confirm=False if levels else True, levels=levels)
    mem = Memory(Path(tmp) / "memory.db")
    _OPEN.append(mem)
    mgr = TaskManager(st, ex)
    flags = Flags(orchestrator_enabled=on)
    return Brain(Router(use_llm=False), ex, mem, tasks=st,
                 orchestrator=mgr, flags=flags), ex, mgr


def t_flag_off_uses_old_path():
    """**开关关着 = v0.19 的行为。**

    注意两种路径的迁移序列**是一样的**（老路的 mark_running 也会补一条
    queued），所以不能靠序列区分 —— 只能靠"编排器有没有真的被调用"。
    这正是"开关关闭时行为与未加前一致"该有的样子：从外面看不出区别。"""
    with _tmp() as tmp:
        st = _store(tmp)
        b, _ex, mgr = _brain(tmp, st, on=False)
        b.handle("C 盘还剩多少空间")
        assert mgr.runs == 0, f"编排器被调用了 {mgr.runs} 次"
        seq = [e["to_state"] for e in st.events(st.list()[0]["task_id"])]
        assert seq == ["created", "queued", "running", "succeeded"], seq


def t_flag_on_drives_state_machine():
    with _tmp() as tmp:
        st = _store(tmp)
        b, _ex, mgr = _brain(tmp, st, on=True)
        b.handle("C 盘还剩多少空间")
        assert mgr.runs == 1, mgr.runs
        seq = [e["to_state"] for e in st.events(st.list()[0]["task_id"])]
        assert seq == ["created", "queued", "running", "succeeded"], seq


def t_flag_on_confirm_round_trip():
    """开着编排器时，确认这条路也要把任务推完 —— 不能因为
    "走的是另一条分支"就把任务卡在 stopped。"""
    with _tmp() as tmp:
        st = _store(tmp)
        b, _ex, mgr = _brain(tmp, st, on=True, levels={"disk_free": "L2"})
        try:
            b.handle("C 盘还剩多少空间")
        except NeedsConfirmation as nc:
            assert nc.task_id, "NeedsConfirmation 没带 task_id"
            assert st.get(nc.task_id)["state"] == "stopped", st.get(nc.task_id)
            b.confirm(nc.request, nc.action, nc.params, True,
                      call_id=nc.call_id, task_id=nc.task_id)
            assert st.get(nc.task_id)["state"] == "succeeded", st.get(nc.task_id)
            return
        raise AssertionError("这条指令没有要求确认，测试前提不成立")


def t_orchestrator_not_installed_is_old_behaviour():
    """装了任务表但没装编排器 → 老路。这一条钉的是"装配缺失不改变行为"。"""
    with _tmp() as tmp:
        st = _store(tmp)
        ex = _exec(tmp)
        mem = Memory(Path(tmp) / "memory.db")
        _OPEN.append(mem)
        b = Brain(Router(use_llm=False), ex, mem, tasks=st,
                  flags=Flags(orchestrator_enabled=True))
        b.handle("C 盘还剩多少空间")
        seq = [e["to_state"] for e in st.events(st.list()[0]["task_id"])]
        assert seq == ["created", "queued", "running", "succeeded"], seq


if __name__ == "__main__":
    print("C 阶段 · 编排器（CA-01 / CA-06 / CA-09）\n")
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
