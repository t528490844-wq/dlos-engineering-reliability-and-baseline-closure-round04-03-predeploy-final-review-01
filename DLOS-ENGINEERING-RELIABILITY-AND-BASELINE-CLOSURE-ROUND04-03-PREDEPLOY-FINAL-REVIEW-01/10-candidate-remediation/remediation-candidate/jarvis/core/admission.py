"""并发准入：哪两条任务允许同时跑（F 阶段 · CA-11）。

**这个文件只回答一个问题**：给定两条任务，它们能不能同时执行。
它不调度、不开线程、不碰数据库 —— 纯判定，能单独测。

为什么值得单独一个文件：并发里唯一"判错了会毁数据"的地方就是这里。
调度判错只是慢一点，准入判错是两个进程同时改同一个文件 —— 而那不是
"结果不对"，是**文件内容变成谁也没写过的东西**，且不可逆。所以这里的
每一条规则都往保守那边偏：拿不准就串行。串行的代价是慢，并行的代价是坏。

## 三条判定

    1. 写足迹不相交才并行
       `write_file` 写 A/x.txt、另一个写 A/y.txt → 可以并行
       都写 A/x.txt → 串行
    2. 说不清写哪儿的一律独占
       `run_command` 能干什么没人知道，它和任何任务都冲突
    3. 只读动作不参与判定
       它不改任何东西，和谁跑都一样

## 为什么"只读 vs 写"不算冲突

写文件是**原子写**（临时文件 + rename），读的人要么看到旧的、要么看到新的，
不会看到写了一半的。所以只读任务和写任务并行是安全的。

这条依赖"所有写动作都是原子的"这个前提。将来若有一个动作直接
`open(path, "w")` 往原文件里灌，这条规则就失效了 —— 那时要在
`ActionSpec` 上标出来，而不是放宽这里。

## 为什么目录级动作要整目录独占

`delete_files` 的 `touches` 只报"当前匹配到的文件"。但并发写一条
`write_file` 到同一个目录、恰好也叫那个名字，它就不在 touches 里了 ——
于是删除会漏掉它，或者删掉一个刚写了一半的。目录级动作必须整目录算。
"""

from __future__ import annotations

import os
from typing import Any

from ..actions import REGISTRY
from .policy import Risk

# 足迹的三种取值。用 `None` / `frozenset()` / 非空 `frozenset` 表达，
# 比定义一个三态枚举省一层转换 —— 但**必须靠这个注释说清**，否则
# 读代码的人会把 `None` 当成"空集"。
#
#   None               说不清（独占）。独占的意思是"不和任何人并行"，
#                      不是"不和任何人串行"。
#   frozenset()        只读。和谁都能并行。
#   frozenset({...})   会写这些路径。和写同一路径的冲突。
Footprint = "frozenset[str] | None"


def _norm(p: str) -> str:
    """把路径归一化成可比较的形式。

    用 `realpath` 而不是 `abspath`，理由是**必须和 `policy.check_path`
    的归一化对齐**：那边用的是 `Path(p).resolve()`，会做两件事 ——
    展开 8.3 短名（`SHAONV~1` → `SHAONVDEMENG`）、跟符号链接。
    `abspath` 两件都不做。

    不对齐的后果是实测出来的：同一个目录，`touches` 走 `check_path`
    拿到长名，`dir_scope` 拿原始参数（短名），两个字符串不相等，
    `_under` 判不成父子 —— 于是"删目录"和"写目录里的文件"被判成
    不冲突，两条任务同时跑。这正是最该被挡住的那一对。

    `normcase` 在 Windows 上做两件事：转小写、正斜杠转反斜杠。
    两件都必要 —— `C:/A/x.txt` 和 `c:\\a\\x.txt` 是同一个文件。

    对不存在的路径：`realpath(strict=False)` 会把已存在的父目录部分
    归一化、不存在的部分原样保留。这正是要的行为 —— `write_file`
    要新建的那个文件此刻还不存在。
    """
    return os.path.normcase(os.path.realpath(os.path.expanduser(str(p))))


def _under(child: str, parent: str) -> bool:
    """`child` 是不是在 `parent` 目录里（含 parent 本身）。两边都要归一化过。

    必须拼分隔符再比：`C:\\a` 和 `C:\\ab` 在字符串上互为前缀，
    但它们是两个不相干的目录。少了那个分隔符，两条任务会被判成冲突 ——
    方向是安全的（多串行一次），但会让"并行"在 a / ab 这种目录名上
    莫名其妙地失效，而用户完全看不出原因。
    """
    if child == parent:
        return True
    return child.startswith(parent + os.sep)


def footprint(action: str, args: dict, ctx: Any) -> "frozenset[str] | None":
    """这条任务会写哪些路径。三种取值见文件头的注释。

    **任何一步算不出来就返回 None（独占）**，不返回空集。
    空集的意思是"确定只读"，而算不出来是"不知道" —— 把不知道当只读，
    就是让一条可能写任何东西的任务混进并发批。
    """
    spec = REGISTRY.get(action)
    if spec is None:
        return None                      # 不认识的动作，当它什么都能干

    # 目录级动作：整个目录都算足迹。这类动作在执行前算不出精确文件表
    # （匹配结果可能被并发任务改掉），只能整目录独占。
    dirs = []
    for key in getattr(spec, "dir_scope", ()):
        v = args.get(key)
        if isinstance(v, str) and v:
            dirs.append(_norm(v))
    if dirs:
        return frozenset(dirs)

    if spec.touches is None:
        # 没有声明写足迹。分两种情况：
        #   safe   → 确定只读（read_file / list_dir / disk_free / system_info）
        #   其它   → 有副作用但说不清动哪儿（run_command）→ 独占
        return frozenset() if spec.risk == Risk.SAFE else None

    try:
        paths = spec.touches(args, ctx) or []
    except Exception:
        # 声明本身跑不通（路径不在白名单、目录刚被删）。真正的错误
        # 由 handler 报，那里的话术比这里准确 —— 在这里当成"独占"，
        # 让它单独跑一次，然后在 handler 里拿到真正的拒绝理由。
        return None
    if not paths:
        # 声明了 touches 却算出来是空的：可能是"没有匹配的文件"。
        # 这种任务大概率会自己报错退出，但**不能当只读** —— 它是写类动作，
        # 算不出目标只是暂时的（并发任务可能刚建了文件）。
        return None
    return frozenset(_norm(p) for p in paths)


def conflict(a: "frozenset[str] | None", b: "frozenset[str] | None") -> bool:
    """两条任务的写足迹冲不冲突。"""
    if a is None or b is None:
        # 任一边说不清 → 冲突。方向保守：不知道就别并行。
        return True
    if not a or not b:
        # 至少一边只读 → 不冲突（原子写保证读到的不是半截内容）。
        return False
    for x in a:
        for y in b:
            if _under(x, y) or _under(y, x):
                return True
    return False


def pick(rows: list[dict], ctx: Any, *, limit: int) -> list[dict]:
    """从"依赖已满足"的一批里，挑出可以同时跑的最多 `limit` 条。

    **按传入顺序贪心，不做最优装箱。** 最优装箱是 NP 的，而它的收益
    只是"这一次多并行一条"；换来的是"为什么这次并行了两条、上次三条"
    这种没人能解释的差异。贪心至少是确定的：同样的输入永远同样的输出。

    返回的是 `rows` 的子集，顺序保持传入顺序。
    """
    if limit <= 1:
        return rows[:1]
    chosen: list[dict] = []
    prints: list[frozenset[str] | None] = []
    for row in rows:
        if len(chosen) >= limit:
            break
        fp = footprint(str(row.get("skill") or ""), dict(row.get("args") or {}), ctx)
        if any(conflict(fp, p) for p in prints):
            continue
        chosen.append(row)
        prints.append(fp)
    return chosen


def describe(action: str, args: dict, ctx: Any) -> str:
    """一句话说清这条任务的足迹，给界面和排查用。"""
    fp = footprint(action, args, ctx)
    if fp is None:
        return "独占（说不清会动哪些文件）"
    if not fp:
        return "只读（可与任何任务并行）"
    return "写 " + "、".join(sorted(fp)[:4]) + ("…" if len(fp) > 4 else "")


__all__ = ["footprint", "conflict", "pick", "describe"]
