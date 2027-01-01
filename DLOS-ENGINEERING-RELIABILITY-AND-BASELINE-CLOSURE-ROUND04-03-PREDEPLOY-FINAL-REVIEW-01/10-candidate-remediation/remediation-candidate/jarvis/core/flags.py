"""功能开关（CA-14 / 需求 item 9）。

**为什么这件事值得单独一个文件。**
新功能一旦写进主路径，"能不能关掉"就不再是配置问题，而是**代码有没有留门**
的问题。等到线上出问题才想关，你会发现编排器已经在 `Brain.turn()` 中间被调用了，
关不掉 —— 只能改代码。开关必须在写第一行编排逻辑之前就存在，否则它永远补不上。

**默认全关。** 这不是保守，是因为"新东西默认开"等于把实验性代码路径变成
默认路径，而实验性代码的错误率天然更高。默认关掉意味着：不写配置的人
行为和以前完全一样。

**开关只影响编排层，不影响执行层。**
关掉编排器，`run_command` 照样要过权限、进沙箱、写审计 —— 那些不是
"可开关的功能"，是底线。把底线做成开关，等于给它配了一个关掉的按钮。

**一个开关只关一件事。** 不做"全部新功能"总闸：出问题时要能回答
"是哪一层坏了"，总闸只能回答"全都坏了"。

**不热切换。** 改开关要重启。热切换会让进程里一半任务走新路径、
一半走旧路径，而那种状态在事后是没法解释的 —— 你看到的两条审计记录
行为不同，却找不到任何"它们跑在不同代码路径上"的痕迹。

**键名带 `_enabled` 后缀（v1.2）。**
原来叫 `orchestrator` / `dag` / `checkpoint` / `parallel`，现在统一成
`*_enabled`。改名的理由不是好看：`[features]` 段里的键在语义上是"某某功能
开没开"，而 `orchestrator = false` 读起来像"编排器 = 假"，也像在给编排器
赋值。带后缀之后，同一个词出现在配置、审计、`/api/state` 三处都不会歧义。

**旧名照收。** 已经在跑的配置文件里写的是老键名，直接不认会让用户的
`orchestrator = true` 静默失效 —— 而那正是这个文件最想避免的一类问题。
所以老名走 `ALIASES` 映射到新名，并在 `legacy` 里记下来，让界面能提示
"这个名字要换掉了"。`parallel` → `concurrent_enabled` 是同一个东西的
两个说法，不是两个开关。
"""

from __future__ import annotations

from dataclasses import dataclass, replace

# 开关名 → 一句话说明。这张表是唯一的事实来源：
# 配置里写错的键会被下面 from_config 挑出来报，而不是静默忽略。
# 静默忽略一个拼错的开关名，表现为"我明明开了它却没生效"，最难查。
KNOWN = {
    "orchestrator_enabled": "编排器。关掉 = 路由出决策后直接调用（A 阶段的老路）",
    "planner_enabled":      "规划层。关掉 = 一句话只对应一个动作，不拆多步",
    "dag_enabled":          "串行 DAG。关掉 = 一次只跑一个任务，不排依赖",
    "checkpoint_enabled":   "文件写检查点。关掉 = 写坏了没法回滚，只能重来",
    "concurrent_enabled":   "并发调度。关掉 = 全部串行",
}

# 旧键名 → 新键名。**只做映射，不做两套字段。**
# 两套字段的写法（新旧各存一份，读的时候 or 一下）会立刻产生
# "两个都为真但值不同怎么办"这种没有正确答案的问题。
ALIASES = {
    "orchestrator": "orchestrator_enabled",
    "dag": "dag_enabled",
    "checkpoint": "checkpoint_enabled",
    "parallel": "concurrent_enabled",
    "concurrent": "concurrent_enabled",
}


@dataclass(frozen=True)
class Flags:
    """每一层各自一道闸。**全关是默认值，也是"什么都没变"的那个值。**"""

    orchestrator_enabled: bool = False
    # 规划层（C 阶段的规划侧）。**它必须依赖编排器** —— 拆出来的多步计划
    # 没有编排器就没人执行。所以 `_planner_on()` 里是"且"不是"或"。
    planner_enabled: bool = False
    dag_enabled: bool = False
    checkpoint_enabled: bool = False
    concurrent_enabled: bool = False
    # 配置里写错的键。不抛异常 —— 一个拼错的开关不该让服务起不来，
    # 但必须让它在 /api/state 里看得见，否则用户会一直以为它开着。
    unknown: tuple[str, ...] = ()
    # 用了旧键名的键。不是错误，但要让人知道"该改名了"。
    # 和 unknown 分开：混在一起的话，真拼错的和只是过时的会分不出来。
    legacy: tuple[str, ...] = ()

    # ------------------------------------------------------------------ 读
    def on(self, name: str) -> bool:
        """按名字读一个开关。旧名也认。"""
        return bool(getattr(self, ALIASES.get(name, name), False))

    def as_dict(self) -> dict:
        return {k: self.on(k) for k in KNOWN}

    def describe(self) -> list[dict]:
        """给界面用：每个开关 + 它管什么 + 现在什么状态。"""
        return [
            {"name": k, "on": self.on(k), "desc": v,
             "fallback": "关着时走老路径" if not self.on(k) else ""}
            for k, v in KNOWN.items()
        ]

    def fallback_note(self) -> str:
        """一句话说清"现在这套系统在哪个模式"。写进审计，也显示在界面上。

        为什么不返回 "normal"/"degraded" 这种词：词是对的，但它不告诉你
        **哪些能力没开**。用户看到"降级"只会问"降了什么"。
        """
        on = [k for k in KNOWN if self.on(k)]
        if not on:
            return "全部关闭：路由 → 直接调用（A 阶段行为）"
        off = [k for k in KNOWN if not self.on(k)]
        if not off:
            return "全部开启"
        return "开启：" + "、".join(on) + "；关闭：" + "、".join(off)

    # ------------------------------------------------------------------ 写
    def with_flag(self, name: str, value: bool) -> "Flags":
        """返回一个新的 Flags，不改自己。frozen 的意义就在这里：
        一个已经被别的对象拿走的 Flags 不会在你手里悄悄变掉。"""
        key = ALIASES.get(name, name)
        if key not in KNOWN:
            raise KeyError(f"未知开关：{name}（已知：{', '.join(KNOWN)}）")
        return replace(self, **{key: bool(value)})

    @classmethod
    def from_config(cls, raw: object) -> "Flags":
        """从 `[features]` 段读。

        接受三种写法，都收：
            [features]
            orchestrator_enabled = true
            dag_enabled = "on"          # 字符串也算，手写配置时很常见
            concurrent_enabled = 0      # 0/1 也算

        旧键名（orchestrator / dag / checkpoint / parallel）也收，
        记进 `legacy`。

        **新名压过旧名。** 同一段里既有 `orchestrator = true` 又有
        `orchestrator_enabled = false` 时，以新名为准 —— 新名是用户
        正在写的那个，旧名多半是没删干净的遗留。反过来（按行序后者覆盖前者）
        会让结果取决于两个键在文件里谁先出现，那是没法解释的。
        """
        if not isinstance(raw, dict):
            return cls()
        vals: dict[str, bool] = {}
        unknown: list[str] = []
        legacy: list[str] = []
        seen_new: set[str] = set()

        # 两遍：先旧名，再新名。新名一定后写，于是天然压过旧名。
        for key_raw, v in raw.items():
            key = str(key_raw).strip().lower()
            if key in KNOWN:
                continue                     # 留给第二遍
            canon = ALIASES.get(key)
            if canon is None:
                unknown.append(key)
                continue
            vals[canon] = _truthy(v)
            legacy.append(key)

        for key_raw, v in raw.items():
            key = str(key_raw).strip().lower()
            if key not in KNOWN:
                continue
            vals[key] = _truthy(v)
            seen_new.add(key)

        # 新名和旧名同时出现时，这个旧名就不算"遗留"了 —— 用户显然
        # 知道新名字，旧名只是没删。留着提示反而在喊狼来了。
        legacy = [k for k in legacy if ALIASES[k] not in seen_new]
        return cls(**vals, unknown=tuple(sorted(set(unknown))),
                   legacy=tuple(sorted(set(legacy))))


_TRUE = {"1", "true", "yes", "on", "y", "t", "开", "是"}
_FALSE = {"0", "false", "no", "off", "n", "f", "关", "否", ""}


def _truthy(v: object) -> bool:
    """**bool("false") 是 True。** 这个坑必须在这里挡掉，否则配置文件里写
    `orchestrator_enabled = "false"` 会把它打开 —— 而写这句话的人本意是关掉它。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    s = str(v).strip().lower()
    if s in _TRUE:
        return True
    if s in _FALSE:
        return False
    return False      # 认不出来的值一律当"关"，宁可少开不要误开


__all__ = ["Flags", "KNOWN", "ALIASES"]
