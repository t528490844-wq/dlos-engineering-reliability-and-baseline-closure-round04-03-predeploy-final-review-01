"""降级态 —— 系统开始连续出错时，把自己收回到"只能聊天"。

**为什么需要这个。**
一个动作反复失败，通常意味着环境已经不是"能干活"的状态了：磁盘满了、
权限被改、驱动掉了、模型开始胡说。这时候继续放它去执行，是把小故障
放大成事故的最短路径。真正的管家在发现自己手抖时会停下来，
而不是更用力地试。

**为什么阈值是 5 而不是 3。**
计数只算"硬失败"（异常 / 验证没过），而 `run_command` 退出码非 0 也算
验证没过 —— 打错三次命令就会降级。5 次是"连打错五个命令还不换思路"
的分界线；正常使用中，中间任何一个动作成功都会清零，所以它只对
"持续性的坏"敏感，对"手滑"不敏感。

**为什么恢复要多因子。**
降级态是"我可能被人接管了"和"我可能坏了"的共同表现。单靠再输一次
密码就恢复，等于让拿到密码的人可以无限刷 —— 而那正是降级想防的事。
所以恢复 = 密码 + 第二样东西（生物，或者一句明确的确认短语），
再加一段冷却。本机没有摄像头/麦克风，第二因子目前退化为确认短语，
这条退化路径是**显式写出来的**，不是假装多因子。

**为什么状态在内存里。**
降级是"这一次会话的自我怀疑"，不是持久属性。写进磁盘的话，
一次异常退出会让程序永远起在降级态，而用户完全不知道发生了什么。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

# 触发降级的失败状态。denied / rejected 不算 —— 那是**正确行为**：
# 用户拒绝、参数非法、复核拦下，都说明系统在正常工作。
FAILURE_STATUS = frozenset({"failed", "unverified"})

# 恢复用的确认短语。不是"再点一次确定"——要点就得打字，打字这个动作
# 本身就在打断肌肉记忆，比一个可以闭眼点的按钮强。
ACK_PHRASE = "我确认恢复"


class DegradedError(Exception):
    """降级态下拒绝执行。消息里必须出现"权限已降级"，界面直接展示它。"""


@dataclass
class Degrader:
    threshold: int = 5
    window_s: float = 600.0        # 只在最近 10 分钟内的失败参与计数
    cooldown_s: float = 30.0       # 进入降级后至少等这么久才能恢复

    _fails: list[tuple[float, str]] = field(default_factory=list)
    _since: float = 0.0
    _reason: str = ""

    # ------------------------------------------------------------------ 记录
    def record(self, status: str, action: str, now: float | None = None) -> bool:
        """记一次执行结果。返回"这次是否刚好触发了降级"。"""
        t = time.time() if now is None else now
        if status in FAILURE_STATUS:
            self._fails.append((t, action))
            self._prune(t)
            if not self.degraded and len(self._fails) >= self.threshold:
                self._since = t
                names = "、".join(dict.fromkeys(a for _, a in self._fails))
                self._reason = (f"连续 {len(self._fails)} 次执行失败（{names}），"
                                f"已收回到仅对话")
                return True
            return False
        # 成功即清零。降级态下不会有成功，所以这里只影响"还没降级"的阶段。
        if status in ("verified", "denied", "rejected"):
            self._fails.clear()
        return False

    def _prune(self, now: float) -> None:
        cut = now - self.window_s
        self._fails = [x for x in self._fails if x[0] >= cut]

    # ------------------------------------------------------------------ 状态
    @property
    def degraded(self) -> bool:
        return self._since > 0

    def snapshot(self, now: float | None = None) -> dict:
        t = time.time() if now is None else now
        return {
            "degraded": self.degraded,
            "reason": self._reason,
            "since": self._since,
            "elapsed_s": int(t - self._since) if self.degraded else 0,
            "cooldown_left_s": max(0, int(self.cooldown_s - (t - self._since)))
                               if self.degraded else 0,
            "failures": len(self._fails),
            "threshold": self.threshold,
            "window_s": int(self.window_s),
        }

    def check(self) -> None:
        """降级态下抛错。消息里带"权限已降级"—— 界面靠它识别。"""
        if not self.degraded:
            return
        raise DegradedError(
            f"权限已降级：{self._reason or '系统处于降级态'}。"
            f"恢复需要密码 + 第二因子，在「安全」页操作"
        )

    # ------------------------------------------------------------------ 恢复
    def recover(self, *, password_ok: bool, factor: str = "",
                factor_ok: bool = False, now: float | None = None) -> tuple[bool, str]:
        """尝试恢复。返回 (成功, 说明)。

        三个条件缺一不可：密码对、第二因子对、冷却期已过。
        任何一个不满足都**保持降级**，并且失败原因要说清楚 ——
        "恢复失败"这四个字帮不了任何人。
        """
        if not self.degraded:
            return True, "当前不在降级态"
        t = time.time() if now is None else now

        left = self.cooldown_s - (t - self._since)
        if left > 0:
            return False, f"冷却中，还要等 {int(left) + 1} 秒"
        if not password_ok:
            return False, "密码不正确"
        if not factor:
            return False, "缺少第二因子（生物识别或确认短语）"
        if not factor_ok:
            return False, "第二因子未通过"

        self._since = 0.0
        self._reason = ""
        self._fails.clear()
        return True, "已恢复"

    def force_recover(self, why: str = "") -> None:
        """给"人工介入"留的口子：重启进程也算一次人工介入。

        降级状态在内存里，所以重启天然就恢复了 —— 这个函数只是让
        "主动清掉"这件事有个明确入口，而不是靠重启去绕过。
        """
        self._since = 0.0
        self._reason = ""
        self._fails.clear()


__all__ = ["Degrader", "DegradedError", "ACK_PHRASE", "FAILURE_STATUS"]
