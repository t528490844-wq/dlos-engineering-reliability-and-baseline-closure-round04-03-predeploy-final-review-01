"""E 阶段 · 文件写检查点与回滚（CA-08）。

这一组测试要钉住的**不是"表建出来了"**，而是七件容易做错的事：

    1. 备份发生在**执行之前**（执行之后再存，存到的是改过的样子）
    2. 新建文件的回滚是"删掉它"，覆盖的回滚是"把副本放回去"
    3. 备份超预算时记 skipped，回滚要**明说撤不了**，不能静默跳过
    4. 回滚之前先把**当前**状态存一份（回滚错了还能再回来）
    5. 恢复顺序是**倒着的**（后做的先撤，正着撤会找不到文件）
    6. move / rename 的**目标**那一份也要记 —— 否则"撤销"变成"复制"
    7. 开关关着（不传 store）时行为和以前**完全一样**

还有两条边界：
    · 用户拒绝 / 参数非法时**不备份** —— 备份本身也在动他的磁盘
    · 幂等重放**不备份** —— 它没有真的执行

不需要 pytest，直接 python tests/test_checkpoint.py
"""

from __future__ import annotations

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
from jarvis.core import AuditLog, Executor, Policy  # noqa: E402
from jarvis.core.checkpoint import CheckpointStore  # noqa: E402
from jarvis.core.idempotency import IdempotencyStore  # noqa: E402

PASS, FAIL = [], []

# 开着的库 / 文件句柄。Windows 上"还开着的 sqlite 文件"删不掉，
# 于是断言全过了、却在退出临时目录时抛 WinError 32 —— 那个异常会把
# 真正的失败盖住，表现成一个和测试内容完全无关的报错。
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


class _Ex(Executor):
    """测试专用执行器：确认一律放行。

    要测的是"备份和回滚对不对"，不是确认流程。不这么做的话，
    每个用例都得记得传 confirm_fn —— 忘一次就会得到 NeedsConfirmation，
    而它在临时目录清理阶段会被另一个异常盖住，表现为一个无关的 WinError。
    """

    def execute(self, request, action_name, raw_args, confirm_fn=None, **kw):
        return super().execute(request, action_name, raw_args,
                               confirm_fn or (lambda _: True), **kw)


def _store(tmp: str, **kw) -> CheckpointStore:
    st = CheckpointStore(Path(tmp) / "ck.db", Path(tmp) / "ckbak", **kw)
    _OPEN.append(st)
    return st


def _exec(tmp: str, *, store=None, idem=None) -> Executor:
    pol = Policy(dir_whitelist=[tmp], confirm_fn=lambda _: True)
    return _Ex(pol, AuditLog(Path(tmp) / "audit.jsonl"), tmp,
               checkpoint=store, idempotency=idem)


def _file(tmp: str, name: str = "a.txt", body: str = "old") -> Path:
    p = Path(tmp) / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")
    return p


# ------------------------------------------------------- 1. 备份发生在执行之前

def t_overwrite_backs_up_original():
    """覆盖写之前要把**原内容**存下来。

    执行之后再存的话，存到的是刚写进去的新内容 —— 那种备份回滚起来
    等于什么都没做，而且从记录上完全看不出来。
    """
    with _tmp() as tmp:
        st = _store(tmp)
        ex = _exec(tmp, store=st)
        p = _file(tmp, body="原始内容")
        rep = ex.execute("写", "write_file",
                         {"path": str(p), "content": "新内容", "overwrite": True},
                         call_id="c1", task_id="t1")
        assert rep.status == "verified", rep.detail
        assert rep.checkpoint_id, "没有留下检查点"
        rows = st.for_task("t1")
        assert len(rows) == 1, rows
        r = rows[0]
        assert r["kind"] == "modify", r
        assert Path(r["backup"]).read_text(encoding="utf-8") == "原始内容", \
            f"备份里存的是改过之后的内容：{Path(r['backup']).read_text(encoding='utf-8')!r}"


def t_new_file_recorded_as_create():
    """新建文件的记录是 create，**不复制副本** —— 回滚 = 删掉它。

    给一个还不存在的文件存副本是纯浪费：那份副本的内容就是"空"，
    而"空"这件事用一个 kind 就能表达。
    """
    with _tmp() as tmp:
        st = _store(tmp)
        ex = _exec(tmp, store=st)
        p = Path(tmp) / "new.txt"
        ex.execute("写", "write_file", {"path": str(p), "content": "hi"},
                   call_id="c1", task_id="t1")
        rows = st.for_task("t1")
        assert len(rows) == 1 and rows[0]["kind"] == "create", rows
        assert rows[0]["backup"] == "", rows[0]["backup"]


def t_no_backup_before_permission():
    """用户拒绝时**不备份**。

    备份本身也在动他的磁盘 —— 拒绝的意思是"别碰我的东西"，
    先复制一批文件进备份目录再告诉他"已取消"，是一种很奇怪的体贴。
    """
    with _tmp() as tmp:
        st = _store(tmp)
        # 这里**不能用 _Ex**：要测的正是"没有 confirm_fn 时会怎样"，
        # 而 _Ex 会把 confirm_fn 补成"一律放行"。
        ex = Executor(Policy(dir_whitelist=[tmp]),
                      AuditLog(Path(tmp) / "audit.jsonl"), tmp, checkpoint=st)
        p = _file(tmp, body="别动我")
        rep = ex.execute("写", "write_file",
                         {"path": str(p), "content": "x", "overwrite": True},
                         call_id="c1", task_id="t1",
                         confirm_fn=lambda _: False)
        assert rep.status == "denied", rep.status
        assert st.for_task("t1") == [], st.for_task("t1")
        assert p.read_text(encoding="utf-8") == "别动我"


def t_no_backup_for_replay():
    """幂等重放不备份 —— 它没有真的执行。

    备份了的话，同一个 call_id 重发十次会留十份一模一样的副本，
    而回滚时会被恢复十次 —— 十次都是同一个内容，看起来对，实际是噪音。
    """
    with _tmp() as tmp:
        st = _store(tmp)
        idem = IdempotencyStore(Path(tmp) / "idem.db")
        _OPEN.append(idem)
        ex = _exec(tmp, store=st, idem=idem)
        p = _file(tmp, body="v0")
        args = {"path": str(p), "content": "v1", "overwrite": True}
        ex.execute("写", "write_file", dict(args), call_id="c1", task_id="t1")
        r2 = ex.execute("写", "write_file", dict(args), call_id="c1", task_id="t1")
        assert r2.replayed is True, f"没被识别成重放：{r2.status} {r2.detail}"
        assert r2.checkpoint_id == "", f"重放留下了检查点：{r2.checkpoint_id}"
        assert len(st.for_task("t1")) == 1, st.for_task("t1")


# ------------------------------------------------------------ 2. 回滚的语义

def t_rollback_restores_original():
    with _tmp() as tmp:
        st = _store(tmp)
        ex = _exec(tmp, store=st)
        p = _file(tmp, body="原始")
        ex.execute("写", "write_file",
                   {"path": str(p), "content": "改过", "overwrite": True},
                   call_id="c1", task_id="t1")
        assert p.read_text(encoding="utf-8") == "改过"
        out = ex.rollback("t1")
        assert out["ok"] is True, out
        assert out["restored"] == 1, out
        assert p.read_text(encoding="utf-8") == "原始", \
            f"回滚后内容不对：{p.read_text(encoding='utf-8')!r}"


def t_rollback_removes_created_file():
    """新建的文件回滚之后必须**不存在**，不是变成空文件。"""
    with _tmp() as tmp:
        st = _store(tmp)
        ex = _exec(tmp, store=st)
        p = Path(tmp) / "brand_new.txt"
        ex.execute("写", "write_file", {"path": str(p), "content": "hi"},
                   call_id="c1", task_id="t1")
        assert p.exists()
        out = ex.rollback("t1")
        assert out["ok"] is True, out
        assert not p.exists(), "新建的文件还在"


def t_rollback_is_idempotent():
    """同一条任务回滚两次，第二次报"没有可回滚的检查点"，不是报错。

    用户点了两下按钮是常态，把第二下报成失败会让他以为回滚坏了。
    """
    with _tmp() as tmp:
        st = _store(tmp)
        ex = _exec(tmp, store=st)
        p = _file(tmp, body="原始")
        ex.execute("写", "write_file",
                   {"path": str(p), "content": "改过", "overwrite": True},
                   call_id="c1", task_id="t1")
        assert ex.rollback("t1")["ok"] is True
        out2 = ex.rollback("t1")
        assert out2["ok"] is False, out2
        assert "没有可回滚" in out2["detail"], out2["detail"]
        assert p.read_text(encoding="utf-8") == "原始"


def t_rollback_unknown_task():
    with _tmp() as tmp:
        st = _store(tmp)
        ex = _exec(tmp, store=st)
        out = ex.rollback("t_nope")
        assert out["ok"] is False
        assert "没有可回滚" in out["detail"], out["detail"]


def t_reverse_order():
    """同一条任务里写两次同一个文件，回滚要回到**最早**那一版。

    顺序是倒着的：先撤第二次（放回 v1），再撤第一次（放回 v0）。
    正着撤的话，第一次那个副本会被第二次的副本盖掉，最后停在 v1 ——
    而 v1 是这条任务**做出来**的状态，不是它开始之前的状态。
    """
    with _tmp() as tmp:
        st = _store(tmp)
        ex = _exec(tmp, store=st)
        p = _file(tmp, body="v0")
        ex.execute("写", "write_file",
                   {"path": str(p), "content": "v1", "overwrite": True},
                   call_id="c1", task_id="t1")
        ex.execute("写", "write_file",
                   {"path": str(p), "content": "v2", "overwrite": True},
                   call_id="c2", task_id="t1")
        assert p.read_text(encoding="utf-8") == "v2"
        out = ex.rollback("t1")
        assert out["restored"] == 2, out
        assert p.read_text(encoding="utf-8") == "v0", \
            f"倒序没生效，停在 {p.read_text(encoding='utf-8')!r}"


# ------------------------------------------------------------ 3. 备份的预算

def t_over_budget_is_skipped_and_said_out_loud():
    """超单文件上限 → 记 skipped，回滚**明说撤不了**。

    静默跳过是最坏的处理：用户看到"回滚完成"，以为全撤干净了，
    而实际上有一个大文件根本没被动过。那比直接说"这个撤不了"危险得多。
    """
    with _tmp() as tmp:
        st = _store(tmp, max_file_bytes=8)
        ex = _exec(tmp, store=st)
        big = _file(tmp, "big.txt", body="x" * 100)
        ex.execute("写", "write_file",
                   {"path": str(big), "content": "new", "overwrite": True},
                   call_id="c1", task_id="t1")
        rows = st.for_task("t1")
        assert len(rows) == 1 and rows[0]["kind"] == "skipped", rows
        assert "超过单文件上限" in rows[0]["note"], rows[0]["note"]

        out = ex.rollback("t1")
        assert out["skipped"] == 1, out
        assert out["restored"] == 0, out
        assert "撤不了" in out["detail"], out["detail"]
        assert any("big.txt" in p for p in out["problems"]), out["problems"]
        # 文件确实没被恢复 —— 这里要钉住的是"说了撤不了"，不是"偷偷撤了"
        assert big.read_text(encoding="utf-8") == "new"


def t_over_total_budget_is_skipped():
    with _tmp() as tmp:
        st = _store(tmp, max_total_bytes=10)
        ex = _exec(tmp, store=st)
        a = _file(tmp, "a.txt", body="a" * 8)
        b = _file(tmp, "b.txt", body="b" * 8)
        ex.execute("写", "write_file",
                   {"path": str(a), "content": "1", "overwrite": True},
                   call_id="c1", task_id="t1")
        ex.execute("写", "write_file",
                   {"path": str(b), "content": "2", "overwrite": True},
                   call_id="c2", task_id="t1")
        kinds = [r["kind"] for r in st.for_task("t1")]
        assert kinds == ["modify", "skipped"], kinds
        out = ex.rollback("t1")
        assert out["restored"] == 1 and out["skipped"] == 1, out


def t_snapshot_before_rollback():
    """回滚之前把**当前**状态再存一份。

    人在慌乱时点错按钮是很常见的事。没有这一份，"回滚错了"就真的没救了。
    这些行标成 discarded：它们是退路，不是待办 —— 不标的话，
    下一次回滚会把它们当成"要恢复的东西"，于是一次撤销变成一次循环。
    """
    with _tmp() as tmp:
        st = _store(tmp)
        ex = _exec(tmp, store=st)
        p = _file(tmp, body="v0")
        ex.execute("写", "write_file",
                   {"path": str(p), "content": "v1", "overwrite": True},
                   call_id="c1", task_id="t1")
        ex.rollback("t1")
        rows = st.for_task("t1")
        pre = [r for r in rows if r["state"] == "discarded"]
        assert len(pre) == 1, [r["state"] for r in rows]
        assert "回滚前的状态" in pre[0]["note"], pre[0]["note"]
        assert Path(pre[0]["backup"]).read_text(encoding="utf-8") == "v1"
        # 再回滚一次不该动它
        assert ex.rollback("t1")["ok"] is False


# ------------------------------------------------------- 4. move / rename 的产物

def t_move_rollback_removes_target():
    """移动的回滚 = 目标消失 + 源回来。

    只备份源不够：回滚会把内容放回源目录，而目标那一份还留着 ——
    用户要的是撤销，拿到的是复制一份。这就是 `creates` 存在的理由。
    """
    with _tmp() as tmp:
        st = _store(tmp)
        ex = _exec(tmp, store=st)
        src = Path(tmp) / "src"
        dst = Path(tmp) / "dst"
        src.mkdir()
        dst.mkdir()
        a = _file(str(src), "a.txt", body="内容")
        rep = ex.execute("移动", "move_files",
                         {"src_dir": str(src), "dst_dir": str(dst), "pattern": "*.txt"},
                         call_id="c1", task_id="t1")
        assert rep.status == "verified", rep.detail
        assert (dst / "a.txt").exists() and not a.exists()

        out = ex.rollback("t1")
        assert out["ok"] is True, out
        assert a.exists(), "源文件没有回来"
        assert a.read_text(encoding="utf-8") == "内容"
        assert not (dst / "a.txt").exists(), "目标那一份没被删掉，撤销变成了复制"


def t_rename_rollback_restores_old_name():
    with _tmp() as tmp:
        st = _store(tmp)
        ex = _exec(tmp, store=st)
        a = _file(tmp, "a.txt", body="内容")
        rep = ex.execute("改名", "rename_batch",
                         {"dir": tmp, "pattern": "*.txt", "add_prefix": "pre_"},
                         call_id="c1", task_id="t1")
        assert rep.status == "verified", rep.detail
        new = Path(tmp) / "pre_a.txt"
        assert new.exists() and not a.exists()

        out = ex.rollback("t1")
        assert out["ok"] is True, out
        assert a.exists(), "旧名没有回来"
        assert not new.exists(), "新名还在"
        assert a.read_text(encoding="utf-8") == "内容"


def t_delete_rollback_restores_files():
    """删除的检查点不是重复保险 —— 回收站和备份的**保留期不一样**：
    回收站会被系统定期清空，检查点库按 prune(days) 清。"""
    with _tmp() as tmp:
        st = _store(tmp)
        ex = _exec(tmp, store=st)
        a = _file(tmp, "x.tmp", body="要留的")
        rep = ex.execute("删", "delete_files",
                         {"dir": tmp, "pattern": "*.tmp"},
                         call_id="c1", task_id="t1")
        assert rep.status == "verified", rep.detail
        assert not a.exists()

        out = ex.rollback("t1")
        assert out["ok"] is True, out
        assert a.exists(), "删除后回滚没有把文件放回来"
        assert a.read_text(encoding="utf-8") == "要留的"


# ---------------------------------------------------------- 5. 计划的整批回滚

def t_plan_prefix_covers_children():
    """容器的回滚要覆盖子任务。

    `submit_plan` 的命名是 `plan_x` + `plan_x_s0/s1`。这里直接按这个
    形状造数据 —— 如果哪天命名变了，这个测试会立刻挂掉，而不会让
    "回滚一份计划"悄悄只撤了容器自己（容器本来就不动文件，等于没撤）。
    """
    with _tmp() as tmp:
        st = _store(tmp)
        a = _file(tmp, "a.txt", body="A0")
        b = _file(tmp, "b.txt", body="B0")
        st.before("write_file", [str(a)], task_id="plan_x_s0", call_id="c0")
        a.write_text("A1", encoding="utf-8")
        st.before("write_file", [str(b)], task_id="plan_x_s1", call_id="c1")
        b.write_text("B1", encoding="utf-8")

        out = st.rollback("plan_x")
        assert out["restored"] == 2, out
        assert a.read_text(encoding="utf-8") == "A0"
        assert b.read_text(encoding="utf-8") == "B0"


def t_plan_prefix_does_not_leak():
    """前缀匹配不能误伤名字相近的另一条任务。

    `plan_x` 不该匹配到 `plan_xy_s0`。用 `plan_x_%` 而不是 `plan_x%`，
    就是为了这一条 —— 后者会把 `plan_xy` 一起卷进来。
    """
    with _tmp() as tmp:
        st = _store(tmp)
        a = _file(tmp, "a.txt", body="A0")
        b = _file(tmp, "b.txt", body="B0")
        st.before("write_file", [str(a)], task_id="plan_x_s0", call_id="c0")
        st.before("write_file", [str(b)], task_id="plan_xy_s0", call_id="c1")
        out = st.rollback("plan_x")
        assert out["restored"] == 1, out
        assert len(st.for_task("plan_xy_s0")) == 1, "另一条任务被卷进来了"


# -------------------------------------------------------------- 6. 默认行为

def t_no_store_keeps_old_behavior():
    """不传 store = 加这个功能之前的行为。

    这是"只加字段不加逻辑"的底线：没接线的路径不能悄悄变。
    """
    with _tmp() as tmp:
        ex = _exec(tmp)          # 不传 store
        p = _file(tmp, body="v0")
        rep = ex.execute("写", "write_file",
                         {"path": str(p), "content": "v1", "overwrite": True},
                         call_id="c1", task_id="t1")
        assert rep.status == "verified", rep.detail
        assert rep.checkpoint_id == "", rep.checkpoint_id
        assert "检查点" not in rep.render(), rep.render()
        # 一次性 undo 照旧
        assert rep.undo_available is True
        assert "已恢复" in ex.undo_last()
        assert p.read_text(encoding="utf-8") == "v0"


def t_empty_task_id_falls_back_to_call_id():
    """没给 task_id 时退回用 call_id 归档，**不能就这么空着**。

    空 task_id 的检查点既不出现在 `recent_tasks()` 里，也没法按任务回滚 ——
    用户"以为能撤"，实际撤不了，而且界面上没有任何迹象。
    宁可退化成一个按调用归档的粒度，也不要静默丢能力。
    """
    with _tmp() as tmp:
        st = _store(tmp)
        ex = _exec(tmp, store=st)
        p = _file(tmp, body="v0")
        rep = ex.execute("写", "write_file",
                         {"path": str(p), "content": "v1", "overwrite": True},
                         call_id="call_orphan")
        assert rep.task_id == "", "前提不成立：这里本来就不该有任务号"
        assert rep.checkpoint_task == "call_orphan", rep.checkpoint_task
        assert rep.as_dict()["rollback_available"] is True
        # 按这个号真的能撤
        out = ex.rollback("call_orphan")
        assert out["ok"] is True, out
        assert p.read_text(encoding="utf-8") == "v0"
        # 而且它在最近列表里看得见
        assert any(r["task_id"] == "call_orphan" for r in st.recent_tasks(5))


def t_read_action_makes_no_checkpoint():
    """读文件不产生检查点。**只有文件写才进检查点** ——
    读没有副作用，给它备份等于把整个磁盘复制一遍。"""
    with _tmp() as tmp:
        st = _store(tmp)
        ex = _exec(tmp, store=st)
        p = _file(tmp, body="内容")
        rep = ex.execute("读", "read_file", {"path": str(p)},
                         call_id="c1", task_id="t1")
        assert rep.status == "verified", rep.detail
        assert rep.checkpoint_id == ""
        assert st.for_task("t1") == []


def t_run_command_makes_no_checkpoint():
    """跑命令不产生检查点，**这是刻意的**。

    一条命令可能写了十个文件、改了三个注册表键、发了一个网络请求。
    声称能回滚它，等于给用户一个假的安全感 —— 那比明说"撤不了"危险。
    """
    with _tmp() as tmp:
        st = _store(tmp)
        ex = _exec(tmp, store=st)
        rep = ex.execute("跑", "run_command", {"cmd": "echo hi"},
                         call_id="c1", task_id="t1")
        assert rep.status in ("verified", "unverified"), rep.status
        assert st.for_task("t1") == [], st.for_task("t1")


# ---------------------------------------------------------------- 7. 记账

def t_audit_records_checkpoint_and_rollback():
    """检查点 id 要进审计，回滚本身也要留一条。

    回滚是一次"动系统"，不是一次查询。不记的话，审计里会出现
    "文件变回去了但没有任何记录"的空洞 —— 那正是事后最难解释的一段。
    """
    with _tmp() as tmp:
        st = _store(tmp)
        ex = _exec(tmp, store=st)
        p = _file(tmp, body="v0")
        rep = ex.execute("写", "write_file",
                         {"path": str(p), "content": "v1", "overwrite": True},
                         call_id="c1", task_id="t1")
        rec = ex.audit.by_call("c1")[0]
        assert rec["extra"].get("checkpoint") == rep.checkpoint_id, rec["extra"]
        assert rec["task_id"] == "t1", rec

        ex.rollback("t1")
        rows = [r for r in ex.audit.tail(10)
                if r.get("action") == "checkpoint.rollback"]
        assert len(rows) == 1, rows
        assert rows[0]["task_id"] == "t1"
        assert rows[0]["extra"]["restored"] == 1, rows[0]["extra"]


def t_rollback_without_store():
    """没装检查点时调回滚，要给一句人话，不是抛异常。"""
    with _tmp() as tmp:
        ex = _exec(tmp)
        out = ex.rollback("t1")
        assert out["ok"] is False
        assert "checkpoint_enabled" in out["detail"], out["detail"]


def t_stats_and_recent():
    with _tmp() as tmp:
        st = _store(tmp)
        a = _file(tmp, "a.txt", body="A")
        st.before("write_file", [str(a)], task_id="t1", call_id="c1")
        st.before("write_file", [str(a)], task_id="t2", call_id="c2")
        stats = st.stats()
        assert stats["records"] == 2, stats
        assert stats["by_kind"] == {"modify": 2}, stats
        recent = st.recent_tasks(5)
        assert len(recent) == 2, recent
        assert recent[0]["task_id"] == "t2", "最近的排前面"
        assert recent[0]["files"] == 1 and recent[0]["open_files"] == 1, recent[0]


def t_prune_deletes_old_backups():
    with _tmp() as tmp:
        st = _store(tmp)
        a = _file(tmp, "a.txt", body="A")
        st.before("write_file", [str(a)], task_id="t1", call_id="c1")
        backup = Path(st.for_task("t1")[0]["backup"])
        assert backup.exists()
        st.conn.execute("UPDATE checkpoints SET created_at='2000-01-01T00:00:00'")
        st.conn.commit()
        assert st.prune(days=7) == 1
        assert not backup.exists(), "备份文件没被删掉，只删了记录"
        assert st.for_task("t1") == []


if __name__ == "__main__":
    print("E 阶段 · 文件写检查点与回滚（CA-08）\n")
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
