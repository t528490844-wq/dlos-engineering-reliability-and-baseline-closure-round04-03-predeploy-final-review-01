"""核心层：审计、策略、执行管线。

注意：Executor 依赖 actions 层，而 actions 层依赖 policy，
所以这里对 Executor 做惰性导出，避免包级循环导入。
"""

from .audit import AuditLog, AuditRecord
from .degrade import DegradedError, Degrader
from .flags import Flags
from .idempotency import IdempotencyStore, fingerprint, result_hash
from .levels import Decision, Level, LevelPolicy, level_of_risk
from .policy import Policy, PolicyError, Risk
from .review import Review, RiskReviewer, Verdict

__all__ = [
    "AuditLog",
    "AuditRecord",
    "Policy",
    "PolicyError",
    "Risk",
    "Review",
    "RiskReviewer",
    "Verdict",
    "Executor",
    "ExecutionReport",
    "NeedsConfirmation",
    # B1 权限层级
    "Level",
    "LevelPolicy",
    "Decision",
    "level_of_risk",
    # B2 降级态
    "Degrader",
    "DegradedError",
    # CA-04 任务表
    "TaskStore",
    "TaskError",
    # CA-01/06/09 编排器
    "TaskManager",
    "RunReport",
    "pipeline_floor",
    # CA-14 功能开关
    "Flags",
    # 需求 item 2 · 幂等记录
    "IdempotencyStore",
    "fingerprint",
    "result_hash",
]


def __getattr__(name: str):
    # tasks 也是惰性的，原因和 Executor 一样、但链条更长：
    #   core.tasks → contracts → actions → core.policy → core/__init__
    # 包级 __init__ 一旦在启动时就把 tasks 拉进来，这条链会在
    # "actions 只初始化了一半"的时候回头要 REGISTRY，直接 ImportError。
    # 惰性导出把这一跳推迟到第一次真正用到 TaskStore 的时候。
    if name in ("TaskStore", "TaskError"):
        from . import tasks

        return getattr(tasks, name)
    if name in ("TaskManager", "RunReport", "pipeline_floor"):
        from . import orchestrator

        return getattr(orchestrator, name)
    if name in ("Executor", "ExecutionReport", "NeedsConfirmation"):
        from . import executor

        return getattr(executor, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
