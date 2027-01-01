"""文件写检查点与回滚（CA-08 / CA-10）。

**它替代的是什么。** 之前每个写文件的动作自己造一个 `undo` 闭包，执行器只
留住**最后一次**（`_last_undo` 一个槽位）。于是"上一步"能撤，"上三步"不能；
进程重启之后一个都撤不了。而这个模块把"写过什么"落进 SQLite，按 `task_id`
归档，重启也在。

**回滚范围是刻意画死的：只有文件写。**

    写文件 / 移动 / 重命名 / 删除     ✅ 能回滚（有副本或"原本不存在"这个事实）
    跑命令 / 动进程 / 改注册表        ❌ 不回滚

后面那类不是"还没做"，是**做不到**：一条 `run_command` 的副作用无法枚举 ——
它可能写了十个文件、改了三个注册表键、发了一个网络请求。声称能回滚它，
等于给用户一个假的安全感，而那比明说"撤不了"危险得多。

**不自动回滚。** 一步失败之后自动撤销前面成功的步骤，看起来体贴，实际是
"在你没要求的时候又动了一次系统"。用户很可能正是要保留前几步的产物
（比如"先备份再覆盖"，第一步的备份不该被撤掉）。所以：**记录检查点，
回滚由人决定。**

**回滚本身也要留退路。** 回滚之前把**当前**状态再存一份（`pre-rollback`）。
不然"回滚错了"就真的没救了 —— 而人在慌乱时点错按钮是很常见的事。

**备份有预算。** 单文件超过 `max_file_bytes`、或一条任务累计超过
`max_total_bytes`，就不备份，记一条 `skipped` 并写明原因。回滚时**明说
哪几步撤不了**，而不是静默跳过 —— 静默跳过会让人以为全撤干净了。
"""

from __future__ import annotations

import shutil
import sqlite3
import threading
import time
import uuid
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS checkpoints (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    checkpoint_id TEXT NOT NULL,
    task_id       TEXT NOT NULL DEFAULT '',
    call_id       TEXT NOT NULL DEFAULT '',
    action        TEXT NOT NULL DEFAULT '',
    path          TEXT NOT NULL,
    -- create  执行前文件不存在 → 回滚 = 删掉它
    -- modify  执行前文件存在   → 回滚 = 把副本放回去
    -- skipped 没能备份（超预算 / 读不了）→ 回滚撤不了，理由在 note 里
    kind          TEXT NOT NULL,
    backup        TEXT NOT NULL DEFAULT '',
    size          INTEGER NOT NULL DEFAULT 0,
    note          TEXT NOT NULL DEFAULT '',
    -- open / restored / discarded
    -- discarded 用于"回滚前存的当前状态"那一批：它们是退路，不是待办
    state         TEXT NOT NULL DEFAULT 'open',
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ck_task ON checkpoints(task_id);
CREATE INDEX IF NOT EXISTS idx_ck_state ON checkpoints(state);
"""

_TS = "%Y-%m-%dT%H:%M:%S"


def _now() -> str:
    return time.strftime(_TS, time.localtime())


class CheckpointError(Exception):
    pass


class CheckpointStore:
    """按任务归档"这次动了哪些文件、动之前长什么样"。"""

    def __init__(self, db_path: str | Path, backup_dir: str | Path, *,
                 max_file_bytes: int = 8 * 1024 * 1024,
                 max_total_bytes: int = 64 * 1024 * 1024,
                 max_files: int = 200):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.backup_dir = Path(backup_dir)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.max_file_bytes = int(max_file_bytes)
        self.max_total_bytes = int(max_total_bytes)
        self.max_files = int(max_files)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ------------------------------------------------------------------ 记账
    def before(self, action: str, paths: list[str], *,
               task_id: str = "", call_id: str = "") -> str:
        """在执行**之前**把目标文件的当前状态存下来。返回 checkpoint_id。

        必须在 handler 之前调用 —— 之后再存，存到的就是"已经被改过"的样子，
        那样回滚等于什么都没做，而且看不出来。

        任何单个文件存不下来都**不影响执行**：记一条 skipped 就继续。
        检查点是为了"能后悔"，不是为了"不许做"。
        """
        cid = "ck_" + uuid.uuid4().hex[:12]
        now = _now()
        # 累计预算是**按任务**算的，不是按这一次调用。
        # 一条任务里连写五个 20MB 的文件，单次调用每次都没超上限，
        # 五次加起来却已经吃了 100MB 磁盘 —— 只看这一次就永远发现不了。
        try:
            used = int(self.conn.execute(
                "SELECT COALESCE(SUM(size),0) FROM checkpoints"
                " WHERE task_id=? AND kind='modify'", (task_id,)).fetchone()[0] or 0)
        except sqlite3.Error:
            used = 0
        total = used
        rows: list[tuple] = []

        for i, raw in enumerate(paths[: self.max_files]):
            p = Path(raw)
            try:
                exists = p.is_file()
            except OSError:
                exists = False

            if not exists:
                # 新建：回滚 = 删掉。不需要副本。
                rows.append((cid, task_id, call_id, action, str(p),
                             "create", "", 0, "", "open", now))
                continue

            try:
                size = p.stat().st_size
            except OSError as e:
                rows.append((cid, task_id, call_id, action, str(p),
                             "skipped", "", 0, f"读不到大小：{e}", "open", now))
                continue

            if size > self.max_file_bytes:
                rows.append((cid, task_id, call_id, action, str(p), "skipped", "",
                             size, f"文件 {size} 字节，超过单文件上限 "
                                   f"{self.max_file_bytes}", "open", now))
                continue
            if total + size > self.max_total_bytes:
                rows.append((cid, task_id, call_id, action, str(p), "skipped", "",
                             size, f"本条任务累计备份已达上限"
                                   f"（已存 {total} / {self.max_total_bytes} 字节）",
                             "open", now))
                continue

            dest = self.backup_dir / cid / f"{i:03d}_{p.name}"
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, dest)
            except OSError as e:
                rows.append((cid, task_id, call_id, action, str(p), "skipped", "",
                             size, f"复制失败：{e}", "open", now))
                continue

            total += size
            rows.append((cid, task_id, call_id, action, str(p),
                         "modify", str(dest), size, "", "open", now))

        if len(paths) > self.max_files:
            rows.append((cid, task_id, call_id, action, str(paths[self.max_files]),
                         "skipped", "", 0,
                         f"一条任务最多备份 {self.max_files} 个文件，其余未记", "open", now))

        with self._lock, self.conn:
            self.conn.executemany(
                "INSERT INTO checkpoints (checkpoint_id, task_id, call_id, action,"
                " path, kind, backup, size, note, state, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
        return cid

    # ------------------------------------------------------------------ 补记
    def note_created(self, checkpoint_id: str, paths: list[str], *,
                     action: str = "", task_id: str = "",
                     call_id: str = "") -> int:
        """执行**之后**补记"这次新造出了这些路径"。回滚时删掉它们。

        为什么不能只靠 `before()`：`move_files` 的产物在执行前根本不存在 ——
        目标文件名要等匹配完才知道。只备份源文件的话，回滚会把内容放回原处，
        而目标那一份还留在那儿，于是"撤销"变成了"复制一份"。

        **这些行不备份内容。** 它们的含义是"回滚时删掉"，不需要副本 ——
        真要留退路，回滚前的 `_snapshot_current` 会再存一遍。

        补记失败不影响执行：已经动完系统了，为了一条记账把成功报成失败，
        用户会以为文件没动，然后重做一遍。
        """
        rows = [(checkpoint_id, task_id, call_id, action, str(Path(p)),
                 "create", "", 0, "执行后新增", "open", _now())
                for p in paths[: self.max_files]]
        if not rows:
            return 0
        try:
            with self._lock, self.conn:
                self.conn.executemany(
                    "INSERT INTO checkpoints (checkpoint_id, task_id, call_id, action,"
                    " path, kind, backup, size, note, state, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
        except sqlite3.Error:
            return 0
        return len(rows)

    # ------------------------------------------------------------------ 回滚
    def rollback(self, task_id: str, *, include_children: bool = True) -> dict:
        """把一条任务（或整份计划）写过的文件恢复回去。

        顺序是**倒着来**：后做的先撤。正着撤的话，"先改名再写内容"这种
        两步会变成"先撤写内容（文件还不叫这个名字）→ 撤改名"，中间那步
        找不到文件。
        """
        with self._lock:
            rows = self._open_rows(task_id, include_children)
            if not rows:
                return {"ok": False, "restored": 0, "failed": 0, "skipped": 0,
                        "detail": "这条任务没有可回滚的检查点"}

            # 先把**当前**状态存一份。回滚错了还能再回来 ——
            # 人在慌乱时点错按钮是很常见的事。
            self._snapshot_current(rows, task_id)

            restored = failed = skipped = 0
            problems: list[str] = []
            for r in reversed(rows):
                kind = r["kind"]
                p = Path(r["path"])
                try:
                    if kind == "create":
                        # 原本不存在 → 删掉它。删之前确认它还在，
                        # 不在了也算"已经回到原样"。
                        if p.exists():
                            p.unlink()
                        restored += 1
                    elif kind == "modify":
                        src = Path(r["backup"])
                        if not src.exists():
                            failed += 1
                            problems.append(f"{p}：备份丢了")
                            continue
                        p.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, p)
                        restored += 1
                    else:
                        skipped += 1
                        problems.append(f"{p}：{r['note'] or '未备份'}")
                except OSError as e:
                    failed += 1
                    problems.append(f"{p}：{e}")

            with self.conn:
                self.conn.execute(
                    "UPDATE checkpoints SET state='restored' WHERE id IN "
                    f"({','.join('?' * len(rows))})",
                    tuple(r["id"] for r in rows),
                )

        detail = f"恢复了 {restored} 个文件"
        if failed:
            detail += f"，{failed} 个失败"
        if skipped:
            detail += f"，{skipped} 个撤不了"
        return {"ok": failed == 0, "restored": restored, "failed": failed,
                "skipped": skipped, "detail": detail,
                "problems": problems[:20]}

    def _open_rows(self, task_id: str, include_children: bool) -> list[sqlite3.Row]:
        if not include_children:
            return self.conn.execute(
                "SELECT * FROM checkpoints WHERE task_id=? AND state='open'"
                " ORDER BY id", (task_id,)).fetchall()
        # 计划回滚：子任务的 task_id 形如 `plan_x_s0`，容器是 `plan_x`。
        # 用前缀匹配把整批捞出来 —— 比再维护一张关系表省事，
        # 而且这个命名本来就是 submit_plan 定死的。
        #
        # **ESCAPE 不能省。** SQLite 的 LIKE 里 `_` 是"任意一个字符"的
        # 通配符：`plan_x_%` 会连 `plan_xy_s0` 一起匹配上（`_` 吃掉了 y）。
        # 少了这个转义，"回滚 plan_x"会顺手把另一份计划也撤了 ——
        # 而那种错误在界面上只表现为"撤多了"，不会有任何报错。
        return self.conn.execute(
            "SELECT * FROM checkpoints WHERE state='open'"
            " AND (task_id=? OR task_id LIKE ? ESCAPE '\\') ORDER BY id",
            (task_id, task_id.replace("\\", "\\\\").replace("_", "\\_") + "\\_%"),
        ).fetchall()

    def _snapshot_current(self, rows: list[sqlite3.Row], task_id: str) -> None:
        """回滚前存一份当前状态。失败就算了 —— 它是退路，不是主路。"""
        cid = "ck_pre_" + uuid.uuid4().hex[:10]
        now = _now()
        out = []
        for i, r in enumerate(rows):
            p = Path(r["path"])
            try:
                if not p.is_file() or p.stat().st_size > self.max_file_bytes:
                    continue
                dest = self.backup_dir / cid / f"{i:03d}_{p.name}"
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, dest)
            except OSError:
                continue
            out.append((cid, task_id, r["call_id"], r["action"], str(p),
                        "modify", str(dest), p.stat().st_size, "回滚前的状态",
                        "discarded", now))
        if out:
            try:
                with self.conn:
                    self.conn.executemany(
                        "INSERT INTO checkpoints (checkpoint_id, task_id, call_id,"
                        " action, path, kind, backup, size, note, state, created_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?)", out)
            except sqlite3.Error:
                pass

    # ------------------------------------------------------------------ 查询
    #
    # 读也要持锁。理由和 tasks.py 里那段一样：`check_same_thread=False`
    # 只是关掉了"跨线程报错"的检查，没有让一个 sqlite 连接变成线程安全的。
    # 并发执行时，一个线程在读、另一个在写同一个连接，会读到 None 或者
    # 直接 `InterfaceError: bad parameter or other API misuse`。
    def for_task(self, task_id: str) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM checkpoints WHERE task_id=? ORDER BY id", (task_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def recent_tasks(self, limit: int = 10) -> list[dict]:
        """最近动过文件的任务，一条任务一行。

        给 `/checkpoints` 和界面用：用户记不住 task_id，只会记"刚才那一下"。
        没有这个列表，"按任务回滚"这个能力在界面上就等于不存在。
        """
        with self._lock:
            rows = self.conn.execute(
                "SELECT task_id, COUNT(*) AS files, MAX(created_at) AS last_at,"
                " SUM(CASE WHEN state='open' THEN 1 ELSE 0 END) AS open_files"
                " FROM checkpoints WHERE task_id<>'' AND state<>'discarded'"
                " GROUP BY task_id ORDER BY MAX(id) DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [dict(r) for r in rows]

    def stats(self) -> dict:
        with self._lock:
            total = self.conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0]
            by_state = {r["state"]: r["n"] for r in self.conn.execute(
                "SELECT state, COUNT(*) AS n FROM checkpoints GROUP BY state")}
            by_kind = {r["kind"]: r["n"] for r in self.conn.execute(
                "SELECT kind, COUNT(*) AS n FROM checkpoints GROUP BY kind")}
        return {"records": total, "by_state": by_state, "by_kind": by_kind}

    def prune(self, days: int = 7) -> int:
        """删掉老备份。**保留窗口要比最长重试窗口长得多** ——
        删早了，"上周那条任务我想撤一下"就永远撤不了。"""
        cutoff = time.strftime(_TS, time.localtime(time.time() - days * 86400))
        rows = self.conn.execute(
            "SELECT * FROM checkpoints WHERE created_at < ?", (cutoff,)
        ).fetchall()
        n = 0
        with self._lock:
            for r in rows:
                b = Path(r["backup"]) if r["backup"] else None
                try:
                    if b is not None and b.exists():
                        b.unlink()
                    n += 1
                except OSError:
                    pass
            with self.conn:
                self.conn.execute("DELETE FROM checkpoints WHERE created_at < ?",
                                  (cutoff,))
        return n

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass


__all__ = ["CheckpointStore", "CheckpointError"]
