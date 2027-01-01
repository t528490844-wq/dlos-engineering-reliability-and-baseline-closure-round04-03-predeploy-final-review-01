"""动作契约层。

铁律：**没有 verifier 的动作不允许注册**。
这条约束写在代码里，而不是写在文档里 —— 保证"模型说做完了"永远不算数。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from ..core.policy import Risk


class ActionError(Exception):
    """参数非法或动作不可执行。"""


class ActionRefused(ActionError):
    """前置条件不满足，压根没有开始执行。

    和 ActionError 的区别只在汇报口径上：
    ActionError → "执行失败"（已经开始动手了）
    ActionRefused → "未执行"（一个字节都没动）

    这个区分不是文字游戏。"文件已存在，需要 overwrite" 报成"执行失败"，
    用户会以为文件被写坏了，实际上什么都没发生。
    """


class ActionTimeout(ActionError):
    """执行超时，进程树已被终止。

    **单独一类，不是"失败"。** 失败值得原样重试，超时不值得 ——
    同一条件重跑一遍还是超时，只会再浪费一次限额。把它单列出来，
    汇报里才能说"这次是跑太久被杀了"，而不是含糊的"执行失败"。

    带上 data 是为了让审计里留下被杀之前的输出：命令跑飞之前的最后
    几十行，往往就是"为什么跑飞"的全部线索。
    """

    def __init__(self, message: str, *, data: dict | None = None,
                 sandboxed: bool = False):
        super().__init__(message)
        self.data = data or {}
        self.sandboxed = sandboxed


@dataclass(frozen=True)
class ParamSpec:
    kind: type
    desc: str = ""
    required: bool = True
    choices: tuple = ()
    minimum: float | None = None
    maximum: float | None = None
    is_path: bool = False


@dataclass
class ActionResult:
    ok: bool
    detail: str
    data: dict = field(default_factory=dict)
    undo: Callable[[], str] | None = None


@dataclass
class VerifyResult:
    passed: bool
    detail: str


@dataclass(frozen=True)
class ActionSpec:
    name: str
    desc: str
    params: dict[str, ParamSpec]
    risk: Risk
    handler: Callable[[dict, "ActionContext"], ActionResult]
    verifier: Callable[[dict, ActionResult, "ActionContext"], VerifyResult]
    summarize: Callable[[dict], str]
    # 这个动作的路径参数是不是"文件操作范围"。
    # True（默认）= 落在目录白名单外就拒绝；False = 只用来定位设备或读元数据
    # （例如 disk_free 的 path 是"查哪个盘"，不是"操作哪个目录"），
    # 不参与白名单校验。设成 False 只跳过白名单，系统目录/敏感文件仍然照查。
    path_scope: bool = True
    # ---- 检查点声明（E 阶段 CA-08）。两个都是可选，**没声明就表示这个动作
    # 不参与回滚** —— 读文件、跑命令、动进程都属于这一类。
    #
    # 为什么是"声明"而不是执行器自己猜：一条 run_command 的副作用无法枚举，
    # 从参数里推"它可能动哪些文件"只能靠猜，而猜错的方向永远是"少算"——
    # 少算的结果是回滚时漏掉几个文件，用户以为撤干净了。
    #
    # touches(args, ctx)  执行**前**会动到哪些文件。执行器拿它去备份。
    #                     传 ctx 是因为要过一遍目录白名单：白名单外的路径
    #                     这个动作本来就动不了，不该被复制进备份目录。
    # creates(args, res, ctx)  执行**后**新造出了哪些路径。回滚时删掉它们。
    #                     为什么必须单独一个：`move_files` 是"源文件消失、
    #                     目标文件出现"。只备份源的话，回滚能把内容放回原处，
    #                     但目标那一份还留着 —— 于是"撤销"变成了"复制一份"。
    touches: Callable[[dict, "ActionContext"], list[str]] | None = None
    creates: Callable[[dict, "ActionResult", "ActionContext"], list[str]] | None = None

    # ---- 并发足迹声明（F 阶段 · CA-11）。参数名列表，值是**目录**。
    #
    # 这些参数指向的目录，整个算这条任务的"写足迹"。填了的动作在并发
    # 调度里独占整个目录 —— 不和任何碰这个目录的任务并行。
    #
    # 为什么需要它：`delete_files` 的 `touches` 只报"此刻匹配到的文件"。
    # 并发写一条 `write_file` 到同一目录、恰好叫那个名字，它就不在
    # touches 里了 —— 于是删除会漏掉它，或者删掉一个刚写了一半的。
    # 执行前算不出的东西，只能按目录圈起来。
    #
    # **留空表示这个动作按 `touches` 的精确文件表判并发**（`write_file`
    # 就是这一类：它只写一个确定的路径，没必要占整个目录）。
    dir_scope: tuple[str, ...] = ()

    def signature(self) -> str:
        parts = []
        for k, v in self.params.items():
            t = v.kind.__name__
            parts.append(f"{k}:{t}" if v.required else f"{k}?:{t}")
        return f"{self.name}({', '.join(parts)})"


@dataclass
class ActionContext:
    """动作执行时可用的环境（策略、数据目录等）。

    `call_id` / `task_id` 是 v1.2 加的（需求 item 1）。**为什么动作要看得到 id**：
    有副作用的动作（写文件、动进程）自己也想在产物里留个溯源标记 ——
    "这个文件是哪一次调用写的"。等 C 阶段编排器要按 id 归档产物时，
    再让 handler 去问执行器要 id，那条路是走不通的（handler 拿不到执行器）。

    执行器每次调用都造一份**副本**再交给 handler，不改共享的 ctx ——
    否则两个并发调用会互相覆盖对方的 id。
    """

    policy: Any
    data_dir: Any
    # 这次调用的身份证。和 ExecutionReport.call_id / 审计里的 call_id 是同一个值。
    call_id: str = ""
    # 这次调用属于哪个任务。空 = 不在任务里（A 阶段全都是空）。
    task_id: str = ""


REGISTRY: dict[str, ActionSpec] = {}


def register(spec: ActionSpec) -> ActionSpec:
    if spec.verifier is None:
        raise ActionError(f"动作 {spec.name} 没有 verifier，拒绝注册")
    if spec.summarize is None:
        raise ActionError(f"动作 {spec.name} 没有 summarize，拒绝注册")
    if spec.name in REGISTRY:
        raise ActionError(f"动作 {spec.name} 重复注册")
    REGISTRY[spec.name] = spec
    return spec


def get(name: str) -> ActionSpec:
    if name not in REGISTRY:
        raise ActionError(f"未知动作 {name}。可用：{sorted(REGISTRY)}")
    return REGISTRY[name]


def all_specs() -> list[ActionSpec]:
    return list(REGISTRY.values())


def validate_args(spec: ActionSpec, raw: dict) -> dict:
    """严格校验。不合格直接抛错，绝不"猜一个差不多的值"。"""
    if not isinstance(raw, dict):
        raise ActionError("参数必须是对象")

    unknown = set(raw) - set(spec.params)
    if unknown:
        raise ActionError(f"未知参数 {sorted(unknown)}")

    out: dict[str, Any] = {}
    for name, ps in spec.params.items():
        if name not in raw or raw[name] is None:
            if ps.required:
                raise ActionError(f"缺少必填参数 {name}")
            continue
        val = raw[name]

        if ps.kind is int:
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ActionError(f"参数 {name} 需要整数")
            val = int(val)
        elif ps.kind is float:
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ActionError(f"参数 {name} 需要数字")
            val = float(val)
        elif ps.kind is str:
            if not isinstance(val, str) or not val.strip():
                raise ActionError(f"参数 {name} 需要非空字符串")
            val = val.strip()
        elif ps.kind is bool:
            if not isinstance(val, bool):
                raise ActionError(f"参数 {name} 需要布尔值")

        if ps.choices and val not in ps.choices:
            raise ActionError(f"参数 {name} 必须是 {list(ps.choices)} 之一，收到 {val!r}")
        if ps.minimum is not None and val < ps.minimum:
            raise ActionError(f"参数 {name} 不能小于 {ps.minimum}")
        if ps.maximum is not None and val > ps.maximum:
            raise ActionError(f"参数 {name} 不能大于 {ps.maximum}")

        out[name] = val

    return out
