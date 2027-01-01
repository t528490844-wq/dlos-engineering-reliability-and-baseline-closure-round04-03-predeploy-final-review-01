"""任务表 —— 编排器的落地处（CA-04）。

**现在没有任何东西往里写。** 这张表在 A 阶段建好，编排器到 C 阶段才出现。
提前建的理由只有一个：`call_id` 必须**从第一天起**就贯穿任务、审计、
检查点三处。等表建好了再回头补 id，历史记录会缺一栏，而那一栏恰恰是
事后唯一能把"这条审计属于哪个任务"接起来的东西。

**为什么是 SQLite 而不是往 audit.jsonl 里塞。**
审计要的是"不可篡改"（HMAC 链 + 只追加），任务要的是"可更新"（状态会变）。
这两件事对存储的要求是相反的：
    审计  写一次，永不改，按行追加，防删防改
    任务  状态反复改，要按 id 查，要按状态筛，要事务
硬塞进一个文件，就只能二选一：要么任务状态不可改（没法更新），
要么审计可改（链就白做了）。所以分开存，用 `call_id` 关联。

**同事务的范围。**
CA-04 要求"任务状态、调用 ID、审计记录同事务"。这里的"审计记录"指的是
**状态迁移事件**（`task_events` 表）—— 它和任务行在同一个 SQLite 库里，
所以能真同事务。跨存储（jsonl 那份审计）做不到同事务，这是物理限制，
不是设计偷懒；两边的取舍是：**先写 jsonl，再写 SQLite**，
宁可出现"审计有、任务没有"（可查）也不要"任务有、审计没有"（查不到）。

**WAL 是必须的。**
默认的 rollback journal 在写入时会锁住整个库，读的人要么等要么报
database is locked。界面每 2 秒轮询一次状态，和写入撞上就是一次可见的卡顿。
WAL 让读写并行，代价是多两个附属文件（-wal / -shm），进程退出时自动合并。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path

from ..contracts import TaskKind, TaskSpec, TaskState, TASK_TRANSITIONS, can_transition

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id     TEXT PRIMARY KEY,
    call_id     TEXT NOT NULL DEFAULT '',
    -- 列名是 "type"：这是数据模型定的名字，后期不会改。
    -- Python 里对应的属性叫 kind（type 是内置名，当字段名会把读者绕进去）。
    "type"      TEXT NOT NULL DEFAULT 'action',
    parent_task_id TEXT NOT NULL DEFAULT '',
    skill       TEXT NOT NULL DEFAULT '',
    submodel    TEXT NOT NULL DEFAULT '',
    args        TEXT NOT NULL DEFAULT '{}',
    params_hash TEXT NOT NULL DEFAULT '',
    depends_on  TEXT NOT NULL DEFAULT '[]',
    level_hint  INTEGER NOT NULL DEFAULT -1,
    -- 任务里有没有不可逆步骤（CA-09）。0/1 而不是 TEXT：
    -- 它只被拿来做"大于零就整体按 L3 走"这一件事，存成文本只是让
    -- 每一处读它的人都得先想一遍"空串算不算真"。
    irreversible INTEGER NOT NULL DEFAULT 0,
    -- CHECK 是"状态枚举写进数据库约束"的落地。应用层的白名单管得住
    -- 自己人，管不住以后有人直接写 SQL；约束是最后一道。
    --
    -- **列名叫 state，需求文档里叫 status。是同一列。**
    -- 这里没有改名，因为改名要连带改三处：`TaskState` 这个枚举类名、
    -- `task_events` 的 from_state / to_state、以及界面读的 t.state。
    -- 只改 tasks 这一列会让同一个 schema 里两个表用两种叫法 ——
    -- 那种不一致比"跟文档差一个词"难查得多。
    -- 对外接口（/api/tasks、TaskSpec.as_dict）用的也是 state。
    state       TEXT NOT NULL CHECK (state IN (
                    'created','queued','running','succeeded','reviewing',
                    'iterating','applied','discarded','failed','interrupted',
                    'stopped','archived')),
    session     TEXT NOT NULL DEFAULT '',
    reason      TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- 状态迁移事件。每一行 = 一次合法迁移（CA-12）。
-- 这张表只追加不改，和审计同一条纪律；区别是它和任务行在同一个事务里，
-- 所以不会出现"任务变了但没留痕"。
CREATE TABLE IF NOT EXISTS task_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL,
    call_id    TEXT NOT NULL DEFAULT '',
    from_state TEXT NOT NULL DEFAULT '',
    to_state   TEXT NOT NULL,
    reason     TEXT NOT NULL DEFAULT '',
    ts         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_call   ON tasks(call_id);
CREATE INDEX IF NOT EXISTS idx_tasks_state  ON tasks(state);
CREATE INDEX IF NOT EXISTS idx_ev_task      ON task_events(task_id);
"""

_TS = "%Y-%m-%dT%H:%M:%S"


def _now() -> str:
    return time.strftime(_TS, time.localtime())


def _hash_params(args: dict) -> str:
    """参数指纹。排序键再序列化 —— 否则 {"a":1,"b":2} 和 {"b":2,"a":1}
    会算出两个不同的指纹，而它们是同一组参数。
    """
    try:
        raw = json.dumps(args or {}, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"))
    except (TypeError, ValueError):
        raw = str(args)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class TaskError(Exception):
    """任务层的错误。非法迁移、重复 id 之类。"""


class TaskStore:
    """任务的持久化。**只管存，不管调度** —— 调度是 C 阶段的 TaskManager。

    这个划分很重要：存储可以独立测试（建表、事务、回滚、重放），
    不需要任何编排逻辑在场。等编排器写出来时，它只需要调用这里的方法。
    """

    def __init__(self, db_path: str | Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        # WAL：读写并行。界面每 2 秒轮询状态，和写入撞上不该卡。
        self.conn.execute("PRAGMA journal_mode=WAL")
        # NORMAL：WAL 下断电只会丢最后几条**已提交之外**的事务，
        # 已提交的一定在。FULL 每条都 fsync，任务表不需要那个代价。
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._migrate()
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def _migrate(self) -> None:
        """把早期建的 tasks 表升到当前形状。

        A 阶段那张表是 `kind` 列、没有 parent_task_id / params_hash、
        也没有 CHECK 约束。**加 CHECK 必须重建表**（SQLite 不支持 ADD CONSTRAINT），
        所以策略是：表是空的就直接重建；表里有数据就只补列、不补约束，
        并留一句提示。

        为什么敢在"有数据"时不重建：现在没有任何东西写这张表，
        真有数据说明是别人手工塞的，那种数据更该保留而不是为了约束丢掉。
        """
        row = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='tasks'"
        ).fetchone()
        if row is None:
            return                       # 新库，SCHEMA 会建对
        ddl = row["sql"] or ""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(tasks)")}
        n = self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        outdated = ("kind" in cols) or ("parent_task_id" not in cols) \
                   or ("params_hash" not in cols) or ("irreversible" not in cols) \
                   or ("CHECK" not in ddl.upper())
        if not outdated:
            return
        if n == 0:
            self.conn.execute("DROP TABLE IF EXISTS tasks")
            self.conn.execute("DROP TABLE IF EXISTS task_events")
            return                       # 交给 SCHEMA 重建
        # 有数据：只补列，不动约束
        for name, ddl_add in (
            ("parent_task_id", "TEXT NOT NULL DEFAULT ''"),
            ("params_hash", "TEXT NOT NULL DEFAULT ''"),
            ("irreversible", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in cols:
                self.conn.execute(f"ALTER TABLE tasks ADD COLUMN {name} {ddl_add}")
        if "kind" in cols and "type" not in cols:
            self.conn.execute('ALTER TABLE tasks RENAME COLUMN kind TO "type"')
        print("  [提示] tasks 表里已有数据，未重建（CHECK 约束只在新建表上生效）")

    # ------------------------------------------------------------------ 写
    def create(self, spec: TaskSpec, reason: str = "") -> TaskSpec:
        """建一个任务。同一个 call_id 再来一次 = 返回已有的那个（CA-13）。

        幂等放在这里而不是调用方：重试、崩溃恢复、用户连点两下，
        三条路都会重复调 create。让每一处调用方自己判重，早晚会漏一处，
        而漏掉的那一处就是"同一个文件被删了两次"。
        """
        if not spec.task_id:
            raise TaskError("task_id 不能为空")
        with self._lock:
            if spec.call_id:
                row = self.conn.execute(
                    "SELECT * FROM tasks WHERE call_id=? LIMIT 1", (spec.call_id,)
                ).fetchone()
                if row is not None:
                    return self._to_spec(row)

            now = _now()
            with self.conn:      # 出错自动回滚；任务行和 created 事件同进同出
                self.conn.execute(
                    'INSERT INTO tasks (task_id, call_id, "type", parent_task_id,'
                    " skill, submodel, args, params_hash, depends_on, level_hint,"
                    " irreversible, state, session, reason, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        spec.task_id, spec.call_id, spec.kind.value,
                        spec.parent_task_id, spec.skill, spec.submodel,
                        json.dumps(spec.args, ensure_ascii=False),
                        spec.params_hash or _hash_params(spec.args),
                        json.dumps(list(spec.depends_on), ensure_ascii=False),
                        int(spec.level_hint), 1 if spec.irreversible else 0,
                        TaskState.CREATED.value,
                        spec.session, reason, spec.created_at or now, now,
                    ),
                )
                self._log_event(self.conn, spec.task_id, spec.call_id,
                                "", TaskState.CREATED.value, reason, now)
            # 回读而不是回传入的那个 —— 传入的 created_at 可能是空的，
            # 直接返回它会让调用方拿到一个"库里不是这个值"的对象。
            return self._to_spec(
                self.conn.execute("SELECT * FROM tasks WHERE task_id=?",
                                  (spec.task_id,)).fetchone()
            )

    def transition(self, task_id: str, new: TaskState, reason: str = "") -> TaskState:
        """改状态。非法迁移直接抛错（CA-12），不做"尽力而为"。

        顺序是**先写事件、再改任务行**。看起来反直觉，但这样有个好处：
        改任务行如果因为任务不存在而没命中任何行，整个事务回滚，
        事件行也一并消失 —— 不会留下"有迁移记录、但任务没变"的孤儿。
        反过来写的话，孤儿会留下，而它是最难解释的一种脏数据。
        """
        with self._lock:
            row = self.conn.execute(
                "SELECT state, call_id FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            if row is None:
                raise TaskError(f"任务不存在：{task_id}")
            old = TaskState(row["state"])
            if not can_transition(old, new):
                allowed = sorted(s.value for s in TASK_TRANSITIONS.get(old, frozenset()))
                raise TaskError(
                    f"非法迁移 {old.value} → {new.value}（允许：{allowed or '无，终态'}）"
                )
            now = _now()
            with self.conn:
                self._log_event(self.conn, task_id, row["call_id"],
                                old.value, new.value, reason, now)
                cur = self.conn.execute(
                    "UPDATE tasks SET state=?, reason=?, updated_at=? WHERE task_id=?",
                    (new.value, reason, now, task_id),
                )
                if cur.rowcount == 0:
                    raise TaskError(f"任务不存在：{task_id}")
        return new

    # ------------------------------------------------- 前期只用的四个状态
    def mark_running(self, task_id: str, reason: str = "") -> TaskState:
        """开始执行。

        **没有调度器的时候，任务其实是"建好就开跑"。但状态机不允许
        created → running 跳步**，所以这里补一条 queued 事件。
        它记录的是"这条任务被取走了"这个事实 —— 排队时间是 0 秒，不等于
        没排过队。反过来（在白名单里放开 created → running）会让后期
        真正有了调度器之后，"有没有排过队"这件事再也查不出来。

        **整个"读状态 → 补 queued → 进 running"必须在一把锁里做完。**
        拆开的话有个真实窗口：A 读到 created，B 也读到 created，
        A 迁到 queued，B 再迁 created→queued 就撞上非法迁移 ——
        而错误信息会指向"状态机拒绝"，让人以为是状态机写错了。
        RLock 可重入，所以这里再加一层不会和 transition 自己那把死锁。
        """
        with self._lock:
            cur = self.get(task_id)
            if cur is not None and cur["state"] == TaskState.CREATED.value:
                self.transition(task_id, TaskState.QUEUED, "被取走执行")
            return self.transition(task_id, TaskState.RUNNING, reason)

    def mark_succeeded(self, task_id: str, reason: str = "") -> TaskState:
        return self.transition(task_id, TaskState.SUCCEEDED, reason)

    def mark_failed(self, task_id: str, reason: str = "") -> TaskState:
        return self.transition(task_id, TaskState.FAILED, reason)

    # 这四个方法**只是写**。谁来调、什么时候调，是 C 阶段 TaskManager 的事。
    # 现在就把入口留好，是因为"状态怎么变"和"谁让它变"是两件事 ——
    # 前者是数据模型（现在定死），后者是调度逻辑（后期写）。

    @staticmethod
    def _log_event(conn, task_id: str, call_id: str, frm: str, to: str,
                   reason: str, ts: str) -> None:
        conn.execute(
            "INSERT INTO task_events (task_id, call_id, from_state, to_state, reason, ts)"
            " VALUES (?,?,?,?,?,?)",
            (task_id, call_id, frm, to, reason, ts),
        )

    # ------------------------------------------------------------------ 读
    #
    # **每个读方法都要持锁。** `check_same_thread=False` 只是关掉了
    # sqlite3 模块那道"跨线程就报错"的检查，它**没有**让一个连接变成
    # 线程安全的 —— Python 的 sqlite3 在执行期间会放掉 GIL，两个线程
    # 同时用一个连接，轻则读到 `None`，重则直接
    # `InterfaceError: bad parameter or other API misuse`。
    #
    # 这个坑是并发测试抓出来的：`mark_running` 里 `get()` 返回了 None，
    # 于是跳过了 created→queued 那一步，直接 created→running 被状态机拒掉，
    # 表现为"任务建了却推不动"，而错误信息完全指向别处。
    #
    # 写方法本来就有锁（建表、迁移、create、transition），漏的是读 ——
    # 因为串行时代读不需要锁，加并发时最容易漏的正是这种"以前没事"的地方。
    def get(self, task_id: str) -> dict | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        return self._to_dict(row) if row else None

    def by_call(self, call_id: str) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM tasks WHERE call_id=? ORDER BY created_at", (call_id,)
            ).fetchall()
        return [self._to_dict(r) for r in rows]

    def list(self, state: TaskState | None = None, limit: int = 50) -> list[dict]:
        with self._lock:
            if state is None:
                rows = self.conn.execute(
                    "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (int(limit),)
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM tasks WHERE state=? ORDER BY created_at DESC LIMIT ?",
                    (state.value, int(limit)),
                ).fetchall()
        return [self._to_dict(r) for r in rows]

    def events(self, task_id: str) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM task_events WHERE task_id=? ORDER BY id", (task_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def children(self, parent_task_id: str) -> list[dict]:
        """一个计划下的子任务，按创建顺序。

        为什么要这个：一条计划跑到一半撞上确认弹窗时，剩下的子任务还是
        `created`。用户点完"允许"之后，得知道"这一批还有哪些没跑" ——
        靠 `parent_task_id` 反查是唯一不引入新表、也不引入内存状态的办法
        （内存状态一重启就没了，而重启恰恰是这种情况下最常见的前因）。
        """
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM tasks WHERE parent_task_id=? ORDER BY created_at, task_id",
                (parent_task_id,),
            ).fetchall()
        return [self._to_dict(r) for r in rows]

    def replay(self, call_id: str) -> list[dict]:
        """按 call_id 回放：任务行 + 它经历过的每一次迁移（CA-04）。

        回放不是"重做"，只是把发生过的事按顺序摆出来。两者的区别在执行层：
        回放永远不碰系统，重做可能会。
        """
        out = []
        for t in self.by_call(call_id):
            out.append({"kind": "task", "task": t})
            for e in self.events(t["task_id"]):
                out.append({"kind": "event", "event": e})
        return out

    def stats(self) -> dict:
        with self._lock:
            total = self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
            by_state = {r["state"]: r["n"] for r in self.conn.execute(
                "SELECT state, COUNT(*) AS n FROM tasks GROUP BY state")}
            events = self.conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0]
        return {"tasks": total, "events": events, "by_state": by_state}

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _to_dict(row: sqlite3.Row) -> dict:
        d = dict(row)
        # 列名是 "type"，对外统一叫 kind —— 调用方不该关心数据库怎么起名。
        if "type" in d:
            d["kind"] = d.pop("type")
        try:
            d["args"] = json.loads(d.get("args") or "{}")
        except Exception:
            d["args"] = {}
        try:
            d["depends_on"] = json.loads(d.get("depends_on") or "[]")
        except Exception:
            d["depends_on"] = []
        return d

    def _to_spec(self, row: sqlite3.Row) -> TaskSpec:
        d = self._to_dict(row)
        return TaskSpec(
            task_id=d["task_id"], kind=TaskKind(d["kind"]),
            call_id=d["call_id"],
            parent_task_id=d.get("parent_task_id", ""),
            skill=d["skill"], submodel=d["submodel"],
            args=d["args"], params_hash=d.get("params_hash", ""),
            depends_on=tuple(d["depends_on"]),
            level_hint=int(d["level_hint"]),
            irreversible=bool(d.get("irreversible", 0)),
            session=d["session"],
            created_at=d["created_at"],
        )

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass


__all__ = ["TaskStore", "TaskError"]
