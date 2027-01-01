"""本地 HTTP 服务：桌面软件的"后端"。

安全约束（v0.3 起强化）：
1. 只监听 127.0.0.1，外部网络不可达；
2. **没有静态令牌**。所有敏感接口都要求"已解锁的会话"，
   会话由密码/人脸/声纹现场换取，存在服务端内存里，进程重启即失效；
3. 未解锁时，除了认证与状态查询，任何 /api 都返回 401 ——
   连"读一眼审计日志"都不行。
4. 确认动作不阻塞线程：前端弹窗答复后，带着答复重新执行一次。
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from ..actions import REGISTRY
from ..actions import files as _files  # noqa: F401  触发注册
from ..actions import shell as _shell  # noqa: F401
from ..actions import system as _system  # noqa: F401
from ..actions import web as _web  # noqa: F401
from .. import __version__
from ..brain import Brain
from ..config import Config
from ..contracts import EventBus
from ..contracts import TaskState
from ..core import AuditLog, AuditRecord, Executor, Policy, Risk, RiskReviewer
from ..core.audit import now_iso
from ..core.checkpoint import CheckpointStore
from ..core.degrade import ACK_PHRASE, Degrader
from ..core.flags import ALIASES, KNOWN, Flags
from ..core.idempotency import IdempotencyStore
from ..core.lessons import LessonStore
from ..core.levels import LevelPolicy
from ..core.orchestrator import TaskManager
from ..core.tasks import TaskStore
from ..inference.backends import BackendError
from ..llm.planner import Planner
from ..inference.gateway import make_gateway
from ..llm.client import LLMClient
from ..llm.router import Router
from ..memory import Memory
from ..memory.distill import Distiller
from ..security import Gate, Vault
from . import ws
from ..net import LoopbackServer
from .channel import Channel, run_command, run_confirm, PENDING_TTL
from .snapshot import build as build_snapshot

UI_DIR = Path(__file__).resolve().parent.parent / "ui"

# 界面静态资源的 MIME 白名单。键是扩展名，值是 Content-Type。
# 只放界面真用得上的：样式、脚本、图标、字体。没有 .html —— 首页只有
# 一个，走 `/` 那条专门的路径，否则 /ui/index.html 就成了第二个入口。
_STATIC_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
}


# 统一主舞台：v0.35 S1.5 起只有一页 index.html（Digital Life OS）。
# 三种空间由前端按 URL 决定：
#   /             → 生命空间（默认首屏）
#   /life         → 显形空间（同一页，纯生命体 + 汇报卡）
#   /presence     → 显形空间
#   ?space=...    → 显式指定 life / presence / steward
# 不再有独立的 life.html 演示页（"演示页能看、主界面不能干"的双轨已拆除）。
_STAGE_PATHS = ("/", "/index.html", "/life", "/life.html", "/presence", "/presence.html")


def page_for(path: str, qs: dict) -> str | None:
    """页面路由 → ui/ 下的文件名；不是页面就返回 None。

    所有入口（/、/life、/presence）都走同一个主舞台 index.html；
    空间切换在前端完成（stage.js），服务端不再区分"演示页 / 主界面"。
    抽成模块级函数是为了能单测。
    """
    if path in _STAGE_PATHS:
        return "index.html"
    return None


def static_path(rel: str) -> Path | None:
    """把 `/ui/` 之后的相对路径解析成一个真实文件；不合法就返回 None。

    **允许子目录**：Three.js 的 build/ 和 examples/jsm/ 是分层的，全塞进
    一个扁平目录不现实。安全边界靠 `resolve()` + `relative_to()`：
    `..`、绝对路径、指向外部的软链接在这一步全部被拦掉，比"削掉目录
    只取文件名"更安全也更好用。

    抽成模块级函数是为了能单测 —— 这是安全相关的一行，不该只靠手点。
    """
    ext = Path(rel).suffix.lower()
    if ext not in _STATIC_TYPES:
        return None
    try:
        base = UI_DIR.resolve()
        fp = (base / rel).resolve()
        fp.relative_to(base)          # 越界直接抛 ValueError
    except (OSError, ValueError):
        return None
    return fp if fp.is_file() else None


# 不需要解锁就能访问的接口（只读、无副作用）
# /api/ball/state 在这里，因为**桌面球是另一个进程**：它没有浏览器会话，
# 拿不到 X-Jarvis-Session，而它又必须在门禁页也亮着 —— 否则锁屏之后
# 桌面上那颗球就是个灰的、点了没反应的死球。它暴露的信息只有
# "六档里的哪一档"和"主窗口在不在"，不含任何内容。
PUBLIC_GET = {"/api/auth/status", "/api/ball/state"}
PUBLIC_POST = {"/api/auth/setup", "/api/auth/unlock", "/api/ball/ping"}

# 球只有这六档，和 index.html 的 `#ball[data-state]` 一一对应。
# 界面自报的状态落不进这个集合就按 idle 处理 —— 宁可显示"就绪"，
# 也不要让球卡在一个不存在的状态里，那会看起来像卡死。
BALL_STATES = frozenset({"idle", "listen", "talk", "think", "confirm", "degraded"})

# 哪些状态可以被"人工确认重来"（CA-10）。
#
#   interrupted  进程没了，不知道做到哪了 —— 这个入口存在的**唯一理由**
#   failed       试过了、不行 —— 改完环境再试一次是合理的
#   stopped      人主动叫停 —— "其实还是做吧"也是合理的
#
# **刻意不含 created**：它一次都没跑过，没有"再做一遍"可言。放它进来，
# 用户看到"重来"按钮会以为这条任务曾经失败过，而它只是在排队。
# 也不含 succeeded / applied —— 那两类要重做是"另一个任务"，不是恢复。
REQUEUE_FROM = frozenset({"interrupted", "failed", "stopped"})

# 主界面多久没心跳就算"关掉了"。
# 界面每 2s 报一次，6s 是三个周期 —— 容忍一次丢包 + 一次卡顿，
# 又不至于让用户关掉窗口后还盯着一个球发呆十几秒。
UI_ALIVE_WINDOW = 6.0
# 窗口最小化 / 切到后台时，浏览器会把定时器压到 1 次/分钟。
# 这时候还按 6s 判死，球就会在用户只是最小化了窗口时冒出来 ——
# 那不是"关掉了"，是"收起来了"，球不该抢戏。
UI_ALIVE_HIDDEN = 95.0
# 界面说了"我要关了"之后，先别急着信。
# 刷新页面也会走 pagehide，信得太快就会每次刷新都在桌面上闪一下球。
UI_GONE_GRACE = 1.5


@dataclass
class AppState:
    root: Path
    cfg: Config
    policy: Policy
    audit: AuditLog
    memory: Memory
    executor: Executor
    # 不叫 models 了：它可能是一个本地 ModelManager，也可能是一条通往
    # Inference 进程的 HTTP 通道。名字叫 models 会让人以为模型就在这个进程里，
    # 而 D-2 恰恰要求 Core 不加载模型。
    inference: object
    brain: Brain
    vault: Vault
    gate: Gate
    # 降级态。挂在 state 上而不是只放在 Executor 里，是因为界面要读它、
    # 恢复接口要改它 —— 只藏在执行管线内部的话，用户没法知道"为什么它不动了"。
    degrader: Degrader = field(default_factory=Degrader)
    # 任务表（CA-04）。**现在没有任何东西往里写** —— 编排器到 C 阶段才出现。
    # 提前挂上是为了两件事：/api/state 能看到它在（空表也是一种状态），
    # 以及 C 阶段接手时不用改 AppState 的形状。
    tasks: Any = None
    # 功能开关（CA-14）。**全关 = A 阶段的老行为。**
    flags: Flags = field(default_factory=Flags)
    # 文件写检查点（CA-08）。None = 没启用，或者库建不起来 ——
    # 两种情况的对外表现一样：文件动作只剩一次性 undo，不能按任务回滚。
    checkpoints: Any = None
    # 编排经验库（CA-07）。**v0.24 只建表，没有任何写入方** ——
    # 挂在这里是为了 /api/state 能说出"表已就绪、0 条"，
    # 而不是等 F 阶段写进去之后才发现库路径不对。
    lessons: Any = None
    # 记忆提纯（C3）。**装上了不等于会跑** —— 它自己的 enabled 决定。
    # 挂在这里是为了两件事：/api/state 能报"提纯跑了几次、写了多少条"，
    # 以及 WS 快照能把它画进记忆域。
    distiller: Any = None
    # 语音（D 阶段）。None = 没装（没装 sounddevice / 没配 ASR 模型）。
    # 快照里 voice.available 会如实说 false，前端据此把麦克风按钮置灰，
    # 而不是让用户点了没反应。
    voice: Any = None
    bus: EventBus = field(default_factory=EventBus)
    pending: dict = field(default_factory=dict)
    started_at: float = field(default_factory=time.time)
    audit_check: dict | None = None
    # 活跃的 WS 会话。留着是为了两件事：/api/state 能看到几条连接在推事件，
    # 以及退出时能把它们一个个关掉（否则进程会等这些线程）。
    channels: set = field(default_factory=set)
    # 执行指令的全局锁。**跨连接**，不是每条连接一把 ——
    # Brain / Executor / 审计文件都不是线程安全的，两个标签页同时下指令
    # 就是两个线程并发跑 run_command。每个 Channel 有自己的指令工队列，
    # 那只保证了"同一条连接内串行"，跨连接还得靠这把锁。
    cmd_lock: Any = field(default_factory=threading.Lock)
    # 主界面最近一次心跳的时刻，以及它自报的球状态。
    # 球是独立进程，没法直接问浏览器"你还开着吗、你在干嘛"，
    # 只能让界面自己报上来。
    ui_seen: float = 0.0
    ui_state: str = "idle"
    # 最后一次心跳说的是"窗口在后台"。后台时定时器被压到 1 次/分，
    # 判死的窗口要放宽，否则最小化就等于关掉了。
    ui_hidden: bool = False
    # 界面主动说的"我要关了"（pagehide 里发的 beacon）。
    ui_gone_ts: float = 0.0

    # ---------------------------------------------------------- 桌面球
    def ui_alive(self) -> bool:
        """主窗口还开着吗。

        三种情况要分清，混在一起就会出错：
          关掉窗口   → 球该出来（这是球存在的理由）
          最小化     → 球不该出来（窗口还在，只是收起来了）
          刷新页面   → 球不该闪（pagehide 也走这条，但下一秒就有新心跳）
        """
        now = time.time()
        if self.ui_gone_ts:
            if now - self.ui_gone_ts < UI_GONE_GRACE:
                return True                  # 可能只是刷新，先当它还开着
            if self.ui_gone_ts > self.ui_seen:
                return False                 # 说关了，之后再没有新心跳
        window = UI_ALIVE_HIDDEN if self.ui_hidden else UI_ALIVE_WINDOW
        return (now - self.ui_seen) < window

    def ball_state(self) -> str:
        """桌面球此刻该显示哪一档。

        主界面开着 → 用界面自报的：只有它知道自己在聆听/思考/等确认。
        主界面关了 → 退回服务端**看得见的事实**：有东西卡着等确认就是
        confirm，否则 idle。**不能拿界面最后一次报的 think 一直转下去** ——
        关掉窗口那一刻的思考早就结束了，球还亮着就是在骗人。
        """
        if self.ui_alive():
            return self.ui_state
        self._gc_pending()
        return "confirm" if self.pending else "idle"

    def ball_seen(self, state: str = "idle", *, hidden: bool = False,
                  gone: bool = False) -> None:
        """收一次界面的心跳。

        `gone` 和 `hidden` 是两件不同的事：gone 是"我要关了"，
        hidden 是"我只是被最小化了"。前者要球出来，后者不要。
        """
        if gone:
            self.ui_gone_ts = time.time()
            return
        self.ui_seen = time.time()
        self.ui_hidden = bool(hidden)
        self.ui_state = state if state in BALL_STATES else "idle"

    # ---------------------------------------------------------- 待确认
    def put_pending(self, info: dict) -> str:
        self._gc_pending()
        import secrets
        tok = secrets.token_urlsafe(12)
        self.pending[tok] = {"info": info, "ts": time.time()}
        return tok

    def pop_pending(self, tok: str) -> dict | None:
        self._gc_pending()
        item = self.pending.pop(tok, None)
        return item["info"] if item else None

    def _gc_pending(self) -> None:
        now = time.time()
        for k in [k for k, v in self.pending.items() if now - v["ts"] > PENDING_TTL]:
            self.pending.pop(k, None)


def _idempotency(data_dir: Path) -> IdempotencyStore | None:
    """建幂等记录库（需求 item 2）。

    **建不起来就不装。** 幂等表不是执行路径上的东西：没有它，执行器退化成
    "每次都执行"—— 那正是加这个功能之前的行为。为了它让整个服务起不来，
    等于把"防重复"排在"能用"前面，顺序反了。
    """
    try:
        return IdempotencyStore(data_dir / "idempotency.db")
    except Exception as e:
        print(f"  [警告] 幂等记录不可用：{type(e).__name__}: {e}")
        return None


def _checkpoint(data_dir: Path) -> CheckpointStore | None:
    """建文件写检查点库（CA-08）。

    **建不起来就不装**，理由和幂等表一模一样：检查点不是执行路径上的东西，
    没有它，文件动作退化成"只剩一次性 undo"—— 那正是加这个功能之前的行为。
    为了它让整个服务起不来，等于把"能后悔"排在"能用"前面。
    """
    try:
        return CheckpointStore(data_dir / "checkpoints.db",
                               data_dir / "checkpoints")
    except Exception as e:
        print(f"  [警告] 检查点库不可用：{type(e).__name__}: {e}")
        return None


def _flags_diff(audit, flags: Flags) -> dict:
    """和上一次启动记下的开关比，返回变了的项。

    只翻最近 200 条：开关记录是启动时写的，200 条足够跨过几十次重启。
    翻整本审计在长时间运行的机器上是几万行的读，而这件事发生在启动路径上 ——
    为了一个提示让启动慢下来，不值。

    **旧键名要归一化再比。** 上一版记的 extra 里是 `orchestrator`，
    这一版读的是 `orchestrator_enabled`；不归一化的话，升级完第一次启动
    会报"四项全都变了"，而用户一个字都没改。
    """
    prev = None
    try:
        for rec in reversed(audit.tail(200)):
            if rec.get("action") == "features":
                prev = (rec.get("extra") or {}).get("flags")
                break
    except Exception:
        return {}          # 审计读不了就当作"没有可比的上一次"，不影响启动
    if not isinstance(prev, dict):
        return {}
    old = {}
    for k, v in prev.items():
        key = ALIASES.get(str(k), str(k))
        if key in KNOWN:
            old[key] = bool(v)
    out = {}
    for k, v in flags.as_dict().items():
        if old.get(k) != v:
            out[k] = {"from": old.get(k), "to": v}
    return out


def build_state(root: Path, cfg: Config, gateway=None) -> AppState:
    """装配一个 Core。

    `gateway` 决定模型在哪：不传就是单进程（本地 ModelManager），
    传了 RemoteGateway 就是分离模式。Core 自己不关心这件事 ——
    它只经 `gateway.engine` 拿到契约 B 的 Engine。
    """
    data_dir = cfg.paths.data
    data_dir.mkdir(parents=True, exist_ok=True)

    pol = cfg.policy
    policy = Policy(
        app_whitelist=pol.get("app_whitelist", []),
        dir_whitelist=[str(Path(d).expanduser()) for d in pol.get("dir_whitelist", [])],
        auto_confirm_medium=bool(pol.get("auto_confirm_medium", False)),
        # 层级覆盖 + 时间段。配置里没写这一段时是一个空策略，
        # 行为和以前完全一致 —— 这是"加了功能但老配置不受影响"的写法。
        levels=LevelPolicy.from_config(pol.get("levels")),
    )
    reviewer = RiskReviewer(
        policy,
        command_whitelist=pol.get("command_whitelist") or None,
    )

    # 沙箱限额。放在建 Executor 之前，因为 run_command 是第一条命令就可能用上。
    sb_cfg = cfg.raw.get("sandbox") or {}
    _shell.configure_sandbox(sb_cfg)

    dg = cfg.raw.get("degrade") or {}
    degrader = Degrader(
        threshold=max(1, int(dg.get("threshold", 5))),
        window_s=float(dg.get("window_s", 600)),
        cooldown_s=float(dg.get("cooldown_s", 30)),
    )

    audit = AuditLog(data_dir / "audit.jsonl")
    # 功能开关（CA-14）要在建执行器**之前**读出来 —— 它决定装不装检查点。
    # 早先它在建完 Brain 之后，那时所有可选件都还是硬编码的，顺序无所谓；
    # 现在它成了装配的输入，位置就必须提前。
    flags = Flags.from_config(cfg.raw.get("features"))

    # 检查点只在开关打开时才建库。关着的时候连文件都不产生 ——
    # "开关关着"和"这个模块不存在"必须是同一件事，否则用户会看到一个
    # 空数据库，然后合理地问"这东西为什么没记任何东西"。
    checkpoints = _checkpoint(data_dir) if flags.on("checkpoint_enabled") else None
    if flags.on("checkpoint_enabled") and checkpoints is None:
        print("  [警告] 检查点已开启，但库建不起来 —— 文件动作只剩一次性 undo")

    mem_cfg = cfg.raw.get("memory") or {}
    memory = Memory(
        data_dir / "memory.db",
        default_retention=str(mem_cfg.get("default_retention", "1m")),
        manual_retention=str(mem_cfg.get("manual_retention", "1y")),
        # C1 检索参数。写在这里而不是写死在代码里：权重是要调的，
        # 调一次改一次代码，最后就没人调了。
        retrieval=mem_cfg.get("retrieval") or {},
    )
    executor = Executor(policy, audit, data_dir, reviewer=reviewer, degrader=degrader,
                        idempotency=_idempotency(data_dir), checkpoint=checkpoints)
    inference = gateway or make_gateway(cfg)

    # 角色名写错要看得见（v0.24）。**不阻断启动** —— 一个拼错的角色
    # （`extarct`）不会报任何错，只会安静地多出一个没人查的角色，
    # 表现是"我明明配了提纯模型，为什么它不用"，而配置看起来完全正常。
    # 只读状态，不加载模型：`status()` 只扫目录和读注册表。
    try:
        for bad in ((inference.status() or {}).get("unknown_roles") or []):
            print(f"  [提示] 模型 {bad.get('model')} 声明了未知角色 "
                  f"{bad.get('role')!r}（合法值见 contracts.KNOWN_ROLES）")
    except Exception:
        pass

    # 任务表（CA-04）。建表、开 WAL。**谁往里写取决于编排器开没开** ——
    # 关着的时候 Brain 自己记一笔（只写不读），开着的时候由 TaskManager 推状态机。
    # 放在 Brain 之前建，是为了让它作为构造参数传进去，而不是建完再挂上去。
    try:
        tasks = TaskStore(data_dir / "tasks.db")
    except Exception as e:
        # 建不起来不该让整个服务挂掉：任务表不是执行路径上的东西，
        # 它空着也能跑。但要在日志里留一句，否则会变成"界面上一片空白"。
        print(f"  [警告] 任务表不可用：{type(e).__name__}: {e}")
        tasks = None

    # 功能开关（CA-14）在上面已经取好了 —— 它现在决定三件事：
    # 装不装检查点、装不装编排器、装不装规划器。这里只负责记账。

    # 编排经验库（CA-07）。**独立库文件，不是 memory.db 里多一张表** ——
    # 隔离靠结构而不是靠"清理代码记得别碰它"。v0.24 只建表，没有任何写入方。
    # 建不起来不影响任何东西（没有代码读它），但要说一声。
    lessons = None
    try:
        lessons = LessonStore(data_dir / "lessons.db")
    except Exception as e:
        print(f"  [警告] 编排经验库不可用：{type(e).__name__}: {e}")

    # 编排器（C 阶段）。**装不装看开关**，装上了也不改变"默认关"的行为 ——
    # 关着的时候 Brain 根本不会调它。
    orchestrator = None
    if flags.on("orchestrator_enabled") and tasks is not None:
        try:
            # 并发（F 阶段）。**默认关**，而且要求编排器也开着 ——
            # 没有编排器就没有"一批任务"，并发无从谈起。
            # 并发度从 [orchestrator] workers 读，缺省 2。
            #
            # 为什么默认是 2 而不是 4/8：这些任务多半在等磁盘和等用户，
            # 不在等 CPU。开到 2 覆盖了"两件互不相干的事一起做"，
            # 再往上，出事时"是哪两条撞的"会变成一道组合题。
            orch_cfg = cfg.raw.get("orchestrator") or {}
            workers = int(orch_cfg.get("workers", 2) or 2)
            concurrent = flags.on("concurrent_enabled")
            if concurrent and not flags.on("dag_enabled"):
                # 并发要按依赖排，DAG 关着就不知道谁和谁有依赖 ——
                # 那不是"少一个优化"，是"可能先跑下游再跑上游"。
                # 所以并发**隐含要求 DAG**：DAG 关着时并发自动不生效。
                print("  [提示] concurrent_enabled 已开但 dag_enabled 关着 ——"
                      " 并发需要依赖图，已按串行处理")
                concurrent = False
            orchestrator = TaskManager(tasks, executor, concurrent=concurrent,
                                       workers=workers)
            # 启动时把上次没收尾的 running 标成 interrupted。**不重做** ——
            # interrupted 的意思是"不知道它做到哪了"，要不要重来是人的决定。
            n = orchestrator.reap_stale()
            if n:
                print(f"  [提示] {n} 个任务上次没收尾，已标成 interrupted（不会自动重做）")
            if concurrent:
                print(f"  [编排] 并发已开：最多同时 {workers} 条互不冲突的任务")
        except Exception as e:
            print(f"  [警告] 编排器不可用：{type(e).__name__}: {e}")
            orchestrator = None
    elif flags.on("orchestrator_enabled"):
        print("  [警告] 编排器已开启，但任务表不可用 —— 退回直接调用")

    client = None
    llm_cfg = cfg.llm
    try:
        client = LLMClient(
            base_url=llm_cfg.get("base_url", "http://127.0.0.1:1234/v1"),
            model=llm_cfg.get("model", "qwen3-8b"),
            allow_remote=bool(llm_cfg.get("allow_remote", False)),
        )
    except ValueError:
        client = None

    use_llm = bool(cfg.router.get("use_llm", True))
    # 核心只认 Engine，不认 ModelManager / RemoteGateway ——
    # 换后端、换进程模型，改的是适配器，不是 Brain
    engine = inference.engine
    bus = EventBus()
    # Router 的 generate 位置传参、空串表示"没拿到"，这里把契约的 str 折回 None
    router = Router(client, use_llm=use_llm,
                    generate=lambda msgs, n=512: (engine.complete(msgs, max_tokens=n) or None))
    # 规划层（C 阶段的规划侧）。**它依赖编排器**：拆出来的多步计划
    # 没有编排器就没人执行，所以编排器没装的时候也不装它。
    planner = None
    if orchestrator is not None and flags.on("planner_enabled"):
        planner = Planner(
            generate=lambda msgs, n=800: (engine.complete(msgs, max_tokens=n) or None))

    # 记忆提纯（C3）。**它不需要开关** —— 提纯失败不影响任何主流程，
    # 而"要不要提纯"这件事用户没法判断（他不知道提纯做了什么），
    # 给一个没人会关的开关只是多一行配置。想关就改 min_input。
    #
    # 拿 extract 引擎：没配这个角色时 `engine_for` 返回 NullEngine，
    # Distiller 会发现它提不出东西，自动退回规则提取。
    # 这里再兜一层 try —— 网关整个挂掉时不该让服务起不来。
    distiller = None
    extract_engine = None
    try:
        # **惰性句柄，不是 engine_for。** 后者"没装就装"，在启动路径上
        # 调它等于每次开机都加载一遍 4.7GB 模型 —— 哪怕今天只打字。
        # 惰性句柄要等到第一次真的提纯才去池里取。
        lazy = getattr(inference, "lazy_engine_for", None)
        extract_engine = lazy("extract") if lazy else inference.engine_for("extract")
    except Exception as e:
        print(f"  [提示] extract 引擎不可用（{type(e).__name__}），提纯走规则提取")
        extract_engine = None
    try:
        _mcfg = cfg.raw.get("memory") or {}
        distiller = Distiller(memory, extract_engine,
                              min_input=int(_mcfg.get("distill_min_chars", 12) or 12),
                              # 默认 False：只留结论，不留原话
                              keep_raw=bool(_mcfg.get("distill_keep_raw", False)))
    except Exception as e:
        print(f"  [警告] 提纯管道不可用：{type(e).__name__}: {e}")
        distiller = None

    brain = Brain(router, executor, memory, engine, bus=bus, tasks=tasks,
                  orchestrator=orchestrator, flags=flags, planner=planner,
                  distiller=distiller)

    # 语音（D 阶段）。**默认关**，关着的时候 st.voice 是 None ——
    # 快照里 voice.available 报 false，界面把麦克风置灰，
    # 和"这个功能还没做"的表现完全一样。
    #
    # `on_text` 这里先不绑：它要调 run_command，而 run_command 需要
    # 完整的 AppState（里面有 cmd_lock、pending、brain）。在 serve() 里绑。
    voice = None
    if cfg.voice.enabled:
        try:
            from ..audio.asr import Asr
            from ..audio.kws import KwsSpotter, WakeWord
            from ..audio.pipeline import VoicePipeline
            from ..audio.tts import Speaker

            _asr = Asr(cfg.voice.asr_model or None, threads=cfg.voice.threads)
            _tts = Speaker(rate=cfg.voice.tts_rate, volume=cfg.voice.tts_volume)
            _wake = WakeWord(list(cfg.voice.wake_words) or None,
                             enabled=cfg.voice.wake)
            # 离线唤醒。**模型不在就当没配** —— 构造出来的对象 ready=False，
            # 管道会自己落回文本匹配，语音不会因此变成"叫不应"。
            _kws = KwsSpotter(
                cfg.voice.kws_model, cfg.voice.kws_keywords,
                threshold=cfg.voice.kws_threshold, score=cfg.voice.kws_score,
                threads=cfg.voice.threads, enabled=cfg.voice.kws,
            )
            voice = VoicePipeline(
                bus=bus, asr=_asr, tts=_tts,
                mode=cfg.voice.mode, tts_enabled=cfg.voice.tts,
                device=None if cfg.voice.device < 0 else cfg.voice.device,
                source=cfg.voice.source, wake=_wake, kws=_kws,
            )
            # 三件事分别报，因为修法完全不同：
            # 模型没找到 → 下模型；依赖没装 → pip；TTS 没声音 → 查系统语音
            print(f"  [语音] ASR：{_asr.kind or '未找到模型'}"
                  f"{'' if _asr.files_ok else '（' + str(cfg.voice.asr_model or '未配置') + '）'}")
            print(f"  [语音] TTS：{_tts.backend or '无可用引擎'}"
                  f"{(' / ' + _tts.voice_name) if _tts.voice_name else ''}")
            # KWS 单独报一行：它决定"喊一声就亮"还是"说完才亮"，
            # 而这个差别用户能直接感觉到，出问题时也该一眼看到原因
            if cfg.voice.kws:
                _kws.load()
                _snap = _kws.snapshot()
                print(f"  [语音] 离线唤醒：{_snap['state']}"
                      f"{'（' + _snap['why'] + '）' if _snap['why'] else ''}"
                      f"{' · ' + str(_snap['keywords']) + ' 个词' if _snap['ready'] else ''}")
            print(f"  [语音] 采集：{cfg.voice.source} · 模式：{cfg.voice.mode}"
                  f"{' · 唤醒词：' + '/'.join(_wake.primary) if _wake.enabled else ''}")
        except Exception as e:
            print(f"  [警告] 语音不可用：{type(e).__name__}: {e}")
            voice = None

    vault = Vault(data_dir)
    gate = Gate(vault, ttl=cfg.security.session_ttl_s)

    # 启动时校验一次审计链。断了就记住结论，让 /api/state 能看到 ——
    # 悄悄失败等于没有这层保护。
    audit_check = None
    if bool((cfg.raw.get("audit") or {}).get("verify_on_start", True)):
        audit_check = audit.verify()
        if not audit_check.get("ok"):
            print(f"  [警告] 审计链校验未通过：{audit_check.get('detail')}")

    # 功能开关（CA-14）。启动时把状态写进审计 ——
    # 事后查"这次为什么行为和上次不一样"，第一个要看的就是它。
    # （flags 本身在上面就取好了，这里只负责记账。）
    # 需求 item 9 的"开关变更写审计"。**不热切换，所以"变更"只能发生在重启时** ——
    # 也就是说：和上一次启动记下的那份比。
    #
    # 为什么不能只记"当前是什么"：审计里连着两条 `features` 记录，
    # 一条全关一条全开，人得自己逐项比对才能看出"这次到底改了什么"。
    # 把差异算出来写进 extra，是让记录自己回答那个问题。
    changed = _flags_diff(audit, flags)
    detail = f"功能开关：{flags.fallback_note()}"
    if changed:
        detail += "；本次变更：" + "、".join(
            f"{k} {v['from']}→{v['to']}" for k, v in changed.items())
    # 和 degrade.recover / forget_fact / memory_cleanup 用同一套写法：
    # 这不是"执行了一个动作"，是"把一件事记下来了"，所以 exec_ok/verify_ok
    # 都是 True。用 unverified 的话界面上每次启动都会挂一个黄点，
    # 而那看起来像"上次出了问题"。
    audit.write(AuditRecord(
        ts=now_iso(), request="启动", action="features", args={},
        risk=Risk.SAFE.value, status="verified",
        exec_ok=True, verify_ok=True, duration_ms=0,
        detail=detail,
        extra={"flags": flags.as_dict(), "unknown": list(flags.unknown),
               "legacy": list(flags.legacy), "changed": changed,
               "kind": "config"},
    ))
    if flags.unknown:
        print(f"  [警告] [features] 里有不认识的开关：{', '.join(flags.unknown)}")
    if flags.legacy:
        print(f"  [提示] [features] 里的旧键名仍生效，建议改成 *_enabled："
              f"{', '.join(flags.legacy)}")
    if changed:
        print("  [开关] 自上次启动有变更：" + "、".join(
            f"{k} {v['from']}→{v['to']}" for k, v in changed.items()))

    return AppState(root=root, cfg=cfg, policy=policy, audit=audit, memory=memory,
                    executor=executor, inference=inference, brain=brain,
                    vault=vault, gate=gate, degrader=degrader,
                    bus=bus, audit_check=audit_check,
                    tasks=tasks, flags=flags, checkpoints=checkpoints,
                    lessons=lessons, distiller=distiller, voice=voice)


class JarvisHandler(BaseHTTPRequestHandler):
    server_version = f"Jarvis/{__version__}"
    state: AppState  # 由 serve() 注入

    # ------------------------------------------------------------- 基础设施
    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"))

    def _static(self, rel: str) -> None:
        """界面静态资源（/ui/*.css、/ui/*.js、/ui/vendor/**）。

        路径合法性交给 `static_path()`（含越界拦截，见那里的注释）。
        这里只负责读文件、定 MIME。

        不缓存（no-store）：本地应用没有 CDN 回源问题，而"改了 CSS 刷新
        看不到效果"是开发时最浪费时间的一类问题。
        """
        fp = static_path(rel)
        if fp is None:
            self._err("not found", 404)
            return
        try:
            body = fp.read_bytes()
        except OSError:
            self._err("not found", 404)
            return
        self._send(200, body, _STATIC_TYPES[fp.suffix.lower()])

    def _err(self, msg: str, code: int = 400, **extra):
        payload = {"error": msg}
        payload.update(extra)
        self._json(payload, code)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        if n > 32 * 1024 * 1024:
            return {}
        try:
            data = json.loads(self.rfile.read(n).decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    # ------------------------------------------------------------- 会话
    def _session(self) -> str | None:
        """当前请求的会话令牌。

        HTTP 走请求头。**WebSocket 只能走 query**：浏览器的
        `new WebSocket()` 不接受自定义请求头，所以 /ws 上多认一个 `?s=`。

        只在 /ws 上认 —— 其他接口继续只读请求头，这样令牌不会出现在
        日志、Referer 和历史记录里。少一个入口，就少一处泄露面。
        """
        tok = self.headers.get("X-Jarvis-Session")
        if tok:
            return tok
        u = urlparse(self.path)
        if u.path == "/ws":
            v = parse_qs(u.query).get("s")
            if v:
                return v[0]
        return None

    def _unlocked(self) -> bool:
        if not self.state.cfg.security.require_auth:
            return True
        return self.state.gate.check(self._session())

    def _need_auth(self, path: str = "") -> bool:
        """返回 True 表示已经发过 401，调用方应立即 return。

        `PUBLIC_GET` 里的接口直接放行。传空字符串（WS 升级那条路）就是
        一律要鉴权 —— WebSocket 能推的是聊天内容和事件，那个不能公开。
        """
        if path in PUBLIC_GET or self._unlocked():
            return False
        self._err("未解锁", 401, need_unlock=True)
        return True

    # ------------------------------------------------------------- GET
    def do_GET(self):
        u = urlparse(self.path)
        path, qs = u.path, parse_qs(u.query)

        page = page_for(path, qs)
        if page:
            # 统一主舞台（生命空间 / 显形空间 / 管家空间都在这一页里切换）
            html = (UI_DIR / page).read_text(encoding="utf-8")
            self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path.startswith("/ui/"):
            self._static(path[4:])
            return
        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        if path == "/ws":
            return self._do_ws(qs)
        if not path.startswith("/api/"):
            self._err("not found", 404)
            return

        if path == "/api/auth/status":
            self._json(self._auth_status())
            return

        if self._need_auth(path):
            return

        st = self.state
        if path == "/api/ball/state":
            # 桌面球每秒问一次。回得越少越好 —— 它是 24fps 画波纹的进程，
            # 别让 JSON 序列化抢它的帧。
            self._json({"state": st.ball_state(), "app_alive": st.ui_alive()})
        elif path == "/api/state":
            self._json({
                "version": __version__,
                "backend": st.inference.status(),
                # 进程模型与推理服务可达性。界面据此区分三种状态：
                # 就绪 / 加载中 / 离线 —— 只报"未加载"会把"服务挂了"
                # 和"模型还没选"混成一件事。
                "inference": st.inference.endpoint(),
                "actions": [
                    {"name": s.name, "signature": s.signature(),
                     "risk": s.risk.value, "desc": s.desc}
                    for s in REGISTRY.values()
                ],
                "facts_count": len(st.memory.all_facts()),
                "audit_count": st.audit.count(),
                "audit_verify": st.audit_check,
                "data_dir": str(st.cfg.paths.data),
                "session": st.gate.session_info(self._session()),
                "auth": st.vault.status(),
                "require_auth": st.cfg.security.require_auth,
                "auth_policy": st.vault.policy,
                "auth_factors": st.vault.enabled_factors(),
                "policy": {
                    "auto_confirm_medium": st.policy.auto_confirm_medium,
                    "apps": sorted(st.policy.app_whitelist),
                    "dirs": [str(d) for d in st.policy.dir_whitelist],
                    # 本会话已免检的 L2 动作。界面上要看得见 ——
                    # 用户点过"本会话允许"之后，得有个地方能确认它记住了什么，
                    # 否则"我到底放行了什么"只能靠记忆。
                    "session_allow": sorted(st.policy.session_allow),
                    # 层级覆盖清单。用户写了什么配置，得能在界面上查回来。
                    "levels": st.policy.levels.describe(),
                },
                # 降级态。界面右上角要挂橙标，安全页要能恢复。
                "degrade": st.degrader.snapshot(),
                # 任务表（CA-04）。C 阶段之前它一直是 0/0 —— 显示出来不是
                # 为了好看，是为了让"编排器还没开"这件事可见，而不是让用户
                # 猜"为什么它不会自己干活"。
                "tasks": st.tasks.stats() if st.tasks is not None else None,
                # 编排器（C 阶段）。**只报"有没有在动"**，不报进度百分比 ——
                # 串行调度里没有有意义的百分比，硬造一个只会让人盯着它看。
                "orchestrator": (
                    st.brain.orchestrator.describe()
                    if getattr(st.brain, "orchestrator", None) is not None
                    else {"enabled": False, "note": "未启用（[features] orchestrator_enabled）"}),
                # 功能开关（CA-14）。关着的时候界面要说清"现在走的是老路径"，
                # 否则用户会以为编排器在工作，只是没效果。
                "features": {
                    "flags": st.flags.as_dict(),
                    "list": st.flags.describe(),
                    "note": st.flags.fallback_note(),
                    "unknown": list(st.flags.unknown),
                    # 用了旧键名的，单独一栏。和 unknown 分开：混在一起的话，
                    # "拼错了"和"只是过时了"分不出来，而前者是真问题。
                    "legacy": list(st.flags.legacy),
                },
                # 幂等记录（需求 item 2）。**显示条数不是显示功能**：
                # 它是"有多少次调用被记成做过了"。为 0 说明一次成功执行都还没有，
                # 不说明幂等没生效 —— 界面不能让人把这两件事看混。
                "idempotency": (
                    st.executor.idempotency.stats()
                    if getattr(st.executor, "idempotency", None) is not None
                    else None),
                # 检查点（CA-08）。**要报"有多少条还没回滚"**，不只报总数 ——
                # 总数只说明"记录过多少"，用户真正想知道的是"我现在能撤几次"。
                "checkpoint": (
                    {**st.checkpoints.stats(),
                     "recent": st.checkpoints.recent_tasks(5)}
                    if getattr(st, "checkpoints", None) is not None
                    else None),
                # 编排经验库（CA-07）。**只报条数** —— 它现在永远是 0，
                # 报出来是为了证明"库真的建出来了"，而不是等 F 阶段写入时
                # 才发现路径不对、权限不对、表不存在。
                "lessons": (
                    st.lessons.stats()
                    if getattr(st, "lessons", None) is not None
                    else None),
                "sandbox": _shell.sandbox_limits(st.cfg.raw.get("sandbox") or {}).as_dict(),
                # 六域快照（v0.26）。**和 WS 的 `state` 帧同一份数据、同一个函数** ——
                # 两条路如果各拼一份，迟早出现"刷新页面后状态和刚连上时不一样"。
                # 加键不破坏老前端：它不认 `snap` 就继续读上面那些老字段。
                "snap": build_snapshot(st),
                "uptime_s": int(time.time() - st.started_at),
                # WS 有没有真的连上，是"客户端能不能收到推送"的唯一证据。
                # 界面上的状态灯如果只看 HTTP 通不通，会一直显示绿色，骗人。
                "ws": {
                    "channels": len(st.channels),
                    "bus": st.bus.stats(),
                    "sessions": [c.stats() for c in list(st.channels)],
                },
            })
        elif path == "/api/tasks":
            # 只读。**没有写接口** —— 建任务、改状态都走编排器（C 阶段），
            # 界面不许直接把一个任务推到 applied。开一个写接口，等于把
            # 状态机的白名单绕过去了。
            if st.tasks is None:
                self._json({"tasks": [], "available": False,
                            "note": "任务表未启用（data/tasks.db 建不起来）"})
                return
            cid = (qs.get("call_id") or [""])[0]
            if cid:
                # 按 call_id 回放：任务行 + 每一次迁移，按发生顺序
                self._json({"call_id": cid, "chain": st.tasks.replay(cid)})
                return
            raw_state = (qs.get("state") or [""])[0].strip()
            state = None
            if raw_state:
                try:
                    state = TaskState(raw_state)
                except ValueError:
                    self._json({"error": f"未知状态：{raw_state}", "tasks": []})
                    return
            try:
                limit = max(1, min(int((qs.get("n") or ["20"])[0]), 200))
            except ValueError:
                limit = 20
            self._json({"tasks": st.tasks.list(state, limit=limit),
                        "stats": st.tasks.stats(), "available": True})
        elif path == "/api/checkpoints":
            # 只读。**回滚不在这里** —— 它是 POST /api/rollback，
            # 因为它会动文件。一个 GET 顺手把文件改回去，等于让浏览器
            # 预取、爬虫、甚至一个 <img src> 都能触发回滚。
            if st.checkpoints is None:
                self._json({"records": [], "recent": [], "available": False,
                            "note": "检查点未启用（[features] checkpoint_enabled）"})
                return
            tid = (qs.get("task_id") or [""])[0].strip()
            if tid:
                self._json({"task_id": tid,
                            "records": st.checkpoints.for_task(tid),
                            "available": True})
                return
            try:
                n = max(1, min(int((qs.get("n") or ["10"])[0]), 50))
            except ValueError:
                n = 10
            self._json({"recent": st.checkpoints.recent_tasks(n),
                        "stats": st.checkpoints.stats(), "available": True})
        elif path == "/api/audit":
            n = int((qs.get("n") or ["20"])[0])
            cid = (qs.get("call_id") or [""])[0]
            if cid:
                # 按 call_id 取这一次调用的全部记录 —— "意图 → 判定 → 执行 → 结果"
                # 串成一条线，界面点一下就能看到完整链路。
                recs = st.audit.by_call(cid)
                self._json({"call_id": cid, "records": recs, "chain": len(recs)})
                return
            out = {"records": st.audit.tail(max(1, min(n, 200)))}
            if (qs.get("verify") or [""])[0] in ("1", "true", "yes"):
                out["verify"] = st.audit.verify()
            self._json(out)
        elif path == "/api/facts":
            # ranked = 按权重排（置顶 > 手动权重 > 提及次数），all = 原始字典序
            # q 存在时走混合检索（C1）：带 score 和 why，能回答"为什么它记得这个"
            q = (qs.get("q") or [""])[0].strip()
            out = {"facts": st.memory.all_facts(),
                   "ranked": st.memory.ranked_facts()}
            # 星海的连线。**由后端算**，因为"关联"要读 events 表 ——
            # 让前端去猜"哪两颗星该连"只能靠坐标距离，那是随机的。
            try:
                out["links"] = st.memory.fact_links()
            except Exception as e:
                out["links"] = []
                out["links_error"] = f"{type(e).__name__}: {e}"
            if q:
                try:
                    out["hits"] = st.memory.search_hybrid(
                        q, limit=max(1, min(int((qs.get("n") or ["10"])[0]), 50)))
                except Exception as e:
                    out["hits"] = []
                    out["error"] = f"{type(e).__name__}: {e}"
                out["q"] = q
            self._json(out)
        elif path == "/api/history":
            n = int((qs.get("n") or ["30"])[0])
            turns = st.memory.recent_turns("ui", max(1, min(n, 200)))
            out = []
            for t in turns:
                meta = {}
                if t.get("meta"):
                    try:
                        meta = json.loads(t["meta"])
                    except Exception:
                        meta = {}
                out.append({"ts": t["ts"], "role": t["role"],
                            "content": t["content"], "meta": meta})
            self._json({"turns": out})
        elif path == "/api/models":
            self._json({"models": st.inference.scan(), "status": st.inference.status()})
        elif path == "/api/auth/attempts":
            # 读接口就该走 GET。之前只挂在 POST 上，客户端按语义发 GET 会拿到 404。
            n = int((qs.get("n") or ["30"])[0])
            self._json({"attempts": st.vault.recent_attempts(max(1, min(n, 200)))})
        elif path == "/api/auth/hardware":
            from ..security import face as face_mod
            from ..security import voice as voice_mod
            self._json({
                "face": face_mod.status(),
                "voice": {"mic_count": voice_mod.mic_count(),
                          "ready": voice_mod.mic_count() > 0},
            })
        else:
            self._err("not found", 404)

    # ------------------------------------------------------------- WebSocket
    def _do_ws(self, qs) -> None:
        """GET /ws 升级成 WebSocket。

        为什么在 do_GET 里就地接管连接：`http.server` 没有"连接生命周期"
        的钩子，升级之后这条连接就不该再走 HTTP 解析了。留在这个线程里
        一直跑到连接结束是最省事也最不容易出错的写法 —— ThreadingHTTPServer
        本来就是一条连接一个线程，`daemon_threads = True` 保证进程退出不卡住。
        """
        reason = ws.check_upgrade(self.headers)
        if reason:
            return self._err(reason, 400)
        if self._need_auth():
            return

        try:
            since = int((qs.get("since") or ["0"])[0] or 0)
        except (TypeError, ValueError):
            since = 0

        key = (self.headers.get("Sec-WebSocket-Key") or "").strip()
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", ws.accept_key(key))
        # 不声明 Sec-WebSocket-Extensions：不协商压缩，帧格式就永远是我们
        # 实现的那一种。permessage-deflate 要额外的解压状态机，收益不值。
        self.end_headers()
        try:
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return
        # 从这里开始这条连接归 WS，HTTP 层不能再碰它
        self.close_connection = True

        st = self.state
        conn = ws.WSConnection(
            self.rfile, self.wfile, sock=self.connection,
            # 升级那一刻可能已经有帧到了（客户端抢跑）。这些字节躺在
            # rfile 的缓冲区里，先捞出来交给解析器，否则第一条消息就丢了。
            preload=ws.drain_buffered(self.connection, self.rfile),
            label=f"{self.client_address[0]}:{self.client_address[1]}",
        )
        ch = Channel(conn, st, since=since, label=conn.label)
        conn.on_text = ch.handle
        # 二进制帧 = 语音 PCM。钩子挂在 Channel 上而不是 app 上：
        # 音频要落到**这条连接**对应的语音管道（将来一个连接一个会话时，
        # 挂全局就会串音）。
        conn.on_binary = ch.handle_binary
        conn.on_close = ch.stop
        st.channels.add(ch)
        ch.start()
        try:
            conn.run()
        finally:
            ch.stop()
            st.channels.discard(ch)

    def _auth_status(self) -> dict:
        st = self.state
        try:
            body = st.gate.status()
        except Exception as e:
            body = {"error": f"{type(e).__name__}: {e}"}
        body["unlocked"] = self._unlocked()
        body["require_auth"] = st.cfg.security.require_auth
        return body

    # ------------------------------------------------------------- POST
    def do_POST(self):
        path = urlparse(self.path).path
        st = self.state
        body = self._body()

        try:
            # ---- 公开接口
            if path == "/api/auth/setup":
                return self._do_setup(body)
            if path == "/api/auth/unlock":
                return self._do_unlock(body)
            if path == "/api/ball/ping":
                # 界面心跳。**必须公开**：门禁页也要报，否则一锁屏
                # 桌面球就以为主窗口关了，会在锁屏界面上弹出来。
                # 它能改的只有"球的颜色"和"在不在"，被伪造也无所谓。
                st.ball_seen(
                    str(body.get("state") or "idle"),
                    hidden=bool(body.get("hidden")),
                    gone=bool(body.get("gone")),
                )
                self._json({"ok": True, "state": st.ball_state()})
                return

            if path == "/api/window/drag":
                # 无边框窗口没有系统标题栏，拖动只能"把这次按下借给系统"。
                # 页面在顶栏按下鼠标时打这个口子；之后是 Windows 自己的
                # 拖动循环在跟鼠标，所以拖起来是原生的、不滞后。
                # **公开**：锁屏时窗口也得能拖，否则解锁页被挡住就动不了了。
                # 它能造成的后果只有"窗口跟着鼠标走"，不值得为它加门禁。
                from ..desktop import frame

                self._json({"ok": frame.begin_drag()})
                return

            if path == "/api/window/minimize":
                # 无边框之后系统不给最小化按钮了。窗口本来能收进任务栏，
                # 不能因为"没边框"就把这条路堵死。同样公开，理由同上。
                from ..desktop import frame

                self._json({"ok": frame.minimize()})
                return

            # ---- 语音（D 阶段）
            #
            # 这几个端点**不公开**，走下面的鉴权。理由：麦克风能把房间里的
            # 声音变成指令，那是比"改窗口大小"高得多的权限。锁屏状态下
            # 谁都能让麦克风开着听，等于装了个窃听器。
            if path.startswith("/api/voice/"):
                if st.voice is None:
                    self._json({"ok": False, "error": "语音未启用（[voice] enabled）"})
                    return
                act = path[len("/api/voice/"):]
                if act == "start":
                    self._json(st.voice.start())
                    return
                if act == "stop":
                    st.voice.stop()
                    self._json({"ok": True})
                    return
                if act == "ptt":
                    if bool(body.get("down")):
                        st.voice.ptt_down()
                    else:
                        st.voice.ptt_up()
                    self._json({"ok": True, "state": st.voice.state})
                    return
                if act == "say":
                    text = str(body.get("text") or "")
                    self._json({"ok": st.voice.say(text)})
                    return
                if act == "mode":
                    self._json({"ok": True, "mode": st.voice.set_mode(str(body.get("mode") or ""))})
                    return
                if act == "tts":
                    self._json({"ok": True, "tts": st.voice.set_tts(bool(body.get("on")))})
                    return
                if act == "barge":
                    st.voice.barge_in()
                    self._json({"ok": True})
                    return
                self._err(f"未知语音操作：{act}", 404)
                return

            # ---- 以下都需要已解锁
            if path != "/api/auth/status" and self._need_auth():
                return

            if path == "/api/auth/lock":
                n = st.gate.lock(body.get("all") and None or self._session())
                self._json({"ok": True, "locked": n})

            elif path == "/api/auth/password":
                old = str(body.get("old", ""))
                new = str(body.get("new", ""))
                st.vault.change_password(old, new)
                self._json({"ok": True})

            elif path == "/api/auth/policy":
                st.vault.set_policy(str(body.get("policy", "")))
                self._json({"ok": True, "status": st.gate.status()})

            elif path == "/api/auth/enroll":
                return self._do_enroll(body)

            elif path == "/api/auth/factor/delete":
                name = str(body.get("factor", ""))
                self._json({"ok": st.vault.remove_template(name),
                            "status": st.gate.status()})

            elif path == "/api/auth/attempts":
                self._json({"attempts": st.vault.recent_attempts(30)})

            elif path == "/api/degrade/recover":
                # 从降级态恢复。**三道条件缺一不可**：密码对、第二因子对、冷却已过。
                #
                # 第二因子为什么是"打一句确认短语"而不是生物识别：本机没有
                # 摄像头和麦克风，生物模板一个也录不进去。与其假装多因子，
                # 不如把退化路径明说 —— 打字这件事本身就在打断肌肉记忆，
                # 比一个可以闭眼点的按钮强。等硬件到位，这里换成 voice/face。
                pw = str(body.get("password", ""))
                ack = str(body.get("ack", "")).strip()
                # 门禁关着的时候不校验密码。理由不是"图方便"：门禁关了就等于
                # 任何能启动这个程序的人都能进来，此时再要求一个他可能根本没设过的
                # 密码，只会把用户永久锁在降级态外面 —— 安全性没增加，可用性归零。
                # 门禁一开，这条分支就自动回到"密码 + 第二因子"。
                need_pw = bool(st.cfg.security.require_auth) and st.vault.initialized
                pw_ok = st.vault.verify_password(pw) if need_pw else True
                ok, msg = st.degrader.recover(
                    password_ok=pw_ok,
                    factor="ack" if ack else "",
                    factor_ok=(ack == ACK_PHRASE),
                )
                if need_pw:
                    if ok:
                        st.vault.reset_failures()
                    else:
                        st.vault.record_failure()
                if ok:
                    st.audit.write(AuditRecord(
                        ts=now_iso(), request="恢复降级态", action="degrade.recover",
                        args={}, risk="medium", status="verified",
                        exec_ok=True, verify_ok=True,
                        detail="密码 + 确认短语，已恢复", duration_ms=0,
                        extra={"confirm": "prompt"},
                    ))
                self._json({"ok": ok, "message": msg,
                            "degrade": st.degrader.snapshot()})

            elif path == "/api/auth/verify":
                # L3 危险操作前的复核。**要求已有会话**（上面的 _need_auth 已挡），
                # 所以它不是"绕过门禁的第二个入口" —— 只是让已进门的人再证明一次是他本人。
                # 不发新会话：这里返回的 token 不存在，前端也不该拿它做什么。
                r = st.gate.reauth(str(body.get("password", "")))
                self._json(r)

            elif path == "/api/command":
                return self._do_command(body)

            elif path == "/api/confirm":
                tok = str(body.get("token", ""))
                allow = bool(body.get("allow", False))
                sess = bool(body.get("session", False))
                turn = run_confirm(st, tok, allow, sess)
                if turn is None:
                    return self._err("确认已过期，请重新下达指令")
                self._json(turn)

            elif path == "/api/facts":
                k = str(body.get("key", "")).strip()
                v = str(body.get("value", "")).strip()
                if not k or not v:
                    return self._err("键和值都不能为空")
                st.memory.remember(k, v)
                self._json({"ok": True, "facts": st.memory.all_facts()})

            elif path == "/api/facts/delete":
                k = str(body.get("key", "")).strip()
                ok = st.memory.forget(k)
                st.audit.write(AuditRecord(
                    ts=now_iso(), request="用户删除记忆", action="forget_fact",
                    args={"key": k}, risk="medium", status="verified" if ok else "rejected",
                    exec_ok=ok, verify_ok=ok,
                    detail="已删除" if ok else "该键不存在", duration_ms=0))
                self._json({"ok": ok})

            elif path == "/api/facts/pin":
                k = str(body.get("key", "")).strip()
                on = bool(body.get("on", True))
                self._json({"ok": st.memory.pin(k, on)})

            elif path == "/api/facts/weight":
                k = str(body.get("key", "")).strip()
                raw_w = body.get("weight")
                w = None if raw_w is None else float(raw_w)
                self._json({"ok": st.memory.set_weight(k, w)})

            elif path == "/api/facts/retention":
                k = str(body.get("key", "")).strip()
                tier = str(body.get("tier", "")).strip()
                try:
                    ok = st.memory.set_retention(k, tier)
                except ValueError as e:
                    return self._err(str(e))
                self._json({"ok": ok})

            elif path == "/api/memory/cleanup":
                dry = bool(body.get("dry_run", False))
                rep = st.memory.cleanup(
                    forgotten_dir=st.cfg.paths.data / "forgotten", dry_run=dry)
                if not dry:
                    st.audit.write(AuditRecord(
                        ts=now_iso(), request="记忆清理", action="memory_cleanup",
                        args={"dry_run": dry}, risk="safe", status="verified",
                        exec_ok=True, verify_ok=True,
                        detail=f"删除 {rep['deleted']} 条（超期 {len(rep['expired'])} / "
                               f"重复 {len(rep['duplicate'])}）",
                        duration_ms=0, extra={"report": {
                            "deleted": rep["deleted"],
                            "expired": len(rep["expired"]),
                            "duplicate": len(rep["duplicate"]),
                            "exported": rep["exported"],
                        }}))
                self._json(rep)

            elif path == "/api/undo":
                self._json({"message": st.executor.undo_last()})

            elif path == "/api/rollback":
                # 按任务回滚文件写（CA-08）。**必须有 task_id** ——
                # 空 task_id 会匹配到所有 task_id 为空的记录（比如老数据），
                # 那一次点击就可能把一堆不相关的文件恢复成旧样子。
                # 宁可报"缺少任务号"，也不要猜"你是不是想撤刚才那次"。
                tid = str(body.get("task_id", "")).strip()
                if not tid:
                    return self._err("缺少 task_id：回滚按任务进行，不接受「最近一次」这种说法")
                # include_children 默认 True：计划是"一个容器 + N 个子任务"，
                # 用户点的是容器的回滚，他要的是整份计划撤销，而不是只撤容器
                # 自己那一步（容器本来就不动文件，撤它等于什么都没做）。
                with_children = bool(body.get("include_children", True))
                out = st.executor.rollback(tid, include_children=with_children)
                out["task_id"] = tid
                self._json(out)

            elif path == "/api/tasks/requeue":
                # 任务级崩溃恢复（CA-10）的**人工入口**。
                #
                # `interrupted` 的含义是"不知道它做到哪了"。自动重来的话，
                # 有副作用的操作就做了两遍 —— 所以这一步只能由人发起，
                # 而且要求一个显式的 ack：这个接口一旦被前端"顺手重试"
                # 调用，整套"不自动重做"的设计就白写了。
                if st.tasks is None:
                    return self._err("任务表未启用")
                tid = str(body.get("task_id", "")).strip()
                if not tid:
                    return self._err("缺少 task_id")
                if not bool(body.get("ack", False)):
                    return self._err(
                        "重来一次会让这条任务里已经做过的部分再做一遍。"
                        "确认要重来请带上 ack=true")
                row = st.tasks.get(tid)
                if row is None:
                    return self._err(f"没有这个任务：{tid}")
                frm = str(row.get("state", ""))
                # **白名单，不是"状态机允许就放行"。** 状态机只回答
                # "这个迁移合不合法"，不回答"这个入口该不该做这个迁移" ——
                # created → queued 在状态机里是合法的（那是正常调度的第一步），
                # 但它不属于"重来"：这条任务一次都没跑过，没有"再做一遍"
                # 可言，从"重来"按钮走进去只会让人以为它曾经失败过。
                if frm not in REQUEUE_FROM:
                    return self._err(
                        f"{frm} 状态不需要重来（只有 "
                        f"{'/'.join(sorted(REQUEUE_FROM))} 才需要人工确认重来）")
                try:
                    # 走状态机白名单，不自己判断 —— 这里只负责"该不该"，
                    # "能不能"仍然由 contracts 里那张表说了算。
                    st.tasks.transition(tid, TaskState.QUEUED, "人工确认重来")
                except Exception as e:
                    return self._err(f"{frm} 不能重新排队：{e}")
                st.audit.write(AuditRecord(
                    ts=now_iso(), request="人工确认重来", action="task.requeue",
                    args={"task_id": tid, "from": frm}, risk=Risk.MEDIUM.value,
                    status="verified", exec_ok=True, verify_ok=True,
                    detail=f"任务从 {frm} 重新排队（可能重复执行已做过的部分）",
                    duration_ms=0,
                    extra={"kind": "task", "from": frm, "to": "queued"},
                    task_id=tid,
                ))
                self._json({"ok": True, "task_id": tid, "from": frm, "to": "queued"})

            elif path == "/api/model/load":
                try:
                    status = st.inference.load(body.get("path") or None)
                    self._json({"ok": True, "backend": status})
                except BackendError as e:
                    self._json({"ok": False, "error": str(e)}, 200)

            elif path == "/api/shutdown":
                # 桌面快捷方式用 pythonw 启动，没有控制台也就没有 Ctrl+C，
                # 所以退出口必须由界面提供。先回响应再停服，
                # 否则客户端拿到的是连接被重置。
                self._json({"ok": True})
                threading.Thread(target=self._shutdown_soon, daemon=True).start()

            else:
                self._err("not found", 404)

        except Exception as e:
            self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    def _shutdown_soon(self) -> None:
        """等响应发完再停。serve_forever 跑在主线程，shutdown 必须从别的线程调。"""
        time.sleep(0.4)
        # 先把 WS 会话关掉：它们各占一条线程阻塞在读上，
        # 不主动断的话进程退出时会挂着等。
        for ch in list(self.state.channels):
            try:
                ch.stop()
                ch.conn.close(ws.CLOSE_GOING_AWAY, "服务退出")
            except Exception:
                pass
        try:
            self.server.shutdown()
        except Exception:
            pass

    # ------------------------------------------------------------- 认证实现
    def _do_setup(self, body: dict) -> None:
        """首次设置主密码。成功后**直接建立会话**。

        为什么要顺手登录：早期版本建完身份就把用户丢回解锁页，
        让他立刻再手输一遍刚设好的密码 —— 多一次输入就多一次打错的机会，
        而且打错还会计入失败次数，第一次用就被锁。
        """
        st = self.state
        if st.vault.initialized:
            return self._err("已经初始化过了")
        password = str(body.get("password", ""))
        # 默认只验密码。生物因子需要用户在面板里显式选择才会生效。
        policy = str(body.get("policy") or "password")
        try:
            st.vault.create(password, policy)
        except Exception as e:
            return self._err(str(e))
        st.vault.log_attempt("setup", True, "创建身份")

        res = st.gate.unlock(password=password)
        if res.get("ok"):
            self._json({"ok": True, "session": res["session"], "factors": res["passed"],
                        "ttl": res.get("ttl"), "status": st.gate.status()})
        else:
            # 极少数情况下刚建的密码都验不过（例如 scrypt 环境异常），
            # 如实返回，让用户去解锁页，而不是假装成功。
            self._json({"ok": False, "reason": res.get("reason", "创建后校验失败"),
                        "reason_code": res.get("reason_code"),
                        "status": st.gate.status()}, 200)

    def _do_unlock(self, body: dict) -> None:
        st = self.state
        from ..security import face as face_mod  # noqa: F401
        from ..security import voice as voice_mod  # noqa: F401

        face_image = None
        if body.get("face_b64"):
            import base64
            import cv2
            import numpy as np
            raw = base64.b64decode(str(body["face_b64"]).split(",")[-1])
            arr = np.frombuffer(raw, dtype=np.uint8)
            face_image = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if face_image is None:
                return self._err("人脸图像解码失败")

        voice_audio = None
        if body.get("voice_b64"):
            import base64
            import numpy as np
            raw = base64.b64decode(str(body["voice_b64"]).split(",")[-1])
            voice_audio = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0

        try:
            res = st.gate.unlock(
                password=body.get("password") if "password" in body else None,
                face_image=face_image,
                voice_audio=voice_audio,
                face_from_camera=bool(body.get("face_from_camera")),
                voice_from_mic=bool(body.get("voice_from_mic")),
            )
        except Exception as e:
            return self._json({"ok": False, "reason_code": "internal",
                               "reason": f"{type(e).__name__}: {e}",
                               "wrong": [], "missing": [], "locked_for": 0}, 200)

        payload = {
            "ok": bool(res.get("ok")),
            "reason_code": res.get("reason_code", ""),
            "reason": res.get("reason", ""),
            "passed": res.get("passed", []),
            "factors": res.get("passed", []),
            "wrong": res.get("wrong", []),
            "missing": res.get("missing", []),
            "scores": res.get("scores", {}),
            "policy": res.get("policy"),
            "locked_for": res.get("locked_for", 0),
        }
        if res.get("ok"):
            payload.update({"session": res["session"], "ttl": res.get("ttl"),
                            "degraded": bool(res.get("degraded")),
                            "notes": res.get("notes", [])})
        self._json(payload, 200)

    def _do_enroll(self, body: dict) -> None:
        """录入生物特征。必须已解锁 —— 否则谁都能给自己录一张脸。"""
        st = self.state
        factor = str(body.get("factor", ""))
        if factor not in ("face", "voice"):
            return self._err("未知因子")

        try:
            if factor == "face":
                from ..security import face as face_mod
                if body.get("image_b64"):
                    import base64
                    import numpy as np
                    import cv2
                    raw = base64.b64decode(str(body["image_b64"]).split(",")[-1])
                    img = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
                    if img is None:
                        return self._err("图片解码失败")
                else:
                    img = face_mod.capture()
                vec = face_mod.embed(img)
                meta = {"dim": int(vec.size), "detector": face_mod.detector_kind()}
                st.vault.set_template("face", face_mod.to_bytes(vec), meta)
            else:
                from ..security import voice as voice_mod
                if body.get("pcm_b64"):
                    import base64
                    import numpy as np
                    raw = base64.b64decode(str(body["pcm_b64"]).split(",")[-1])
                    audio = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
                else:
                    audio = voice_mod.record(float(body.get("seconds", 2.5)))
                vec = voice_mod.embed(audio)
                meta = {"dim": int(vec.size), "seconds": float(body.get("seconds", 2.5))}
                st.vault.set_template("voice", voice_mod.to_bytes(vec), meta)

        except Exception as e:
            return self._json({"ok": False, "error": str(e)}, 200)

        self._json({"ok": True, "factor": factor,
                    "meta": st.vault.factor_meta(factor),
                    "status": st.gate.status()})

    # ------------------------------------------------------------- 指令
    def _do_command(self, body: dict) -> None:
        text = str(body.get("text", "")).strip()
        if not text:
            return self._err("指令为空")
        try:
            # call_id 可选（需求 item 1）：前端重试时把上一次的 id 带回来，
            # 幂等表据此认出"这是同一次调用"，不会把同一个动作做第二遍。
            self._json(run_command(self.state, text,
                                   call_id=str(body.get("call_id") or "")))
        except ValueError as e:
            self._err(str(e))


def _voice_background(state: AppState, text: str) -> dict:
    """没被唤醒的那段人声：**只记账，不回应。**

    这是"它在旁边听到一句话"和"它在跟我说话"的分界线。走错这一步的代价
    很具体：用户在客厅打电话，助手突然插一句"好的，已记录您的会议" ——
    从此他会把麦克风关掉。

    所以这里：
    1. 不调 `run_command`（那会触发规划、执行、甚至动文件）
    2. 不出声
    3. 只调 `distiller.distill()`，让提纯管道抽 {人物, 时间, 意图, 待办}
    """
    d = getattr(state, "distiller", None)
    out: dict = {"ok": False, "text": text, "notes": 0}
    if d is None:
        return out
    try:
        notes = d.distill(text, call_id="", session="voice")
        out.update(ok=True, notes=len(notes or []))
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def _voice_turn(state: AppState, text: str) -> dict:
    """语音转写出来的一句话，走和打字**完全同一条路**。

    `run_command` 是 HTTP / WS / 语音三个入口的公共出口，所以这里不做
    任何特殊处理 —— 语音能做的和打字能做的必须是同一件事。
    唯一的区别是结果要念出来。
    """
    try:
        r = run_command(state, text)
    except Exception as e:
        msg = f"出错了：{type(e).__name__}"
        try:
            state.voice.say(msg)
        except Exception:
            pass
        return {"kind": "error", "text": f"{msg}: {e}"}

    kind = str(r.get("kind") or "")
    if kind == "need_confirm":
        # **需要确认的动作不能靠"念出来"过。** 用户听不到按钮，
        # 而且"念一个 L3 动作然后等他说话同意"等于把确认降级成口头答应 ——
        # 那正是确认环节要防的东西。所以这里只说一句，让他去看屏幕。
        try:
            state.voice.say("这个操作需要你在界面上确认一下。")
        except Exception:
            pass
        # 语音回合没有请求方（转写 → Brain 是服务端自己发起的），need_confirm
        # 的返回值到不了前端。所以广播一条 confirm 事件，让主舞台把确认单弹出来 ——
        # 安全边界不变：token / TTL / 允许拒绝仍然走原来的 pending 流程。
        bus = getattr(state, "bus", None)
        if bus is not None:
            try:
                from ..contracts import EventKind
                bus.publish(EventKind.CONFIRM, **r)
            except Exception:
                pass
        return r

    reply = str(r.get("text") or "").strip()
    if reply:
        # 长回复不全念。念 500 字要一分半，而用户多半只想知道结论。
        # 截断处要说清"还有更多"，否则他以为回复就这么短。
        spoken = reply
        if len(spoken) > 180:
            spoken = spoken[:180].rstrip() + "……详细内容在屏幕上。"
        try:
            state.voice.say(spoken)
        except Exception:
            pass
    return r


def serve(state: AppState, port: int = 0) -> tuple[ThreadingHTTPServer, int]:
    # 语音的出口在这儿绑：转写出来的话要走 run_command，而它需要完整的
    # AppState（cmd_lock、pending、brain 都在里面）。在 build_state 里
    # 绑不了 —— 那时候 AppState 还没造出来。
    if getattr(state, "voice", None) is not None:
        state.voice.on_text = lambda text: _voice_turn(state, text)
        # 背景音的落点：**不调主模型**，只走提纯。
        # 这是"未唤醒的背景音 → 静默转写 → 提纯管道"里的后半段，
        # 前半段（判定有没有唤醒词）在 VoicePipeline 里做。
        state.voice.on_background = lambda text: _voice_background(state, text)

    handler = type("BoundHandler", (JarvisHandler,), {"state": state})
    # LoopbackServer 而不是 ThreadingHTTPServer：Windows 上后者允许
    # 两个进程绑同一端口（SO_REUSEADDR 的语义不同），见 jarvis/net.py
    httpd = LoopbackServer(("127.0.0.1", port), handler)
    httpd.daemon_threads = True
    actual = httpd.server_address[1]
    _start_sweeper(state)
    return httpd, actual


def _start_sweeper(state: AppState) -> None:
    """记忆清理的定时扫描（SU-11）。

    为什么需要线程：3 小时档如果只靠"每日一次"清理，实际会拖到第二天才删，
    档位就名不副实。短档必须高频扫。

    审计不在这里 —— 它由 SU-06 单独长期保留，本线程只碰 memory.db。
    """
    cfg = state.cfg.raw.get("memory") or {}
    minutes = int(cfg.get("short_sweep_minutes", 30) or 30)
    interval = max(1, minutes) * 60

    def loop() -> None:
        # 启动先扫一次：上次退出到现在的过期条目不该等到下一个周期
        _sweep_once(state)
        elapsed = 0
        tick = 15
        while not getattr(state, "_stopping", False):
            time.sleep(tick)
            elapsed += tick
            if elapsed >= interval:
                elapsed = 0
                _sweep_once(state)

    threading.Thread(target=loop, name="jarvis-memory-sweep", daemon=True).start()


def _sweep_once(state: AppState) -> None:
    try:
        rep = state.memory.cleanup(forgotten_dir=state.cfg.paths.data / "forgotten")
        if rep.get("deleted"):
            state.audit.write(AuditRecord(
                ts=now_iso(), request="定时记忆清理", action="memory_cleanup",
                args={"trigger": "sweep"}, risk="safe", status="verified",
                exec_ok=True, verify_ok=True,
                detail=f"删除 {rep['deleted']} 条", duration_ms=0))
    except Exception as e:      # 清理失败不该让服务挂掉
        print(f"  [警告] 记忆清理失败：{type(e).__name__}: {e}")
