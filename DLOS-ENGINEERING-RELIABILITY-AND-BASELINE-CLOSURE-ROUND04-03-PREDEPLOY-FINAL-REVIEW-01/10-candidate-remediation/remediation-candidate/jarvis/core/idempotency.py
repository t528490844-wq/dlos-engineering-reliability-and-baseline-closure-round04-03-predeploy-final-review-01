"""幂等记录（需求 item 2）。

**要解决的问题不是"重复提交"，是"重试"。**
一次调用可能因为超时、断线、用户手抖连点、崩溃恢复而被发起两遍。
第二遍如果照原样执行，副作用就发生两次 —— 删文件删两次还算好，
"追加一行到日志"、"转一笔账"这类操作重做一次就是错的数据。

**幂等键默认等于 call_id。** 这一条是刻意的：调用方不必额外生成一个 id，
"同一次调用"天然就是"同一个键"。想换键的场景（比如同一个任务要跑两遍
但只去重其中一遍）再显式传。

**和 tasks 表的分工。**
    tasks          一个任务一行，状态会变，按 task_id 查
    idempotency    一次调用一行，写完就不变，按 idempotency_key 查
一个任务下可以有多次调用（迭代、重试、子调用），所以两者是 1:N，
用 task_id 关联。**不合并**：任务的字段会反复更新，幂等记录必须只追加 ——
混在一起，一次状态更新就可能把"这条已经执行过了"的记录改坏。

**为什么存 result_hash 还存 result。**
需求给的字段里只有 result_hash。但"命中直接返回缓存结果"要求能返回
结果本身，只有哈希返回不了。所以多一列 result（JSON）：
    result_hash  判重 / 对外汇报用的指纹
    result       真正要还回去的那份东西
两者的用途不同，缺一个都得后期加列。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS idempotency (
    idempotency_key TEXT PRIMARY KEY,
    call_id         TEXT NOT NULL DEFAULT '',
    task_id         TEXT NOT NULL DEFAULT '',
    skill           TEXT NOT NULL DEFAULT '',
    result_hash     TEXT NOT NULL DEFAULT '',
    result          TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_idem_call ON idempotency(call_id);
CREATE INDEX IF NOT EXISTS idx_idem_task ON idempotency(task_id);
CREATE INDEX IF NOT EXISTS idx_idem_ts   ON idempotency(created_at);
"""

_TS = "%Y-%m-%dT%H:%M:%S"


def _now() -> str:
    return time.strftime(_TS, time.localtime())


def fingerprint(skill: str, args: dict) -> str:
    """参数指纹。排序键再序列化 —— 否则 {"a":1,"b":2} 和 {"b":2,"a":1}
    会算出两个不同的指纹，而它们是同一组参数。
    """
    try:
        raw = json.dumps({"skill": skill, "args": args or {}},
                         ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"))
    except (TypeError, ValueError):
        raw = f"{skill}:{args}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def result_hash(result: dict) -> str:
    """结果指纹。用来回答"这次的结果和上次一样吗"，
    而不是用来判重（判重看 key）。
    """
    try:
        raw = json.dumps(result or {}, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"))
    except (TypeError, ValueError):
        raw = str(result)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class IdempotencyStore:
    """幂等记录的存取。**只管存和查，不判断该不该执行** ——
    那个判断在执行器里（它才知道这次调用成不成功）。
    """

    def __init__(self, db_path: str | Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ------------------------------------------------------------------ 读
    def lookup(self, key: str) -> dict | None:
        """按 key 取一条。没有就返回 None（不是抛错 —— "没执行过"是常态）。"""
        if not key:
            return None
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM idempotency WHERE idempotency_key=?", (key,)
            ).fetchone()
        if row is None:
            return None
        d = dict(row)
        try:
            d["result"] = json.loads(d.get("result") or "{}")
        except Exception:
            d["result"] = {}
        return d

    def by_call(self, call_id: str) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM idempotency WHERE call_id=? ORDER BY created_at",
                (call_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def stats(self) -> dict:
        with self._lock:
            total = self.conn.execute("SELECT COUNT(*) FROM idempotency").fetchone()[0]
            skills = {r["skill"]: r["n"] for r in self.conn.execute(
                "SELECT skill, COUNT(*) AS n FROM idempotency GROUP BY skill")}
        return {"records": total, "by_skill": skills}

    # ------------------------------------------------------------------ 写
    def record(self, key: str, *, call_id: str = "", task_id: str = "",
               skill: str = "", result: dict | None = None) -> None:
        """记一条"这次已经做过了"。

        `INSERT OR IGNORE`：同一个 key 已经有记录时**不覆盖**。
        覆盖会把"第一次"的时间戳和结果抹掉，而排查问题时第一个要看的就是
        第一次 —— 第二次是重复，第一次才是原因。
        """
        if not key:
            return
        payload = result or {}
        with self._lock:
            with self.conn:
                self.conn.execute(
                    "INSERT OR IGNORE INTO idempotency"
                    " (idempotency_key, call_id, task_id, skill, result_hash,"
                    "  result, created_at) VALUES (?,?,?,?,?,?,?)",
                    (key, call_id, task_id, skill, result_hash(payload),
                     json.dumps(payload, ensure_ascii=False, default=str), _now()),
                )

    def prune(self, days: int = 7) -> int:
        """清掉过期的幂等记录。

        **保留窗口要比"最长重试窗口"长得多。** 删早了，迟到的重试就会被
        当成第一次执行 —— 那正是这个表要防的事。7 天是个保守值：
        没有任何正常的重试会跨一周。
        """
        if days <= 0:
            return 0
        cutoff = time.strftime(_TS, time.localtime(time.time() - days * 86400))
        with self._lock:
            with self.conn:
                cur = self.conn.execute(
                    "DELETE FROM idempotency WHERE created_at < ?", (cutoff,))
        return cur.rowcount

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass


__all__ = ["IdempotencyStore", "fingerprint", "result_hash"]
