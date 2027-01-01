"""大脑：把一句话变成"计划 → 执行 → 回复"。

分工刻意写死：
- 计划：规则优先，模型兜底（Router）
- 执行：永远走 Executor 的管线
- 回复：执行类任务由系统生成，聊天类才交给模型
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .actions import REGISTRY
from .contracts import Engine, EventBus, EventKind, NullEngine, Stage, TaskSpec
from .core.executor import Executor, NeedsConfirmation
from .core.flags import Flags
from .inference.backends import BackendError
from .llm.planner import split_clauses
from .llm.router import Plan, Router
from .memory import Memory

PERSONA = (
    "你是用户的本地数字生命，名字叫回声（Echo），住在用户的电脑里。所有数据都在本机，你不上网。\n"
    "说话简洁、直接、不奉承。不知道就说不知道，不确定就说不确定。\n"
    "你只能通过系统提供的动作来操作电脑；做不到的事要明确说做不到，不要假装完成。\n"
    "你没有执行能力：所有操作都由系统执行，执行结果由系统用固定格式写在对话里，"
    "你绝不能自己编造执行结果、进度、耗时或任何方括号开头的状态标签。\n"
    "回答控制在三句话以内。"
)

# 系统汇报的专属特征。模型吐出这些，就是在伪造执行结果。
_FORGED = re.compile(
    r"\[(?:已执行|未执行|执行失败|已拒绝|未知)[^\]]{0,20}\]"
    r"|已验证|验证未通过"
    r"|\(\s*\d+\s*ms\s*\)"
)


def forged_report(text: str) -> bool:
    """这段回复是不是在冒充系统汇报？"""
    return bool(_FORGED.search(text))


@dataclass
class Turn:
    kind: str                       # report / need_confirm / chat / no_action
    turn_id: str = ""
    text: str = ""
    plan: dict | None = None
    report: dict | None = None
    confirm: dict | None = None
    source: str = ""
    elapsed_ms: int = 0
    meta: dict = field(default_factory=dict)
    # 这一轮对应的调用 id（需求 item 1）。report 里也有一份（来自执行器），
    # 但聊天、拒绝、兜底回答这些分支没有 report —— 不给 Turn 一个字段，
    # 那些分支的 call_id 就在半路丢了，而它们同样写进了记忆和事件流。
    call_id: str = ""

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "turn_id": self.turn_id,
            "text": self.text,
            "plan": self.plan,
            "report": self.report,
            "confirm": self.confirm,
            "source": self.source,
            "elapsed_ms": self.elapsed_ms,
            "meta": self.meta,
            "call_id": self.call_id,
        }


class Brain:
    """把一句话变成"计划 → 执行 → 回复"。

    只依赖契约，不依赖具体后端：`engine` 是 `contracts.Engine`，
    换成 mock / 8B / 双卡 27B，这个类一个字都不用改。
    `bus` 可选 —— 传了就往外发事件，没传就是纯同步调用（测试场景）。
    `tasks` 可选 —— 传了就把每次执行记成一条任务。
    `orchestrator` 可选 —— 传了**并且开关打开**时，任务由状态机推进；
    不传或关着，走的是 v0.19 的老路（建一条任务、直接调执行器）。
    """

    def __init__(self, router: Router, executor: Executor, memory: Memory,
                 engine: Engine | None = None, session: str = "ui",
                 bus: EventBus | None = None, tasks: Any = None,
                 orchestrator: Any = None, flags: Flags | None = None,
                 planner: Any = None, distiller: Any = None):
        self.router = router
        self.executor = executor
        self.memory = memory
        self.engine: Engine = engine or NullEngine()
        self.session = session
        self.bus = bus
        # 任务表（需求 item 3）。传 None 就完全不写 ——
        # 单测和命令行不需要它，行为和没有这张表时一模一样。
        self.tasks = tasks
        # 编排器（C 阶段）。**装上了不等于开着** —— 还要看开关。
        # 这两件事分开是有意的：出问题时能"关掉它但不拆装配"，
        # 而拆装配意味着改代码。
        self.orchestrator = orchestrator
        # 规划层（C 阶段的规划侧）。同样：装了不等于开着。
        self.planner = planner
        # 记忆提纯（C3）。**装了不等于会跑** —— Distiller 自己的 enabled 决定。
        # 它跑在对话之后、异步，主流程不等它。
        self.distiller = distiller
        self.flags = flags or Flags()

    def _orch_on(self) -> bool:
        """编排器开没开。**两个条件缺一不可**：装了，且开关是开的。

        只看"装没装"的话，默认配置就会走新路径 —— 而开关存在的全部意义
        就是让默认配置走老路径。
        """
        return self.orchestrator is not None and self.flags.on("orchestrator_enabled")

    def _planner_on(self) -> bool:
        """规划层开没开。**它要求编排器也开着** —— 拆出来的多步计划
        没有编排器就没人执行，那就等于把用户的话拆碎之后再丢掉。
        """
        return (self.planner is not None
                and self.flags.on("planner_enabled")
                and self._orch_on())

    def _emit(self, event_kind: EventKind, turn_id: str, **data) -> None:
        # 形参不叫 kind —— 事件体自带 kind 字段，见 EventBus.publish 的注释。
        if self.bus is not None:
            self.bus.publish(event_kind, turn_id=turn_id, **data)

    # ------------------------------------------------------- 任务表（只写不读）
    #
    # 需求 item 3 的原话是"任务表（只写不读）……前期 status 只写
    # created / running / succeeded / failed，不做状态机逻辑，不读不调度"。
    #
    # 也就是说：**要有人往里写，但没有任何人读它**。这两件事缺一不可 ——
    # 只建表不写，验收那条"tasks 表有记录"就是空的；写了又读，
    # 就成了偷偷把编排逻辑接进主链路。
    #
    # 这里只有"记一笔"这一个动作，没有依赖、没有排队、没有调度。
    # 谁也不会因为这张表而改变行为 —— 下面两个方法连返回值都不看。

    def _task_begin(self, skill: str, args: dict, cid: str) -> str:
        """记一条"这次要执行 X"。返回 task_id；记不下来就返回空串。

        **任何异常都吞掉。** 任务表是旁路记录，它坏了不该让用户的指令执行不了 ——
        那等于给主链路加了一个新的失败点，而这一轮的全部要求恰恰是"不影响主链路"。
        """
        if self.tasks is None:
            return ""
        try:
            spec = TaskSpec(
                task_id="task_" + uuid.uuid4().hex[:12],
                call_id=cid,
                skill=skill,
                args=dict(args or {}),
                # params_hash 留空：TaskStore.create 会自己算。
                # 这里再算一遍等于把同一个算法放两个地方，早晚算得不一样。
                session=self.session,
            )
            self.tasks.create(spec)
            self.tasks.mark_running(spec.task_id, "执行中")
            return spec.task_id
        except Exception:
            return ""

    def _task_end(self, task_id: str, status: str) -> None:
        """记一条"这次结束了"。状态只落到 succeeded / failed 两个。"""
        if not task_id or self.tasks is None:
            return
        try:
            if status in ("verified", "unverified"):
                # unverified 也算 succeeded：任务"执行完了"，只是验证没过。
                # 验证结论在审计的 status 里，任务状态不该替它下结论。
                self.tasks.mark_succeeded(task_id, f"执行完成（{status}）")
            else:
                self.tasks.mark_failed(task_id, f"未完成（{status}）")
        except Exception:
            pass

    # ------------------------------------------------------------------ 上下文
    def _context(self, text: str = "", limit: int = 12) -> str:
        """和这句话相关的记忆（C1）。

        **在这之前是 `all_facts()[:20]`** —— 按 key 字典序取前 20 条。
        于是"我的显卡是 RX 9070 XT"能不能进上下文，取决于它的 key 首字母
        排第几。那不是检索，是抓阄：记忆一多，回答就开始莫名其妙地漏东西，
        而且漏得没有规律，查都没法查。

        现在按相关度取。检索**没有命中时退回按权重排的前 20 条** ——
        空上下文比"少而准"更糟：用户问"我叫什么"时，关键词可能一个都不中，
        但系统得让模型看见已知事实，否则它只能回答"我不知道"。
        """
        if text and text.strip():
            try:
                hits = self.memory.search_hybrid(text, limit=limit)
            except Exception:
                hits = []      # 检索坏了不该让对话挂掉，退回老路
            if hits:
                return "\n".join(h["text"] for h in hits)
        facts = self.memory.ranked_facts(limit=20)
        if not facts:
            return ""
        return "\n".join(f"{f['key']}={f['value']}" for f in facts)

    def _chat_messages(self, text: str) -> list[dict]:
        msgs = [{"role": "system", "content": PERSONA}]
        ctx = self._context(text)
        if ctx:
            msgs.append({"role": "system", "content": f"已知事实：\n{ctx}"})
        for t in self.memory.recent_turns(self.session, limit=6):
            if t["role"] not in ("user", "assistant"):
                continue
            content = t["content"]
            if t["role"] == "assistant":
                # 历史里的系统汇报只留一句摘要。
                # 原样喂回去，小模型会照着格式编一份新的 —— 实测发生过。
                meta = {}
                if t.get("meta"):
                    try:
                        meta = json.loads(t["meta"])
                    except Exception:
                        meta = {}
                rep = meta.get("report")
                if rep:
                    content = f"[系统已执行 {rep.get('action')}，结论由系统核对]"
                elif meta.get("kind") == "rejected":
                    content = "[系统已拒绝该请求]"
            msgs.append({"role": t["role"], "content": content})
        msgs.append({"role": "user", "content": text})
        return msgs

    # ------------------------------------------------------------------ 主流程
    def handle(self, text: str, *, call_id: str = "") -> Turn:
        t0 = time.perf_counter()
        turn_id = uuid.uuid4().hex[:12]
        # call_id 在**第一行**就定下来，而不是等到执行前（v1.2）。
        # 理由：它要贯穿的不只是"执行"这一段 —— 用户说的那句话写进记忆时
        # 就得带着它，否则事后从审计里拿到一个 call_id，翻记忆却找不到
        # "用户当时是怎么说的"。规划阶段的 Plan.call_id 也用它。
        #
        # **调用方可以传进来**（需求 item 1）：重试、断线重发、前端自动重试
        # 都会把上一次的 id 带回来，幂等表据此认出"这是同一次调用"。
        # 传空就生成一个新的 —— "没有 id" 和 "同一个 id" 是两件事。
        cid = call_id or ("call_" + uuid.uuid4().hex[:12])
        text = text.strip()
        self.memory.log_turn(self.session, "user", text, call_id=cid)
        # 提纯：丢进队列就返回，**不等它**。它要调一次模型，
        # 而用户等的是"它回我这句话"，不是"它把我的话归档了"。
        # 放在 log_turn 之后，是为了让原文先落库 —— 提纯失败时
        # 至少还有原话可查，而不是两边都空。
        if self.distiller is not None:
            try:
                self.distiller.distill_async(text, call_id=cid, session=self.session)
            except Exception:
                # 提纯的任何问题都不该影响这句话被回答
                pass
        self._emit(EventKind.TURN_START, turn_id, text=text, call_id=cid)

        # 1. 记忆指令（不需要模型，也不需要动作）
        if text.startswith("记住") and "=" in text:
            k, _, v = text[2:].partition("=")
            self.memory.remember(k.strip(), v.strip())
            return self._finish(self._say(Turn(
                turn_id=turn_id, kind="chat", call_id=cid,
                text=f"记住了：{k.strip()} = {v.strip()}", source="memory")), t0)

        # 2. 规划
        self._emit(EventKind.STAGE, turn_id, stage=Stage.PLAN.value, call_id=cid)
        ctx = self._context(text)
        plan, pset = self._decide(text, ctx, cid)

        # 2.5 多步计划：**先给用户看，不直接执行。**
        # 一个 5 步计划里错一步，用户看到的是"前四步都成了、第五步炸了"，
        # 而前四步已经动过他的文件。
        if pset is not None:
            return self._finish(self._need_plan(pset, cid, turn_id), t0)

        if not plan.ok:
            # 被闸门拦下的指令，直接回拦截理由 —— 不让模型去"圆场"，
            # 否则它会用一段听起来很配合的话把拒绝糊过去。
            if plan.source == "guard":
                return self._finish(self._say(Turn(
                    turn_id=turn_id, kind="rejected", call_id=cid,
                    text=plan.note, source="guard")), t0)
            reply = self._fallback_chat(text, plan)
            return self._finish(self._say(Turn(
                turn_id=turn_id,
                kind="chat" if reply else "no_action",
                call_id=cid,
                text=reply or (plan.note or "没有可执行的动作"),
                source=plan.source,
            )), t0)

        # 3. 执行（NeedsConfirmation 会向上抛出，由服务层生成确认令牌）
        self._emit(EventKind.ACTION_START, turn_id,
                   action=plan.action, args=plan.args, source=plan.source, call_id=cid)
        if self._orch_on():
            # 编排器开：任务由状态机推进（created → queued → running → succeeded）。
            # 中间多出来的那条 `queued` 事件不是装饰 —— 它记的是"依赖检查过了、
            # 可以开跑"，后期有了真正的队列，这一条就是排队时间的起点。
            report, _tid = self.orchestrator.run_action(
                text, plan.action, plan.args, call_id=cid)
        else:
            # 老路（v0.19）：建一条任务、直接调执行器、把状态写成成功/失败。
            task_id = self._task_begin(plan.action, plan.args, cid)
            report = self.executor.execute(text, plan.action, plan.args,
                                           call_id=cid, task_id=task_id)
            self._task_end(task_id, report.status)
        self._emit(EventKind.ACTION_END, turn_id,
                   action=plan.action, status=report.status, call_id=cid,
                   ms=int((time.perf_counter() - t0) * 1000))

        self.memory.log_turn(self.session, "assistant", report.render(),
                             meta={"report": report.as_dict(), "source": plan.source},
                             call_id=cid)
        return self._finish(
            Turn(turn_id=turn_id, kind="report", text=report.render(), call_id=cid,
                 plan={"action": plan.action, "args": plan.args,
                       "call_id": plan.call_id},
                 report=report.as_dict(), source=plan.source),
            t0,
        )

    # ------------------------------------------------------------ 规划层（C）
    def _decide(self, text: str, ctx: str, cid: str):
        """决定这句话怎么处理。返回 (Plan, None) 或 (None, PlanSet)。

        **两件事的顺序是有讲究的：**

        先看"有没有明确的多步边界"。有就必须走规划层 —— 因为一条规则会把
        整句吞掉：`列出 A，然后做 B` 里 `列出` 先命中，B 就被**静默丢掉**了。
        那不是"规则优先"，那是漏。用户说的是两件事，系统只做了一件，
        而且不报错。

        没有多步边界时才走"规则优先"：规则命中就说明这是一条明确的单步
        指令，不需要模型参与。让模型先去拆一条"打开记事本"，只会多一次
        调用和一次编错的机会。

        规划器也没有结果时，最后才轮到模型做单步兜底 —— 和 v0.19 一样。
        """
        planner_on = self._planner_on()

        def as_action(pset):
            # 单步计划 = 一次普通动作。走老路更省事，也更好排查
            # （审计里一眼能看出是哪个动作，而不是"某份计划"）。
            st = pset.steps[0]
            return Plan(st.skill, dict(st.args), "planner", call_id=cid)

        if planner_on and split_clauses(text):
            pset = self.planner.plan(text, ctx)
            if pset.ok:
                return (None, pset) if pset.multi else (as_action(pset), None)
            # 拆句失败：交给下面那条路，让模型再试一次单步

        plan = self.router.route(text, ctx, allow_llm=not planner_on)
        # 路由的输出也带 id（需求 item 1 的"路由输出"那一项）。
        # 路由自己不知道 id，由调用方回填 —— 它只管"这句话是什么动作"。
        plan.call_id = cid
        if plan.ok or not planner_on:
            return plan, None

        pset = self.planner.plan(text, ctx)
        if pset.ok:
            return (None, pset) if pset.multi else (as_action(pset), None)

        # 规划器也没结果 → 让模型做单步兜底，和以前完全一样。
        plan = self.router.route(text, ctx)
        plan.call_id = cid
        return plan, None

    def _need_plan(self, pset: Any, cid: str, turn_id: str) -> Turn:
        """把计划摆给用户看。**不执行** —— 这一步只是问。"""
        lines = [f"这个要分 {len(pset.steps)} 步做："]
        for i, st in enumerate(pset.steps, 1):
            spec = REGISTRY.get(st.skill)
            try:
                summary = spec.summarize(st.args) if spec else f"{st.skill} {st.args}"
            except Exception:
                summary = f"{st.skill} {st.args}"
            dep = ""
            if st.depends_on:
                dep = "（依赖第 " + "、".join(str(d + 1) for d in st.depends_on) + " 步）"
            lines.append(f"  {i}. {summary}{dep}")
        if pset.level >= 3:
            lines.append("其中有不可撤销的步骤，我会再单独问一次。")
        lines.append("确认后按这个顺序执行；任何一步失败，后面的都会停下。")
        return self._say(Turn(
            turn_id=turn_id, kind="need_plan", call_id=cid, source=pset.source,
            text="\n".join(lines),
            plan={"steps": [s.as_dict() for s in pset.steps],
                  "source": pset.source, "level": pset.level, "call_id": cid},
        ))

    def run_plan(self, steps: list[dict], allow: bool, *, call_id: str = "") -> Turn:
        """用户看过计划之后：执行，或者取消。

        **取消也要留一条记录。** 不然审计里只有"用户说过这句话"，
        看不到"他后来决定不做" —— 那两件事在复盘时完全不同。
        """
        t0 = time.perf_counter()
        turn_id = uuid.uuid4().hex[:12]
        cid = call_id or ("call_" + uuid.uuid4().hex[:12])

        if not allow:
            return self._finish(self._say(Turn(
                turn_id=turn_id, kind="rejected", call_id=cid, source="plan",
                text="计划已取消，没有做任何改动。")), t0)

        # 用户点头 = 对计划里出现的每个 L2 动作点了一次"本会话允许"。
        # **这句话要写在卡片上**（前端会显示），不能偷偷做 ——
        # 用户有权知道自己的这次点头覆盖了多大范围。
        # L3 不受影响：`allow_for_session` 对 destructive 直接忽略。
        self._allow_plan(steps)

        self._emit(EventKind.ACTION_START, turn_id, action="plan",
                   args={"steps": len(steps)}, source="plan", call_id=cid)
        try:
            ids = self.orchestrator.submit_plan(steps, call_id=cid, session=self.session)
        except Exception as e:
            return self._finish(self._say(Turn(
                turn_id=turn_id, kind="rejected", call_id=cid, source="plan",
                text=f"计划没法执行：{type(e).__name__}: {e}")), t0)

        # NeedsConfirmation 会从这里抛出去（计划里有不可逆步骤时），
        # 由服务层生成确认令牌。已经跑完的步骤留在任务表里，不会白跑。
        reports = self.orchestrator.run(ids)
        text = self._plan_report(ids)
        self._emit(EventKind.ACTION_END, turn_id, action="plan",
                   status="verified" if reports else "rejected", call_id=cid,
                   ms=int((time.perf_counter() - t0) * 1000))
        self.memory.log_turn(self.session, "assistant", text, call_id=cid,
                             meta={"kind": "plan", "source": "plan"})
        return self._finish(Turn(
            turn_id=turn_id, kind="report", call_id=cid, text=text, source="plan",
            plan={"action": "plan", "args": {"steps": len(steps)}, "call_id": cid},
        ), t0)

    def _allow_plan(self, steps: list[dict]) -> None:
        for st in steps:
            spec = REGISTRY.get(str(st.get("skill") or ""))
            if spec is None:
                continue
            try:
                self.executor.policy.allow_for_session(spec.name, spec.risk)
            except Exception:
                pass          # 策略对象没有这个方法也不该让计划跑不起来

    def _plan_report(self, ids: list[str]) -> str:
        """按任务表的**最终状态**汇总，而不是按 run() 的返回值。

        重试同一个 call_id 时 `run()` 一条都不会推进（都已经跑过了），
        于是返回值是空的 —— 只看它的话，用户会以为"计划什么都没做"。
        """
        rows = []
        for tid in ids:
            row = self.orchestrator.tasks.get(tid)
            if row is None or row.get("kind") == "pipeline":
                continue
            rows.append(row)
        ok = sum(1 for r in rows if r["state"] == "succeeded")
        if not rows:
            return "计划没有可执行的步骤。"
        head = (f"[计划执行完毕] {len(rows)} 步，成功 {ok} 步" if ok == len(rows)
                else f"[计划未全部完成] {len(rows)} 步，成功 {ok} 步")
        mark = {"succeeded": "✓", "failed": "✗", "discarded": "—",
                "stopped": "…", "interrupted": "?", "created": "·"}
        lines = [head]
        for i, r in enumerate(rows, 1):
            lines.append(f"  {i}. {mark.get(r['state'], '·')} {r['skill']}"
                         f" — {r['reason'] or r['state']}")
        return "\n".join(lines)

    def confirm(self, request: str, action: str, args: dict, allow: bool,
                *, call_id: str = "", task_id: str = "") -> Turn:
        """用户在弹窗里点了允许/拒绝之后继续执行。

        `call_id` 必须由确认令牌带回来 —— 用户点了"允许"之后发生的执行，
        和最初那条指令是同一次调用，审计里要能看出来是同一件事的延续，
        而不是凭空冒出来的第二条。`task_id` 同理：不带的话，一次任务
        在时间线上会断成两截。
        """
        t0 = time.perf_counter()
        turn_id = uuid.uuid4().hex[:12]
        self._emit(EventKind.STAGE, turn_id, stage=Stage.EXECUTE.value, call_id=call_id)
        if self._orch_on() and task_id:
            # 编排器开：任务停在 stopped（等确认），要把它重新推回 queued →
            # running。**call_id 用带回来的那个** —— 用户点"允许"之后的执行
            # 和最初那条指令是同一次调用，幂等键必须一样，否则同一条指令
            # 会留下两条互不相干的审计记录。
            report = self.orchestrator.resume(task_id, request, action, args,
                                              allow=allow, call_id=call_id)
            # 这一条如果属于某个计划，把计划里剩下的接着推。
            # 没有这一步，"第 3 步要确认"就等于"计划停在第 3 步"。
            rest = self.orchestrator.continue_plan(task_id)
        else:
            report = self.executor.execute(request, action, args,
                                           confirm_fn=lambda _: allow,
                                           call_id=call_id, task_id=task_id)
            rest = []
        text = report.render()
        if rest:
            # 后续步骤只报一行一条 —— 把每一条的完整 render 拼上来，
            # 一段话就变成十几个方括号标题，反而看不清哪一步出了问题。
            mark = {"succeeded": "✓", "failed": "✗", "discarded": "—",
                    "stopped": "…", "interrupted": "?", "created": "·"}
            text += "\n随后："
            for i, r in enumerate(rest, 1):
                text += f"\n  {i}. {mark.get(r.state, '·')} {r.skill} — {r.detail or r.state}"
        # 这一条属于某份计划时，说一句"整份计划完了没有"。
        # 不说的话，用户点完最后一次确认只看到"system_info 已执行"，
        # 不知道前面那几步加起来算不算做完了。
        if self._orch_on() and task_id:
            pid = str((self.orchestrator.tasks.get(task_id) or {}).get("parent_task_id") or "")
            if pid:
                parent = self.orchestrator.tasks.get(pid) or {}
                if parent.get("state") == "succeeded":
                    text += "\n（整份计划已全部完成）"
        self._emit(EventKind.ACTION_END, turn_id,
                   action=action, status=report.status, call_id=report.call_id,
                   ms=int((time.perf_counter() - t0) * 1000))
        self.memory.log_turn(self.session, "assistant", text,
                             meta={"report": report.as_dict(), "source": "confirm"},
                             call_id=report.call_id)
        return self._finish(
            Turn(turn_id=turn_id, kind="report", text=text,
                 call_id=report.call_id,
                 plan={"action": action, "args": args, "call_id": report.call_id},
                 report=report.as_dict(), source="confirm"),
            t0,
        )

    # ------------------------------------------------------------------ 兜底
    def _fallback_chat(self, text: str, plan: Plan) -> str:
        if not self.engine.ready():
            return ""
        try:
            out = self.engine.complete(self._chat_messages(text), max_tokens=400)
        except BackendError as e:
            return f"（本地模型报错：{e}）"
        except Exception as e:
            return f"（推理异常：{type(e).__name__}）"

        out = (out or "").strip()
        if not out:
            return ""
        if forged_report(out):
            # 模型冒充系统汇报。宁可什么都不说，也不能让它骗人。
            return ("模型试图伪造一条执行结果，已丢弃。"
                    "这句话没有对应任何真实动作，请换个说法再试。")
        return out

    def _say(self, turn: Turn) -> Turn:
        """把非执行类回复也落进历史，否则刷新页面后这些对话会凭空消失。"""
        if turn.text:
            self.memory.log_turn(self.session, "assistant", turn.text,
                                 meta={"kind": turn.kind, "source": turn.source},
                                 call_id=turn.call_id)
        return turn

    def _finish(self, turn: Turn, t0: float) -> Turn:
        """所有分支的终点。TURN_END 只在这里发一次，早退的分支才不会漏。"""
        turn.elapsed_ms = int((time.perf_counter() - t0) * 1000)
        if turn.turn_id:
            self._emit(EventKind.TURN_END, turn.turn_id,
                       kind=turn.kind, ms=turn.elapsed_ms)
        return turn

    # ------------------------------------------------------------------ 元信息
    def actions_doc(self) -> list[dict]:
        return [
            {
                "name": s.name,
                "signature": s.signature(),
                "risk": s.risk.value,
                "desc": s.desc,
            }
            for s in REGISTRY.values()
        ]
