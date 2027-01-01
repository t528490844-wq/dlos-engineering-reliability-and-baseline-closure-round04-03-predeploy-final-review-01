"""S1.6 预留能力的功能开关（默认全关）。

**为什么另起一份，不塞进 `core/flags.py`。**
`flags.py` 里的五个键（编排器 / 规划层 / DAG / 检查点 / 并发）已经被
`tests/test_flags.py` 钉成"冻结的五个"—— 它们出现在配置、审计、`/api/state`
三处，改名或加键都会破坏历史记录的口径。新能力（L4 最高授权 / ComfyUI /
自我学习）是另一组闸门，配置段也分开：`[reserve]`。

**同样默认全关。** 不写 `[reserve]` 段 = 三个能力全部关闭 = 现有对话、权限、
审计、WS、形态系统、27 项测试的行为一行不变。关着的时候，各模块的入口直接
抛 `*Disabled`，不留下"半开"的路径。

**同样不热切换。** 改开关要重启 —— 理由和 CA-14 一样：进程里一半任务走新路、
一半走老路的状态事后没法解释。

**同样把写错的键挑出来。** 拼错的开关名如果静默忽略，表现就是"我明明开了它
却没生效"，这是最难查的一类问题。`[reserve]` 里的嵌套表（如 `redlines`）不是
开关，跳过不报。
"""

from __future__ import annotations

from dataclasses import dataclass, replace

# 开关名 → 一句话说明（唯一事实来源）。
RESERVE_KNOWN = {
    "sovereign_l4_enabled": "L4 / SOVEREIGN 最高授权（三重生物认证 + 令牌 + 缓冲段）",
    "comfyui_enabled": "ComfyUI 本地生成能力适配器（独立进程，按需启动）",
    "self_learning_enabled": "自我学习循环（空闲调度，只产出草稿/建议/沙箱验证）",
}

_TRUE = {"1", "true", "yes", "on", "y", "t", "开", "是"}
_FALSE = {"0", "false", "no", "off", "n", "f", "关", "否", ""}


def _truthy(v: object) -> bool:
    """和 `core/flags.py` 同一条规则：`bool("false")` 是 True，这里必须挡掉。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    s = str(v).strip().lower()
    if s in _TRUE:
        return True
    if s in _FALSE:
        return False
    return False          # 认不出来的值一律当"关"


@dataclass(frozen=True)
class ReserveFlags:
    """三个预留能力各自的闸门。**默认全关 = 什么都没变。**"""

    sovereign_l4_enabled: bool = False
    comfyui_enabled: bool = False
    self_learning_enabled: bool = False
    unknown: tuple[str, ...] = ()

    def on(self, name: str) -> bool:
        if name not in RESERVE_KNOWN:
            raise KeyError(f"未知预留开关：{name}（已知：{', '.join(RESERVE_KNOWN)}）")
        return bool(getattr(self, name))

    def as_dict(self) -> dict:
        return {k: self.on(k) for k in RESERVE_KNOWN}

    def describe(self) -> list[dict]:
        return [
            {"name": k, "on": self.on(k), "desc": v,
             "fallback": "关着时该能力不存在，现有行为不变" if not self.on(k) else ""}
            for k, v in RESERVE_KNOWN.items()
        ]

    def with_flag(self, name: str, value: bool) -> "ReserveFlags":
        if name not in RESERVE_KNOWN:
            raise KeyError(f"未知预留开关：{name}")
        return replace(self, **{name: bool(value)})

    @classmethod
    def from_config(cls, raw: object) -> "ReserveFlags":
        """从 `config.toml` 的 `[reserve]` 段读。

        嵌套表（例如 `[reserve.redlines]` 读进来是 dict）属于其它预留配置，
        不是开关，跳过且不算 unknown。
        """
        if not isinstance(raw, dict):
            return cls()
        vals: dict[str, bool] = {}
        unknown: list[str] = []
        for key_raw, v in raw.items():
            key = str(key_raw).strip().lower()
            if isinstance(v, dict):
                continue                      # [reserve.redlines] 之类的子表
            if key in RESERVE_KNOWN:
                vals[key] = _truthy(v)
            else:
                unknown.append(key)
        return cls(**vals, unknown=tuple(sorted(set(unknown))))


__all__ = ["ReserveFlags", "RESERVE_KNOWN"]
