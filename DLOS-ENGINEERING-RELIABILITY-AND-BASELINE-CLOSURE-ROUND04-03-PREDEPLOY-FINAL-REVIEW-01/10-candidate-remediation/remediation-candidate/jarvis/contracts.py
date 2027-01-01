"""契约层 —— 这个文件冻结的是"层与层之间怎么说话"，不是"层里怎么实现"。

改这里的任何东西都要三思：它同时约束客户端、核心、网关、技能四层。
里面每一个类型都对应架构图上的一条橙带。

    契约 A  客户端 ↔ 核心     Event / EventKind / EventBus
    契约 B  核心 ↔ 模型网关   Engine / Caps / Chunk
    契约 C  核心 ↔ 技能       ActionSpec（从 actions 重导出，避免两处定义）
    契约 D  认知 ↔ 编排       TaskSpec / TaskState（v1.1 冻结，C 阶段才有人实现）

为什么单独一个文件：
类型定义散落在各模块里等于没有契约。半年后想换后端、加语音、上双卡，
第一件事就是翻遍代码找"到底该实现哪几个方法"。集中在一处，
`grep contracts` 就能看到全部边界。

骨架期的纪律：
1. 跨层只走这里定义的类型，不 import 具体实现；
2. 每个协议都有 Null / Mock 实现，测试不依赖真模型；
3. 同一套测试要在 mock / 8B / 27B 三档上都能过。
"""

from __future__ import annotations

import json
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterator, Protocol, runtime_checkable

# 契约 C 从动作层重导出：定义只有一份，这里只是"契约总入口"。
# 之所以不搬过来，是因为 ActionSpec 与 ParamSpec 的校验逻辑和 handler 强耦合，
# 搬动会牵一发动全身，而契约要的是"看得见边界"，不是"文件整齐"。
from .actions import (  # noqa: F401
    REGISTRY,
    ActionContext,
    ActionError,
    ActionResult,
    ActionSpec,
    ParamSpec,
    VerifyResult,
)

__all__ = [
    # 契约 A
    "Stage", "EventKind", "Event", "EventBus",
    # 契约 B
    "Caps", "Chunk", "Engine", "NullEngine",
    # 契约 C
    "REGISTRY", "ActionSpec", "ParamSpec", "ActionResult", "VerifyResult",
    "ActionContext", "ActionError",
    # 契约 D（CA-02 / CA-03 / CA-12）
    "TaskKind", "TaskState", "TaskSpec", "TASK_TRANSITIONS",
    "can_transition", "terminal_states",
]


# ============================================================ 契约 A · 事件

class Stage(str, Enum):
    """一次 turn 内部会经过的阶段。SSE 用它点亮状态流。"""

    PERCEIVE = "perceive"     # 听写 / 识别意图
    PLAN = "plan"             # 规则匹配或模型规划
    EXECUTE = "execute"       # 真正动系统
    VERIFY = "verify"         # 独立复核
    AUDIT = "audit"           # 落审计


class EventKind(str, Enum):
    """事件类型。**枚举值是协议的一部分，改了就是破坏性变更。**"""

    TURN_START = "turn.start"
    STAGE = "stage"
    TOKEN = "token"
    ACTION_START = "action.start"
    ACTION_END = "action.end"
    TURN_END = "turn.end"
    ERROR = "error"
    # 语音状态变化（D 阶段）。**加值不是破坏性变更** —— 老客户端收到
    # 不认识的 kind 会忽略它，而新客户端靠它把麦克风灯点亮。
    # 不用 turn.* 是因为语音状态和"这一轮对话"不是一回事：
    # 用户在听、在想、在说，都可能发生在一轮之外（比如刚连上就在听）。
    VOICE = "voice"
    # 语音回合里冒出来的"要用户点头"（v0.35 S1.5）。**加值不是破坏性变更** ——
    # 打字回合的 need_confirm 走的是 WS `result` 帧（请求-应答成对）；
    # 语音回合没有"请求方"，转写→Brain 是服务端自己发起的，只能靠事件广播
    # 告诉所有在线界面"现在有一张确认单要弹"。data 就是 need_confirm 那一帧
    # （含 token / confirm / call_id / ttl），前端原样交给 showConfirm()。
    CONFIRM = "confirm"


@dataclass
class Event:
    kind: EventKind
    turn_id: str = ""
    data: dict = field(default_factory=dict)
    seq: int = 0
    ts: float = field(default_factory=time.time)
    # ---- 三个预留字段（需求 item 8）。**前期全部为空，但必须存在。**
    #
    # msg_id    这条消息自己的 id。和 seq 不是一回事：seq 是**服务端**的事件
    #           序号（断线重连补发靠它），msg_id 是**消息**的 id（客户端要能
    #           引用"我说的就是这一条"）。**默认空串，不自动生成** ——
    #           自动生成一个 ev_{seq} 看着体贴，实际是把两个身份焊死在一起，
    #           等真需要区分时反而拆不开。要用的那一层自己填。
    # reply_to  这条消息在回应哪一条。请求/应答、确认/结果、
    #           子模型派发/回报，都要靠它配对。没有它，前端收到两条 result
    #           只能按到达顺序猜谁是谁 —— 而乱序到达是常态。
    # metadata  自由扩展位。**故意不定义结构** —— 一旦这里有了 schema，
    #           它就变成第四个契约，改一次要同时改四层。留成 dict，
    #           用的人自己约定，读不懂就忽略。
    msg_id: str = ""
    reply_to: str = ""
    metadata: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        """把 kind 钉死成 `EventKind`。

        **这不是防御性编程，是补一个真出过的洞。** `EventKind` 继承 str，
        所以 `Event("voice")` 和 `Event(EventKind.VOICE)` 在比较、序列化
        （`json.dumps`）上表现完全一样 —— 直到 `to_dict()` 里那句
        `self.kind.value`，字符串没有 `.value`，直接 AttributeError。

        更糟的是**触发时机**：事件是先发布、先入历史、先推给在线客户端的，
        只有断线重连补发历史时才会走到 `to_dict()`。于是症状是
        "界面正常，重连一次就崩"—— 而崩的地方在读线程里，表现为
        "连上了但界面永远不动"。

        所以在这里一次性转换：字符串转成枚举，别的类型直接报错。
        **报错比容错好** —— 传错类型是写代码时的错误，早一秒炸就少查一天。
        """
        if isinstance(self.kind, str) and not isinstance(self.kind, EventKind):
            try:
                self.kind = EventKind(self.kind)
            except ValueError as e:
                raise TypeError(
                    f"未知事件类型 {self.kind!r}，可选：{[k.value for k in EventKind]}"
                ) from e
        elif not isinstance(self.kind, EventKind):
            raise TypeError(
                f"Event.kind 必须是 EventKind，收到 {type(self.kind).__name__}"
                "（是不是把 Event 对象当成 kind 传进来了？）")

    def to_dict(self) -> dict:
        """线上格式：协议字段在外层，payload 嵌在 data 里。

        为什么不平铺：payload 里本来就有 kind 字段（chat/report/rejected）。
        平铺时 `**self.data` 会把顶层 kind 覆盖成 "report"，前端按 kind
        分发就会把一次 turn 结束误判成汇报事件 —— 而且这种错不报错，
        只表现为界面行为诡异。嵌一层从结构上杜绝所有重名，代价只是
        前端多写一个 .data。

        三个预留字段**始终输出**（哪怕是空串 / 空 dict）。省略空值的写法
        看着省字节，实际会让前端写 `if ('reply_to' in msg)` 这种分支 ——
        而"字段不存在"和"字段是空的"从此变成两件事，迟早有人只判了前者。
        """
        return {
            "kind": self.kind.value,
            "turn_id": self.turn_id,
            "seq": self.seq,
            "ts": self.ts,
            "msg_id": self.msg_id,
            "reply_to": self.reply_to,
            "metadata": dict(self.metadata),
            "data": dict(self.data),
        }

    def to_sse(self) -> str:
        """SSE 帧。`id:` 让浏览器断线重连时能带上 Last-Event-ID 补发。"""
        body = json.dumps(self.to_dict(), ensure_ascii=False)
        return f"id: {self.seq}\nevent: {self.kind.value}\ndata: {body}\n\n"


class EventBus:
    """进程内广播。

    Brain 往里 publish，SSE 端点往里 subscribe。没有这个，客户端层画的
    "语音状态指示 / 通知 / 执行进度" 全是无源之水 —— 它们都要核心主动推。

    保留一段 history 是为了断线重连：SSE 客户端带 Last-Event-ID 回来时，
    把漏掉的事件补上，否则界面上会出现"进度条卡在一半"的假死。
    """

    def __init__(self, history: int = 200) -> None:
        self._subs: list[queue.Queue] = []
        self._history: deque[Event] = deque(maxlen=history)
        self._seq = 0
        self._lock = threading.Lock()

    def publish(self, event_kind: EventKind, turn_id: str = "",
                *, msg_id: str = "", reply_to: str = "",
                metadata: dict | None = None, **data: Any) -> Event:
        # 第一个形参不能叫 kind：事件体里本来就有 kind 字段（chat/report/rejected），
        # 叫 kind 会让 publish(K, kind="chat") 直接 TypeError。
        #
        # msg_id / reply_to / metadata 是关键字形参而不是走 **data：
        # 它们属于**信封**，不属于 payload。混进 data 的话前端得写
        # `msg.data.msg_id`，而信封字段理应在信封上。
        with self._lock:
            self._seq += 1
            ev = Event(kind=event_kind, turn_id=turn_id, data=data, seq=self._seq,
                       msg_id=msg_id, reply_to=reply_to,
                       metadata=dict(metadata or {}))
            self._history.append(ev)
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(ev)
            except queue.Full:
                pass
        return ev

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=512)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def since(self, seq: int) -> list[Event]:
        """补发 seq 之后的事件（断线重连用）。"""
        with self._lock:
            return [e for e in self._history if e.seq > seq]

    def bounds(self) -> tuple[int, int]:
        """(最老还留着的事件 seq, 最新的事件 seq)。

        补发这件事必须能判断"补不齐"：历史是个定长 deque，客户端断开太久，
        中间那段就滚掉了。没有这两个数，服务端只能假装补发成功 ——
        客户端会以为状态是连续的，而实际上缺了几段。
        """
        with self._lock:
            if not self._history:
                return self._seq, self._seq
            return self._history[0].seq, self._seq

    def stats(self) -> dict:
        with self._lock:
            return {
                "seq": self._seq,
                "history": len(self._history),
                "subscribers": len(self._subs),
            }


# ============================================================ 契约 B · 引擎

# 角色枚举。**这是角色名的唯一来源**，注册表校验和界面展示都读它。
#
# 为什么要有这个常量，而不是到处写字符串：角色名写错了不会报错 ——
# `roles = ["chat", "extarct"]` 只是安静地多出一个没人用的角色，
# 而 `for_role("extract")` 永远返回 None，表现成"配了但没生效"。
# 有了它，写错的角色能在启动时被指出来（不阻断，只提示）。
#
# 八个角色各自对应一件事，不重叠：
#
#     chat     主对话
#     code     代码生成 / 重构
#     vision   看图
#     asr      语音转文字
#     tts      文字转语音
#     embed    向量化（文档 RAG）
#     route    意图路由
#     extract  结构化提取（记忆提纯：人物 / 时间 / 意图 / 决定 / 待办）
#
# `extract` 是 v0.24 补的。它和 `chat` 分开的理由：提纯要的是**稳定输出一个
# JSON 结构**，主对话模型擅长的是"说得像人话"。用同一个模型干这两件事，
# 最典型的表现是提纯时夹带解释文字，解析器只能靠正则去抠。分开之后，
# 没配 extract 模型时走降级（`engine_for("extract")` → NullEngine），
# 提纯管道自己决定"退回规则提取"还是"这轮不提取"，而不是让主模型硬凑。
KNOWN_ROLES: tuple[str, ...] = (
    "chat", "code", "vision", "asr", "tts", "embed", "route", "extract",
)


@dataclass(frozen=True)
class Caps:
    """能力声明。

    这是整个契约里最容易被忽略、却最该冻结的东西：上层必须能问
    "你能不能看图"，而不是假设你能。8B 没有视觉、骨架期没有 ASR，
    认知层要据此降级，而不是抛异常。

    `roles` 是 SU-13 落进来的：一个模型能干什么，用角色声明，
    而不是靠文件名或路径去猜。P0 要求视觉与代码各有一个模型，
    路由层据此派单；缺角色就降级，不崩。

    角色名的合法取值见 `KNOWN_ROLES`。这里**不做校验** —— 校验放在注册表
    读取配置的地方：Caps 是"模型自己报的能力"，它报了一个我们还不认识的
    角色（比如将来某个后端自带 `rerank`），不该因此被判定为非法。
    """

    ctx: int = 4096
    modalities: frozenset[str] = frozenset({"text"})
    roles: frozenset[str] = frozenset({"chat"})
    devices: int = 1              # 双卡到手时是 2，现在留位
    max_batch: int = 1
    model: str = ""

    def has(self, modality: str) -> bool:
        return modality in self.modalities

    def has_role(self, role: str) -> bool:
        return role in self.roles

    def as_dict(self) -> dict:
        return {
            "ctx": self.ctx,
            "modalities": sorted(self.modalities),
            "roles": sorted(self.roles),
            "devices": self.devices,
            "max_batch": self.max_batch,
            "model": self.model,
        }


@dataclass
class Chunk:
    """流式片段。非流式后端一次性吐一个 finish=True 的整块。"""

    delta: str = ""
    finish: bool = False


@runtime_checkable
class Engine(Protocol):
    """模型网关的统一接口。

    换 llama.cpp → vLLM → SGLang，换 8B → 27B，换单卡 → 双卡，
    上层（认知、记忆、客户端）一行都不该改。

    故意把 `complete` 和 `stream` 分开：
    - `complete` 是现在所有代码都在用的同步整块返回，换后端时最不容易出错；
    - `stream` 是给 SSE 和流式语音预留的，默认实现可以退化成"一次性 yield"。

    **请求体上的三个可选字段（需求 item 8）：task_id / call_id / metadata。**
    它们现在没有任何调用方会传，实现也可以完全不理 —— 但**签名必须收**。
    理由是同一个：等编排器要按任务派发子模型时，它会传 task_id 下去；
    那时候再改签名，等于把每一个实现（现在 5 个，以后更多）翻一遍，
    而且第三方实现会在运行时报 TypeError，而不是在编译/启动时。
    现在留三个带默认值的关键字形参，代价是每个实现多写 20 个字符。

    需求原文还提到 chat / embed / tool_call 三个入口。本项目的 Engine 只有
    complete / stream 两个（embed 走 memory 的字符 n-gram，tool_call 走
    Router 的 JSON 规划，都不经过网关）。将来真加这两个方法时，
    照同样的形状带上这三个字段即可 —— 这条注释就是那个约定。
    """

    name: str

    @property
    def caps(self) -> Caps: ...

    def ready(self) -> bool: ...

    def complete(self, messages: list[dict], *, max_tokens: int = 512,
                 task_id: str = "", call_id: str = "",
                 metadata: dict | None = None) -> str: ...

    def stream(self, messages: list[dict], *, max_tokens: int = 512,
               task_id: str = "", call_id: str = "",
               metadata: dict | None = None) -> Iterator[Chunk]: ...


class NullEngine:
    """没有模型时的实现。

    项目的一条底线：一个模型都没有也要能跑。纯规则模式下截图、磁盘、
    进程、文件操作照常工作，只是不做自然语言规划。
    """

    name = "none"

    @property
    def caps(self) -> Caps:
        # roles 必须显式清空。Caps 的默认值是 {"chat"}，不写就等于
        # "没有模型，但我能聊天" —— 路由层会照着派单，然后在 complete() 上落空。
        return Caps(ctx=0, modalities=frozenset(), roles=frozenset(),
                    devices=0, max_batch=0, model="")

    def ready(self) -> bool:
        return False

    def complete(self, messages: list[dict], *, max_tokens: int = 512,
                 task_id: str = "", call_id: str = "",
                 metadata: dict | None = None) -> str:
        return ""

    def stream(self, messages: list[dict], *, max_tokens: int = 512,
               task_id: str = "", call_id: str = "",
               metadata: dict | None = None) -> Iterator[Chunk]:
        return iter(())


def stream_from_text(text: str, size: int = 8) -> Iterator[Chunk]:
    """把整块文本切成流。给不支持真流式的后端做默认实现。"""
    for i in range(0, len(text), size):
        yield Chunk(delta=text[i:i + size])
    yield Chunk(delta="", finish=True)


# ============================================================ 契约 D · 任务
#
# CA-02 / CA-03 / CA-12 的落点。**v1.1 冻结，但 A 阶段没有实现者** ——
# 现在只有结构，编排器要到 C 阶段才出现。
#
# 为什么现在就冻结：路由现在的输出是"一次性决策"（action + args），
# 编排器要的是"任务"（有 id、有依赖、有生命周期）。这两者的形状不一样，
# 而形状是**最难改的东西** —— 字段可以加，语义不能改。
# 等编排器写出来再定 schema，等于把已经写好的调用点全翻一遍。
#
# 为什么状态机是 11 个而不是 4 个：
# 少了 reviewing / iterating，编排器的"复核不过就改一版再来"就只能塞进
# running 里，而 running 里的任务无法回答"它到底卡在哪一步"。
# 状态的数量不是复杂度，是**可观测性** —— 每一个状态都对应一句
# 能对用户说出口的话。

class TaskKind(str, Enum):
    """任务的两种形状。**值是协议的一部分。**"""

    ACTION = "action"        # 直接调一个技能，一次执行就结束
    PIPELINE = "pipeline"    # 多个子任务按依赖排，串行推进


class TaskState(str, Enum):
    """任务生命周期。**值是协议的一部分，改了就是破坏性变更。**

    分成三段看：
        还没开始   created → queued
        在跑       running → succeeded → reviewing → iterating →（回到 queued）
        结束了     applied / discarded / failed / interrupted / stopped / archived

    `interrupted` 是"跑到一半进程没了"。它和 failed 的区别是：
    failed 是"它试过了，不行"；interrupted 是"不知道它做到哪了"。
    后者绝不能自动重做 —— 有副作用的操作重做一次就是两次。

    **`succeeded` 和 `applied` 是两件事。** succeeded 是"执行完了、验证过了"；
    applied 是"人看过、采纳了"。中间隔着 reviewing。合并成一个的话，
    "采纳"这个动作就没有位置可放，而它恰恰是编排器最后要人点的那一下。

    **`queued` 为什么在。** 需求给的清单里没有它，但同一份文档的风险约束里
    写着"queued 重新排队" —— 说明这个状态在后期是存在的。少了它，
    failed / interrupted / stopped 想重来就只能直接进 running，
    而"直接进 running"意味着跳过了依赖检查。两个都留。
    """

    CREATED = "created"          # 建出来了，还没排队
    QUEUED = "queued"            # 排队等执行
    RUNNING = "running"          # 正在执行
    SUCCEEDED = "succeeded"      # 执行完了，验证过了（还没被人采纳）
    REVIEWING = "reviewing"      # 等独立复核
    ITERATING = "iterating"      # 复核没过，改一版重来
    APPLIED = "applied"          # 采纳
    DISCARDED = "discarded"      # 放弃（人不要了，不是失败）
    FAILED = "failed"            # 失败
    INTERRUPTED = "interrupted"  # 中断（进程没了，状态未知）
    STOPPED = "stopped"          # 人主动叫停
    ARCHIVED = "archived"        # 归档，不再参与调度


# 允许的迁移。**白名单，不是黑名单** —— 没写在这里的迁移一律拒绝。
#
# 几条刻意的"不允许"：
#   - 任何状态都不能直接回 created（能回去就等于能重放）
#   - failed 不能直接进 running（必须经过 queued，让调度器重新看一遍依赖）
#   - applied / archived 是终态，出不去（已采纳的任务再改就是另一件事了）
#   - interrupted 只能去 queued 或 archived，且必须由人确认（CA-10）
#   - succeeded 不能直接进 applied：必须经过 reviewing，
#     否则"采纳"就退化成"执行成功自动生效"
TASK_TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.CREATED:     frozenset({TaskState.QUEUED, TaskState.DISCARDED}),
    TaskState.QUEUED:      frozenset({TaskState.RUNNING, TaskState.STOPPED,
                                      TaskState.DISCARDED}),
    TaskState.RUNNING:     frozenset({TaskState.SUCCEEDED, TaskState.FAILED,
                                      TaskState.INTERRUPTED, TaskState.STOPPED}),
    TaskState.SUCCEEDED:   frozenset({TaskState.REVIEWING, TaskState.ARCHIVED}),
    TaskState.REVIEWING:   frozenset({TaskState.APPLIED, TaskState.ITERATING,
                                      TaskState.DISCARDED, TaskState.FAILED}),
    TaskState.ITERATING:   frozenset({TaskState.QUEUED, TaskState.FAILED,
                                      TaskState.DISCARDED, TaskState.STOPPED}),
    TaskState.INTERRUPTED: frozenset({TaskState.QUEUED, TaskState.ARCHIVED}),
    TaskState.FAILED:      frozenset({TaskState.QUEUED, TaskState.ARCHIVED}),
    TaskState.STOPPED:     frozenset({TaskState.QUEUED, TaskState.ARCHIVED}),
    TaskState.DISCARDED:   frozenset({TaskState.ARCHIVED}),
    TaskState.APPLIED:     frozenset({TaskState.ARCHIVED}),
    TaskState.ARCHIVED:    frozenset(),
}


def terminal_states() -> frozenset[TaskState]:
    """没有出边的状态。归档之后不再参与任何调度。"""
    return frozenset(s for s, nxt in TASK_TRANSITIONS.items() if not nxt)


def can_transition(old: TaskState, new: TaskState) -> bool:
    """纯函数，不写任何东西。真正的拒绝与审计在 C 阶段的 TaskManager 里。

    现在就把它写成可调用的，是为了让"状态机长什么样"这件事有唯一的、
    可测试的答案 —— 而不是等编排器写出来时，白名单散落在 if/elif 里。
    """
    return new in TASK_TRANSITIONS.get(old, frozenset())


@dataclass(frozen=True)
class TaskSpec:
    """任务描述。路由的输出从"一次决策"升级成"一个任务"（CA-02）。

    字段分三类，加字段时要先想清楚它属于哪一类：
        身份    task_id / call_id
        内容    kind / skill / submodel / args
        编排    depends_on / level_hint / session

    **call_id 属于任务，不属于"这一次尝试"。** CA-13 要求"同一任务重试
    不重复产生副作用"，那么重试之间必须共享同一个 id —— 如果每次重试
    生成新 id，幂等就无从谈起（检查点按 id 找，找不到就会再建一个）。
    """

    task_id: str
    kind: TaskKind = TaskKind.ACTION
    # 幂等键。**重试、崩溃恢复、检查点回滚都认它，全程不变。**
    #
    # 但注意它和 task_id 的关系不是一一对应：一个任务可以有多次 call_id
    # （迭代、重试、子调用），这里存的是**第一个** call_id，作为"这条任务
    # 是从哪次调用开始的"。要查"这个任务下所有调用"，走审计表的 task_id 列。
    call_id: str = ""
    # 父任务。空 = 顶层任务。串行 DAG 阶段用它连链，现在只存不用。
    parent_task_id: str = ""
    skill: str = ""                  # kind=action 时用
    submodel: str = ""               # kind=pipeline 时用（角色名，不是文件名）
    args: dict = field(default_factory=dict)
    # 参数的指纹（sha256 前 16 位）。**为什么存哈希也存原文**：
    # 哈希用来判"参数有没有变过"（比较便宜、也不怕日志里出现敏感值），
    # 原文用来重放和排查。两者用途不同，缺一个都会在后期补。
    params_hash: str = ""
    # 依赖的任务 id。串行 DAG 只要求"前一个跑完"；并行要等到 F 阶段。
    depends_on: tuple[str, ...] = ()
    # 权限预判。**只是提示，不是判定** —— 真正的判定在执行器里，
    # 编排器无权放行任何东西（CA-X3：父子 Agent 层级权限下放不采纳）。
    #
    # 但它可以**往上抬**：一个任务里只要有一处不可逆（`irreversible`），
    # 整条管道就按 L3 走。抬是收紧，不是放行，所以不违反上面那条。
    level_hint: int = -1
    # 这个任务里有没有"做了就回不去"的步骤（CA-09）。
    #
    # 为什么是任务级而不是步骤级：用户同意的是"把这批文件归档"，
    # 不是"第 3 步覆盖同名文件"。按步骤问，会在他还没看到全貌时
    # 就用掉一次确认；按任务问，他看到的是一句完整的意图。
    #
    # **它只影响档位，不改变执行**。写在这里是因为它必须入库 ——
    # 崩溃恢复（E 阶段）要能回答"上次那条跑到一半的任务，是不是不可逆的"，
    # 而那个问题只能从任务行里读出来。
    irreversible: bool = False
    session: str = ""
    created_at: str = ""

    def as_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "call_id": self.call_id,
            "parent_task_id": self.parent_task_id,
            "kind": self.kind.value,
            "skill": self.skill,
            "submodel": self.submodel,
            "args": dict(self.args),
            "params_hash": self.params_hash,
            "depends_on": list(self.depends_on),
            "level_hint": self.level_hint,
            "irreversible": self.irreversible,
            "session": self.session,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "TaskSpec":
        return cls(
            task_id=str(d.get("task_id", "")),
            kind=TaskKind(d.get("kind", "action")),
            call_id=str(d.get("call_id", "")),
            parent_task_id=str(d.get("parent_task_id", "")),
            skill=str(d.get("skill", "")),
            submodel=str(d.get("submodel", "")),
            args=dict(d.get("args") or {}),
            params_hash=str(d.get("params_hash", "")),
            depends_on=tuple(d.get("depends_on") or ()),
            level_hint=int(d.get("level_hint", -1)),
            irreversible=bool(d.get("irreversible", False)),
            session=str(d.get("session", "")),
            created_at=str(d.get("created_at", "")),
        )
