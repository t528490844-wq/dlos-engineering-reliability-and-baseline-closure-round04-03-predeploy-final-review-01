"""A 阶段增量 · 任务表与状态机（CA-02 / CA-04 / CA-12 / CA-13）。

这一组测试针对的是 CA 文档第 5 节的三条验收约束，原文是：

    - 状态迁移白名单（非法迁移一律拒绝，不做"尽力而为"）
    - SQLite WAL + 事务（任务行与迁移事件同进同出）
    - 幂等调用 ID（同一 call_id 重复 create 不产生第二条）

**为什么在还没有编排器的时候就测存储层。**
存储可以独立验证：建表、事务、回滚、重放，全都不需要任何调度逻辑在场。
等编排器写出来再测，出错时你分不清是"存储写错了"还是"调度调错了"，
而这两类的修法完全相反。

**最后一节测的是"谁往里写"。**
需求 item 3 说的是"任务表（只写不读）"—— 所以必须有人写，但没人读。
那两件事缺一不可：只建表不写，验收那条"tasks 表有记录"就是空的；
写了又读，就成了偷偷把编排逻辑接进主链路。所以那里测的是
"一次执行留下一条记录"，以及"任务表坏了，用户的指令照样跑"。

**这里刻意不测的东西。**
不测"任务怎么被调度"——那是 C 阶段的 TaskManager。这个文件里没有任何
线程、没有任何 wait，全部是同步的写-读-断言。

不需要 pytest，直接 python tests/test_tasks.py
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.actions import files as _files  # noqa: F401,E402  触发注册
from jarvis.actions import system as _system  # noqa: F401,E402
from jarvis.brain import Brain  # noqa: E402
from jarvis.contracts import (  # noqa: E402
    TASK_TRANSITIONS,
    TaskKind,
    TaskSpec,
    TaskState,
    can_transition,
    terminal_states,
)
from jarvis.core import AuditLog, Executor, Policy  # noqa: E402
from jarvis.core.tasks import TaskError, TaskStore  # noqa: E402
from jarvis.llm.router import Router  # noqa: E402
from jarvis.memory import Memory  # noqa: E402

PASS, FAIL = [], []

S = TaskState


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


def _store(tmp: str) -> TaskStore:
    return TaskStore(Path(tmp) / "tasks.db")


def _spec(task_id="t1", call_id="call_a", **kw) -> TaskSpec:
    return TaskSpec(task_id=task_id, call_id=call_id, **kw)


# ------------------------------------------------------------ 1. 库与 WAL

def t_wal_enabled():
    """WAL 不是性能优化，是正确性：界面每 2 秒轮询，和写入撞上不该报
    database is locked。这条断言挂了，说明 PRAGMA 没生效（或被回滚了）。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        mode = st.conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal", mode
        st.close()


def t_wal_sidecar_files():
    """WAL 下写入会落地 -wal / -shm 两个附属文件。它们不在，说明实际
    走的还是 rollback journal（某些网络盘/只读目录会静默降级）。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec())
        db = Path(tmp) / "tasks.db"
        assert Path(str(db) + "-wal").exists(), "没有 -wal 文件"
        st.close()


def t_schema_tables():
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        names = {r[0] for r in st.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"tasks", "task_events"} <= names, names
        st.close()


def t_survives_reopen():
    """关掉再开，数据还在。WAL 在最后一个连接关闭时会合并回主库 ——
    如果合并失败，重开就是空库，而这只会在"下次启动"时才暴露。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec())
        st.transition("t1", S.QUEUED)
        st.close()

        st2 = _store(tmp)
        row = st2.get("t1")
        assert row is not None, "重开后任务不见了"
        assert row["state"] == "queued", row["state"]
        assert len(st2.events("t1")) == 2, len(st2.events("t1"))
        st2.close()


# ------------------------------------------------------------ 2. 幂等（CA-13）

def t_idempotent_by_call_id():
    """同一个 call_id 建两次，第二次返回第一条，表里只有一行。

    幂等键放在存储层而不是调用方：重试、崩溃恢复、用户连点两下，
    三条路都会重复调 create。让每处调用方自己判重，早晚漏一处。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        a = st.create(_spec("t1", "call_same"))
        b = st.create(_spec("t2", "call_same"))     # 连 task_id 都不一样
        assert a.task_id == b.task_id == "t1", (a.task_id, b.task_id)
        assert len(st.by_call("call_same")) == 1, st.by_call("call_same")
        assert st.stats()["tasks"] == 1, st.stats()
        st.close()


def t_idempotent_no_extra_event():
    """重复 create 不写第二条 created 事件。否则重放时会看到
    "建了两次"，而实际只建了一次 —— 回放失真比丢数据更难查。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec("t1", "call_same"))
        st.create(_spec("t1", "call_same"))
        assert len(st.events("t1")) == 1, st.events("t1")
        st.close()


def t_empty_call_id_not_deduped():
    """call_id 为空时**不做**幂等。空串不是"同一个调用"，它是"没有 id"。
    把空串当键去重，会把两个无关的任务合成一个。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec("t1", ""))
        st.create(_spec("t2", ""))
        assert st.stats()["tasks"] == 2, st.stats()
        st.close()


def t_different_call_id_creates_new():
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec("t1", "call_a"))
        st.create(_spec("t2", "call_b"))
        assert st.stats()["tasks"] == 2, st.stats()
        st.close()


def t_duplicate_task_id_raises():
    """task_id 是主键。不同 call_id 撞同一个 task_id 必须炸 —— 静默覆盖
    等于把前一个任务的历史抹掉。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec("t1", "call_a"))
        try:
            st.create(_spec("t1", "call_b"))
            raise AssertionError("主键冲突没抛错")
        except sqlite3.IntegrityError:
            pass
        st.close()


# ------------------------------------------------------------ 3. 白名单（CA-12）

def t_twelve_states():
    """12 个状态，每个都有出边定义。

    v1.2 从 11 加到 12：补了 `succeeded`。原来是 running 直接连到 reviewing，
    于是"执行完了、验证过了"这个事实没有任何状态能表达 —— 它只在
    running → reviewing 的那一瞬间存在过，事后再也查不到"它跑成功过"。
    """
    assert len(list(TaskState)) == 12, [s.value for s in TaskState]
    for s in TaskState:
        assert s in TASK_TRANSITIONS, f"{s.value} 没在迁移表里定义出边"


def t_succeeded_is_not_applied():
    """succeeded 和 applied 是两件事，中间必须隔着 reviewing。

    succeeded = 执行完了、验证过了
    applied   = 人看过、采纳了

    合并的话，"采纳"这个动作就没有位置可放，而它恰恰是编排器最后
    要人点的那一下。**这条断言就是防止以后有人"简化"掉中间那步。**
    """
    assert not can_transition(S.SUCCEEDED, S.APPLIED), "succeeded 不该直接进 applied"
    assert can_transition(S.SUCCEEDED, S.REVIEWING)
    assert can_transition(S.REVIEWING, S.APPLIED)


def t_running_goes_to_succeeded_not_reviewing():
    """running 的出口是 succeeded / failed / interrupted / stopped。
    不该有 reviewing —— 复核是"跑完了之后"的事，不是"跑的过程中"的事。"""
    assert TASK_TRANSITIONS[S.RUNNING] == frozenset(
        {S.SUCCEEDED, S.FAILED, S.INTERRUPTED, S.STOPPED}), TASK_TRANSITIONS[S.RUNNING]


def t_queued_exists_even_though_spec_omitted_it():
    """需求给的 11 个状态里没有 queued，但风险约束里写着"queued 重新排队"。

    少了它的后果：failed / interrupted / stopped 想重来只能直接进 running，
    而"直接进 running"意味着跳过了依赖检查。
    """
    assert S.QUEUED in TASK_TRANSITIONS
    assert can_transition(S.FAILED, S.QUEUED)
    assert can_transition(S.INTERRUPTED, S.QUEUED)
    assert can_transition(S.STOPPED, S.QUEUED)
    assert can_transition(S.ITERATING, S.QUEUED)


def t_terminal_states():
    assert terminal_states() == frozenset({S.ARCHIVED}), terminal_states()


def t_cannot_return_to_created():
    """任何状态都不能回 created。能回去就等于能重放，
    而重放一个带副作用的任务就是执行两次。"""
    for s in TaskState:
        assert not can_transition(s, S.CREATED), f"{s.value} 能回 created"


def t_failed_must_queue_first():
    """failed 不能直接进 running。必须经过 queued，让调度器重新看一遍依赖 ——
    失败常常是因为依赖没就绪，直接重跑还是同样的失败。"""
    assert not can_transition(S.FAILED, S.RUNNING)
    assert can_transition(S.FAILED, S.QUEUED)


def t_interrupted_needs_human():
    """interrupted 是"不知道做到哪了"，绝不能自动重做。
    只能去 queued（人确认后重排）或 archived（人放弃）。"""
    assert not can_transition(S.INTERRUPTED, S.RUNNING)
    assert can_transition(S.INTERRUPTED, S.QUEUED)
    assert can_transition(S.INTERRUPTED, S.ARCHIVED)
    out = TASK_TRANSITIONS[S.INTERRUPTED]
    assert out == frozenset({S.QUEUED, S.ARCHIVED}), out


def t_illegal_transition_rejected():
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec())
        try:
            st.transition("t1", S.APPLIED)      # created → applied 跳了三步
            raise AssertionError("非法迁移没抛错")
        except TaskError as e:
            assert "非法迁移" in str(e), str(e)
        st.close()


def t_illegal_transition_leaves_no_event():
    """被拒的迁移**一条事件都不留**，状态也不变。
    留下半条记录比什么都不留更糟 —— 回放时会看到一次没发生的迁移。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec())
        before = len(st.events("t1"))
        try:
            st.transition("t1", S.ARCHIVED)
        except TaskError:
            pass
        assert len(st.events("t1")) == before, st.events("t1")
        assert st.get("t1")["state"] == "created", st.get("t1")["state"]
        st.close()


def t_missing_task_raises():
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        try:
            st.transition("nope", S.QUEUED)
            raise AssertionError("不存在的任务没抛错")
        except TaskError as e:
            assert "不存在" in str(e), str(e)
        st.close()


def t_full_happy_path():
    """created → queued → running → succeeded → reviewing → applied → archived。
    每一步都留一条事件，一共 7 条（含 created）。

    **注意中间那个 succeeded** —— v1.1 的这条路径是
    running → reviewing（跳过 succeeded），现在不行了：那等于说
    "跑完了"不是一个可记录的事实，只是走向复核路上的一瞬。
    """
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec(), reason="用户要求整理 D 盘")
        for s in (S.QUEUED, S.RUNNING, S.SUCCEEDED, S.REVIEWING, S.APPLIED, S.ARCHIVED):
            st.transition("t1", s, reason=f"-> {s.value}")
        assert st.get("t1")["state"] == "archived", st.get("t1")["state"]
        ev = st.events("t1")
        assert len(ev) == 7, [e["to_state"] for e in ev]
        assert ev[0]["from_state"] == "" and ev[0]["to_state"] == "created"
        st.close()


def t_iterating_loop():
    """复核不过 → iterating → 回 queued → running。这条环是编排器的
    主循环，它必须走通，且每次经过都留痕。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec())
        for s in (S.QUEUED, S.RUNNING, S.SUCCEEDED, S.REVIEWING,
                  S.ITERATING, S.QUEUED, S.RUNNING):
            st.transition("t1", s)
        assert st.get("t1")["state"] == "running"
        assert len(st.events("t1")) == 8, len(st.events("t1"))
        st.close()


def t_archived_is_final():
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec())
        for s in (S.QUEUED, S.STOPPED, S.ARCHIVED):
            st.transition("t1", s)
        for s in TaskState:
            try:
                st.transition("t1", s)
                raise AssertionError(f"archived 还能迁到 {s.value}")
            except TaskError:
                pass
        st.close()


# ------------------------------------------------------------ 3.5 事务

def t_transition_event_is_atomic():
    """状态变了就必须有事件，有事件就必须状态变了。
    这条是 CA-04"同事务"的直接断言 —— 不许出现两者之一。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec())
        st.transition("t1", S.QUEUED, reason="排队")
        row = st.get("t1")
        ev = st.events("t1")[-1]
        assert ev["to_state"] == row["state"], (ev["to_state"], row["state"])
        assert ev["reason"] == row["reason"], (ev["reason"], row["reason"])
        st.close()


def t_event_carries_call_id():
    """事件行也带 call_id。事后按 call_id 反查时，事件表要能自己筛，
    不必先查任务再 join 回来。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec("t1", "call_zzz"))
        st.transition("t1", S.QUEUED)
        assert all(e["call_id"] == "call_zzz" for e in st.events("t1")), st.events("t1")
        st.close()


# ------------------------------------------ 4. 数据模型对齐（需求 item 3/4）
#
# 这一段钉的是"字段形状"，不是"调度逻辑"。字段是后期最难改的东西：
# 加一列要迁移，改一个列名要改所有读过它的代码，而**改语义**（同一列
# 从存 A 变成存 B）连迁移都救不回来 —— 历史数据全得重新解释。

def t_state_enum_is_enforced_by_db():
    """11 个（现在是 12 个）状态值写进数据库约束，不只是写进 Python 枚举。

    应用层的白名单管得住自己人，管不住以后有人直接写 SQL —— 手工修数据、
    导入导出、第三方工具。约束是最后一道。
    """
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        try:
            st.conn.execute(
                "INSERT INTO tasks (task_id, state, created_at, updated_at)"
                " VALUES ('bad', 'bogus', '2024-01-01T00:00:00', '2024-01-01T00:00:00')"
            )
            st.conn.commit()
            raise AssertionError("非法状态被写进去了 —— CHECK 约束没生效")
        except sqlite3.IntegrityError:
            pass
        st.close()


def t_all_twelve_states_pass_check():
    """12 个状态**每一个**都要能写进去。少写一个的后果是那个状态
    永远存不进库，而报错发生在运行到那一步的时候 —— 也就是最不该崩的时刻。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        for i, s in enumerate(TaskState):
            st.conn.execute(
                "INSERT INTO tasks (task_id, state, created_at, updated_at)"
                " VALUES (?,?,?,?)",
                (f"t{i}", s.value, "2024-01-01T00:00:00", "2024-01-01T00:00:00"))
        st.conn.commit()
        assert st.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 12
        st.close()


def t_column_named_type_mapped_to_kind():
    """列名是 `type`（数据模型定的，后期不改），对外叫 kind。

    `type` 是 Python 内置名，当字段名会把读者绕进去；但数据库里必须叫
    type —— 那是数据模型的字面要求。映射放在 _to_dict 一处，
    调用方永远看不到 `type` 这个键。
    """
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec(kind=TaskKind.PIPELINE))
        row = st.get("t1")
        assert "type" not in row, row.keys()
        assert row["kind"] == "pipeline", row["kind"]
        # 库里那一列确实叫 type
        cols = {r["name"] for r in st.conn.execute("PRAGMA table_info(tasks)")}
        assert "type" in cols and "kind" not in cols, cols
        st.close()


def t_params_hash_recorded():
    """params_hash 是"参数有没有变过"的廉价判断。

    为什么存哈希也存原文：哈希用来比较（不怕日志里出现敏感值、也不受
    键序影响），原文用来重放和排查。缺一个后期都得补。
    """
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec(args={"path": "D:/a.txt", "n": 3}))
        h = st.get("t1")["params_hash"]
        assert len(h) == 16, h
        # 同样的参数换键序，指纹必须一样
        st.create(_spec("t2", "call_b", args={"n": 3, "path": "D:/a.txt"}))
        assert st.get("t2")["params_hash"] == h, "键序不同被算成了两个指纹"
        # 参数变了，指纹就得变
        st.create(_spec("t3", "call_c", args={"path": "D:/a.txt", "n": 4}))
        assert st.get("t3")["params_hash"] != h
        st.close()


def t_parent_task_id_recorded():
    """parent_task_id 空 = 顶层任务。子任务靠它连回父任务，
    DAG 阶段要用它连链 —— 现在只存不用，但列必须在。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec("t1", "call_a"))
        st.create(_spec("t2", "call_b", parent_task_id="t1"))
        assert st.get("t1")["parent_task_id"] == ""
        assert st.get("t2")["parent_task_id"] == "t1"
        st.close()


# ------------------------------------------- 5. 前期只用的三个入口（item 3）
#
# 这三个方法**只写不读**：没有调度器，谁也读不到它们的结果。留着是因为
# "状态怎么变"（数据模型）和"谁让它变"（调度逻辑）是两件事，前者现在定死。

def t_mark_running_inserts_queued_first():
    """created → running 是非法迁移，所以 mark_running 先补一条 queued。

    **没有选择在白名单里放开 created → running**：那会让后期真正有了
    调度器之后，"有没有排过队"这件事再也查不出来。排队时间是 0 秒，
    不等于没排过队。
    """
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec())
        st.mark_running("t1")
        assert st.get("t1")["state"] == "running"
        tos = [e["to_state"] for e in st.events("t1")]
        assert tos == ["created", "queued", "running"], tos
        st.close()


def t_mark_succeeded_and_failed():
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec("t1", "call_a"))
        st.mark_running("t1")
        st.mark_succeeded("t1", reason="验证通过")
        assert st.get("t1")["state"] == "succeeded"

        st.create(_spec("t2", "call_b"))
        st.mark_running("t2")
        st.mark_failed("t2", reason="参数不对")
        assert st.get("t2")["state"] == "failed"
        st.close()


def t_mark_failed_cannot_skip_running():
    """created 直接 mark_failed 必须被拒。**不是"跳过一步也没什么"** ——
    跳过 running 意味着这次任务从没被执行过，而 failed 的语义是
    "执行了但没成"。两者在事后统计里是不同的事。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec())
        try:
            st.mark_failed("t1")
            raise AssertionError("created → failed 不该被放行")
        except TaskError:
            pass
        st.close()


# ------------------------------------------------------------ 6. 回放与统计

def t_replay_order():
    """回放给出的是"发生过的事按顺序"，不是"重做"。
    顺序错了，界面上的时间线就是乱的。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec())
        st.transition("t1", S.QUEUED)
        st.transition("t1", S.RUNNING)
        chain = st.replay("call_a")
        kinds = [c["kind"] for c in chain]
        assert kinds[0] == "task", kinds
        assert kinds.count("task") == 1, kinds
        assert kinds.count("event") == 3, kinds
        tos = [c["event"]["to_state"] for c in chain if c["kind"] == "event"]
        assert tos == ["created", "queued", "running"], tos
        st.close()


def t_stats():
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec("t1", "call_a"))
        st.create(_spec("t2", "call_b"))
        st.transition("t1", S.QUEUED)
        s = st.stats()
        assert s["tasks"] == 2, s
        assert s["events"] == 3, s
        assert s["by_state"] == {"created": 1, "queued": 1}, s["by_state"]
        st.close()


def t_list_by_state():
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec("t1", "call_a"))
        st.create(_spec("t2", "call_b"))
        st.transition("t2", S.QUEUED)
        queued = st.list(S.QUEUED)
        assert [t["task_id"] for t in queued] == ["t2"], queued
        assert len(st.list()) == 2
        st.close()


# ------------------------------------------------------------ 7. 字段往返

def t_spec_roundtrip():
    """args / depends_on 存成 JSON，取回来必须和写进去的一样。
    这类"看着没问题"的字段最容易被当成字符串塞进去，直到编排器读它时才炸。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        spec = TaskSpec(
            task_id="t1", call_id="call_a", kind=TaskKind.PIPELINE,
            skill="", submodel="writer",
            args={"path": "D:/x.txt", "n": 3, "中文": "值"},
            depends_on=("t0", "t00"), level_hint=2, session="sess_1",
        )
        st.create(spec)
        back = st.create(TaskSpec(task_id="t1", call_id="call_a"))  # 走幂等路径回读
        assert back.kind == TaskKind.PIPELINE, back.kind
        assert back.submodel == "writer", back.submodel
        assert back.args == {"path": "D:/x.txt", "n": 3, "中文": "值"}, back.args
        assert back.depends_on == ("t0", "t00"), back.depends_on
        assert back.level_hint == 2, back.level_hint
        assert back.session == "sess_1", back.session
        st.close()


def t_created_at_filled():
    """调用方没给 created_at 时，返回的对象里也要有值 ——
    否则调用方拿到的是"刚建出来但没有时间"的任务。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        got = st.create(_spec())
        assert got.created_at, "created_at 是空的"
        assert got.created_at == st.get("t1")["created_at"]
        st.close()


def t_level_hint_is_only_a_hint():
    """level_hint 落库，但不参与任何判定。这条断言的作用是提醒：
    编排器读它只为了"提前问一句"，真正的放行在执行器里（CA-X3）。"""
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.create(_spec(level_hint=3))
        assert st.get("t1")["level_hint"] == 3
        assert st.get("t1")["state"] == "created", "level_hint 不该影响状态"
        st.close()


# ------------------------------------------- 8. 谁往里写（需求 item 3 的"只写"）
#
# 需求原话："任务表（只写不读）……前期 status 只写
# created / running / succeeded / failed，不做状态机逻辑，不读不调度。"
#
# 也就是说：**要有人写，但没有任何人读**。这两件事缺一不可 ——
# 只建表不写，验收那条"tasks 表有记录"就是空的；
# 写了又读，就成了偷偷把编排逻辑接进主链路。

@contextmanager
def _env(tmp: str, tasks="auto"):
    """一次执行的全套家当，退出时**先关库再删目录**。

    Windows 上"还开着的 sqlite 文件"删不掉，于是断言全过了、
    却在退出临时目录时抛 WinError 32 —— 那个异常会把真正的失败盖住，
    表现成一个和测试内容完全无关的报错。
    """
    st = _store(tmp) if tasks == "auto" else tasks
    pol = Policy(dir_whitelist=[tmp], confirm_fn=lambda _: True)
    ex = Executor(pol, AuditLog(Path(tmp) / "audit.jsonl"), tmp)
    mem = Memory(Path(tmp) / "memory.db")
    brain = Brain(Router(use_llm=False), ex, mem, tasks=st)
    try:
        yield brain, ex, st
    finally:
        mem.close()
        if isinstance(st, TaskStore):
            st.close()


def t_execution_leaves_one_task_row():
    """一次执行 = 一条任务记录，状态落到 succeeded。

    这条断言就是验收里那句"tasks 表有记录"的直接检查。
    """
    with tempfile.TemporaryDirectory() as tmp:
        with _env(tmp) as (b, _ex, st):
            turn = b.handle("C 盘还剩多少空间")
            assert turn.kind == "report", turn.kind
            rows = st.list()
            assert len(rows) == 1, rows
            row = rows[0]
            assert row["state"] == "succeeded", row["state"]
            assert row["skill"] == "disk_free", row["skill"]
            assert row["call_id"] == turn.call_id, (row["call_id"], turn.call_id)
            assert row["params_hash"], "params_hash 没算出来"


def t_task_row_links_to_audit():
    """任务行的 task_id 能在审计里反查到那一次执行。

    没有这条，任务表和审计就是两本互不相干的账 ——
    "这个任务到底动了什么"只能靠时间戳猜。
    """
    with tempfile.TemporaryDirectory() as tmp:
        with _env(tmp) as (b, ex, st):
            b.handle("C 盘还剩多少空间")
            row = st.list()[0]
            recs = ex.audit.by_task(row["task_id"])
            assert len(recs) == 1, recs
            assert recs[0]["call_id"] == row["call_id"]
            assert recs[0]["status"] == "verified", recs[0]["status"]


def t_failed_execution_marks_failed():
    """没成的执行也留一条，状态是 failed。

    只记成功的会得到一个"从来不出错"的任务表 —— 那比不记更误导。
    """
    with tempfile.TemporaryDirectory() as tmp:
        with _env(tmp) as (b, _ex, st):
            # 目录不在白名单里 → 策略层拒绝 → rejected
            turn = b.handle("列出 C:\\Windows 里有什么文件")
            assert turn.kind == "report", turn.kind
            assert turn.report["status"] == "rejected", turn.report["status"]
            row = st.list()[0]
            assert row["state"] == "failed", row["state"]


def t_task_table_failure_does_not_break_execution():
    """任务表坏了，用户的指令照样执行。

    这是验收里"不影响主链路"的直接检查。任务表是旁路记录，
    它坏了不该让指令执行不了 —— 那等于给主链路加了一个新的失败点。
    """

    class Boom:
        def __getattr__(self, name):
            def _boom(*a, **k):
                raise RuntimeError("任务库坏了")
            return _boom

    with tempfile.TemporaryDirectory() as tmp:
        with _env(tmp, Boom()) as (b, _ex, _st):
            turn = b.handle("C 盘还剩多少空间")
            assert turn.kind == "report", turn.kind
            assert turn.report["status"] == "verified", turn.report["status"]


def t_no_tasks_store_is_old_behaviour():
    """不传任务表 = 和加这个功能之前完全一样。"""
    with tempfile.TemporaryDirectory() as tmp:
        with _env(tmp, None) as (b, ex, _st):
            turn = b.handle("C 盘还剩多少空间")
            assert turn.kind == "report"
            assert turn.report["task_id"] == "", turn.report["task_id"]
            assert ex.audit.tail(1)[0]["task_id"] == ""


def t_chat_turn_writes_no_task():
    """聊天不写任务。任务表记的是"要动系统的事"，
    一句"你好"也占一行的话，这张表就没有信息量了。"""
    with tempfile.TemporaryDirectory() as tmp:
        with _env(tmp) as (b, _ex, st):
            turn = b.handle("你好")
            assert turn.kind in ("chat", "no_action"), turn.kind
            assert st.stats()["tasks"] == 0, st.stats()


if __name__ == "__main__":
    print("A 阶段增量 · 任务表与状态机\n")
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
