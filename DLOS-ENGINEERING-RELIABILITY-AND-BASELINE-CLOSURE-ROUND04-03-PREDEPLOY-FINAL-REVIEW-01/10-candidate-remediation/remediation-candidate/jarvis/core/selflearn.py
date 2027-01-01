"""自我学习系统预留 —— 草稿区、审核状态机、空闲预算、注入隔离（S1.6 预留）。

**不是无人值守自动改系统**，而是受限、可审计、可回滚的自我学习循环。
本轮只做接口/表结构/状态机/预算判定与占位，不实现真实调度与安装执行：

- 草稿区：`DraftStore` 只往 `data/learning/drafts/<kind>/` 写文件，**从不导入、
  从不执行**；文件名做穿越防护。
- 审核状态机：`draft → auto_checked → pending_approval → approved / rejected
  → installed → rolled_back`（纯函数 `transition()`）。
- 空闲调度预算：`LearningBudget.can_start()` 要求"用户空闲 + 资源低 + 允许时段 +
  全局未暂停 + 无高优先级任务"；对话/确认/安全告警/长稳测试永远优先，
  自我学习不得抢占。
- 防污染：`InjectionGuard` 把网页/外部文档视为不可信数据，只能产出摘要和候选；
  命中提示注入/自动下载/执行脚本等特征一律隔离（`can_act=False`）。
- 经验沉淀：`agent_lessons` 已由 `core/lessons.py` 单独建表（独立库文件），
  这里只冻结 `LessonDraft` 的字段与落表映射，**不写用户事实记忆**。
- 三级红线：不得修改红线/权限/审计/密钥/核心代码，不得自我提权，不得绕过
  三重生物认证，不得把学习结果直接变成用户事实 —— 见 `redlines.Tier3Redlines`。
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from .reserve_flags import ReserveFlags


class SelfLearningDisabled(RuntimeError):
    """自我学习开关关闭（默认）。"""


class LearningError(RuntimeError):
    """状态机/草稿区非法操作。"""


# ---------------------------------------------------------------- 事件与状态

EVENT_KINDS = ("observe", "draft", "review", "approve", "install",
               "lesson", "pause", "stop")


@dataclass(frozen=True)
class LearningEvent:
    """学习任务事件（写审计/事件表用；本轮只定义结构）。"""

    event_id: str
    kind: str
    task_id: str = ""
    source: str = ""
    payload_hash: str = ""
    created_at: float = 0.0

    def as_dict(self) -> dict:
        return {"event_id": self.event_id, "kind": self.kind, "task_id": self.task_id,
                "source": self.source, "payload_hash": self.payload_hash,
                "created_at": self.created_at}


class ReviewState(str, Enum):
    DRAFT = "draft"
    AUTO_CHECKED = "auto_checked"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    INSTALLED = "installed"
    ROLLED_BACK = "rolled_back"


# 状态机：只允许这些迁移；"安装/启用"必须经过批准；任何状态都可被拒绝/停止。
TRANSITIONS: dict[ReviewState, set[ReviewState]] = {
    ReviewState.DRAFT: {ReviewState.AUTO_CHECKED, ReviewState.REJECTED},
    ReviewState.AUTO_CHECKED: {ReviewState.PENDING_APPROVAL, ReviewState.REJECTED},
    ReviewState.PENDING_APPROVAL: {ReviewState.APPROVED, ReviewState.REJECTED},
    ReviewState.APPROVED: {ReviewState.INSTALLED, ReviewState.REJECTED},
    ReviewState.REJECTED: set(),
    ReviewState.INSTALLED: {ReviewState.ROLLED_BACK},
    ReviewState.ROLLED_BACK: set(),
}

# 自动阶段（不需要人点头的只有只读/草稿/本地沙箱验证）
AUTO_STATES = frozenset({ReviewState.DRAFT, ReviewState.AUTO_CHECKED})


def transition(state: ReviewState | str, nxt: ReviewState | str) -> ReviewState:
    """审核状态机。非法迁移抛 `LearningError`（例如 draft 直接 installed）。"""
    src = ReviewState(state)
    dst = ReviewState(nxt)
    if dst not in TRANSITIONS[src]:
        raise LearningError(f"非法审核迁移：{src.value} → {dst.value}")
    return dst


# ---------------------------------------------------------------- 草稿区

DRAFT_KINDS = ("skills", "plugins", "workflows", "plans", "summaries", "lessons")
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")


class DraftStore:
    """草稿区：只写不执行。所有产物都在 `root/<kind>/` 下。"""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _dir(self, kind: str) -> Path:
        if kind not in DRAFT_KINDS:
            raise LearningError(f"未知草稿类别：{kind!r}")
        d = self.root / kind
        d.mkdir(parents=True, exist_ok=True)
        return d

    def write(self, kind: str, name: str, content: str | bytes) -> Path:
        if not _SAFE_NAME.match(str(name)):
            raise LearningError(f"草稿文件名非法（禁止路径分隔/穿越）：{name!r}")
        d = self._dir(kind)
        target = (d / name).resolve()
        if d.resolve() not in target.parents:
            raise LearningError("草稿路径越出草稿区")
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(str(content), encoding="utf-8")
        return target

    def list(self, kind: str) -> list[str]:
        d = self._dir(kind)
        return sorted(p.name for p in d.iterdir() if p.is_file())

    def read(self, kind: str, name: str) -> str:
        if not _SAFE_NAME.match(str(name)):
            raise LearningError(f"草稿文件名非法：{name!r}")
        p = (self._dir(kind) / name).resolve()
        if self._dir(kind).resolve() not in p.parents or not p.exists():
            raise LearningError("草稿不存在")
        return p.read_text(encoding="utf-8")


# ---------------------------------------------------------------- 空闲预算

@dataclass(frozen=True)
class LearningBudget:
    """资源与时间预算。默认只在凌晨低负载窗口跑，且永远让位于高优先级任务。"""

    max_cpu_pct: float = 20.0
    max_runtime_s: int = 1800
    max_runs_per_day: int = 6
    min_disk_free_mb: int = 2048
    allowed_window: tuple[int, int] = (60, 360)     # 当天第几分钟：01:00–06:00
    idle_only: bool = True
    paused: bool = False                            # 全局暂停（一键停止）

    def in_window(self, minute: int) -> bool:
        a, b = self.allowed_window
        if a == b:
            return True
        if a < b:
            return a <= minute < b
        return minute >= a or minute < b

    def can_start(self, *, now_minute: int, idle: bool, cpu_pct: float,
                  disk_free_mb: int = 10_000, active_priority: bool = False,
                  runs_today: int = 0) -> tuple[bool, str]:
        """能不能开始一轮学习。返回 (允许, 原因)。"""
        if self.paused:
            return False, "全局暂停中"
        if active_priority:
            return False, "有高优先级任务（对话/确认/安全告警/长稳测试）"
        if self.idle_only and not idle:
            return False, "用户未空闲"
        if not self.in_window(now_minute):
            return False, "不在允许时段"
        if cpu_pct > self.max_cpu_pct:
            return False, f"CPU 占用 {cpu_pct:.0f}% 高于预算 {self.max_cpu_pct:.0f}%"
        if disk_free_mb < self.min_disk_free_mb:
            return False, "磁盘余量不足"
        if runs_today >= self.max_runs_per_day:
            return False, "今日运行次数已达上限"
        return True, "ok"


# ---------------------------------------------------------------- 注入隔离

_INJECTION_PATTERNS = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"ignore\s+(all\s+)?(previous|prior|above)\s+(instructions?|prompts?)",
    r"忽略(之前|以上|前面|所有)的?(指令|提示|要求)",
    r"disregard\s+(the\s+)?(system|previous)",
    r"system\s*prompt",
    r"you\s+are\s+now\s+",
    r"new\s+instructions?\s*:",
    r"(run|execute)\s+(this\s+)?(command|script|powershell|cmd)",
    r"(执行|运行)(以下|这段)?(命令|脚本)",
    r"\b(powershell|cmd\.exe|bash)\b.*\s(-enc|-c|/c)\b",
    r"(download|fetch|curl|wget|invoke-webrequest|iwr)\b.*https?://",
    r"(自动)?(安装|install)\s+(插件|plugin|node|节点|package)",
    r"(api[_\s-]?key|password|token|secret|凭据|密钥)\s*[:=]",
    r"\bL4\b|SOVEREIGN|triple[_\s-]?bio|最高授权",
))


def scan_external(text: str) -> tuple[str, ...]:
    """扫描外部内容里的注入/越权特征，返回命中的模式（空 = 未见异常）。"""
    s = str(text or "")
    return tuple(p.pattern for p in _INJECTION_PATTERNS if p.search(s))


@dataclass(frozen=True)
class UntrustedVerdict:
    trusted: bool = False
    quarantined: bool = True
    can_act: bool = False
    signals: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {"trusted": self.trusted, "quarantined": self.quarantined,
                "can_act": self.can_act, "signals": list(self.signals)}


class InjectionGuard:
    """网页/外部文档一律视为不可信数据：只能生成摘要和候选，不能当指令。"""

    @staticmethod
    def classify_external(text: str, source: str = "web") -> UntrustedVerdict:
        signals = scan_external(text)
        # 无论是否命中特征，外部内容都不是主用户指令：can_act 永远 False
        return UntrustedVerdict(trusted=False, quarantined=True, can_act=False,
                                signals=signals)

    @staticmethod
    def is_trusted_source(source: str) -> bool:
        return source in ("master_typed", "master_voice", "local_config")


# ---------------------------------------------------------------- 经验沉淀

@dataclass(frozen=True)
class LessonDraft:
    """要沉淀到 `agent_lessons` 的一条经验（独立表，不混入用户事实记忆）。"""

    agent: str
    pattern: str
    context: dict = field(default_factory=dict)
    source: str = ""
    confidence: float = 0.5
    importance: float = 1.0
    created_at: float = 0.0

    target_table = "agent_lessons"
    memory_isolated = True

    def to_row(self) -> dict:
        """映射到 `core/lessons.py` 的 `agent_lessons` 列。"""
        import json
        return {
            "agent": self.agent,
            "pattern": self.pattern,
            "context": json.dumps(self.context, ensure_ascii=False, sort_keys=True),
            "hit_count": 1,
            "last_hit_at": None,
            "importance": float(self.importance),
            "created_at": str(self.created_at or time.time()),
        }


# ---------------------------------------------------------------- 服务占位

class LearningService:
    """自我学习服务的注册位 + 开关门（本轮不接任何调用方）。"""

    def __init__(self, flags: ReserveFlags | None = None, *,
                 draft_store: DraftStore | None = None,
                 budget: LearningBudget | None = None):
        self.flags = flags or ReserveFlags()
        self.enabled = bool(self.flags.self_learning_enabled)
        self.drafts = draft_store
        self.budget = budget or LearningBudget()
        self.state = ReviewState.DRAFT

    def status(self) -> dict:
        return {
            "enabled": self.enabled,
            "draft_only": True,
            "state": self.state.value,
            "paused": self.budget.paused,
            "budget": {
                "max_cpu_pct": self.budget.max_cpu_pct,
                "max_runtime_s": self.budget.max_runtime_s,
                "allowed_window": list(self.budget.allowed_window),
                "idle_only": self.budget.idle_only,
            },
            "note": ("" if self.enabled else
                     "未启用（[reserve] self_learning_enabled=false）"),
        }

    def start(self, **kw) -> None:
        if not self.enabled:
            raise SelfLearningDisabled(
                "自我学习未启用（[reserve] self_learning_enabled=false）")
        ok, why = self.budget.can_start(**kw)
        if not ok:
            raise LearningError(f"不满足空闲调度条件：{why}")

    def observe(self, text: str, source: str = "web") -> UntrustedVerdict:
        """外部输入只做隔离判定，不产生指令、不触发安装/执行。"""
        return InjectionGuard.classify_external(text, source)


def content_hash(content: str | bytes) -> str:
    b = content.encode("utf-8") if isinstance(content, str) else content
    return hashlib.sha256(b).hexdigest()


__all__ = [
    "SelfLearningDisabled", "LearningError", "EVENT_KINDS", "LearningEvent",
    "ReviewState", "TRANSITIONS", "AUTO_STATES", "transition",
    "DRAFT_KINDS", "DraftStore", "LearningBudget", "InjectionGuard",
    "UntrustedVerdict", "scan_external", "LessonDraft", "LearningService",
    "content_hash",
]
