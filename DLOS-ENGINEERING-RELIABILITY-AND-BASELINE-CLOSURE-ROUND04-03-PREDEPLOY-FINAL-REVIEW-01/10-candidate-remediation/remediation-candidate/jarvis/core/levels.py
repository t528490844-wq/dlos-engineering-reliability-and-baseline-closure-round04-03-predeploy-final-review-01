"""权限层级 L0–L3。

**为什么要有"层级"，明明已经有 Risk 了。**
`Risk` 是**动作自己声明的**三档（safe / medium / destructive），它是
技能作者写死的属性 —— 一个动作永远是同一档。但"同一件事在不同时间
该不该放行"根本不是动作的属性，是**用户当下的决定**：

- 白天允许自动读文件，晚上十一点之后想让它先问一句；
- 平时 `run_command` 是 L3，但在自己机器上跑 `dir` 就属于白名单；
- 某个动作太吵，想把它整体抬到"每次都得点头"。

这些都不该改动作代码。所以分成两层：
    声明层（ActionSpec.risk）  —— 技能作者说"这东西最少要多小心"
    策略层（LevelPolicy）      —— 用户说"在我这儿还要更小心"

**只升不降是铁律，不是偏好。** 配置能把 `read_file` 从 L0 抬到 L2，
但不能把 `delete_file` 从 L3 按到 L0。允许降级的话，`config.toml` 就
成了绕过所有安全设计的后门 —— 而它恰好是最容易被误改、被复制粘贴、
被"网上抄一段"的那个文件。降级请求会被**接受但不生效**，并在理由里
写明"已忽略"，这样用户至少知道自己写的配置没起作用，而不是以为生效了。

**时间段为什么在这里，而不在调度器里。**
它约束的是"能不能执行"，不是"什么时候执行"。放进调度器就变成了
"到点才跑"，语义完全不同 —— 用户要的是"晚上别自己动文件"，
不是"晚上才动文件"。
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field
from enum import IntEnum


class Level(IntEnum):
    """四档。数值就是档位，比较大小即比较严格程度。"""

    L0 = 0   # 只读，不产生任何副作用
    L1 = 1   # 有副作用但完全可逆，执行后告知（不打断）
    L2 = 2   # 有副作用，执行前确认
    L3 = 3   # 不可逆，每次确认 + 独立复核

    @property
    def needs_confirm(self) -> bool:
        """L2 起要人点头。L1 只记审计不弹窗 —— 那是它和 L2 的唯一区别。"""
        return self >= Level.L2

    @property
    def label(self) -> str:
        return f"L{int(self)}"

    @classmethod
    def parse(cls, raw: object) -> "Level | None":
        """从配置里读一档。接受 "L2" / "l2" / 2 / "2"，其余返回 None。

        返回 None 而不是抛异常：配置写错不该让程序起不来，
        该让这一条规则失效并留下理由 —— 由调用方决定怎么记。
        """
        if isinstance(raw, bool):
            return None
        if isinstance(raw, int):
            return cls(raw) if 0 <= raw <= 3 else None
        if isinstance(raw, str):
            s = raw.strip().lower().lstrip("l")
            if s.isdigit() and 0 <= int(s) <= 3:
                return cls(int(s))
        return None


# 动作声明的 Risk 落到哪一档。
# MEDIUM → L2（要确认），因为项目里目前没有"可逆且不值得打断"的动作；
# 真出现那种动作时，它应该显式声明 L1，而不是靠这里猜。
def level_of_risk(risk: object) -> Level:
    return {
        "safe": Level.L0,
        "medium": Level.L2,
        "destructive": Level.L3,
    }.get(getattr(risk, "value", str(risk)), Level.L2)


@dataclass(frozen=True)
class Rule:
    """一条针对某个动作的策略。"""

    level: Level | None = None
    # 允许的时间段，单位是"当天第几分钟"。None = 不限时间。
    window: tuple[int, int] | None = None
    # 窗口之外升到哪一档。默认 L2（要确认）而不是 L3 ——
    # 用户说"晚上别自己动"，意思是"问一句"，不是"完全不许"。
    outside: Level = Level.L2

    def in_window(self, minute: int) -> bool:
        if self.window is None:
            return True
        a, b = self.window
        if a == b:
            return True          # 00:00-00:00 视为全天，而不是"一秒都不行"
        if a < b:
            return a <= minute < b
        # 跨零点，比如 22:00-06:00
        return minute >= a or minute < b


@dataclass(frozen=True)
class Decision:
    """一次层级判定的结果。带理由，因为"为什么被拦"必须能给人看。"""

    level: Level
    declared: Level
    reasons: tuple[str, ...] = ()
    # 配置里写了更低的档，被忽略了。单独标出来，界面才能提示"你这条没生效"。
    ignored_downgrade: bool = False

    @property
    def raised(self) -> bool:
        return self.level > self.declared

    def as_dict(self) -> dict:
        return {
            "level": int(self.level),
            "label": self.level.label,
            "declared": int(self.declared),
            "reasons": list(self.reasons),
            "ignored_downgrade": self.ignored_downgrade,
        }


def _parse_hhmm(raw: object) -> int | None:
    if not isinstance(raw, str) or ":" not in raw:
        return None
    try:
        h, m = raw.split(":", 1)
        h, m = int(h), int(m)
    except ValueError:
        return None
    if not (0 <= h <= 24 and 0 <= m < 60):
        return None
    return min(h * 60 + m, 24 * 60 - 1)


class LevelPolicy:
    """把"声明档位"翻译成"这一次实际用哪一档"。

    规则来源只有一个：`config.toml` 的 `[policy.levels]`。写法：

        [policy.levels]
        read_file = "L2"                     # 抬到要确认
        delete_file = "L0"                   # 想降级 —— 会被忽略并记理由
        run_command = { level = "L3", from = "08:00", to = "23:00", outside = "L3" }

    也支持 `"*"` 作为通配：给所有动作设一个底线，再按动作单独覆盖。
    两条规则同时命中时取**高**的那一档，理由合并。
    """

    def __init__(self, rules: dict[str, Rule] | None = None, *,
                 clock=None):
        self.rules: dict[str, Rule] = dict(rules or {})
        # 注入时钟是为了测试能站在"半夜"这个位置上。生产环境永远用真实时间。
        self._clock = clock or (lambda: _dt.datetime.now())

    # ------------------------------------------------------------------ 构造
    @classmethod
    def from_config(cls, raw: dict | None, *, clock=None) -> "LevelPolicy":
        rules: dict[str, Rule] = {}
        for name, spec in (raw or {}).items():
            key = str(name).strip()
            if not key:
                continue
            rule = cls._parse_rule(spec)
            if rule is not None:
                rules[key] = rule
        return cls(rules, clock=clock)

    @staticmethod
    def _parse_rule(spec: object) -> Rule | None:
        if isinstance(spec, (str, int)) and not isinstance(spec, bool):
            lv = Level.parse(spec)
            return Rule(level=lv) if lv is not None else None
        if not isinstance(spec, dict):
            return None

        lv = Level.parse(spec.get("level")) if "level" in spec else None
        a = _parse_hhmm(spec.get("from"))
        b = _parse_hhmm(spec.get("to"))
        window = (a, b) if a is not None and b is not None else None
        outside = Level.parse(spec.get("outside")) if "outside" in spec else None
        if lv is None and window is None:
            return None
        return Rule(level=lv, window=window,
                    outside=outside if outside is not None else Level.L2)

    # ------------------------------------------------------------------ 判定
    def resolve(self, action: str, declared: Level,
                now: _dt.datetime | None = None) -> Decision:
        """算出这一次的档位。**永远 >= declared**。"""
        moment = now or self._clock()
        minute = moment.hour * 60 + moment.minute
        reasons: list[str] = []
        level = declared
        ignored = False

        # 通配在前、具体在后：具体规则可以继续往上抬，但抬上去就下不来。
        for key in ("*", action):
            rule = self.rules.get(key)
            if rule is None:
                continue
            if rule.level is not None:
                if rule.level > level:
                    level = rule.level
                    reasons.append(f"策略把 {key} 抬到 {rule.level.label}")
                elif rule.level < declared:
                    # 低于声明值的配置一律不生效。记下来，别静默。
                    ignored = True
                    reasons.append(
                        f"配置想把 {key} 降到 {rule.level.label}，"
                        f"低于动作声明的 {declared.label}，已忽略")
            if rule.window is not None and not rule.in_window(minute):
                if rule.outside > level:
                    level = rule.outside
                a, b = rule.window
                reasons.append(
                    f"{moment:%H:%M} 不在 {a // 60:02d}:{a % 60:02d}–"
                    f"{b // 60:02d}:{b % 60:02d} 之内，按 {rule.outside.label} 处理")
            elif rule.window is not None and rule.level is None:
                # 只配了时间段、没配档位：窗口内维持声明值，什么都不用记。
                pass

        return Decision(level=level, declared=declared,
                        reasons=tuple(reasons), ignored_downgrade=ignored)

    def describe(self) -> list[dict]:
        """给界面/接口看的规则清单。用户得能查"我到底配了什么"。"""
        out = []
        for name, r in sorted(self.rules.items()):
            out.append({
                "action": name,
                "level": r.level.label if r.level is not None else None,
                "window": (f"{r.window[0] // 60:02d}:{r.window[0] % 60:02d}-"
                           f"{r.window[1] // 60:02d}:{r.window[1] % 60:02d}"
                           ) if r.window else None,
                "outside": r.outside.label,
            })
        return out


__all__ = ["Level", "Rule", "Decision", "LevelPolicy", "level_of_risk"]
