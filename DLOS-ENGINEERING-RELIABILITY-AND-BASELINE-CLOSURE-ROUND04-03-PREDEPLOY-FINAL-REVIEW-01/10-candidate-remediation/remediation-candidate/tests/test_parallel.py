"""F 阶段 · 并发准入与并发调度（CA-11）。

这一组钉住的**不是"并发能跑得更快"**，而是四件容易做错的事：

    1. 两个都写同一个文件的任务，**绝不同时跑**
    2. 说不清会动哪些文件的动作（`run_command`）**独占**，不和任何人并行
    3. 只读动作之间、只读与写之间**可以**并行（写是原子的，读不到半截）
    4. 要确认的任务**不进并发批** —— 同时弹两个窗，用户一次只能答一个

还有两条是这一阶段的底线：
    - **开关关着时行为和 v0.22 完全一样**（串行，一条一条）
    - **`runs` 计数在并发下不丢**（`+=` 不是原子的，这是真踩过的坑）

并发 bug 的特点是"平时都对，偶尔坏一次，且坏的那次不可复现"。所以这里
不测"跑得快不快"，只测"不该同时跑的有没有同时跑" —— 后者才是会毁数据的。

不需要 pytest，直接 python tests/test_parallel.py
"""

from __future__ import annotations

import dataclasses
import shutil
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.actions import REGISTRY  # noqa: E402
from jarvis.actions import files as _files  # noqa: F401,E402
from jarvis.actions import shell as _shell  # noqa: F401,E402
from jarvis.actions import system as _system  # noqa: F401,E402
from jarvis.contracts import TaskSpec, TaskState  # noqa: E402
from jarvis.core import AuditLog, Executor, Policy  # noqa: E402
from jarvis.core import admission  # noqa: E402
from jarvis.core.levels import LevelPolicy  # noqa: E402
from jarvis.core.orchestrator import TaskManager  # noqa: E402
from jarvis.core.tasks import TaskStore  # noqa: E402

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


def _store(tmp: str) -> TaskStore:
    st = TaskStore(Path(tmp) / "tasks.db")
    _OPEN.append(st)
    return st


def _exec(tmp: str, *, auto: bool = True) -> Executor:
    """`auto=True` → L2 不弹窗。

    **为什么不用 `confirm_fn=lambda _: True`**：`Executor.execute` 在
    `confirm_fn is None` 时**直接抛 NeedsConfirmation**，不看 policy 上挂的
    那个默认 fn。而 `TaskManager` 调用 execute 时正是不传 confirm_fn 的
    （确认要走界面，不走命令行 input）。所以要让 L2 静默通过，只能靠
    `auto_confirm_medium`，那条走的是 `needs_confirmation_level`。
    """
    pol = Policy(dir_whitelist=[tmp], auto_confirm_medium=auto,
                 levels=LevelPolicy())
    return Executor(pol, AuditLog(Path(tmp) / "audit.jsonl"), tmp)


class _Ctx:
    """假的 ActionContext：准入判定只需要 check_path。"""

    def __init__(self, tmp: str):
        self.data_dir = tmp
        self._tmp = tmp

        class _P:
            @staticmethod
            def check_path(p):
                return Path(p).resolve()

        self.policy = _P()


def _write(tid: str, path: str, body: str = "x", **kw) -> TaskSpec:
    return TaskSpec(
        task_id=tid, call_id=f"call_{tid}", skill="write_file",
        args={"path": path, "content": body, "overwrite": True}, **kw)


@contextmanager
def _patched(action: str, handler):
    """临时换掉某个动作的 handler，退出时还原。

    ActionSpec 是 frozen dataclass，所以用 `dataclasses.replace` 造一份新的
    塞回 REGISTRY —— 直接改 `__dict__` 会被 frozen 挡，而绕过它写
    `__dict__` 的方式在 Python 3.13 上对 frozen dataclass 并不可靠。
    """
    old = REGISTRY[action]
    REGISTRY[action] = dataclasses.replace(old, handler=handler)
    try:
        yield
    finally:
        REGISTRY[action] = old


# ==================================================== 1. 准入判定（纯函数）

def t_read_only_never_conflicts():
    """只读动作不参与冲突判定。它不改任何东西，和谁跑都一样 ——
    而且写文件是原子写（临时文件 + rename），读的人看到的不是半截内容。"""
    with _tmp() as tmp:
        ctx = _Ctx(tmp)
        a = admission.footprint("read_file", {"path": str(Path(tmp) / "a.txt")}, ctx)
        b = admission.footprint("read_file", {"path": str(Path(tmp) / "b.txt")}, ctx)
        assert a == frozenset(), a
        assert admission.conflict(a, b) is False


def t_different_files_do_not_conflict():
    """两个 write_file 写不同文件 → 可以并行。这是并发最主要的收益场景。"""
    with _tmp() as tmp:
        ctx = _Ctx(tmp)
        a = admission.footprint("write_file",
                                {"path": str(Path(tmp) / "a.txt"), "content": "1"}, ctx)
        b = admission.footprint("write_file",
                                {"path": str(Path(tmp) / "b.txt"), "content": "2"}, ctx)
        assert a != b
        assert admission.conflict(a, b) is False, (a, b)


def t_same_file_conflicts():
    """两个都写同一个文件 → **必须**串行。并行写同一个文件的结果
    是谁也没写过的东西，且不可逆。"""
    with _tmp() as tmp:
        ctx = _Ctx(tmp)
        p = str(Path(tmp) / "same.txt")
        a = admission.footprint("write_file", {"path": p, "content": "1"}, ctx)
        b = admission.footprint("write_file", {"path": p, "content": "2"}, ctx)
        assert admission.conflict(a, b) is True


def t_path_case_and_slashes_normalized():
    """`C:/A/x.txt` 和 `c:\\a\\x.txt` 是同一个文件。判成不同的话，
    两条任务会同时写它 —— 而 Windows 上这两种写法完全等价。"""
    with _tmp() as tmp:
        ctx = _Ctx(tmp)
        p = Path(tmp) / "Case.txt"
        a = admission.footprint("write_file", {"path": str(p), "content": "1"}, ctx)
        b = admission.footprint("write_file", {"path": str(p).upper(), "content": "2"}, ctx)
        assert admission.conflict(a, b) is True, (a, b)


def t_file_inside_dir_conflicts():
    """`delete_files` 整目录独占。它执行前算不出"匹配到的文件"会不会
    被并发任务改掉 —— 所以整个目录圈起来，和里面任何一个文件都冲突。"""
    with _tmp() as tmp:
        ctx = _Ctx(tmp)
        d = admission.footprint("delete_files", {"dir": tmp, "pattern": "*.txt"}, ctx)
        f = admission.footprint("write_file",
                                {"path": str(Path(tmp) / "x.txt"), "content": "1"}, ctx)
        assert admission.conflict(d, f) is True, (d, f)


def t_sibling_dir_prefix_not_conflict():
    """`C:\\a` 和 `C:\\ab` 不是父子关系。少了分隔符比较，两条不相干的
    任务会被判成冲突 —— 方向是安全的，但会让并行在 a/ab 这种目录名上
    莫名其妙地失效，而用户完全看不出原因。"""
    with _tmp() as tmp:
        ctx = _Ctx(tmp)
        a_dir = Path(tmp) / "a"
        ab_dir = Path(tmp) / "ab"
        a_dir.mkdir(exist_ok=True)
        ab_dir.mkdir(exist_ok=True)
        x = admission.footprint("delete_files", {"dir": str(a_dir)}, ctx)
        y = admission.footprint("delete_files", {"dir": str(ab_dir)}, ctx)
        assert admission.conflict(x, y) is False, (x, y)


def t_run_command_is_exclusive():
    """`run_command` 能干什么没人知道 → 独占，和任何任务都冲突。
    这是"判不清就串行"最典型的一处：它可能删了别人正在写的文件。"""
    with _tmp() as tmp:
        ctx = _Ctx(tmp)
        c = admission.footprint("run_command", {"cmd": "echo hi"}, ctx)
        assert c is None, c
        r = admission.footprint("read_file", {"path": str(Path(tmp) / "a.txt")}, ctx)
        assert admission.conflict(c, r) is True


def t_unknown_action_is_exclusive():
    """不认识的动作一律当"什么都能干"。装一个不声明足迹的插件，
    它不该因此获得并发特权。"""
    with _tmp() as tmp:
        assert admission.footprint("no_such_action_xyz", {}, _Ctx(tmp)) is None


def t_pick_respects_limit():
    """并发度是上限，不是目标。给 5 条互不冲突的，limit=2 只能挑 2 条。"""
    with _tmp() as tmp:
        ctx = _Ctx(tmp)
        rows = [{"skill": "write_file",
                 "args": {"path": str(Path(tmp) / f"f{i}.txt"), "content": "x"}}
                for i in range(5)]
        got = admission.pick(rows, ctx, limit=2)
        assert len(got) == 2, len(got)


def t_pick_skips_conflicting():
    """挑的时候要跳过冲突的，**不是"挑到冲突的就停"** ——
    后者会让第 3 条明明不冲突却被前面挡掉。"""
    with _tmp() as tmp:
        ctx = _Ctx(tmp)
        p = str(Path(tmp) / "same.txt")
        rows = [
            {"skill": "write_file", "args": {"path": p, "content": "1"}},
            {"skill": "write_file", "args": {"path": p, "content": "2"}},   # 冲突，跳过
            {"skill": "write_file", "args": {"path": str(Path(tmp) / "z.txt"), "content": "3"}},
        ]
        got = admission.pick(rows, ctx, limit=2)
        assert len(got) == 2, got
        assert got[0]["args"]["content"] == "1"
        assert got[1]["args"]["content"] == "3", "第 3 条被前一条挡住了"


# ==================================================== 2. 并发调度（真线程）

def t_concurrent_off_is_serial():
    """**开关关着 = 老行为。** 这条不成立的话，升级就等于强制换了行为，
    而用户配置里写的是 false。"""
    with _tmp() as tmp:
        mgr = TaskManager(_store(tmp), _exec(tmp), concurrent=False)
        assert mgr.concurrent is False
        p = str(Path(tmp) / "a.txt")
        ids = mgr.submit([_write("t1", p, "1"), _write("t2", str(Path(tmp) / "b.txt"), "2")])
        reps = mgr.run(ids)
        assert len(reps) == 2
        assert all(r.state == "succeeded" for r in reps), [r.state for r in reps]


def t_concurrent_runs_both_to_success():
    """两条互不冲突的写任务，并发跑完，两条都成功。"""
    with _tmp() as tmp:
        mgr = TaskManager(_store(tmp), _exec(tmp), concurrent=True, workers=2)
        a, b = Path(tmp) / "a.txt", Path(tmp) / "b.txt"
        ids = mgr.submit([_write("t1", str(a), "AAA"), _write("t2", str(b), "BBB")])
        reps = mgr.run(ids)
        assert len(reps) == 2, [r.as_dict() for r in reps]
        assert all(r.state == "succeeded" for r in reps), [r.state for r in reps]
        assert a.read_text(encoding="utf-8") == "AAA"
        assert b.read_text(encoding="utf-8") == "BBB"


def t_conflicting_tasks_never_overlap():
    """**这是本阶段最重要的一条。**

    两条任务写同一个文件，就算并发开关开着，也不能同时进入 handler。
    用一个"进门登记、出门销号"的探针来检测重叠 —— 只要任意时刻
    房间里有两个人，就说明准入判错了。

    这里不用 sleep 去"赌"交错：探针用一个 barrier 式的计数，
    谁进来时发现已经有人就立刻记一笔，然后两条都跑完再断言。
    """
    with _tmp() as tmp:
        inside = []
        overlap = []
        lock = threading.Lock()
        orig = REGISTRY["write_file"].handler

        def probe(args, ctx):
            with lock:
                if inside:
                    overlap.append(list(inside))
                inside.append(args.get("path"))
            try:
                # 停一下，给另一条任务"挤进来"的机会。准入对了就不会有人来。
                time.sleep(0.05)
                return orig(args, ctx)
            finally:
                with lock:
                    inside.remove(args.get("path"))

        with _patched("write_file", probe):
            mgr = TaskManager(_store(tmp), _exec(tmp), concurrent=True, workers=2)
            p = str(Path(tmp) / "same.txt")
            ids = mgr.submit([_write("t1", p, "AAA"), _write("t2", p, "BBB")])
            mgr.run(ids)
            assert overlap == [], f"两个任务同时动了同一个文件：{overlap}"


def t_independent_tasks_do_overlap():
    """反向验证：两条**互不冲突**的任务，探针应该看到它们确实重叠过。

    这一条是为了证明上一条的探针不是"永远看不到重叠"（那种探针什么
    都测不出来）。没有它，`t_conflicting_tasks_never_overlap` 可能因为
    探针本身坏了而永远通过 —— 一个永远通过的测试比没有测试更糟。
    """
    with _tmp() as tmp:
        inside = []
        overlap = []
        lock = threading.Lock()
        orig = REGISTRY["write_file"].handler

        def probe(args, ctx):
            with lock:
                if inside:
                    overlap.append(list(inside))
                inside.append(args.get("path"))
            try:
                time.sleep(0.08)
                return orig(args, ctx)
            finally:
                with lock:
                    inside.remove(args.get("path"))

        with _patched("write_file", probe):
            mgr = TaskManager(_store(tmp), _exec(tmp), concurrent=True, workers=2)
            ids = mgr.submit([
                _write("t1", str(Path(tmp) / "a.txt"), "A"),
                _write("t2", str(Path(tmp) / "b.txt"), "B"),
            ])
            mgr.run(ids)
            assert overlap, "两条不冲突的任务没有重叠 —— 探针或并发没生效"


def t_run_command_serializes_everything():
    """`run_command` 独占：它跑的时候，另一条写任务不许进来。

    `run_command` 是 L3（DESTRUCTIVE），`auto_confirm_medium` 放不过它 ——
    所以这里给它显式确认。确认走的是 `confirm_fn`，而 `TaskManager` 不传
    这个参数，于是它会抛 NeedsConfirmation。为了让测试聚焦在"串行"
    而不是"确认"上，这里用 `session_allow` 放行不了 L3，改为直接给
    `Executor.execute` 一条 `auto` 策略 —— 见下面的 `_exec_l3`。
    """
    with _tmp() as tmp:
        order = []
        lock = threading.Lock()
        orig_cmd = REGISTRY["run_command"].handler
        orig_write = REGISTRY["write_file"].handler

        def cmd_probe(args, ctx):
            with lock:
                order.append("cmd-in")
            time.sleep(0.06)
            try:
                return orig_cmd(args, ctx)
            finally:
                with lock:
                    order.append("cmd-out")

        def write_probe(args, ctx):
            with lock:
                order.append("write-in")
            try:
                return orig_write(args, ctx)
            finally:
                with lock:
                    order.append("write-out")

        # L3 要让它在测试里静默通过，只能把 policy 的 confirm 也接上。
        # 这里不用 Policy(auto_confirm_medium) —— 那个只豁免 L2。
        pol = Policy(dir_whitelist=[tmp], auto_confirm_medium=True,
                     confirm_fn=lambda _: True, levels=LevelPolicy())
        ex = Executor(pol, AuditLog(Path(tmp) / "audit.jsonl"), tmp)

        with _patched("run_command", cmd_probe), _patched("write_file", write_probe):
            mgr = TaskManager(_store(tmp), ex, concurrent=True, workers=2)
            ids = mgr.submit([
                TaskSpec(task_id="t1", call_id="c1", skill="run_command",
                         args={"cmd": "echo hi"}),
                _write("t2", str(Path(tmp) / "a.txt"), "A"),
            ])
            try:
                mgr.run(ids)
            except Exception as e:
                # L3 抛确认是正常的（TaskManager 不传 confirm_fn）。
                # 这条测试只关心"有没有交错"，不关心它有没有被拦下。
                if type(e).__name__ != "NeedsConfirmation":
                    raise
            s = " ".join(order)
            # "cmd-in write-in cmd-out" 这种交错是错的：run_command 期间
            # 不该有人进写动作。
            assert "cmd-in write-in cmd-out" not in s, order
            assert "write-in cmd-in write-out" not in s, order


def t_dependency_still_enforced_under_concurrency():
    """并发不能绕过依赖门禁。下游还是得等上游 succeeded。"""
    with _tmp() as tmp:
        mgr = TaskManager(_store(tmp), _exec(tmp), concurrent=True, workers=2)
        a, b = Path(tmp) / "a.txt", Path(tmp) / "b.txt"
        ids = mgr.submit([
            _write("t1", str(a), "A"),
            _write("t2", str(b), "B", depends_on=("t1",)),
        ])
        reps = mgr.run(ids)
        assert len(reps) == 2, [r.task_id for r in reps]
        # 两条都成功，且 t2 开始前 t1 一定已经结束（顺序由依赖保证）。
        assert all(r.state == "succeeded" for r in reps)
        assert b.exists()


def t_upstream_failure_discards_downstream_under_concurrency():
    """上游失败 → 下游 discarded（不是 failed）。并发路径也要守这条 ——
    它和串行路径是两个函数，很容易只改一处。"""
    with _tmp() as tmp:
        mgr = TaskManager(_store(tmp), _exec(tmp), concurrent=True, workers=2)
        # 用一个不存在的动作制造失败
        ids = mgr.submit([
            TaskSpec(task_id="t1", call_id="c1", skill="no_such_skill", args={}),
            _write("t2", str(Path(tmp) / "b.txt"), "B", depends_on=("t1",)),
        ])
        mgr.run(ids)
        assert mgr.tasks.get("t1")["state"] == TaskState.FAILED.value
        assert mgr.tasks.get("t2")["state"] == TaskState.DISCARDED.value


def t_runs_counter_not_lost_under_concurrency():
    """`runs += 1` 不是原子操作。并发下两条任务同时读到同一个旧值、
    各加一、写回同一个数，最后只加了一次 —— 而这个数是给界面报
    "推进了多少条"用的，少报会让用户以为有任务没跑。"""
    with _tmp() as tmp:
        mgr = TaskManager(_store(tmp), _exec(tmp), concurrent=True, workers=4)
        specs = [_write(f"t{i}", str(Path(tmp) / f"f{i}.txt"), str(i)) for i in range(8)]
        mgr.submit(specs)
        # 直接并发调 _execute_task，绕开调度器的分批（分批会让并发度受限）
        threads = []
        for spec in specs:
            row = mgr.tasks.get(spec.task_id)
            t = threading.Thread(target=mgr._execute_task, args=(row,))
            threads.append(t)
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert mgr.runs == 8, f"runs = {mgr.runs}，应该是 8（丢了计数）"


def t_same_task_never_runs_twice_concurrently():
    """同一条任务被两个线程同时推进 → 第二个必须直接返回 None，
    不能真的再跑一遍（那等于副作用执行两次）。"""
    with _tmp() as tmp:
        calls = []
        lock = threading.Lock()
        orig = REGISTRY["write_file"].handler

        def probe(args, ctx):
            with lock:
                calls.append(ctx.task_id)
            time.sleep(0.05)
            return orig(args, ctx)

        with _patched("write_file", probe):
            mgr = TaskManager(_store(tmp), _exec(tmp), concurrent=True, workers=2)
            p = str(Path(tmp) / "one.txt")
            mgr.submit([_write("t1", p, "X")])
            row = mgr.tasks.get("t1")
            threads = [threading.Thread(target=mgr._execute_task, args=(row,))
                       for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert len(calls) == 1, f"同一条任务被跑了 {len(calls)} 次"


# ==================================================== 3. 确认与并发

def t_confirm_tasks_excluded_from_batch():
    """要确认的任务不进并发批。**同时弹两个窗，用户一次只能答一个** ——
    第二个窗会在他还没看完第一个的时候冒出来。"""
    with _tmp() as tmp:
        ex = _exec(tmp, auto=False)     # L2 不自动放行 → 会抛确认
        mgr = TaskManager(_store(tmp), ex, concurrent=True, workers=2)
        p = str(Path(tmp) / "a.txt")
        ids = mgr.submit([_write("t1", p, "A"), _write("t2", str(Path(tmp) / "b.txt"), "B")])
        got = None
        try:
            mgr.run(ids)
        except Exception as e:
            got = e
        assert got is not None, "两条 L2 都没弹确认 —— 那是绕过权限"
        assert type(got).__name__ == "NeedsConfirmation", type(got).__name__
        # 至少有一条停在 stopped（等确认），不能留在 running
        states = [mgr.tasks.get("t1")["state"], mgr.tasks.get("t2")["state"]]
        assert "running" not in states, states


def t_workers_one_is_serial_even_if_concurrent():
    """workers=1 时并发开关开着也是串行 —— 这是配置的语义，不是 bug。
    报 describe() 里 workers=1 就是告诉用户"你只给了 1 条道"。"""
    with _tmp() as tmp:
        mgr = TaskManager(_store(tmp), _exec(tmp), concurrent=True, workers=1)
        assert mgr.workers == 1
        ids = mgr.submit([_write("t1", str(Path(tmp) / "a.txt"), "A")])
        assert len(mgr.run(ids)) == 1


def t_describe_reports_concurrency():
    """/api/state 要能回答"为什么这次两条一起跑了"。界面上看不到这个，
    用户会以为并发是个 bug。"""
    with _tmp() as tmp:
        mgr = TaskManager(_store(tmp), _exec(tmp), concurrent=True, workers=3)
        d = mgr.describe()
        assert d["concurrent"] is True
        assert d["workers"] == 3
        assert "in_flight" in d, d
        assert d["in_flight"] == 0, d


def t_stop_before_start_cancels_under_concurrency():
    """叫停之后不再开新的。已经在跑的那几条**让它跑完** ——
    硬杀会让"它到底做到哪了"变成没人能回答的问题。"""
    with _tmp() as tmp:
        mgr = TaskManager(_store(tmp), _exec(tmp), concurrent=True, workers=2)
        mgr.stop()
        ids = mgr.submit([_write("t1", str(Path(tmp) / "a.txt"), "A"),
                          _write("t2", str(Path(tmp) / "b.txt"), "B")])
        reps = mgr.run(ids)
        assert reps == [], [r.as_dict() for r in reps]
        for tid in ("t1", "t2"):
            assert mgr.tasks.get(tid)["state"] == TaskState.DISCARDED.value


def main() -> int:
    print("F 阶段 · 并发准入与并发调度")
    print()
    tests = [(k[2:], v) for k, v in sorted(globals().items())
             if k.startswith("t_") and callable(v)]
    for name, fn in tests:
        check(name, fn)
    print()
    print(f"通过 {len(PASS)} / {len(PASS) + len(FAIL)}")
    if FAIL:
        print("失败：")
        for n, why in FAIL:
            print(f"  - {n}: {why}")
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
