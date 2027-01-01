"""执行管线。

这是整个项目最核心的一段代码。它规定了唯一的执行路径：

    校验参数 → 风险确认 → 执行 → 独立验证 → 落审计 → 由系统生成汇报

任何一环失败都会中止，并把真实原因返回给用户。
模型不参与这条路径上的任何判断，也不参与汇报的措辞。

GUI 场景下，确认动作是异步的：管线会抛出 NeedsConfirmation，
由前端弹窗拿到用户答复后，带着 confirm_fn 重新走一遍。
重新走一遍是安全的 —— 因为抛错发生在 handler 之前，没有任何副作用发生。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from ..actions import (
    REGISTRY,
    ActionContext,
    ActionError,
    ActionRefused,
    ActionTimeout,
    get,
    validate_args,
)
from .audit import AuditLog, AuditRecord, now_iso
from .checkpoint import CheckpointStore
from .degrade import DegradedError, Degrader
from .idempotency import IdempotencyStore
from .levels import Decision, Level
from .policy import Policy, Risk
from .review import Review, RiskReviewer

# 八类状态。**值是协议的一部分** —— 界面、审计、事件流都按它分发，
# 加一类要同步改 index.html 的 `STATUS_TEXT`。
#
#   verified    执行了，且独立验证通过
#   unverified  执行了，但验证没过（或验证器自己出错）
#   failed      执行过程中出错
#   timeout     超时被杀（沙箱按墙钟或 CPU 时间终止的，算单独一类：
#               它和 failed 的处理方式不同 —— failed 值得重试，timeout 值得改参数）
#   denied      到了执行前，被策略或人拒绝
#   rejected    压根没开始（参数非法 / 复核禁止 / 降级态）
#
# 后两类是需求 item 7 的**占位**，前期不写入：
#   interrupted 进程没了，状态未知。**和 failed 不是一回事** —— failed 是
#               "它试过了，不行"，interrupted 是"不知道它做到哪了"，
#               后者绝不能自动重做（有副作用的操作重做一次就是两次）。
#   rolled_back 已回滚（检查点阶段才写入）。
#
# 为什么现在就把两个空位占上：统计口径是按这八个值分组的。等 C/E 阶段
# 真要写这两个值时再往枚举里插，"这一栏历来没有数据"和"这一栏是新加的"
# 就再也分不清了 —— 而它们对"能不能回滚"的判断完全不同。
STATUSES = ("verified", "unverified", "failed", "timeout",
            "denied", "rejected",
            "interrupted", "rolled_back")


class NeedsConfirmation(Exception):
    """需要用户确认。携带足够信息让前端弹出准确的提示。"""

    def __init__(self, request: str, action: str, params: dict, risk: Risk, summary: str,
                 review: Review | None = None, *, call_id: str = "",
                 level: Level | None = None, decision: Decision | None = None,
                 task_id: str = ""):
        super().__init__(summary)
        self.request = request
        self.action = action
        # 注意：不能叫 args —— Exception.args 是特殊属性，赋值会被强转成元组
        self.params = params
        self.risk = risk
        self.summary = summary
        self.review = review
        # call_id 是这一条指令的身份证。从"意图"到"权限判定"到"执行"到"审计"
        # 全程用它串起来 —— 没有它，审计里三条记录（拒绝、确认、执行）
        # 只能靠时间戳猜是不是同一次调用。
        self.call_id = call_id
        # 这次调用属于哪个任务。**确认这一步也要带着它** ——
        # 用户点"允许"之后发生的那次执行，得和最初那条指令挂在同一个任务下，
        # 否则一次任务在时间线上会断成两截。
        self.task_id = task_id
        self.level = level if level is not None else risk.level
        self.decision = decision

    def as_dict(self) -> dict:
        out = {
            "call_id": self.call_id,
            "task_id": self.task_id,
            "request": self.request,
            "action": self.action,
            "args": self.params,
            "risk": self.risk.value,
            "level": int(self.level),
            # 只有 L2 才提供"本会话允许"。L3 不给：不可逆的动作每次都得人看一眼，
            # 把那个复选框摆在那儿本身就是一种诱导。
            "session_allowable": self.level == Level.L2,
            "summary": self.summary,
        }
        if self.decision is not None and self.decision.reasons:
            out["level_reasons"] = list(self.decision.reasons)
        if self.review is not None:
            out["review"] = self.review.as_dict()
        return out


@dataclass
class ExecutionReport:
    request: str
    action: str
    args: dict
    status: str          # verified / unverified / failed / timeout / denied / rejected
    ok: bool
    detail: str
    verify_detail: str = ""
    duration_ms: int = 0
    data: dict = field(default_factory=dict)
    undo_available: bool = False
    # 这次执行的风险档。界面要拿它画"颜色 + 图标 + 文案"三重表达 ——
    # 只给状态（已执行/失败）的话，用户看不出这动作本来有多危险。
    risk: str = ""
    # 这条指令的身份证，和 NeedsConfirmation.call_id 是同一个值。
    call_id: str = ""
    # 这次调用属于哪个任务。A 阶段恒为空串（没有编排器），
    # 但字段必须在：等编排器接上之后，界面要按 task_id 把多次调用聚成一条任务线，
    # 而"历史上的调用没有 task_id"这件事是补不回来的。
    task_id: str = ""
    # 这条结果是不是**重放**出来的（幂等命中，没有真的执行）。
    # 单独一个字段而不是塞进 status：从用户视角这件事确实已经完成了，
    # 报"未执行"是另一种谎；但界面和审计要能看出"没有重复执行"。
    replayed: bool = False
    # 生效档位（策略层算完之后）。和 risk 不一定对应：
    # 配置把 read_file 抬到 L2 时，risk 还是 safe，但 level 是 2。
    level: int = 0
    # 这次是怎么被放行的：auto / prompt / session
    confirm_mode: str = "auto"
    # 有没有套沙箱。没套的话，界面要能说清"限额没生效"。
    sandboxed: bool = False
    # 这次执行留下的检查点 id（CA-08）。空 = 没有检查点（开关关着、
    # 动作没声明会动文件、或者备份失败）。
    #
    # **它和 undo_available 不是一回事。** undo 是"上一步"的一次性闭包，
    # 活在内存里，进程重启就没了；检查点是按 task_id 落盘的，
    # 三天后还能按任务回滚。两个都留着：undo 是即时的，检查点是持久的。
    checkpoint_id: str = ""
    # 检查点挂在哪个任务下。**正常情况下等于 task_id**，但任务表坏掉时
    # task_id 是空串 —— 那时检查点会退回到用 call_id 归档。
    #
    # 为什么不让它就这么空着：空 task_id 的检查点既不出现在
    # `recent_tasks()` 里，也没法按任务回滚 —— 用户"以为能撤"，实际撤不了，
    # 而且界面上没有任何迹象。宁可退化成一个按调用归档的粒度，也不要静默丢能力。
    checkpoint_task: str = ""

    @property
    def trustworthy(self) -> bool:
        """只有通过独立验证的结果才算"可信完成"。"""
        return self.status == "verified"

    def as_dict(self) -> dict:
        return {
            "call_id": self.call_id,
            "task_id": self.task_id,
            "request": self.request,
            "action": self.action,
            "args": self.args,
            "status": self.status,
            "ok": self.ok,
            "detail": self.detail,
            "verify_detail": self.verify_detail,
            "duration_ms": self.duration_ms,
            "data": self.data,
            "undo_available": self.undo_available,
            "risk": self.risk,
            "level": self.level,
            "confirm_mode": self.confirm_mode,
            "sandboxed": self.sandboxed,
            "replayed": self.replayed,
            "trustworthy": self.trustworthy,
            "checkpoint_id": self.checkpoint_id,
            "checkpoint_task": self.checkpoint_task,
            "rollback_available": bool(self.checkpoint_id),
        }

    def render(self) -> str:
        head = {
            "verified": "[已执行 · 已验证]",
            "unverified": "[已执行 · 验证未通过]",
            "failed": "[执行失败]",
            "timeout": "[超时终止]",
            "denied": "[已拒绝]",
            "rejected": "[未执行]",
            # 这两类前期不会产生。写上是为了让"万一出现了"也能说人话，
            # 而不是掉到 [未知] 里去 —— [未知] 会让人以为是程序坏了。
            "interrupted": "[已中断 · 状态未知]",
            "rolled_back": "[已回滚]",
        }.get(self.status, "[未知]")
        # 重放时把标题也换掉。只靠 detail 里那句"（重放，未重复执行）"不够：
        # 用户扫一眼看到的是方括号里那四个字，"已执行"和"没有重复执行"
        # 摆在同一屏上就是自相矛盾。
        if self.replayed:
            head = "[重放 · 未重复执行]"

        lines = [f"{head} {self.action}  ({self.duration_ms} ms)"]
        if self.detail:
            lines.append(f"  结果：{self.detail}")
        if self.verify_detail:
            lines.append(f"  验证：{self.verify_detail}")
        if self.undo_available:
            lines.append("  可撤销：输入 /undo 回滚")
        # 检查点单独一行，不和 undo 合并 —— 两者的作用范围不一样：
        # undo 只撤"上一次"，检查点按任务撤，而且重启之后还在。
        # 写成同一句话会让用户以为 /undo 也能撤三天前那次。
        if self.checkpoint_id:
            where = (f"按任务回滚：{self.checkpoint_task}" if self.checkpoint_task
                     else "（无归档号，无法回滚）")
            lines.append(f"  检查点：{self.checkpoint_id} · {where}")
        return "\n".join(lines)


class Executor:
    def __init__(self, policy: Policy, audit: AuditLog, data_dir: Any,
                 reviewer: RiskReviewer | None = None,
                 degrader: Degrader | None = None,
                 idempotency: IdempotencyStore | None = None,
                 checkpoint: CheckpointStore | None = None):
        self.policy = policy
        self.audit = audit
        self.ctx = ActionContext(policy=policy, data_dir=data_dir)
        self.reviewer = reviewer or RiskReviewer(policy)
        # 降级态。不传就是一个永远不降级的空壳 —— 单测里不想被它干扰时
        # 就不用管，行为和 v0.15 完全一致。
        self.degrader = degrader or Degrader()
        # 幂等记录。不传就退化成"每次都执行" —— 和加这个功能之前一样。
        self.idempotency = idempotency
        # 文件写检查点（CA-08）。**不传就是老行为**：动作自己造的那个
        # 一次性 undo 照旧生效，只是不会落盘、也不按任务归档。
        # 和上面两个同一个套路 —— 新能力默认不改变已有行为，
        # 这样"开关关着"和"这个模块根本不存在"才是同一件事。
        self.checkpoint = checkpoint
        self._last_undo: Callable[[], str] | None = None

    def execute(
        self,
        request: str,
        action_name: str,
        raw_args: dict,
        confirm_fn: Callable[[str], bool] | None = None,
        *,
        call_id: str = "",
        task_id: str = "",
        idempotency_key: str = "",
        level_floor: Level | None = None,
    ) -> ExecutionReport:
        t0 = time.perf_counter()
        # 这条指令的身份证。前端在"确认"那一步会把它带回来，于是
        # 意图 → 判定 → 执行 → 审计 四段能拼成一条完整的链。
        cid = call_id or ("call_" + uuid.uuid4().hex[:12])
        # 幂等键默认等于 call_id：调用方不必再生成一个 id，
        # "同一次调用"天然就是"同一个键"。想换键的场景再显式传。
        ikey = idempotency_key or cid
        # 这次执行是怎么被放行的：auto 不需要确认 / prompt 弹窗点过 / session 本会话已放行。
        # 审计里必须留这一笔 —— 否则事后分不清"我点过"和"它自己跑的"。
        confirm_mode = "auto"
        # 生效档位先按声明值占位；走到第 5 步会被策略层覆盖。
        level = Level.L0
        # 检查点 id。**在 def finish 之前就要有这个名字** —— finish 会读它，
        # 而它在"还没备份"的那些分支（拒绝、参数错、重放）里必须是个空串，
        # 不能是"未定义"。
        ck_id = ""
        # 检查点挂在哪个任务下。正常就是 task_id，任务表坏了才退回 call_id。
        ck_tid = ""

        def finish(status: str, ok: bool, detail: str, verify_detail: str = "",
                   data: dict | None = None, undo_available: bool = False,
                   risk: Risk | None = None, review: Review | None = None,
                   lvl: Level | None = None, decision: Decision | None = None,
                   sandboxed: bool = False, replayed: bool = False) -> ExecutionReport:
            ms = int((time.perf_counter() - t0) * 1000)
            declared = REGISTRY[action_name].risk if action_name in REGISTRY else None
            effective = risk or declared
            eff_level = lvl if lvl is not None else (
                effective.level if effective else level)
            rep = ExecutionReport(
                request=request,
                action=action_name,
                args=raw_args if isinstance(raw_args, dict) else {},
                status=status,
                ok=ok,
                detail=detail,
                verify_detail=verify_detail,
                duration_ms=ms,
                data=data or {},
                undo_available=undo_available,
                call_id=cid,
                task_id=task_id,
                level=int(eff_level),
                confirm_mode=confirm_mode,
                sandboxed=sandboxed,
                replayed=replayed,
                checkpoint_id=ck_id,
                checkpoint_task=ck_tid,
            )
            rep.risk = effective.value if effective else ""
            extra = {"verify_detail": verify_detail,
                     "confirm": confirm_mode,
                     "level": int(eff_level),
                     "call_id": cid,
                     "idempotency_key": ikey}
            if ck_id:
                # 审计里带上检查点 id：事后查"这次能不能撤"，
                # 第一个要看的就是它，而不是去翻备份目录的时间戳。
                extra["checkpoint"] = ck_id
                extra["checkpoint_task"] = ck_tid
            if replayed:
                extra["idempotent_hit"] = True
            if decision is not None and decision.reasons:
                extra["level_reasons"] = list(decision.reasons)
            if decision is not None and decision.ignored_downgrade:
                extra["level_downgrade_ignored"] = True
            if review is not None:
                extra["review"] = review.as_dict()
            # 重放的 exec_ok / verify_ok 一律留空。
            #
            # 状态沿用原结果是需求要的（从用户视角这件事确实完成了），
            # 但这两个布尔说的是"**这一次**执行成功了吗、验证过了吗"——
            # 这一次什么都没跑。填 True 会让"成功执行次数"这个统计
            # 把重放也算进去，而那个数直接决定"这套系统到底跑了多少活"。
            # None 的含义在这里是准确的：没有发生，所以无从判断。
            exec_flag = None if replayed else (
                ok if status in ("verified", "unverified", "failed", "timeout") else None)
            verify_flag = None if replayed else (
                True if status == "verified" else (False if status == "unverified" else None))
            self.audit.write(
                AuditRecord(
                    ts=now_iso(),
                    request=request,
                    action=action_name,
                    args=rep.args,
                    risk=effective.value if effective else "unknown",
                    status=status,
                    exec_ok=exec_flag,
                    verify_ok=verify_flag,
                    detail=detail,
                    duration_ms=ms,
                    extra=extra,
                    call_id=cid,
                    task_id=task_id,
                )
            )
            # 计数放在写审计之后：先留痕再改状态，顺序反了会出现
            # "降级了但审计里看不出为什么"的窗口期。
            # 重放不计 —— 它没有真的执行，不该影响"连续失败"的判断。
            if not replayed:
                self.degrader.record(status, action_name)
            return rep

        # 1. 动作存在吗
        try:
            spec = get(action_name)
        except ActionError as e:
            return finish("rejected", False, str(e))

        # 1.2 幂等：这次调用是不是已经做过了。
        # **放在降级检查之前** —— 重放不是"动系统"，它只是把上次的结果还回去；
        # 而降级态要挡的是"再动一次"。反过来的话，降级期间用户重试一次
        # 已经成功的操作，会得到"权限已降级"，看起来像操作失败了。
        cached = self.idempotency.lookup(ikey) if self.idempotency else None
        if cached is not None:
            payload = cached.get("result") or {}
            # 状态沿用原结果：从用户视角看，这件事**确实已经完成**，
            # 报成"未执行"是另一种谎。但 detail 里要说清没有重复执行。
            return finish(
                str(payload.get("status") or "verified"),
                bool(payload.get("ok", True)),
                f"（重放，未重复执行）{payload.get('detail', '')}".strip(),
                str(payload.get("verify_detail") or ""),
                payload.get("data") or {},
                undo_available=False,
                sandboxed=bool(payload.get("sandboxed")),
                replayed=True,
            )

        # 1.5 降级态。**放在参数校验之前**：降级期间连"这条命令写错了"都不该
        # 回给用户 —— 那会让界面看起来像在正常工作。只回一句权限已降级。
        try:
            self.degrader.check()
        except DegradedError as e:
            return finish("rejected", False, str(e))

        # 2. 参数合法吗
        try:
            args = validate_args(spec, raw_args)
        except ActionError as e:
            return finish("rejected", False, f"参数校验未通过：{e}")

        # 3. 独立复核（不信任技能声明的 risk，只升不降）
        review = self.reviewer.review(spec, args)
        if review.forbidden:
            # 禁止项不给确认机会：删系统目录、改注册表、命令里塞 format 之类，
            # 弹一个"确认吗"只会训练用户闭眼点确定。
            return finish("rejected", False, f"风险复核拒绝：{review.render()}",
                          risk=review.risk, review=review)

        # 4. 策略层：声明风险 → 生效档位（配置覆盖 + 时间段，只升不降）
        decision = self.policy.decide(spec.name, review.risk)
        level = decision.level
        # 4.5 任务级抬升（CA-09）。整条管道里只要有一处不可逆，
        # 每一步都按 L3 走 —— 用户同意的是"这批文件归档"，
        # 不是"第 3 步覆盖同名文件"，按步骤分别问会把一次同意拆成
        # 四五次点头，而人点到第三次就不看了。
        #
        # **只升不降。** 编排器能把档位往上抬，不能往下压：往下压等于
        # 给"把多个动作拼起来"开了一个绕过权限的后门，而拼装恰恰是
        # 最容易被模型牵着走的一步。
        if level_floor is not None and level_floor > level:
            decision = replace(
                decision, level=level_floor,
                reasons=tuple(decision.reasons) + (
                    f"任务含不可逆步骤，整体按 {level_floor.label} 处理",))
            level = level_floor
        # 报告里的 risk 仍然按复核后的粗档记，但 level 用策略层的结果。
        # 两者不一致是正常的：配置把 read_file 抬到 L2 时，risk 还是 safe。

        # 5. 权限放行吗（此处可能抛出 NeedsConfirmation，尚未产生任何副作用）
        try:
            summary = spec.summarize(args)
        except Exception:
            summary = f"{spec.name} {args}"
        if review.reasons:
            summary = f"{summary}（复核：{review.render()}）"
        if decision.reasons:
            summary = f"{summary}（层级：{'；'.join(decision.reasons)}）"

        if self.policy.needs_confirmation_level(level):
            if self.policy.session_allowed_level(spec.name, level):
                # 本会话已经放行过同类 L2。**仍然走完审计**，只是不弹窗 ——
                # 不记的话"本会话允许"就等于顺手关掉了审计，
                # 而那正是它和 auto_confirm_medium 的全部区别。
                confirm_mode = "session"
            elif confirm_fn is None:
                raise NeedsConfirmation(request, spec.name, args, review.risk, summary,
                                        review, call_id=cid, level=level,
                                        decision=decision, task_id=task_id)
            elif not self.policy.confirm(review.risk, summary, confirm_fn):
                return finish("denied", False, "用户拒绝或策略未放行，未做任何改动",
                              risk=review.risk, review=review, lvl=level, decision=decision)
            else:
                confirm_mode = "prompt"

        # 5.5 检查点（CA-08）。**放在确认之后、handler 之前。**
        #
        # 放确认之前：用户点"拒绝"也会先复制一批文件进备份目录 ——
        # 拒绝的意思是"别动我的东西"，而复制本身就是在动。
        # 放 handler 之后：存到的是"已经被改过"的样子，那种备份
        # 回滚起来等于什么都没做，而且从记录上完全看不出来。
        #
        # 每次调用给一份带 call_id / task_id 的上下文副本：ctx 是共享的，
        # 直接改它会让两个并发调用互相覆盖对方的 id。
        ctx = replace(self.ctx, call_id=cid, task_id=task_id)
        if self.checkpoint is not None and spec.touches is not None:
            ck_id, ck_tid = self._snapshot(spec, args, ctx, cid, task_id)

        # 6. 执行
        try:
            result = spec.handler(args, ctx)
        except ActionRefused as e:
            # 前置条件不满足，什么都没动 —— 报"未执行"，不报"执行失败"
            return finish("rejected", False, f"未执行：{e}",
                          risk=review.risk, review=review, lvl=level, decision=decision)
        except ActionTimeout as e:
            # 超时是单独一类：它和 failed 的处理方式不同 ——
            # failed 值得重试，timeout 值得改参数（或者说明这条命令根本不该跑）。
            return finish("timeout", False, f"超时终止：{e}",
                          data=getattr(e, "data", None),
                          risk=review.risk, review=review, lvl=level, decision=decision,
                          sandboxed=bool(getattr(e, "sandboxed", False)))
        except ActionError as e:
            return finish("failed", False, f"执行中止：{e}",
                          risk=review.risk, review=review, lvl=level, decision=decision)
        except Exception as e:  # 动作内部异常不允许静默
            return finish("failed", False, f"执行异常：{type(e).__name__}: {e}",
                          risk=review.risk, review=review, lvl=level, decision=decision)

        sandboxed = bool((result.data or {}).get("sandboxed"))

        # 6.5 补记"这次新造出了哪些路径"（move / rename 的目标那一份）。
        # 放在验证之前：验证只是确认结果，不会改变"系统已经被动过"这个事实，
        # 而漏记的后果是回滚时留下孤儿文件 —— 那比验证结论重要。
        if ck_id and spec.creates is not None:
            try:
                new_paths = spec.creates(args, result, ctx) or []
            except Exception:
                new_paths = []
            if new_paths:
                # 归档号必须和 `before()` 那次一致，否则回滚只撤一半：
                # 删掉了新名字，却没把旧内容放回去。
                self.checkpoint.note_created(ck_id, new_paths, action=spec.name,
                                             task_id=ck_tid, call_id=cid)

        # 7. 独立验证（不信 handler 的自述）
        try:
            vr = spec.verifier(args, result, ctx)
        except Exception as e:
            return finish(
                "unverified", result.ok,
                result.detail,
                f"验证器异常，无法确认结果：{type(e).__name__}: {e}",
                result.data, risk=review.risk, review=review, lvl=level,
                decision=decision, sandboxed=sandboxed,
            )

        if result.undo is not None:
            self._last_undo = result.undo

        status = "verified" if vr.passed else "unverified"
        rep = finish(
            status, result.ok, result.detail, vr.detail, result.data,
            undo_available=result.undo is not None, risk=review.risk,
            review=review, lvl=level, decision=decision, sandboxed=sandboxed,
        )
        # 只记"真的做成了"的。失败和超时不进幂等表 —— 它们本来就该允许重试，
        # 记进去反而会让"改完参数再试一次"被当成重复请求挡掉。
        if self.idempotency is not None and status in ("verified", "unverified"):
            self.idempotency.record(
                ikey, call_id=cid, task_id=task_id, skill=action_name,
                result={"status": rep.status, "ok": rep.ok, "detail": rep.detail,
                        "verify_detail": rep.verify_detail, "data": rep.data,
                        "sandboxed": rep.sandboxed},
            )
        return rep

    def _snapshot(self, spec, args: dict, ctx: ActionContext,
                  cid: str, task_id: str) -> tuple[str, str]:
        """把这次要动的文件先存一份。返回 (检查点 id, 归档用的任务号)。

        **备份失败不拦执行。** 检查点是为了"能后悔"，不是为了"不许做" ——
        磁盘满了就不让用户写文件，那是把保险箱的钥匙交给了保险箱本身。
        超预算的那几条会记成 skipped，回滚时明说撤不了。

        任务号为空时退回 `call_id`。理由见 `ExecutionReport.checkpoint_task`：
        空任务号的检查点既看不见也撤不了，而用户不会知道这件事。
        """
        try:
            paths = spec.touches(args, ctx) or []
        except Exception:
            # 声明本身出错（路径不在白名单、目录刚被删）。真正的错误
            # 由 handler 报，那里的话术比这里准确 —— 在这里拦下来，
            # 用户会看到"检查点失败"，而实际原因是"这个目录你动不了"。
            return "", ""
        if not paths:
            return "", ""
        tid = task_id or cid
        try:
            return self.checkpoint.before(spec.name, paths,
                                          task_id=tid, call_id=cid), tid
        except Exception:
            return "", ""

    def undo_last(self) -> str:
        if self._last_undo is None:
            return "没有可撤销的操作"
        fn, self._last_undo = self._last_undo, None
        try:
            return fn()
        except Exception as e:
            return f"撤销失败：{type(e).__name__}: {e}"

    def rollback(self, task_id: str, *, include_children: bool = True) -> dict:
        """按任务回滚文件写（CA-08）。**只能由人发起，任何地方都不自动调。**

        为什么不自动：一步失败之后自动撤销前面成功的步骤，看起来体贴，
        实际是"在用户没要求时又动了一次系统"。用户很可能正是要保留
        前几步的产物（"先备份再覆盖"里，第一步的备份不该被撤掉）。

        回滚本身也落审计 —— 它是一次"动系统"，不是一次查询。
        不记的话，审计里会出现"文件变回去了但没有任何记录"的空洞，
        而那正是事后最难解释的一段。
        """
        if self.checkpoint is None:
            return {"ok": False, "restored": 0, "failed": 0, "skipped": 0,
                    "detail": "检查点未启用（[features] checkpoint_enabled）",
                    "problems": []}
        try:
            out = self.checkpoint.rollback(task_id, include_children=include_children)
        except Exception as e:
            out = {"ok": False, "restored": 0, "failed": 0, "skipped": 0,
                   "detail": f"回滚出错：{type(e).__name__}: {e}", "problems": []}
        self.audit.write(AuditRecord(
            ts=now_iso(), request="回滚文件写", action="checkpoint.rollback",
            args={"task_id": task_id, "include_children": include_children},
            # 回滚不改档位、也不要确认：它是在**撤销**一次已经发生的事，
            # 弹一个"确认要撤销吗"只会让人在慌乱时多点一次。
            # 但它必须留痕，所以 status 按真实结果记。
            risk=Risk.MEDIUM.value,
            status="verified" if out.get("ok") else "failed",
            exec_ok=bool(out.get("ok")), verify_ok=bool(out.get("ok")),
            detail=str(out.get("detail", "")), duration_ms=0,
            extra={"restored": out.get("restored", 0),
                   "failed": out.get("failed", 0),
                   "skipped": out.get("skipped", 0),
                   "problems": out.get("problems") or [],
                   "kind": "rollback"},
            task_id=task_id,
        ))
        return out

