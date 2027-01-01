"""L4 缓冲段（缓段）状态机 —— 接口与持久化实现（S1.6 预留）。

状态：`pending_grace → executing → completed / failed`，或 `pending_grace → canceled`。

规则（总纲三.4、三.5）：
- 倒计时结束前**不得提前执行**：`schedule()` 只建 pending 记录，只有 `due()`
  在 `now >= due_at` 时才把它原子地切到 `executing` 并返回给调度方。
- 到期后**自动执行，不再走普通二次确认**：由 Core 服务（调度器）调用
  `run_due(executor)`；执行结果落 `completed` / `failed`。
- 缓冲期内允许取消/修改/撤销：`cancel()` / `modify()` 后原任务 `canceled`，
  **不得继续执行**；修改后必须用**新令牌**重新绑定新指令/新参数。
- 界面关闭/重启后状态仍有效：状态在 SQLite（`sovereign_grace.db`）里，
  不依赖页面/全息卡/内存；`recover()` 负责重启后的核对。
- 防重复执行：`due()` 用 `UPDATE ... WHERE state='pending_grace'` 原子抢占；
  执行标识 `execution_id = task_id`；令牌 nonce 在进入 `executing` 时消费一次，
  已消费的 nonce 再次进入直接失败（防重放）。
- 进程异常后恢复：`recover(executed_check=...)` 对停在 `executing` 的任务按
  实际是否已执行（外部核对回调）落到 `completed` / `failed`；无法核对的
  留在 `unreconciled` 里如实报告，不猜。

本轮**不接调度器**：`GraceMachine` 没有任何代码路径被 `server/` 或 `core/` 调用，
只在测试与文档里使用。功能开关关闭时 `schedule()` 抛 `SovereignDisabled`。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from .sovereign import (
    SovereignDisabled,
    SovereignError,
    SovereignGuard,
    SovereignToken,
    canonical_json,
)


class GraceState(str, Enum):
    PENDING = "pending_grace"
    EXECUTING = "executing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"


TERMINAL = {GraceState.COMPLETED, GraceState.FAILED, GraceState.CANCELED}

ALLOWED = {
    GraceState.PENDING: {GraceState.EXECUTING, GraceState.CANCELED},
    GraceState.EXECUTING: {GraceState.COMPLETED, GraceState.FAILED},
    GraceState.COMPLETED: set(),
    GraceState.FAILED: set(),
    GraceState.CANCELED: set(),
}


class GraceError(RuntimeError):
    """状态机非法操作（对已终态任务取消/修改、不可取消的任务被取消等）。"""


def can_transition(src: GraceState | str, dst: GraceState | str) -> bool:
    try:
        return GraceState(dst) in ALLOWED[GraceState(src)]
    except ValueError:
        return False


@dataclass(frozen=True)
class GraceTask:
    task_id: str
    nonce: str
    master_directive_id: str
    directive_hash: str
    action: str
    target: str
    params_hash: str
    scope_json: str
    grace_period_ms: int
    cancelable: bool
    auto_execute_on_timeout: bool
    state: str
    due_at: float
    created_at: float
    updated_at: float
    started_at: float | None = None
    finished_at: float | None = None
    result: str | None = None
    error: str | None = None
    execution_id: str = ""
    attempts: int = 0
    revision: int = 1

    @property
    def terminal(self) -> bool:
        return GraceState(self.state) in TERMINAL

    def as_dict(self) -> dict:
        return {
            "task_id": self.task_id, "nonce": self.nonce,
            "master_directive_id": self.master_directive_id,
            "action": self.action, "target": self.target,
            "params_hash": self.params_hash, "state": self.state,
            "due_at": self.due_at, "grace_period_ms": self.grace_period_ms,
            "cancelable": self.cancelable,
            "auto_execute_on_timeout": self.auto_execute_on_timeout,
            "execution_id": self.execution_id, "attempts": self.attempts,
            "revision": self.revision, "result": self.result, "error": self.error,
        }


_SCHEMA = """
CREATE TABLE IF NOT EXISTS grace_tasks (
    task_id TEXT PRIMARY KEY,
    nonce TEXT NOT NULL UNIQUE,
    master_directive_id TEXT NOT NULL,
    directive_hash TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    params_hash TEXT NOT NULL,
    scope_json TEXT NOT NULL,
    grace_period_ms INTEGER NOT NULL,
    cancelable INTEGER NOT NULL,
    auto_execute_on_timeout INTEGER NOT NULL,
    state TEXT NOT NULL,
    due_at REAL NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    result TEXT,
    error TEXT,
    execution_id TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_grace_state ON grace_tasks(state);
CREATE INDEX IF NOT EXISTS idx_grace_due ON grace_tasks(due_at);
"""


class GraceStore:
    """缓冲段持久化（SQLite 单文件）。**没有删除接口**：终态记录保留供追溯。"""

    def __init__(self, db_path: str | Path):
        raw = str(db_path).strip()
        # Qoder P1：缓冲段必须落盘（重启后仍能按原 due_at 恢复）；禁止 :memory:
        if not raw or raw == ":memory:":
            raise GraceError("缓冲段状态库必须是持久化文件路径，禁止 :memory:")
        self.path = Path(raw)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(raw, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.executescript(_SCHEMA)
            self.conn.commit()

    def _row(self, r: sqlite3.Row | None) -> GraceTask | None:
        if r is None:
            return None
        d = dict(r)
        for k in ("cancelable", "auto_execute_on_timeout"):
            d[k] = bool(d[k])
        return GraceTask(**d)

    def insert(self, task: GraceTask) -> None:
        with self._lock:
            self.conn.execute(
                """INSERT INTO grace_tasks (
                    task_id, nonce, master_directive_id, directive_hash, action,
                    target, params_hash, scope_json, grace_period_ms, cancelable,
                    auto_execute_on_timeout, state, due_at, created_at, updated_at,
                    started_at, finished_at, result, error, execution_id, attempts,
                    revision
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (task.task_id, task.nonce, task.master_directive_id,
                 task.directive_hash, task.action, task.target, task.params_hash,
                 task.scope_json, task.grace_period_ms, int(task.cancelable),
                 int(task.auto_execute_on_timeout), task.state, task.due_at,
                 task.created_at, task.updated_at, task.started_at, task.finished_at,
                 task.result, task.error, task.execution_id, task.attempts,
                 task.revision))
            self.conn.commit()

    def get(self, task_id: str) -> GraceTask | None:
        with self._lock:
            r = self.conn.execute(
                "SELECT * FROM grace_tasks WHERE task_id=?", (task_id,)).fetchone()
        return self._row(r)

    def list_state(self, state: GraceState | str) -> list[GraceTask]:
        s = state.value if isinstance(state, GraceState) else str(state)
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM grace_tasks WHERE state=? ORDER BY due_at", (s,)).fetchall()
        return [self._row(r) for r in rows]

    def all(self) -> list[GraceTask]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM grace_tasks ORDER BY created_at, task_id").fetchall()
        return [self._row(r) for r in rows]

    def _transition(self, task_id: str, src: GraceState, dst: GraceState,
                    extra: dict | None = None) -> bool:
        if not can_transition(src, dst):
            raise GraceError(f"非法状态迁移：{src.value} → {dst.value}")
        sets = ["state=?", "updated_at=?"]
        vals: list = [dst.value, (extra or {}).get("updated_at")]
        for k, v in (extra or {}).items():
            if k == "updated_at":
                continue
            sets.append(f"{k}=?")
            vals.append(v)
        vals.extend([task_id, src.value])
        with self._lock:
            cur = self.conn.execute(
                f"UPDATE grace_tasks SET {', '.join(sets)} WHERE task_id=? AND state=?",
                vals)
            self.conn.commit()
            return cur.rowcount == 1

    # 原子抢占：pending_grace → executing
    def claim(self, task_id: str, now: float, execution_id: str) -> bool:
        return self._transition(
            task_id, GraceState.PENDING, GraceState.EXECUTING,
            {"updated_at": now, "started_at": now, "execution_id": execution_id,
             "attempts": 1})

    def cancel(self, task_id: str, now: float, reason: str) -> bool:
        return self._transition(
            task_id, GraceState.PENDING, GraceState.CANCELED,
            {"updated_at": now, "finished_at": now, "error": reason})

    def finish(self, task_id: str, ok: bool, now: float, *,
               result: str | None = None, error: str | None = None) -> bool:
        dst = GraceState.COMPLETED if ok else GraceState.FAILED
        return self._transition(
            task_id, GraceState.EXECUTING, dst,
            {"updated_at": now, "finished_at": now, "result": result, "error": error})

    def replace_pending(self, old_id: str, now: float, reason: str,
                        new_task: GraceTask) -> bool:
        """Qoder P1：`modify` 的原子替换。

        单事务（BEGIN IMMEDIATE）里把旧任务 `pending_grace → canceled` 并插入
        新任务；旧任务若已被 `due()` 抢占/取消（rowcount != 1）则整体回滚、
        返回 False —— 不会出现"旧任务照常执行、新任务又被建立"的双授权。
        """
        if not can_transition(GraceState.PENDING, GraceState.CANCELED):
            raise GraceError("非法状态迁移：pending_grace → canceled")
        with self._lock:
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                cur = self.conn.execute(
                    "UPDATE grace_tasks SET state=?, updated_at=?, finished_at=?, error=? "
                    "WHERE task_id=? AND state=?",
                    (GraceState.CANCELED.value, now, now, reason, old_id,
                     GraceState.PENDING.value))
                if cur.rowcount != 1:
                    self.conn.rollback()
                    return False
                self.conn.execute(
                    """INSERT INTO grace_tasks (
                        task_id, nonce, master_directive_id, directive_hash, action,
                        target, params_hash, scope_json, grace_period_ms, cancelable,
                        auto_execute_on_timeout, state, due_at, created_at, updated_at,
                        started_at, finished_at, result, error, execution_id, attempts,
                        revision
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (new_task.task_id, new_task.nonce, new_task.master_directive_id,
                     new_task.directive_hash, new_task.action, new_task.target,
                     new_task.params_hash, new_task.scope_json, new_task.grace_period_ms,
                     int(new_task.cancelable), int(new_task.auto_execute_on_timeout),
                     new_task.state, new_task.due_at, new_task.created_at,
                     new_task.updated_at, new_task.started_at, new_task.finished_at,
                     new_task.result, new_task.error, new_task.execution_id,
                     new_task.attempts, new_task.revision))
                self.conn.commit()
                return True
            except sqlite3.IntegrityError as e:
                self.conn.rollback()
                raise GraceError(f"新任务与已有任务冲突（task_id={new_task.task_id}）：{e}") from e
            except Exception:
                self.conn.rollback()
                raise

    def reconcile(self, task_id: str, ok: bool, now: float, note: str) -> bool:
        """重启恢复时把停在 executing 的任务按核对结果落终态。"""
        return self.finish(task_id, ok, now, result=note if ok else None,
                           error=None if ok else note)

    def close(self) -> None:
        with self._lock:
            self.conn.close()


class GraceMachine:
    """缓冲段状态机 + 到期调度接口。

    `guard` 是 `SovereignGuard`（同一功能开关 + 同一凭证库）。`clock` 可注入，
    测试里用假时钟推进倒计时，不 sleep。
    """

    def __init__(self, store: GraceStore, guard: SovereignGuard, *, clock=time.time):
        self.store = store
        self.guard = guard
        self._clock = clock

    def _now(self, now: float | None) -> float:
        return self._clock() if now is None else float(now)

    # ------------------------------------------------------------ 建立
    def schedule(self, token: SovereignToken, *, action: str, target: str,
                 params: dict | None, now: float | None = None) -> GraceTask:
        """校验令牌绑定后建立缓冲段任务（pending_grace）。**不执行**。"""
        if not self.guard.enabled:
            raise SovereignDisabled("L4 未启用（[reserve] sovereign_l4_enabled=false）")
        t = self._now(now)
        vr = self.guard.verify(token, directive=token.directive, action=action,
                               target=target, params=params, now=t)
        if not vr.sovereign:
            raise SovereignError("令牌校验失败，不能进入缓冲段：" + "；".join(vr.reasons),
                                 reasons=vr.reasons)
        task = self._build_task(token, action=action, now=t)
        self.store.insert(task)
        return task

    @staticmethod
    def _build_task(token: SovereignToken, *, action: str, now: float) -> GraceTask:
        due = now + max(0, int(token.grace_period_ms)) / 1000.0
        return GraceTask(
            task_id=token.master_directive_id,
            nonce=token.nonce,
            master_directive_id=token.master_directive_id,
            directive_hash=token.directive_hash,
            action=str(action),
            target=token.target,
            params_hash=token.params_hash,
            scope_json=canonical_json(token.resource_scope.as_dict()),
            grace_period_ms=int(token.grace_period_ms),
            cancelable=bool(token.cancelable),
            auto_execute_on_timeout=bool(token.auto_execute_on_timeout),
            state=GraceState.PENDING.value,
            due_at=due,
            created_at=now,
            updated_at=now,
            execution_id=token.master_directive_id,
            revision=1,
        )

    # ------------------------------------------------------------ 取消 / 修改
    def cancel(self, task_id: str, *, reason: str = "user_cancel",
               now: float | None = None) -> bool:
        t = self._now(now)
        task = self.store.get(task_id)
        if task is None:
            raise GraceError(f"任务不存在：{task_id}")
        if task.state != GraceState.PENDING.value:
            raise GraceError(f"任务状态为 {task.state}，不能在缓冲期取消")
        if not task.cancelable:
            raise GraceError("该指令的缓冲段不可取消（cancelable=false）")
        ok = self.store.cancel(task_id, t, reason)
        if ok:
            self.guard.mark_finished(task.nonce, "canceled", outcome=reason, now=t)
        return ok

    def modify(self, task_id: str, *, new_token: SovereignToken, action: str,
               target: str, params: dict | None, now: float | None = None) -> GraceTask:
        """缓冲期内修改指令：原任务作废（canceled/modified），新指令需新令牌。

        Qoder P1（竞态）：旧实现先读状态再 `cancel()`（且忽略返回值）再 `schedule()`，
        `due()` 在两步之间抢占时会出现"旧任务已进入 executing 仍被新建新任务"。
        现在：① 先校验新令牌（失败时旧任务保持 pending 不变）；② `replace_pending()`
        在单事务里原子地取消旧任务 + 插入新任务，旧任务不再 pending 则整体失败。
        """
        t = self._now(now)
        task = self.store.get(task_id)
        if task is None:
            raise GraceError(f"任务不存在：{task_id}")
        if task.state != GraceState.PENDING.value:
            raise GraceError(f"任务状态为 {task.state}，不能在缓冲期修改")
        if not task.cancelable:
            raise GraceError("该指令的缓冲段不可修改（cancelable=false）")
        if not self.guard.enabled:
            raise SovereignDisabled("L4 未启用（[reserve] sovereign_l4_enabled=false）")
        vr = self.guard.verify(new_token, directive=new_token.directive, action=action,
                               target=target, params=params, now=t)
        if not vr.sovereign:
            raise SovereignError("新令牌校验失败，不能修改缓冲段任务：" + "；".join(vr.reasons),
                                 reasons=vr.reasons)
        new_task = self._build_task(new_token, action=action, now=t)
        if not self.store.replace_pending(task_id, t, "modified", new_task):
            raise GraceError("任务已被到期调度抢占或状态已变化，不能修改")
        self.guard.mark_finished(task.nonce, "canceled", outcome="modified", now=t)
        return self.store.get(new_task.task_id) or new_task

    # ------------------------------------------------------------ 到期
    def due(self, now: float | None = None) -> list[GraceTask]:
        """把到期且仍 pending 的任务原子切到 executing，返回给调度方执行。

        提前调用（now < due_at）返回空列表；同一任务只会被返回一次。
        """
        t = self._now(now)
        out: list[GraceTask] = []
        for task in self.store.list_state(GraceState.PENDING):
            if task.due_at > t:
                continue
            if not task.auto_execute_on_timeout:
                # 明确配置了"到期不自动执行"：作废，要求重新授权（不能停在 pending 里被误触发）
                if self.store.cancel(task.task_id, t, "auto_execute_disabled"):
                    self.guard.mark_finished(task.nonce, "canceled",
                                             outcome="auto_execute_disabled", now=t)
                continue
            if not self.store.claim(task.task_id, t, task.task_id):
                continue                          # 被其它调度者抢先 / 已被取消
            # Qoder P1（过期复核）：抢占后、执行前按凭证库复核令牌有效期与绑定，
            # 防止"令牌已过期但缓冲段还没到点"的任务到期后照常执行。
            cred = self.guard.store.get(task.nonce)
            expired = (cred is None or not cred.get("expires_at")
                       or t > float(cred["expires_at"]))
            mismatch = (cred is not None and (
                str(cred.get("directive_hash") or "") != str(task.directive_hash)
                or str(cred.get("action") or "") != str(task.action)
                or str(cred.get("target") or "") != str(task.target)
                or str(cred.get("params_hash") or "") != str(task.params_hash)))
            if expired or mismatch:
                why = "token_expired" if expired else "credential_binding_mismatch"
                self.store.finish(task.task_id, False, t, error=why)
                self.guard.mark_finished(task.nonce, "failed", outcome=why, now=t)
                continue
            if not self.guard.consume_nonce(task.nonce, t):
                self.store.finish(task.task_id, False, t, error="nonce_already_consumed")
                self.guard.mark_finished(task.nonce, "failed",
                                         outcome="nonce_already_consumed", now=t)
                continue
            out.append(self.store.get(task.task_id))
        return out

    def complete(self, task_id: str, ok: bool, *, result: str | None = None,
                 error: str | None = None, now: float | None = None) -> bool:
        t = self._now(now)
        task = self.store.get(task_id)
        if task is None:
            raise GraceError(f"任务不存在：{task_id}")
        done = self.store.finish(task_id, ok, t, result=result, error=error)
        if done:
            self.guard.mark_finished(task.nonce, "completed" if ok else "failed",
                                     outcome=result if ok else error, now=t)
        return done

    def run_due(self, executor, now: float | None = None) -> list[dict]:
        """Core 到期调度接口：取出到期任务 → 调执行器 → 落终态。

        `executor(task) -> (ok: bool, result)` 或 `bool`；抛异常按 failed 记录，
        异常不会逃出本函数（一个任务失败不影响其它到期任务）。
        """
        t = self._now(now)
        reports: list[dict] = []
        for task in self.due(t):
            try:
                res = executor(task)
                if isinstance(res, tuple):
                    ok, result = bool(res[0]), (None if res[1] is None else str(res[1]))
                else:
                    ok, result = bool(res), None
                err = None if ok else "executor_returned_false"
            except Exception as e:                    # noqa: BLE001
                ok, result, err = False, None, f"{type(e).__name__}: {e}"
            self.complete(task.task_id, ok, result=result, error=err, now=t)
            reports.append({"task_id": task.task_id, "ok": ok,
                            "result": result, "error": err})
        return reports

    # ------------------------------------------------------------ 重启恢复
    def recover(self, now: float | None = None, executed_check=None) -> dict:
        """重启/异常后的状态恢复。

        - `pending_grace`：保留，由 `due()` 按原 `due_at` 继续调度（不会丢）。
        - `executing`：说明上次进程在"已开始执行、未落终态"时中断。
          传了 `executed_check(task_id) -> bool | None` 时按实际结果核对：
            True  → completed（已执行，不重跑）
            False → failed（未执行/被中断，不自动重跑，等重新授权）
            None  → 留在 unreconciled 如实上报
          没传回调则全部留在 unreconciled，不猜。
        """
        t = self._now(now)
        pending = self.store.list_state(GraceState.PENDING)
        executing = self.store.list_state(GraceState.EXECUTING)
        unreconciled: list[str] = []
        reconciled: list[dict] = []
        for task in executing:
            verdict = None if executed_check is None else executed_check(task.task_id)
            if verdict is True:
                if self.store.reconcile(task.task_id, True, t, "recovered:executed"):
                    self.guard.mark_finished(task.nonce, "completed",
                                             outcome="recovered:executed", now=t)
                reconciled.append({"task_id": task.task_id, "state": "completed"})
            elif verdict is False:
                if self.store.reconcile(task.task_id, False, t, "interrupted"):
                    self.guard.mark_finished(task.nonce, "failed",
                                             outcome="interrupted", now=t)
                reconciled.append({"task_id": task.task_id, "state": "failed"})
            else:
                unreconciled.append(task.task_id)
        return {
            "pending": [x.task_id for x in pending],
            "executing": [x.task_id for x in executing],
            "reconciled": reconciled,
            "unreconciled": unreconciled,
            "now": t,
        }

    def counts(self) -> dict:
        out = {s.value: 0 for s in GraceState}
        for task in self.store.all():
            out[task.state] = out.get(task.state, 0) + 1
        return out

    def close(self) -> None:
        self.store.close()


__all__ = [
    "GraceState", "GraceTask", "GraceError", "GraceStore", "GraceMachine",
    "TERMINAL", "ALLOWED", "can_transition",
]
