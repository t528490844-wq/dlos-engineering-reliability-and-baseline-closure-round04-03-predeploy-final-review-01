"""编排器：把一串任务按依赖推进（CA-01 / CA-06 / CA-11 / CA-09）。

**它只做三件事**，多一件都不做：

    1. 按 `depends_on` 决定"下一个该跑谁"
    2. 用状态机把每一次推进落成一条迁移事件
    3. 上游没成的时候把下游**放弃**掉，而不是让它带着残缺的输入去跑

**串行与并发是两条路，不是一条路加个参数。** 串行时任何时刻只有一条任务
在动，出问题时"它当时在干什么"有唯一答案；并发时这个答案不存在，所以
并发只在**开关打开**时才走，而并发里唯一"判错会毁数据"的地方（准入）
单独放在 `admission.py` 里，能脱离线程单独测。

**为什么并发不能顺手做。** 串行下"上一步"是个有意义的词：`/undo`、
`_last_undo`、审计里的 `prev`，全都靠它。并发之后"上一步"没了 ——
两条任务同时结束，谁是上一步？所以并发模式**不承诺 `/undo`**，
回滚一律按 `task_id` 走检查点（E 阶段已经建好了）。
"""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Any, Sequence

from ..contracts import TaskKind, TaskSpec, TaskState
from . import admission
from .executor import NeedsConfirmation
from .levels import Level
from .tasks import TaskError, TaskStore

# 依赖算"满足了"的状态。
#
# reviewing / applied / archived 都算：它们表示**这一步的执行已经成功过**，
# 后面只是人对结果的处置。下游要的是产物，不是"人已经点头"。
#
# iterating 不算 —— 那表示结果正在被推翻重做，下游现在拿去用会用到旧版，
# 而"用了旧版"这种错不会报错，只表现为结果莫名其妙地差一点。
SATISFIED = frozenset({
    TaskState.SUCCEEDED,
    TaskState.REVIEWING,
    TaskState.APPLIED,
    TaskState.ARCHIVED,
})

# 依赖算"废了"的状态。下游不启动，直接放弃。
BROKEN = frozenset({
    TaskState.FAILED,
    TaskState.DISCARDED,
    TaskState.STOPPED,
    TaskState.INTERRUPTED,
})


def pipeline_floor(specs: Sequence[TaskSpec]) -> Level | None:
    """整条管道的档位下限。有一步不可逆，整条按 L3。

    写成独立函数是为了它能被单独测：这条规则一旦错了，错的方向是
    **放行**一个本该问人的任务，而那是最不该靠"跑一遍看看"来验证的东西。
    """
    return Level.L3 if any(s.irreversible for s in specs) else None


@dataclass
class RunReport:
    """一次推进的结果。**给调用方看的是这一条，不是整个 RunReport 列表。**"""

    task_id: str
    skill: str
    state: str
    ok: bool
    detail: str
    report: dict | None = None

    def as_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "skill": self.skill,
            "state": self.state,
            "ok": self.ok,
            "detail": self.detail,
            "report": self.report,
        }


class TaskManager:
    """串行推进一组任务。

    `executor` 可以不传 —— 不传就只能推"容器任务"（kind=pipeline），
    执行层直接跳过。这个口子不是给生产的，是给测试用的：想验证调度逻辑
    而不想真的动文件时，传 None 就能把执行层摘掉。

    **不热切换。** 开关在启动时定，运行中改了不会生效 —— 那种"一半任务
    走新路径一半走旧路径"的状态事后没法解释。
    """

    def __init__(self, tasks: TaskStore, executor: Any = None, *,
                 session: str = "ui", max_steps: int = 64,
                 concurrent: bool = False, workers: int = 2):
        self.tasks = tasks
        self.executor = executor
        self.session = session
        # 单次 run() 最多推几步。设上限不是为了性能，是为了让"依赖成环"
        # 或者"永远等一个不会来的任务"变成一条明确的报错，而不是一个
        # 转不停的循环 —— 后者在界面上表现为"卡住了"，查起来极难。
        self.max_steps = max(1, int(max_steps))
        # 并发开关与并发度。**默认关、默认 2 条** ——
        # 并发度不是越大越好：这些任务多数是"改几个文件"，瓶颈在磁盘和
        # 用户等待，不在 CPU。开到 2 已经能覆盖"两件互不相干的事同时做"，
        # 再往上加，出事时"是哪两条撞的"会变成一道组合题。
        self.concurrent = bool(concurrent)
        self.workers = max(1, int(workers))
        # 用户原话。**不入库**：任务表里没有 request 列，而为了它改 schema
        # 不划算（schema 是协议，改一次要连带改迁移、导出、界面）。
        # 重启之后回落到"编排任务：技能名"，审计里仍然能靠 task_id 查到。
        #
        # 并发下会被多个线程同时读写 → 加锁。
        self._requests: dict[str, str] = {}
        self._req_lock = threading.Lock()
        self._stop = threading.Event()
        # 累计推进过多少条任务。`describe()` 报它，测试也靠它回答
        # "这一轮到底走的是编排器还是老路" —— 两种路径的状态迁移序列
        # 是一样的（老路的 mark_running 也补 queued），所以只能靠
        # "编排器有没有真的被调用"来区分。
        #
        # **+= 不是原子操作。** 并发下两条任务同时读到同一个旧值、
        # 各加一、写回同一个数，最后只加了一次。加锁。
        self.runs = 0
        self._runs_lock = threading.Lock()
        # 每条任务的状态迁移是串行的（TaskStore 自己带 RLock），但
        # "同一条任务被两个线程同时推进"必须在这里挡住 —— 那不是
        # 数据库能不能扛住的问题，是同一条任务被跑两遍。
        self._busy: set[str] = set()
        self._busy_lock = threading.Lock()

    # ------------------------------------------------------------------ 提交
    def submit(self, specs: Sequence[TaskSpec], *, reason: str = "") -> list[str]:
        """建一批任务并检查依赖。**只建不跑** —— 跑是 run() 的事。

        分成两步不是为了好看：建完之后用户可能还要看一眼"它打算干什么"，
        也可能中途改主意。建和跑合在一起，就没有那个"看一眼"的位置了。
        """
        prepared = [self._normalize(s) for s in specs]
        if not prepared:
            return []
        self._validate(prepared)

        floor = pipeline_floor(prepared)
        ids: list[str] = []
        for spec in prepared:
            if floor is not None:
                hint = Level(spec.level_hint) if 0 <= spec.level_hint <= 3 else None
                if hint is None or hint < floor:
                    spec = replace(spec, level_hint=int(floor))
            self.tasks.create(spec, reason)
            ids.append(spec.task_id)
        return ids

    def submit_plan(self, steps: Sequence[dict], *, call_id: str = "",
                    session: str = "") -> list[str]:
        """把一串步骤建成"一个容器 + N 个子任务"，返回要推进的 id（容器在最后）。

        容器（kind=pipeline）不是装饰：它给整条计划一个能被引用的 id。
        计划跑到一半撞上确认弹窗时，用户点完"允许"要能知道"这一批还剩哪些
        没跑" —— 靠 `children(plan_id)` 反查是唯一不引入新表、也不引入
        内存状态的办法（内存状态一重启就没了，而重启恰恰是这种场景下
        最常见的前因）。

        `steps` 是 `llm.planner.Step.as_dict()` 的形状，不是 TaskSpec：
        那一层用下标表示依赖，因为它还没有 id。
        """
        plan_id = "plan_" + uuid.uuid4().hex[:12]
        child_ids = [f"{plan_id}_s{i}" for i in range(len(steps))]

        specs: list[TaskSpec] = []
        for i, st in enumerate(steps):
            deps = []
            for d in (st.get("depends_on") or []):
                try:
                    di = int(d)
                except (TypeError, ValueError):
                    continue
                # 规划层已经保证只指向更早的步骤，这里再挡一次 ——
                # 这道校验的代价是一行，而漏掉它的代价是一个环。
                if 0 <= di < i:
                    deps.append(child_ids[di])
            specs.append(TaskSpec(
                task_id=child_ids[i],
                call_id=f"{call_id}_s{i}" if call_id else "",
                skill=str(st.get("skill") or ""),
                args=dict(st.get("args") or {}),
                parent_task_id=plan_id,
                depends_on=tuple(dict.fromkeys(deps)),
                irreversible=bool(st.get("irreversible")),
                session=session or self.session,
            ))
        specs.append(TaskSpec(
            task_id=plan_id,
            call_id=f"{call_id}_plan" if call_id else "",
            kind=TaskKind.PIPELINE,
            depends_on=tuple(child_ids),
            session=session or self.session,
        ))
        self.submit(specs)
        return child_ids + [plan_id]

    def continue_plan(self, task_id: str) -> list[RunReport]:
        """一条子任务被确认之后，把这一批里还没跑接着推。

        没有这一步的话，"计划里第 3 步要确认"就等于"计划停在第 3 步" ——
        用户点完允许，第 4、5 步永远停在 created，而界面上它们显示"已建"，
        看起来像在排队，实际没有任何东西会推它们。
        """
        row = self.tasks.get(task_id) or {}
        pid = str(row.get("parent_task_id") or "")
        if not pid:
            return []
        rest = [c["task_id"] for c in self.tasks.children(pid)
                if c["state"] == TaskState.CREATED.value]
        if not rest:
            # 子任务都跑完了，但**容器可能还停在 created** ——
            # 最后一步是"刚刚被确认完的那条"，它走的是 resume()，
            # 不经过 run()，所以没人去推容器。不补这一下的话，
            # 一份已经做完的计划会永远显示"已建"。
            parent = self.tasks.get(pid)
            if parent is not None and parent["state"] == TaskState.CREATED.value:
                self.run([pid])
            return []
        # 容器也一起推（它要等所有子任务完成后才能 succeeded），
        # 但**不放进返回值** —— 它不是"后续步骤"，把它算进去会让调用方
        # 多报一行 `1. ✓  — 子任务全部完成`，看起来像有一件事没名字。
        out = self.run(rest + [pid])
        return [r for r in out if r.task_id != pid]

    def _normalize(self, spec: TaskSpec) -> TaskSpec:
        return replace(
            spec,
            task_id=spec.task_id or ("task_" + uuid.uuid4().hex[:12]),
            # **每个任务一个 call_id，不能共用。**
            # TaskStore.create 按 call_id 判重（CA-13），同一批里两条任务
            # 共用一个 id 的话，第二条会静默地拿到第一条的行 —— 表现为
            # "管道只跑了一个任务"，而且不报错。
            call_id=spec.call_id or ("call_" + uuid.uuid4().hex[:12]),
            session=spec.session or self.session,
        )

    def _validate(self, specs: Sequence[TaskSpec]) -> None:
        ids = [s.task_id for s in specs]
        if len(set(ids)) != len(ids):
            raise TaskError("同一批任务里有重复的 task_id")

        cids = [s.call_id for s in specs]
        if len(set(cids)) != len(cids):
            raise TaskError("同一批任务里有重复的 call_id：一个任务一个幂等键")

        known = set(ids)
        for s in specs:
            for d in s.depends_on:
                if d in known:
                    continue
                if self.tasks.get(d) is None:
                    # 依赖指向一个不存在的任务，**在提交时就报错**。
                    # 放到运行期的话，它会表现为"这条任务永远不启动"，
                    # 而"永远不动"是最难和"卡住了"区分的一种状态。
                    raise TaskError(f"任务 {s.task_id} 依赖的 {d} 不存在")

        self._check_cycle(specs)

    @staticmethod
    def _check_cycle(specs: Sequence[TaskSpec]) -> None:
        """依赖成环必须在提交时拦下。

        SQLite 不会因为环而报错，它只会让每条任务都"等一个永远不来的依赖"。
        那时候界面上是一排 queued，看起来像在排队，实际是死局。
        """
        deps = {s.task_id: [d for d in s.depends_on if d] for s in specs}
        color: dict[str, int] = {}          # 1 = 在栈上，2 = 已走完

        def walk(node: str, path: list[str]) -> None:
            c = color.get(node, 0)
            if c == 2:
                return
            if c == 1:
                raise TaskError("任务依赖成环：" + " → ".join(path + [node]))
            color[node] = 1
            for d in deps.get(node, []):
                if d in deps:
                    walk(d, path + [node])
            color[node] = 2

        for n in deps:
            walk(n, [])

    # ------------------------------------------------------------------ 推进
    def run(self, ids: Sequence[str], *,
            stop: threading.Event | None = None) -> list[RunReport]:
        """推进到"没有可推进的任务"为止。并发开关打开时走并发路径。

        **中途要确认时会把 NeedsConfirmation 原样抛出去**，剩下的任务留在
        created。这是刻意的：抛出去之后调用方才能生成确认令牌，而留在
        created 意味着"这些还没开始"，用户点头之后 `run(同样的 ids)`
        就能接着推 —— 不需要额外的断点续传机制。

        **并发下这条语义不变，但代价要说清**：一批里只要有一条要确认，
        已经开跑的那几条会跑完（不可能把已经动手的线程收回来），
        没开跑的留在 created。所以并发模式下"要确认的步骤"可能不是
        严格按顺序停的 —— 这是并发的固有代价，不是 bug。
        """
        if not self.concurrent or self.workers <= 1:
            return self._run_serial(ids, stop=stop)
        return self._run_concurrent(ids, stop=stop)

    def _run_serial(self, ids: Sequence[str], *,
                    stop: threading.Event | None = None) -> list[RunReport]:
        pending = list(dict.fromkeys(ids))       # 去重且保序
        out: list[RunReport] = []
        steps = 0
        while pending:
            flag = stop or self._stop
            if flag.is_set():
                for tid in list(pending):
                    self._cancel(tid, "用户叫停")
                break

            progressed = False
            for tid in list(pending):
                row = self.tasks.get(tid)
                if row is None or row["state"] != TaskState.CREATED.value:
                    pending.remove(tid)
                    continue
                verdict = self._deps(row)
                if verdict == "broken":
                    self._discard(tid, self._broken_reason(row))
                    pending.remove(tid)
                    progressed = True
                    continue
                if verdict == "wait":
                    continue
                rep = self._execute_task(row)
                out.append(self._as_report(tid, row, rep))
                pending.remove(tid)
                progressed = True
                steps += 1
                if steps >= self.max_steps:
                    raise TaskError(
                        f"推进步数超过上限 {self.max_steps}，疑似死循环")

            if not progressed:
                # 这一批里没有能跑的了，**停下来，但不放弃**。
                #
                # 放弃是不可逆的决定（discarded 出不去），而"这一批里没有
                # 能跑的"不等于"永远跑不了" —— 最常见的原因是调用方只传了
                # 下游的 id（先跑上游，再单独推下游）。把它们丢掉，
                # 用户下次看到的是一排"已放弃"，而他什么都没放弃。
                #
                # 真正成环的情况在 submit 时就已经拦下了，不会走到这里。
                break
        return out

    def _run_concurrent(self, ids: Sequence[str], *,
                        stop: threading.Event | None = None) -> list[RunReport]:
        """按"依赖满足 + 足迹不冲突"成批推进。

        每轮做三件事：找出所有**可以开始**的任务 → 从中挑一批互不冲突的
        → 一起跑完这一批。跑完一批才看下一批，而不是"谁空了就补谁" ——
        后者会让"这一轮到底跑了几条"取决于线程调度，同一个输入两次跑出
        不同的批次数，事后没法解释。
        """
        pending = list(dict.fromkeys(ids))
        out: list[RunReport] = []
        steps = 0
        # 线程池只建一次：每条任务建一个池等于把线程创建的开销摊到任务上，
        # 而任务本身往往只有几毫秒。
        pool = ThreadPoolExecutor(max_workers=self.workers,
                                  thread_name_prefix="jarvis-task")
        try:
            while pending:
                flag = stop or self._stop
                if flag.is_set():
                    for tid in list(pending):
                        self._cancel(tid, "用户叫停")
                    break

                # 1. 扫一遍：把不可跑的丢掉，把可以开始的收进来。
                ready: list[dict] = []
                for tid in list(pending):
                    row = self.tasks.get(tid)
                    if row is None or row["state"] != TaskState.CREATED.value:
                        pending.remove(tid)
                        continue
                    verdict = self._deps(row)
                    if verdict == "broken":
                        self._discard(tid, self._broken_reason(row))
                        pending.remove(tid)
                        continue
                    if verdict == "wait":
                        continue
                    ready.append(row)

                if not ready:
                    # 和串行一样：没有能跑的就停，**不放弃**。
                    break

                # 2. 挑一批互不冲突的。**要确认的任务不进批** ——
                # 并发跑两条 L2 会让界面同时弹两个窗，而用户只能一次
                # 答一个。它们留在 pending，这一轮结束（或这一批跑完）
                # 之后由串行路径单独处理。
                batch = self._pick_batch(ready)
                if not batch:
                    # 所有能跑的都"要确认"，交给串行路径 ——
                    # 它会在第一条上抛 NeedsConfirmation，语义和以前一致。
                    row = ready[0]
                    rep = self._execute_task(row)
                    out.append(self._as_report(row["task_id"], row, rep))
                    pending.remove(row["task_id"])
                    steps += 1
                    if steps >= self.max_steps:
                        raise TaskError(
                            f"推进步数超过上限 {self.max_steps}，疑似死循环")
                    continue

                reports, stopped = self._run_batch(pool, batch)
                for tid, row, rep in reports:
                    out.append(self._as_report(tid, row, rep))
                    pending.remove(tid)
                steps += len(reports)
                if steps >= self.max_steps:
                    raise TaskError(
                        f"推进步数超过上限 {self.max_steps}，疑似死循环")
                if stopped is not None:
                    # 这一批里有任务要确认。已经跑完的留在任务表里
                    # （它们真的做完了），把确认请求抛给调用方。
                    raise stopped
        finally:
            # **不 cancel_futures**：已经提交的任务要让它跑完。
            # 强行取消会让"它到底做到哪了"变成没人能回答的问题 ——
            # 这和 stop() 不硬杀正在跑的任务是同一条理由。
            pool.shutdown(wait=True)
        return out

    def _pick_batch(self, ready: list[dict]) -> list[dict]:
        """从"依赖已满足"的任务里挑出可以同时跑的一批。

        两道筛子，顺序不能反：
            1. 先排除"要确认的" —— 它们不该和别人并行，理由见调用处
            2. 再按足迹挑互不冲突的

        反过来的话，一批里可能混进一条要确认的，然后整批停下来等它 ——
        而"停下来"的代价已经付了（其他条跑完了），等于白等。
        """
        candidates = [r for r in ready if not self._needs_confirm(r)]
        if not candidates:
            return []
        ctx = getattr(self.executor, "ctx", None)
        return admission.pick(candidates, ctx, limit=self.workers)

    def _needs_confirm(self, row: dict) -> bool:
        """这条任务大概会不会要人点头。**只做预判，不做判定。**

        真正的判定在执行器里 —— 这里算错的方向只有两种：
        - 判成"要确认"（其实不用）→ 少并行一条，行为仍然正确
        - 判成"不用确认"（其实要）→ 它进了批，在批里抛 NeedsConfirmation，
          `_run_batch` 会把它收住并抛给调用方，行为也正确

        所以这个函数可以粗糙，但不能缺失：缺了它，两条 L2 会同时弹窗，
        而用户一次只能答一个 —— 第二个窗会在他还没看完第一个的时候冒出来。

        判定顺序刻意和 `Executor.execute` 的第 3–5 步对齐（复核 → 策略
        档位 → 本会话放行），**不是为了复用，是为了不产生"这里说不用、
        那里说要"的分歧**。分歧的代价不是并行错了，是用户被问了两遍
        或者一次都没被问。
        """
        if self.executor is None:
            return False
        skill = str(row.get("skill") or "")
        spec = admission.REGISTRY.get(skill)
        if spec is None:
            return True
        try:
            review = self.executor.reviewer.review(spec, dict(row.get("args") or {}))
            if review.forbidden:
                return True          # 复核就拒了，单独跑一次拿到准确话术
            lvl = self.executor.policy.decide(spec.name, review.risk).level
            floor = self._floor(row)
            if floor is not None and floor > lvl:
                lvl = floor
            if not self.executor.policy.needs_confirmation_level(lvl):
                return False
            return not self.executor.policy.session_allowed_level(skill, lvl)
        except Exception:
            # 算不出来就当"要确认" —— 保守方向是少并行，不是多并行。
            return True

    def _run_batch(self, pool: ThreadPoolExecutor,
                   batch: list[dict]) -> tuple[list[tuple[str, dict, Any]],
                                               NeedsConfirmation | None]:
        """同时跑一批，等全部结束。返回 (结果, 第一个确认请求)。"""
        futs = {}
        for row in batch:
            futs[pool.submit(self._execute_task, row)] = row

        reports: list[tuple[str, dict, Any]] = []
        stopped: NeedsConfirmation | None = None
        for fut, row in futs.items():
            tid = row["task_id"]
            try:
                rep = fut.result()
            except NeedsConfirmation as e:
                # 这条停在 stopped 了（_execute_task 里已经迁过状态）。
                # **不能在这里继续抛** —— 同批其他任务还在跑，先把它们
                # 收完，再把确认请求交给调用方。
                stopped = stopped or e
                continue
            except Exception:
                # _execute_task 里已经把失败落库了；这里只需要产出一条
                # 报告，让调用方知道"这条没成"。异常本身不再往上抛 ——
                # 一条任务的失败不该打断整批。
                rep = None
            reports.append((tid, row, rep))
        return reports, stopped

    def run_action(self, request: str, action: str, args: dict, *,
                   call_id: str = "", level_hint: int = -1,
                   irreversible: bool = False) -> tuple[Any, str]:
        """一个动作 = 一条任务。Brain 走的就是这条。

        返回 (执行报告, task_id)。报告可能是 None（容器任务没有报告），
        但这条路径上不会是 None。
        """
        cid = call_id or ("call_" + uuid.uuid4().hex[:12])
        hint = int(level_hint)
        # 单条任务也要过一遍档位下限。**漏在这里的后果是放行** ——
        # 一个不可逆的动作会按它自己声明的 L0 跑掉，而"整体按 L3 走"
        # 这条规则在 submit 里生效、在 run_action 里不生效，是最典型的
        # "两条路行为不一致"，且只有真出了事才会被发现。
        floor = pipeline_floor([TaskSpec(task_id="", irreversible=bool(irreversible))])
        if floor is not None and (hint < 0 or Level(hint) < floor):
            hint = int(floor)
        spec = TaskSpec(
            task_id="task_" + uuid.uuid4().hex[:12],
            call_id=cid,
            skill=action,
            args=dict(args or {}),
            level_hint=hint,
            irreversible=bool(irreversible),
            session=self.session,
        )
        # 同 call_id 再来一次 → 拿回原来那条（CA-13）。
        stored = self.tasks.create(spec)
        tid = stored.task_id
        with self._req_lock:
            self._requests[tid] = request
        row = self.tasks.get(tid)
        if row is None:
            raise TaskError(f"任务建了却读不到：{tid}")

        if row["state"] != TaskState.CREATED.value:
            # 状态机已经走过一遍了，**不再推它**：重试不该让一条已完成
            # 的任务退回 running，那会让"它到底跑过几次"无从回答。
            # 让执行器按幂等键把上次的结果还回来就行。
            rep = self.executor.execute(
                request, action, dict(args or {}), call_id=stored.call_id,
                task_id=tid, level_floor=self._floor(row))
            return rep, tid

        return self._execute_task(row), tid

    def _execute_task(self, row: dict) -> Any:
        tid = row["task_id"]
        # **同一条任务不许被两个线程同时推进。**
        # TaskStore 的锁保的是"两次写不打架"，保不了"同一条任务被跑两遍" ——
        # 后者在并发下会出现：一轮扫描把它收进 ready，另一轮的扫描也可能
        # 收进（那时它还是 created，因为第一条线程还没 mark_running）。
        # 两遍执行 = 两次副作用，而第二遍的幂等键是一样的，执行器会当成
        # 重放挡掉 —— 但"挡掉"发生在 handler 之后，也就是说它白跑了一趟。
        # 真正危险的是 level 判定和检查点那几步也跑了两遍。
        with self._busy_lock:
            if tid in self._busy:
                return None
            self._busy.add(tid)
        try:
            return self._execute_task_inner(row)
        finally:
            with self._busy_lock:
                self._busy.discard(tid)

    def _execute_task_inner(self, row: dict) -> Any:
        tid = row["task_id"]
        self.tasks.mark_running(tid, "编排器取走")

        if row.get("kind") == TaskKind.PIPELINE.value:
            # 容器任务自己不动系统，它只是把子任务的完成状态收拢一下。
            # 依赖已经由 _deps 检查过了，走到这里说明子任务都成功了。
            #
            # **不计入 runs**：`runs` 报的是"实际执行过多少条动作"，
            # 把容器算进去会让"一次两步的计划"显示成推进了 3 条。
            self.tasks.mark_succeeded(tid, "子任务全部完成")
            return None

        if self.executor is None:
            self._bump_runs()
            self.tasks.mark_succeeded(tid, "无执行器（只调度，不执行）")
            return None

        self._bump_runs()

        with self._req_lock:
            request = self._requests.get(tid) or f"编排任务：{row.get('skill', '')}"
        try:
            rep = self.executor.execute(
                request, row["skill"], dict(row.get("args") or {}),
                call_id=row["call_id"], task_id=tid,
                level_floor=self._floor(row),
            )
        except NeedsConfirmation:
            # 停在"等用户点头"这一步。**不能留在 running** —— 留在 running
            # 的话，一次没人理的弹窗会让这条任务永远显示"执行中"，
            # 而界面上没有任何东西能把它推走。
            #
            # 用 stopped 而不是 interrupted：interrupted 的意思是
            # "不知道它做到哪了"，而这里明确知道 —— 一步都没做。
            self.tasks.transition(tid, TaskState.STOPPED, "等用户确认")
            raise

        if rep.status in ("verified", "unverified"):
            # unverified 也算 succeeded：任务"执行完了"，只是验证没过。
            # 验证结论在审计的 status 里，任务状态不该替它下结论。
            self.tasks.mark_succeeded(tid, f"执行完成（{rep.status}）")
        else:
            self.tasks.mark_failed(tid, f"未完成（{rep.status}）")
        return rep

    def _bump_runs(self) -> None:
        """runs += 1，原子。`+=` 在并发下会丢计数，理由见 __init__。"""
        with self._runs_lock:
            self.runs += 1

    def resume(self, task_id: str, request: str, action: str, args: dict, *,
               allow: bool, call_id: str = "") -> Any:
        """用户回应确认之后，把这条任务接着跑完。

        **同一次调用。** call_id 从确认令牌带回来，不新生成 —— 用户点"允许"
        之后发生的执行，和最初那条指令是同一次调用，审计里要能看出来是
        同一件事的延续。
        """
        row = self.tasks.get(task_id)
        if row is None or self.executor is None:
            # 任务表里没有（编排器关着时建的，或者表被清过）——
            # 退化成一次普通执行。编排层缺数据不该把用户卡住。
            return self.executor.execute(request, action, args,
                                         confirm_fn=lambda _: allow,
                                         call_id=call_id)

        with self._req_lock:
            self._requests[task_id] = request
        st = TaskState(row["state"])
        advanced = False
        if st is TaskState.STOPPED:
            self.tasks.transition(task_id, TaskState.QUEUED, "用户已回应，重新排队")
            st = TaskState.QUEUED
        if st is TaskState.CREATED:
            self.tasks.transition(task_id, TaskState.QUEUED, "用户确认后排队")
            st = TaskState.QUEUED
        if st is TaskState.QUEUED:
            self.tasks.transition(task_id, TaskState.RUNNING, "用户确认后执行")
            advanced = True

        rep = self.executor.execute(
            request, action, args, confirm_fn=lambda _: allow,
            call_id=call_id or row["call_id"], task_id=task_id,
            level_floor=self._floor(row),
        )
        if advanced:
            if rep.status in ("verified", "unverified"):
                self.tasks.mark_succeeded(task_id, f"执行完成（{rep.status}）")
            else:
                self.tasks.mark_failed(task_id, f"未完成（{rep.status}）")
        return rep

    # ------------------------------------------------------------------ 停止
    def stop(self) -> None:
        """叫停。**下一条任务开始前生效**，不打断正在跑的那条 ——
        执行器里的沙箱有自己的超时机制，从外面硬杀会让"它到底做到哪了"
        变成一个没人能回答的问题。"""
        self._stop.set()

    def clear_stop(self) -> None:
        self._stop.clear()

    def _cancel(self, tid: str, reason: str) -> None:
        row = self.tasks.get(tid)
        if row is None:
            return
        st = TaskState(row["state"])
        try:
            if st is TaskState.CREATED:
                self.tasks.transition(tid, TaskState.DISCARDED, reason)
            elif st is TaskState.QUEUED:
                self.tasks.transition(tid, TaskState.STOPPED, reason)
        except TaskError:
            pass

    def _discard(self, tid: str, reason: str) -> None:
        row = self.tasks.get(tid)
        if row is None or row["state"] != TaskState.CREATED.value:
            return
        try:
            self.tasks.transition(tid, TaskState.DISCARDED, reason)
        except TaskError:
            pass

    # ------------------------------------------------------------------ 依赖
    def _deps(self, row: dict) -> str:
        """'ok' / 'wait' / 'broken'。"""
        for d in row.get("depends_on") or []:
            drow = self.tasks.get(d)
            if drow is None:
                return "broken"
            st = TaskState(drow["state"])
            if st in BROKEN:
                return "broken"
            if st not in SATISFIED:
                return "wait"
        return "ok"

    def _broken_reason(self, row: dict) -> str:
        for d in row.get("depends_on") or []:
            drow = self.tasks.get(d)
            if drow is None:
                return f"依赖 {d} 不存在"
            if TaskState(drow["state"]) in BROKEN:
                return f"上游 {d} 未成功（{drow['state']}），不启动"
        return "上游未成功，不启动"

    @staticmethod
    def _floor(row: dict) -> Level | None:
        try:
            v = int(row.get("level_hint", -1))
        except (TypeError, ValueError):
            return None
        return Level(v) if 0 <= v <= 3 else None

    def _as_report(self, tid: str, row: dict, rep: Any) -> RunReport:
        # 状态要**回读**，不能用传进来的 row —— 那一份是执行前的快照，
        # 里面的 state 还停在 created。用它的话，每条报告都会说"还没开始"。
        after = self.tasks.get(tid) or row
        # rep 为 None 有两种来路：容器任务（它本来就没有报告），
        # 和"批里抛了异常"（异常本身已经落成 failed 了）。
        # 前者 ok 该是 True，后者该是 False —— 靠最终状态区分，
        # 不能一律 `getattr(rep, "ok", True)`，那会让失败的任务报成功。
        ok = bool(getattr(rep, "ok", False)) if rep is not None else (
            after.get("state") == TaskState.SUCCEEDED.value)
        return RunReport(
            task_id=tid,
            skill=row.get("skill", ""),
            state=after.get("state", ""),
            ok=ok,
            detail=str(getattr(rep, "detail", "") or ""),
            report=rep.as_dict() if hasattr(rep, "as_dict") else None,
        )

    # ------------------------------------------------------------------ 收尾
    def reap_stale(self) -> int:
        """把上次进程留下的 running 标成 interrupted。**不重做。**

        为什么需要它：进程被杀之后，那几行会永远停在 running。之后每次
        `run()` 都会跳过它们（状态不是 created），于是它们既不动、也不报错 ——
        界面上显示"执行中"，实际上没有任何东西在执行。

        为什么**不自动重做**：interrupted 的含义是"不知道它做到哪了"。
        有副作用的操作重做一次就是两次，而"两次"在很多场景下是不可接受的
        （两次转账、两次追加写日志）。要不要重来是人的决定。

        **只应在启动时调用一次。** 运行期调用会把正在跑的任务误判成中断。
        """
        n = 0
        for row in self.tasks.list(TaskState.RUNNING, limit=1000):
            try:
                self.tasks.transition(row["task_id"], TaskState.INTERRUPTED,
                                      "进程重启，上次执行未收尾")
                n += 1
            except TaskError:
                pass
        return n

    def describe(self) -> dict:
        """给 /api/state 用。**只报"有没有在动"，不报进度百分比** ——
        调度器里没有有意义的百分比，硬造一个只会让人盯着它看。

        `concurrent` / `workers` 一起报出来，是因为用户需要能回答
        "为什么这次两条任务一起跑了" —— 如果界面上看不到这个，他会以为
        是 bug。`in_flight` 是此刻真的在跑的条数（`_busy` 的大小），
        不是"排队的条数"，两者混起来会让人误判"是不是卡住了"。
        """
        with self._busy_lock:
            in_flight = len(self._busy)
        return {
            "enabled": self.executor is not None,
            "stopped": self._stop.is_set(),
            "max_steps": self.max_steps,
            "runs": self.runs,
            "pending": len(self.tasks.list(TaskState.CREATED, limit=200)),
            "concurrent": self.concurrent,
            "workers": self.workers,
            "in_flight": in_flight,
        }


__all__ = ["TaskManager", "RunReport", "SATISFIED", "BROKEN", "pipeline_floor"]
