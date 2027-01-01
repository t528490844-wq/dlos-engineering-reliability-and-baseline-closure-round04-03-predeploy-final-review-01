"""C 阶段 · 规划层（一句话 → 多步任务）。

这一组要钉住的**不是"能拆出步骤"**，而是七件容易做错的事：

    1. 规则能拆的句子，不问模型（确定性优先）
    2. 任何一个子句认不出来 → 整句交给模型，不搞"认出一半就执行一半"
    3. 模型编的动作名、编的路径、指向后面的依赖 —— 全部作废**整份计划**
    4. 不可逆标记由代码按技能声明判定，不采信模型的说法
    5. 多步计划**先给用户看，不直接执行**
    6. 单步计划走老路（不为了"统一"把简单情况也塞进编排器）
    7. 规划层关着 / 编排器没装 → 行为和以前完全一样

第 3 条是这一组里最重要的。一个 5 步计划里错一步，用户看到的是
"前四步都成了、第五步炸了"，而前四步已经动过他的文件。

不需要 pytest，直接 python tests/test_planner.py
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.actions import files as _files  # noqa: F401,E402
from jarvis.actions import shell as _shell  # noqa: F401,E402
from jarvis.actions import system as _system  # noqa: F401,E402
from jarvis.brain import Brain  # noqa: E402
from jarvis.core import AuditLog, Executor, Policy  # noqa: E402
from jarvis.core.flags import Flags  # noqa: E402
from jarvis.core.idempotency import IdempotencyStore  # noqa: E402
from jarvis.core.orchestrator import TaskManager  # noqa: E402
from jarvis.core.tasks import TaskStore  # noqa: E402
from jarvis.llm.planner import Planner, PlanSet, plan_by_rules, split_clauses  # noqa: E402
from jarvis.llm.router import Router  # noqa: E402
from jarvis.memory import Memory  # noqa: E402

PASS, FAIL = [], []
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


class FakeModel:
    """假模型：返回预先写好的 JSON 文本。"""

    def __init__(self, payload):
        self.payload = payload
        self.calls = 0

    def __call__(self, messages, max_tokens=800):
        self.calls += 1
        return self.payload if isinstance(self.payload, str) else json.dumps(self.payload)


def _plan(steps):
    return PlanSet(steps=steps, source="llm")


# ------------------------------------------------------------ 1. 拆句

def t_split_on_then():
    got = split_clauses("列出 C:\\Windows 里有什么文件，然后查一下 C 盘还剩多少空间")
    assert len(got) == 2, got
    assert got[0].startswith("列出"), got


def t_no_split_returns_empty():
    """**返回空列表，不是返回原文。** 返回原文会让调用方误以为
    "拆成功了，只有一句"，于是拿着整句去走规则。"""
    assert split_clauses("C 盘还剩多少空间") == []
    assert split_clauses("你好") == []


def t_rule_plan_two_steps():
    p = plan_by_rules("列出 C:\\Windows 里有什么文件，然后查一下 C 盘还剩多少空间")
    assert p.ok, p.note
    assert [s.skill for s in p.steps] == ["list_dir", "disk_free"], [s.skill for s in p.steps]
    assert p.steps[0].depends_on == (), p.steps[0].depends_on
    assert p.steps[1].depends_on == (0,), p.steps[1].depends_on
    assert p.source == "rule"


def t_rule_plan_gives_up_when_a_clause_is_unknown():
    """两个子句认出一个 → **整体放弃**，交给模型。

    只执行前半句的话，用户会以为后半句被理解了，实际没有。"""
    p = plan_by_rules("列出 C:\\Windows 里有什么文件，然后给我讲个笑话")
    assert not p.ok, [s.skill for s in p.steps]
    assert "第 2 句" in p.note, p.note


# ------------------------------------------------------------ 2. 模型校验

def t_model_two_steps_ok():
    m = FakeModel({"steps": [
        {"skill": "disk_free", "args": {"path": "C:\\"}, "why": "看 C 盘"},
        {"skill": "system_info", "args": {}, "depends_on": [0], "why": "看系统"},
    ]})
    p = Planner(m).plan("先看 C 盘空间，再看系统信息")
    assert p.ok, p.note
    assert len(p.steps) == 2, p.steps
    assert p.steps[1].depends_on == (0,), p.steps[1].depends_on
    assert p.source == "llm"


def t_unknown_skill_drops_whole_plan():
    """模型编了一个动作名 → **整份计划作废**，不是"跳过那一步"。"""
    m = FakeModel({"steps": [
        {"skill": "disk_free", "args": {"path": "C:\\"}},
        {"skill": "format_everything", "args": {}},
    ]})
    p = Planner(m).plan("先看 C 盘空间，再格式化")
    assert not p.ok, p.steps
    assert "不在动作清单" in p.note, p.note


def t_bad_args_drops_whole_plan():
    """参数在**提交前**校验。放到执行时才发现，用户已经为一个
    注定失败的计划点过头了。"""
    m = FakeModel({"steps": [
        {"skill": "disk_free", "args": {"path": "C:\\"}},
        {"skill": "write_file", "args": {"content": "只有内容没有路径"}},
    ]})
    p = Planner(m).plan("先看空间再写点东西")
    assert not p.ok, p.steps
    assert "参数不合法" in p.note, p.note


def t_forward_dependency_drops_plan():
    """依赖只能指向更早的步骤 —— 这条约束把环从结构上排除了。"""
    m = FakeModel({"steps": [
        {"skill": "disk_free", "args": {"path": "C:\\"}, "depends_on": [1]},
        {"skill": "system_info", "args": {}},
    ]})
    p = Planner(m).plan("随便说点什么")
    assert not p.ok, p.steps
    assert "更早" in p.note, p.note


def t_self_dependency_drops_plan():
    m = FakeModel({"steps": [{"skill": "disk_free", "args": {"path": "C:\\"},
                              "depends_on": [0]}]})
    p = Planner(m).plan("看 C 盘空间")
    assert not p.ok, p.steps


def t_too_many_steps_drops_plan():
    m = FakeModel({"steps": [{"skill": "system_info", "args": {}} for _ in range(9)]})
    p = Planner(m).plan("干九件事")
    assert not p.ok, p.steps
    assert "超过上限" in p.note, p.note


def t_fabricated_path_drops_plan():
    """模型很擅长补全一个"看起来合理"的路径。猜错的路径要么不存在，
    要么存在但不是用户的 —— 后者更糟。"""
    m = FakeModel({"steps": [
        {"skill": "disk_free", "args": {"path": "C:\\"}},
        {"skill": "write_file", "args": {"path": "C:\\Users\\你\\Desktop\\a.txt",
                                         "content": "hi", "overwrite": True}},
    ]})
    p = Planner(m).plan("先看空间，然后把结果写到桌面")
    assert not p.ok, p.steps
    assert "找不到依据" in p.note, p.note


def t_traceable_path_is_accepted():
    m = FakeModel({"steps": [
        {"skill": "disk_free", "args": {"path": "C:\\"}},
        {"skill": "write_file", "args": {"path": "D:\\x.txt", "content": "hi",
                                         "overwrite": True}},
    ]})
    p = Planner(m).plan("先看 C 盘空间，然后把结果写到 D:\\x.txt")
    assert p.ok, p.note
    assert p.steps[1].args["path"] == "D:\\x.txt", p.steps[1].args


def t_irreversible_comes_from_risk_not_model():
    """模型说"这步安全"不作数。标记直接看技能声明的风险 ——
    技能作者写死的属性，比模型的自我评估可靠。"""
    m = FakeModel({"steps": [
        {"skill": "disk_free", "args": {"path": "C:\\"}},
        {"skill": "delete_files", "args": {"dir": "D:\\tmp", "pattern": "*.log"},
         "depends_on": [0]},
    ]})
    p = Planner(m).plan("先看空间，然后把 D:\\tmp 里的日志删掉")
    assert p.ok, p.note
    assert p.steps[1].irreversible is True, p.steps[1]
    assert p.steps[0].irreversible is False, p.steps[0]
    assert p.level == 3, p.level


def t_single_step_needs_intent_support():
    """只有一步时，要求"这句话里确实提到了这个动作" ——
    和 Router 里 `intent_supported` 是同一道锁。"""
    m = FakeModel({"steps": [{"skill": "screenshot", "args": {}}]})
    p = Planner(m).plan("今天天气怎么样")
    assert not p.ok, p.steps
    assert "对不上" in p.note, p.note


def t_model_returns_nothing():
    m = FakeModel({"steps": []})
    p = Planner(m).plan("给我讲个笑话")
    assert not p.ok, p.steps


# ------------------------------------------------------------ 3. Brain 接线

def _exec(tmp: str, *, confirm: bool = False) -> Executor:
    pol = Policy(dir_whitelist=[tmp], confirm_fn=None if not confirm else (lambda _: True))
    store = IdempotencyStore(Path(tmp) / "idem.db")
    _OPEN.append(store)
    return Executor(pol, AuditLog(Path(tmp) / "audit.jsonl"), tmp, idempotency=store)


def _brain(tmp: str, *, on: bool = True, planner=True, model=None):
    st = TaskStore(Path(tmp) / "tasks.db")
    _OPEN.append(st)
    ex = _exec(tmp)
    mem = Memory(Path(tmp) / "memory.db")
    _OPEN.append(mem)
    mgr = TaskManager(st, ex)
    flags = Flags(orchestrator_enabled=on, planner_enabled=on)
    pl = Planner(model) if planner else None
    b = Brain(Router(use_llm=False), ex, mem, tasks=st, orchestrator=mgr,
              flags=flags, planner=pl)
    return b, ex, st, mgr


def t_brain_returns_need_plan_and_does_not_execute():
    """多步计划**先给用户看**。这条断言钉的是"什么都没做"——
    任务表里一条记录都不该有。"""
    with _tmp() as tmp:
        b, _ex, st, _m = _brain(tmp)
        turn = b.handle(f"列出 {tmp} 里有什么文件，然后查一下 C 盘还剩多少空间")
        assert turn.kind == "need_plan", turn.kind
        assert len(turn.plan["steps"]) == 2, turn.plan
        assert "分 2 步" in turn.text, turn.text
        assert st.stats()["tasks"] == 0, st.stats()


def t_brain_run_plan_executes_all_steps():
    with _tmp() as tmp:
        b, _ex, st, mgr = _brain(tmp)
        turn = b.handle(f"列出 {tmp} 里有什么文件，然后查一下 C 盘还剩多少空间")
        out = b.run_plan(turn.plan["steps"], True, call_id=turn.call_id)
        assert out.kind == "report", out.kind
        assert "2 步" in out.text, out.text
        # 任务表里是"2 个子任务 + 1 个容器"，都该是 succeeded。
        # 容器也是任务行 —— 它是"整份计划"这个节点，不是多余的记录。
        rows = st.list()
        assert st.stats()["by_state"] == {"succeeded": 3}, st.stats()
        assert sum(1 for r in rows if r["kind"] == "action") == 2, rows
        assert sum(1 for r in rows if r["kind"] == "pipeline") == 1, rows
        assert mgr.runs == 2, mgr.runs


def t_brain_run_plan_denied_does_nothing():
    with _tmp() as tmp:
        b, _ex, st, _m = _brain(tmp)
        turn = b.handle(f"列出 {tmp} 里有什么文件，然后查一下 C 盘还剩多少空间")
        out = b.run_plan(turn.plan["steps"], False, call_id=turn.call_id)
        assert out.kind == "rejected", out.kind
        assert st.stats()["tasks"] == 0, st.stats()


def t_plan_confirm_grants_session_allow_for_medium():
    """计划确认 = 对计划里每个 L2 动作点了一次"本会话允许"。

    这条行为**写在卡片上**，不是偷偷做的 —— 用户有权知道这次点头
    覆盖了多大范围。"""
    with _tmp() as tmp:
        p = Path(tmp) / "a.txt"
        b, ex, st, _m = _brain(tmp)
        steps = [{"skill": "write_file",
                  "args": {"path": str(p), "content": "hi", "overwrite": True},
                  "depends_on": [], "irreversible": False, "why": "写个文件"}]
        b.run_plan(steps, True, call_id="call_allow")
        assert "write_file" in ex.policy.session_allow, ex.policy.session_allow
        assert p.read_text(encoding="utf-8") == "hi"


def t_plan_does_not_session_allow_destructive():
    with _tmp() as tmp:
        b, ex, _st, _m = _brain(tmp)
        steps = [{"skill": "delete_files", "args": {"dir": tmp, "pattern": "*.nope"},
                  "depends_on": [], "irreversible": True, "why": "删"}]
        try:
            b.run_plan(steps, True, call_id="call_del")
        except Exception:
            pass
        assert "delete_files" not in ex.policy.session_allow, ex.policy.session_allow


def t_planner_off_means_no_plan():
    """开关关着 → 不拆，行为和 v0.19 一样。

    **注意它会只做前半句。** 这是老行为，不是这一轮引入的：
    一条规则命中"列出 C:\\Windows"，后半句就被静默丢掉了。
    规划层存在的全部理由就是修这个 —— 所以这条断言既钉"关掉不改变行为"，
    也钉住"关掉之后确实有这个缺陷"。"""
    with _tmp() as tmp:
        b, _ex, st, _m = _brain(tmp, on=False)
        turn = b.handle(f"列出 {tmp} 里有什么文件，然后查一下 C 盘还剩多少空间")
        assert turn.kind != "need_plan", turn.kind
        assert turn.kind == "report", turn.kind
        assert st.stats()["tasks"] == 1, st.stats()


def t_planner_needs_orchestrator():
    """规划层要求编排器也开着 —— 拆出来的计划没人执行就等于把话拆碎丢掉。"""
    with _tmp() as tmp:
        st = TaskStore(Path(tmp) / "tasks.db")
        _OPEN.append(st)
        ex = _exec(tmp)
        mem = Memory(Path(tmp) / "memory.db")
        _OPEN.append(mem)
        b = Brain(Router(use_llm=False), ex, mem, tasks=st,
                  flags=Flags(planner_enabled=True), planner=Planner(None))
        assert b._planner_on() is False
        assert b._orch_on() is False


# ------------------------------------------------------------ 4. 计划 → 任务

def t_submit_plan_creates_container_and_children():
    with _tmp() as tmp:
        st = TaskStore(Path(tmp) / "tasks.db")
        _OPEN.append(st)
        mgr = TaskManager(st, None)
        steps = [{"skill": "disk_free", "args": {"path": "C:\\"}, "depends_on": []},
                 {"skill": "disk_free", "args": {"path": "D:\\"}, "depends_on": [0]}]
        ids = mgr.submit_plan(steps, call_id="call_p")
        plan_id = ids[-1]
        kids = st.children(plan_id)
        assert len(kids) == 2, [k["task_id"] for k in kids]
        assert all(k["parent_task_id"] == plan_id for k in kids), kids
        assert st.get(plan_id)["kind"] == "pipeline", st.get(plan_id)
        mgr.run(ids)
        assert st.get(plan_id)["state"] == "succeeded", st.get(plan_id)["state"]


def t_plan_with_write_step_parks_then_continues():
    """计划里第 1 步要确认 → 停在 stopped；用户点头之后，
    **第 2 步必须接着跑**，不能永远停在 created。"""
    with _tmp() as tmp:
        st = TaskStore(Path(tmp) / "tasks.db")
        _OPEN.append(st)
        ex = _exec(tmp)                       # 不自动确认
        mgr = TaskManager(st, ex)
        p = Path(tmp) / "b.txt"
        steps = [{"skill": "write_file",
                  "args": {"path": str(p), "content": "hi", "overwrite": True},
                  "depends_on": []},
                 {"skill": "disk_free", "args": {"path": "C:\\"}, "depends_on": [0]}]
        ids = mgr.submit_plan(steps, call_id="call_pp")
        try:
            mgr.run(ids)
        except Exception as e:
            assert type(e).__name__ == "NeedsConfirmation", type(e).__name__
        parked = st.get(ids[0])
        assert parked["state"] == "stopped", parked["state"]

        rep = mgr.resume(ids[0], "写文件", "write_file", steps[0]["args"],
                         allow=True, call_id=parked["call_id"])
        assert rep.status == "verified", rep.status
        rest = mgr.continue_plan(ids[0])
        assert [r.skill for r in rest] == ["disk_free"], [r.skill for r in rest]
        assert st.get(ids[1])["state"] == "succeeded", st.get(ids[1])["state"]
        # 容器也要收尾。不收的话，一份已经做完的计划会永远显示"已建" ——
        # 因为最后一步走的是 resume()，不经过 run()，没人去推它。
        plan_id = ids[-1]
        assert st.get(plan_id)["state"] == "succeeded", st.get(plan_id)["state"]


if __name__ == "__main__":
    print("C 阶段 · 规划层（一句话 → 多步任务）\n")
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
