"""一条 WebSocket 连接上的 Jarvis 会话。

传输在 ws.py（只懂字节），业务在 brain/executor（只懂指令）。
这个文件是两者之间的接线，并且**把"执行一条指令"收敛成一个函数** ——
HTTP 的 /api/command 和 WS 的 {"type":"command"} 走的是同一条路径。
不这么做的话，两条路各自演化，迟早出现"网页上能跑、WS 上跑不了"这种分叉。

消息协议（客户端 → 服务端）：

    {"type":"command", "text":"...", "id":"c1"}     执行一条指令
    {"type":"confirm", "token":"...", "allow":true} 回应确认弹窗
    {"type":"subscribe", "since":12}                从 seq 12 之后补发事件
    {"type":"ping"}                                 探活
    {"type":"voice", "action":"ptt_down"}           语音控制（见 _voice）
    <binary>                                        16k/mono/int16le PCM 块

二进制帧**只走语音**。它和文本帧共用一条连接，所以顺序天然有序 ——
不需要另开一条 WS，也就不需要为"两条连接谁先到"写同步逻辑。
前端按 30ms 一块推，服务端 `RemoteRecorder` 负责重新切块对齐。

    可选字段（都收，都不影响老客户端）：
        msg_id     这条消息的 id（不写就用 id）
        metadata   自由扩展位，原样带回在 result 帧里
        call_id    只在 command 上有意义：重试时把上一次的带回来，
                   幂等表据此认出"同一次调用"，不会把动作做第二遍

服务端 → 客户端：

    事件帧   直接是 Event.to_dict()：{kind, turn_id, seq, ts, msg_id, reply_to, metadata, data}
             带 kind 的帧就是事件，跟下面的控制帧不会混。
    控制帧   {"type":"hello", ...}     连上先发一条，带上当前 seq
             {"type":"result", ...}    某条指令的结果（带原样回传的 id）
             {"type":"error", ...}
             {"type":"pong"}
             {"type":"resync", ...}    缺口太大，历史里补不齐了

为什么事件帧不再包一层 {"type":"event","event":{...}}：
Event.to_dict() 已经是线上格式，再包一层等于同一条消息有两套形状，
前端要写两处解析。用"有没有 type 字段"区分事件与控制帧，一条规则管到底。

三个预留字段（需求 item 8）：msg_id / reply_to / metadata。
    msg_id    这条消息的 id。服务端发的每一条都有（ws_1、ws_2……），
              客户端拿它去重 —— 补发（subscribe / 断线重连）会把同一条
              事件再发一次，只靠 seq 判重的话，"补发"和"真的又发生了一次"
              在界面上长得一模一样。
    reply_to  在回应客户端哪一条消息。**原来只有 result 帧带 id**，
              而 id 是客户端自己起的名字；现在统一成 reply_to，
              客户端不必再猜"这个 error 是哪条指令的"。
    metadata  自由扩展位，**不定义结构**。客户端传的 metadata 原样带回
              在 result 帧里 —— 那是客户端自己的事，服务端只负责别弄丢。

客户端的 `id` 字段照旧认（老前端不改也能跑）：有 msg_id 就用 msg_id，
没有就用 id。两个都收，是因为"改名"这件事不该成为一次破坏性变更。
"""

from __future__ import annotations

import json
import queue
import threading
import time
from typing import Any

from .. import __version__
from ..actions import REGISTRY
from ..core.executor import NeedsConfirmation
from .snapshot import build as build_snapshot
from ..core.policy import Risk

HEARTBEAT_HINT = 20

# 哪些事件会改变"现在是什么样"。只有这些才值得重发一次快照 ——
# 一条 `audit` 事件说明"又记了一笔账"，但它不改变任何一个域的状态，
# 为它推一次几十 KB 的快照纯属浪费。
STATE_KINDS = ("task", "voice", "inference", "memory", "confirm",
               "degrade", "auth", "orchestr", "checkpoint")

# 两次快照之间最少隔多久。执行一条指令会产生十几条事件，
# 每条都推快照的话，客户端在 200ms 里会收到十几帧几乎一样的 30KB JSON ——
# 不是带宽问题，是主线程会被 JSON.parse 和重渲染占满，界面反而卡住。
STATE_MIN_GAP = 0.4

# 待确认的存活时间。前端拿它画 L2 弹窗顶部那条倒计时进度条 ——
# 倒计时必须来自服务端真实 TTL，前端自己编一个 60 秒，
# 用户在 61 秒时点"允许"就会拿到"确认已过期"，而进度条看起来还剩一大截。
PENDING_TTL = 300


# ---------------------------------------------------------------- 共用执行路径

def _need_confirm(state, nc: NeedsConfirmation) -> dict:
    """把一次"要用户点头"变成可以直接发出去的帧。

    HTTP 与 WS 共用，`run_command` 和 `run_confirm` 也共用 ——
    计划里第 3 步要确认时，`run_confirm` 会再抛一次 NeedsConfirmation，
    返回的帧必须和第一次长得一模一样，否则前端就得写两套解析。
    """
    tok = state.put_pending({"request": nc.request, "action": nc.action,
                             "args": nc.params, "risk": nc.risk.value,
                             "call_id": nc.call_id, "level": int(nc.level),
                             "task_id": nc.task_id})
    return {"kind": "need_confirm", "token": tok, "confirm": nc.as_dict(),
            "call_id": nc.call_id, "task_id": nc.task_id,
            "ttl": PENDING_TTL,
            "source": "plan", "text": f"需要你确认：{nc.summary}"}


def _need_plan(state, turn) -> dict:
    """把一份多步计划变成确认帧。**复用 need_confirm 的通道** ——
    前端不需要认识第三种卡片，token / 超时 / 允许拒绝全是现成的。"""
    plan = turn.plan or {}
    steps = plan.get("steps") or []
    level = int(plan.get("level", 2))
    tok = state.put_pending({"kind": "plan", "request": turn.text,
                             "steps": steps, "call_id": turn.call_id,
                             "level": level})
    return {
        "kind": "need_confirm", "token": tok,
        "confirm": {
            "action": "计划",
            "summary": f"分 {len(steps)} 步执行；任何一步失败，后面的都会停下。",
            "level": level,
            "steps": steps,
            "args": {},
            # 计划级确认等价于对计划里每个 L2 动作点一次"本会话允许"。
            # 把它显式置真，前端才会把这句话写在按钮旁边 ——
            # 用户有权知道这次点头覆盖了多大范围。
            "session_allowable": True,
        },
        "call_id": turn.call_id, "task_id": "",
        "ttl": PENDING_TTL, "source": "plan", "text": turn.text,
    }


def run_command(state, text: str, *, call_id: str = "") -> dict:
    """执行一条指令，返回可以直接 JSON 化的结果。

    HTTP 与 WS 共用。返回值有两种形状：
        {"kind":"report"/"chat"/..., ...}          正常一轮
        {"kind":"need_confirm", "token":..., ...}  要用户点头

    确认不走阻塞等待：把待办存进 state.pending，回一个 token，
    前端弹窗答复后再带着 token 调回来。这样服务端的线程不会被一个
    没人理的弹窗占住。

    `call_id` 可选（需求 item 1）。不传就由 Brain 生成一个新的。
    **传了就是"重试同一次调用"** —— 幂等表按它判重，于是网络断线重发、
    用户手抖连点两下、前端自动重试，都不会让同一个动作做第二遍。
    前端现在还没传，所以这条链在 UI 上暂时不会触发；留参数是为了
    等它要传的时候不必再改一次接口。

    **全程持 state.cmd_lock**：Brain 不是线程安全的（它会写记忆、写审计、
    改执行上下文），而 HTTP 是多线程的、每个 WS 连接还有自己的指令工。
    只靠"每个连接内串行"挡不住两个标签页同时下指令。
    """
    text = (text or "").strip()
    if not text:
        raise ValueError("指令为空")
    with state.cmd_lock:
        try:
            turn = state.brain.handle(text, call_id=call_id)
        except NeedsConfirmation as nc:
            # call_id 存进待办里，用户点"允许"时原样带回来 ——
            # 否则确认之后的那次执行在审计里会是一条没有来历的新记录。
            # task_id 同理：不带的话，一次任务在时间线上会断成两截。
            return _need_confirm(state, nc)
    if turn.kind == "need_plan":
        # 多步计划：**先给用户看，不执行。** 一个 5 步计划里错一步，
        # 用户看到的是"前四步都成了、第五步炸了"，而前四步已经动过他的文件。
        return _need_plan(state, turn)
    return turn.as_dict()


def run_confirm(state, token: str, allow: bool, session: bool = False) -> dict | None:
    """回应用户的确认。token 过期/不存在返回 None。

    `session=True` 表示用户点的是"本会话允许"：除了这次放行，
    还要把同类 L2 记进会话免检名单。**L3 会忽略这个参数** ——
    前端不给 L3 这个选项，但后端不能靠前端守规矩。
    """
    with state.cmd_lock:
        info = state.pop_pending(str(token or ""))
        if not info:
            return None

        # ---- 多步计划：整批执行，或者整批取消
        if info.get("kind") == "plan":
            steps = info.get("steps") or []
            if allow and session:
                # 计划级"本会话允许"：只对计划里**出现过的**动作生效，
                # 而且 `allow_for_session` 对 destructive 直接忽略 ——
                # 一次计划确认不该把删除变成长期免检。
                for st in steps:
                    spec = REGISTRY.get(str(st.get("skill") or ""))
                    if spec is None:
                        continue
                    try:
                        state.policy.allow_for_session(spec.name, spec.risk)
                    except Exception:
                        pass
            try:
                turn = state.brain.run_plan(steps, bool(allow),
                                            call_id=str(info.get("call_id") or ""))
            except NeedsConfirmation as nc:
                # 计划里有不可逆步骤：整批确认过了，但那一步仍要单独问。
                return _need_confirm(state, nc)
            return turn.as_dict()

        if allow and session:
            # 按**生效档位**记免检，而不是按声明风险 —— 配置把 read_file 抬到 L2
            # 之后，用户点"本会话允许"要能真的对它生效。L3 仍然被忽略。
            try:
                from ..core.levels import Level
                lv = Level(int(info.get("level", 0)))
                if lv == Level.L2:
                    state.policy.allow_for_session_level(info["action"], lv)
                else:
                    state.policy.allow_for_session(info["action"], Risk(info["risk"]))
            except (KeyError, ValueError, TypeError):
                pass
        try:
            turn = state.brain.confirm(info["request"], info["action"],
                                       info["args"], bool(allow),
                                       call_id=str(info.get("call_id") or ""),
                                       task_id=str(info.get("task_id") or ""))
        except NeedsConfirmation as nc:
            # 这一条属于某个计划，而计划里后面还有要确认的步骤 ——
            # 不接住的话，HTTP 层会把它当成 500 抛出去，用户看到的是
            # "服务出错"，而实际只是"还有一步要你点头"。
            return _need_confirm(state, nc)
    return turn.as_dict()


# ---------------------------------------------------------------- 连接会话

class Channel:
    """把 EventBus 接到一条 WS 连接上，并把收到的消息转成动作。

    线程：
        事件泵   订阅 EventBus，把事件推给客户端
        指令工   串行执行客户端发来的 command / confirm
    两条线程是分开的：指令可能跑几十秒（等模型），期间心跳和别的推送不能停。
    指令串行也是刻意的 —— Brain 不是线程安全的，而且并发执行两条写文件的指令
    本身就不该发生。
    """

    def __init__(self, conn, state, since: int = 0, label: str = "") -> None:
        self.conn = conn
        self.state = state
        self.label = label
        self.since = max(0, int(since or 0))
        self.last_sent = self.since
        self._cmd_q: queue.Queue = queue.Queue(maxsize=8)
        self._bus_q: queue.Queue | None = None
        self._stopped = threading.Event()
        self._threads: list[threading.Thread] = []
        self.replayed = 0
        # 控制帧的编号（msg_id）。**每条连接自己数**，不是全局 ——
        # 全局编号会让两条连接的消息交错，"ws_1" 出现在两处，
        # 客户端按它去重就会把别人的消息当成自己的。
        self._msg_seq = 0
        # 快照节流：上次发快照的时刻 + "欠一次"的标记。
        # 被节流掉的那次不丢，等事件泵空转时补上 —— 直接丢掉的话，
        # 一次密集执行结束后界面会停在倒数第二个状态。
        self._state_ts = 0.0
        self._state_due = False

    # -------------------------------------------------------------- 控制帧
    def _frame(self, kind: str, *, reply_to: str = "",
               metadata: dict | None = None, **fields: Any) -> dict:
        """造一条控制帧，把三个预留字段补齐。

        为什么统一走这个函数而不是各处手写 dict：预留字段一旦有一个地方
        忘了填，客户端就会遇到"有时有、有时没有"的帧 —— 那种不一致
        比字段不存在更难查，因为它只在某些消息类型上复现。
        """
        self._msg_seq += 1
        out = {"type": kind, "msg_id": f"ws_{self._msg_seq}",
               "reply_to": reply_to, "metadata": dict(metadata or {})}
        out.update(fields)
        return out

    def _send_state(self) -> None:
        """推一帧完整快照。

        **不做增量补丁。** 补丁要维护"第几版"，一旦版本错位就是永久错位，
        而全量只有几十 KB。省这点带宽换来一个只在特定时序下复现的 bug，
        不划算。
        """
        try:
            snap = build_snapshot(self.state)
        except Exception as e:
            # 快照构造失败不能让这条连接死掉 —— 事件流还在工作，
            # 前端至少还能靠事件推进。明说一声，别让它以为"没状态就是没状态"。
            self.conn.send_json(self._frame(
                "error", scope="state",
                message=f"状态快照构造失败：{type(e).__name__}: {e}"))
            return
        self._state_ts = time.time()
        self._state_due = False
        self.conn.send_json(self._frame("state", data=snap))

    def _maybe_state(self, kind: str) -> None:
        """事件之后按需推快照。节流，但不丢。"""
        if not any(kind.startswith(k) for k in STATE_KINDS):
            return
        if time.time() - self._state_ts < STATE_MIN_GAP:
            self._state_due = True
            return
        self._send_state()

    # -------------------------------------------------------------- 生命周期
    def start(self) -> None:
        # 顺序很重要：**先订阅再补发**。
        # 反过来会有窗口期：补发完、订阅前发布的事件谁都不管，直接丢。
        self._bus_q = self.state.bus.subscribe()
        oldest, latest = self.state.bus.bounds()
        self.conn.send_json(self._frame(
            "hello",
            version=__version__,
            seq=latest,
            since=self.since,
            heartbeat_s=HEARTBEAT_HINT,
        ))
        # 连上先给一帧"现在是什么样"。**在补发历史之前** ——
        # 前端拿到骨架就能先把界面画出来，之后的历史事件只是填充细节。
        # 反过来（先补发几百条事件再给快照）会让界面空白几秒，
        # 而这正是用户刚打开它、最想立刻看到东西的时刻。
        self._send_state()
        # since 不能超过服务端当前的 seq。超过意味着客户端和服务端不是同一段历史
        # （最典型：服务重启过，seq 从 0 重新数，而客户端还记着上次的 42）。
        # 不夹的话 last_sent=42 比之后每一条事件的 seq 都大，事件泵会把它们
        # 全部当成"已经发过"而丢掉 —— 界面看起来就是"连上了，但永远不动"。
        # 这时候补发没有意义（补的也是另一段历史的编号），明说一声让客户端重置。
        if self.since > latest:
            self.conn.send_json(self._frame(
                "resync",
                **{"from": self.since, "to": latest, "oldest": oldest,
                   "reason": "since 超出服务端进度（服务重启过？）"},
            ))
            self.since = latest
        self.last_sent = self.since
        self._replay(self.since)

        for name, fn in (("pump", self._pump), ("work", self._work)):
            t = threading.Thread(target=fn, name=f"ws-{name}-{self.label}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        if self._stopped.is_set():
            return
        self._stopped.set()
        if self._bus_q is not None:
            self.state.bus.unsubscribe(self._bus_q)
            self._bus_q = None
        try:
            self._cmd_q.put_nowait(None)
        except queue.Full:
            pass

    # -------------------------------------------------------------- 事件推送
    def _replay(self, since: int, *, live: bool = False) -> None:
        """补发 `since` 之后的事件。

        `live=True` 表示这条连接本来就是活的（只是中间漏了序号），
        `live=False` 是刚连上 / 重新 subscribe。
        """
        events = self.state.bus.since(since)
        if not events:
            return
        oldest, _ = self.state.bus.bounds()
        # 缺口补不齐时明说。客户端据此知道"你漏了东西"，可以重拉历史，
        # 而不是以为界面上的状态是完整的。
        if events[0].seq > since + 1:
            self.conn.send_json(self._frame(
                "resync",
                **{"from": since, "to": events[0].seq, "oldest": oldest}))
        from ..contracts import EventKind
        for ev in events:
            # 确认单是**一次性的实时提示**：新连上的界面补发历史里的旧确认单，
            # 只会弹出一个早已过期/已处理的弹窗（token 不在 pending 里，
            # 点允许只会得到"确认已过期"）。新界面要看的是当前快照。
            # 活连接漏号补发时照发 —— 那张确认单可能真的还挂着。
            if getattr(ev, "kind", None) == EventKind.CONFIRM and not live:
                continue
            self._send_event(ev)

    def _send_event(self, ev) -> None:
        self.conn.send_json(ev.to_dict())
        # 用 max：subscribe 可能带着更旧的 since 回来，不能把进度往回拨
        self.last_sent = max(self.last_sent, ev.seq)
        self.replayed += 1
        # 这条事件有没有改变"现在是什么样"。改了就推快照（受节流约束）。
        # 用 .value 取协议里的 kind 字符串：EventKind 是 (str, Enum)，
        # 直接 str() 得到的是 "EventKind.VOICE"，STATE_KINDS 一条都对不上 ——
        # 症状是"事件照推、快照永远不推"，界面状态全靠 HTTP 轮询才动。
        kind = getattr(ev, "kind", "") or ""
        self._maybe_state(str(getattr(kind, "value", kind) or ""))

    def _pump(self) -> None:
        q = self._bus_q
        while not self._stopped.is_set() and q is not None:
            try:
                ev = q.get(timeout=0.25)
            except queue.Empty:
                # 空转的时候把欠着的那次快照补上。
                # 不补的话，一次密集执行结束后界面会停在倒数第二个状态 ——
                # 因为最后那几条事件全被节流挡掉了。
                if self._state_due:
                    self._send_state()
                continue
            if ev.seq <= self.last_sent:
                continue
            if ev.seq > self.last_sent + 1:
                # 队列满过，中间漏了。历史里还有就补，没有就靠 _replay 发 resync。
                self._replay(self.last_sent, live=True)
            if ev.seq > self.last_sent:
                self._send_event(ev)

    # -------------------------------------------------------------- 收消息
    def handle(self, text: str) -> None:
        """在 WS 读线程里调用，必须快速返回 —— 慢活儿丢给指令工。"""
        try:
            msg = json.loads(text)
        except (ValueError, TypeError):
            return self._err("消息不是合法 JSON")
        if not isinstance(msg, dict):
            return self._err("消息必须是 JSON 对象")

        kind = str(msg.get("type") or "")
        # 客户端消息的 id：新字段 msg_id 优先，老的 id 兜底。
        # 两个都认是刻意的 —— 改名不该让老前端突然收不到 reply_to。
        mid = msg.get("msg_id")
        if mid in (None, ""):
            mid = msg.get("id")
        mid = "" if mid is None else str(mid)

        if kind == "ping":
            self.conn.send_json(self._frame("pong", reply_to=mid, t=time.time()))
            return
        if kind == "subscribe":
            try:
                since = int(msg.get("since") or 0)
            except (TypeError, ValueError):
                return self._err("since 必须是整数", mid)
            self._replay(max(0, since))
            return
        if kind in ("command", "confirm"):
            # 把 mid 和 metadata 一起塞进队列：指令工在另一条线程里，
            # 拿不到这里解析出来的值。让它在队列里跟着消息走，
            # 比让它回头再解析一遍 JSON 更不容易错。
            msg["_reply_to"] = mid
            try:
                self._cmd_q.put_nowait(msg)
            except queue.Full:
                return self._err("上一条指令还在执行，请稍后", mid)
            return
        if kind == "voice":
            self._voice(str(msg.get("action") or ""), msg, mid)
            return
        return self._err(f"未知消息类型：{kind or '空'}", mid)

    # -------------------------------------------------------------- 语音
    def handle_binary(self, data: bytes) -> None:
        """二进制帧 = 一段 PCM。**在读线程里被调用，必须极快返回。**

        `feed()` 只做"int16 → float32 → 切块 → 入队"，是纯内存操作
        （30ms 的块 = 480 个样本，微秒级）。识别在语音管道自己的线程里跑，
        所以这里不需要再往队列里丢一层。
        """
        v = getattr(self.state, "voice", None)
        if v is None or not data:
            return
        v.feed(data)

    def _voice(self, action: str, msg: dict, mid: str) -> None:
        """语音控制。

        **和 /api/voice/* 走同一套方法**，不另写一份 —— 两条路径各自演化
        的结果一定是"网页上能说话、WS 上不行"（这个坑在 command 上踩过）。
        差别只有一处：HTTP 每次都要带完整参数，WS 可以只发一个动作。
        """
        v = getattr(self.state, "voice", None)
        if v is None:
            return self._err("语音未启用（config.toml 的 [voice] enabled）", mid)

        if action == "ptt_down":
            v.ptt_down()
            out: dict = {"ok": True, "state": v.state}
        elif action == "ptt_up":
            v.ptt_up()
            out = {"ok": True, "state": v.state}
        elif action == "start":
            out = dict(v.start())
        elif action == "stop":
            v.stop()
            out = {"ok": True, "state": v.state}
        elif action == "barge_in":
            v.barge_in()
            out = {"ok": True, "state": v.state}
        elif action == "mode":
            out = {"ok": True, "mode": v.set_mode(str(msg.get("mode") or ""))}
        elif action == "tts":
            out = {"ok": True, "tts": v.set_tts(bool(msg.get("on")))}
        elif action == "say":
            out = {"ok": v.say(str(msg.get("text") or ""))}
        elif action == "state":
            out = {"ok": True, "state": v.snapshot()}
        else:
            return self._err(f"未知语音动作：{action or '空'}", mid)

        # 回一帧确认。**前端需要它**：按下按钮到灯变亮之间如果有 200ms
        # 没有回应，用户会以为没按到，于是再按一次（于是变成 ptt_up）。
        self.conn.send_json(self._frame("voice_ack", reply_to=mid,
                                        action=action, **out))

    def _work(self) -> None:
        while not self._stopped.is_set():
            try:
                msg = self._cmd_q.get(timeout=0.5)
            except queue.Empty:
                continue
            if msg is None:
                return
            reply_to = str(msg.get("_reply_to") or "")
            meta = msg.get("metadata")
            meta = dict(meta) if isinstance(meta, dict) else {}
            try:
                if msg.get("type") == "command":
                    out = run_command(self.state, str(msg.get("text") or ""),
                                      call_id=str(msg.get("call_id") or ""))
                else:
                    out = run_confirm(self.state, str(msg.get("token") or ""),
                                      bool(msg.get("allow")),
                                      bool(msg.get("session")))
                    if out is None:
                        self._err("确认已过期，请重新下达指令", reply_to)
                        continue
                self.conn.send_json(self._frame(
                    "result", reply_to=reply_to, metadata=meta,
                    # id 保留一份：老前端只认它。两份指向同一个值，
                    # 不会出现"两个 id 不一样该信哪个"的问题。
                    id=reply_to or None, turn=out))
            except ValueError as e:
                self._err(str(e), reply_to)
            except Exception as e:                      # 单条指令失败不该断连接
                self._err(f"{type(e).__name__}: {e}", reply_to)

    def _err(self, message: str, mid: Any = None) -> None:
        self.conn.send_json(self._frame(
            "error", reply_to="" if mid is None else str(mid), message=message,
            # id 保留：老前端只认这个字段。
            id=mid))

    # -------------------------------------------------------------- 元信息
    def stats(self) -> dict:
        return {
            "label": self.label,
            "since": self.since,
            "last_sent": self.last_sent,
            "sent_events": self.replayed,
            "pending_commands": self._cmd_q.qsize(),
            "alive": not self._stopped.is_set(),
        }
