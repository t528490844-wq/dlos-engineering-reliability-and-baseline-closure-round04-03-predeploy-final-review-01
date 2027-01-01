"""权限与风险策略。

这是"绝对安全"的落点。核心思想：
1. 白名单，不是黑名单。没被允许的一律拒绝。
2. 破坏性动作永远二次确认，不给开关关掉。
3. 路径必须落在允许目录内，防止路径穿越。
"""

from __future__ import annotations

import os
from enum import Enum
from pathlib import Path
from typing import Callable

from .levels import Decision, Level, LevelPolicy, level_of_risk


class Risk(str, Enum):
    SAFE = "safe"                # 只读，无需确认
    MEDIUM = "medium"            # 有副作用但可撤销，默认确认
    DESTRUCTIVE = "destructive"  # 不可逆，永远确认

    @property
    def level(self) -> int:
        """界面上的 L0–L3 档位。

        L1（有副作用但完全可逆、只需事后告知）目前**没有任何动作落在那里**。
        这里不为了凑齐四档去拆 MEDIUM —— 那会让审计里出现两个含义相同的等级，
        查记录时分不清"当时到底弹没弹窗"。等真有动作需要它时再加。
        """
        return {"safe": 0, "medium": 2, "destructive": 3}.get(self.value, 2)


class PolicyError(Exception):
    """策略拒绝执行。"""


class Policy:
    def __init__(
        self,
        app_whitelist: list[str] | None = None,
        dir_whitelist: list[str] | None = None,
        auto_confirm_medium: bool = False,
        confirm_fn: Callable[[str], bool] | None = None,
        levels: LevelPolicy | None = None,
    ):
        self.app_whitelist = {a.lower() for a in (app_whitelist or [])}
        self.dir_whitelist = [Path(d).resolve() for d in (dir_whitelist or [])]
        self.auto_confirm_medium = auto_confirm_medium
        self.confirm_fn = confirm_fn or self._default_confirm
        # 层级策略：把"动作声明的档位"翻译成"这一次实际用哪一档"。
        # 不传就是一个空策略 —— 此时行为和没有这一层完全一致，
        # 老测试、老调用方一行都不用改。
        self.levels = levels or LevelPolicy()
        # 本会话内被"本会话允许"放行过的 L2 动作名。**只活在这个进程里**，
        # 重启即清空：免检的范围必须跟"这一次坐下来用它"对齐，
        # 写进配置文件就会变成"上个月手滑点过一次，从此永久免检"。
        self.session_allow: set[str] = set()

    @staticmethod
    def _default_confirm(prompt: str) -> bool:
        try:
            ans = input(f"{prompt} [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        return ans in ("y", "yes", "是")

    def check_app(self, name: str) -> None:
        if not self.app_whitelist:
            raise PolicyError("应用白名单为空，拒绝启动任何程序")
        if name.lower() not in self.app_whitelist:
            raise PolicyError(
                f"应用 {name} 不在白名单内。允许的：{sorted(self.app_whitelist)}"
            )

    def check_path(self, path: str | Path) -> Path:
        if not self.dir_whitelist:
            raise PolicyError("目录白名单为空，拒绝对任何路径操作")
        p = Path(path).expanduser().resolve()
        for allowed in self.dir_whitelist:
            try:
                p.relative_to(allowed)
                return p
            except ValueError:
                continue
        raise PolicyError(
            f"路径 {p} 不在允许目录内。允许的：{[str(d) for d in self.dir_whitelist]}"
        )

    def needs_confirmation(self, risk: Risk) -> bool:
        """这个风险等级是否需要人点头。DESTRUCTIVE 永远返回 True。"""
        return self.needs_confirmation_level(level_of_risk(risk))

    def needs_confirmation_level(self, level: Level) -> bool:
        """按**生效档位**判断要不要弹窗。

        和 `needs_confirmation(risk)` 的区别：那个只看动作声明的风险，
        这个看"策略层算完之后"的档位。配置把 `read_file` 抬到 L2 之后，
        走这条才会弹窗 —— 只读声明值的话，配置等于白写。

        `auto_confirm_medium` 只豁免 L2。L3 是"不可逆"，那个开关的文案
        说的是"中等风险"，没有理由让它顺手把不可逆也放了。
        """
        if level <= Level.L1:
            return False
        if level == Level.L2 and self.auto_confirm_medium:
            return False
        return True

    def decide(self, action: str, risk: Risk, now=None) -> Decision:
        """算出这一次的档位。策略层是纯函数，不改任何状态。"""
        return self.levels.resolve(action, level_of_risk(risk), now)

    def session_allowed(self, action: str, risk: Risk) -> bool:
        """这个动作在本会话内是否已经免检。

        **只对 MEDIUM 生效**：DESTRUCTIVE 每次都要人点头。
        放开的话，一次"本会话允许"就把不可逆动作变成长期免检，
        而那个复选框的文案说的是"同类操作" —— 用户不会认为它包含删除。
        """
        return risk == Risk.MEDIUM and action in self.session_allow

    def session_allowed_level(self, action: str, level: Level) -> bool:
        """按生效档位判断免检。L2 才谈得上"本会话允许"。"""
        return level == Level.L2 and action in self.session_allow

    def allow_for_session(self, action: str, risk: Risk) -> None:
        """记住"本会话允许"。DESTRUCTIVE 直接忽略，不报错 ——
        前端不该提供这个选项，但后端不能靠前端守规矩。"""
        if risk == Risk.MEDIUM:
            self.session_allow.add(action)

    def allow_for_session_level(self, action: str, level: Level) -> None:
        if level == Level.L2:
            self.session_allow.add(action)

    def forget_session_allow(self) -> None:
        self.session_allow.clear()

    def confirm(self, risk: Risk, description: str,
                confirm_fn: Callable[[str], bool] | None = None) -> bool:
        fn = confirm_fn or self.confirm_fn
        return bool(fn(f"[{risk.value}] 即将执行：{description}。确认？"))

    def gate(self, risk: Risk, description: str,
             confirm_fn: Callable[[str], bool] | None = None) -> bool:
        """返回 True 表示放行。DESTRUCTIVE 永不自动放行。"""
        if not self.needs_confirmation(risk):
            return True
        return self.confirm(risk, description, confirm_fn)


def resolve_data_dir(raw: str) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = Path(os.getcwd()) / p
    p.mkdir(parents=True, exist_ok=True)
    return p
