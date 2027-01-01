"""断句：这段是不是人在说话，他说完了没有。

## 为什么不用 webrtcvad

`webrtcvad` 要额外一个 C 扩展，且它对中文的调参不敏感（它判的是
"像不像人声"的频谱特征，语言无关）。而实际决定断句好不好用的是三件事：
底噪估计、起始延迟、收尾延迟 —— 这三样都得自己调，用不用它都一样。
所以直接用能量阈值，零依赖，参数全在明处。

**能量阈值的真实短板不是"吵的时候不准"，是"安静的时候太准"。**
空调声、风扇声都是稳定的低能量，底噪估计会把它们吸收进去；
但如果底噪估计一开始就错了（用户按下说话时环境正好很吵），
整段会被判成"一直在说"，断不了句。所以底噪要**只降不升**地跟：
突然变吵不跟，慢慢变吵才跟。这样"人开始说话"永远比底噪快一步。

## 状态机

    idle ──连续 start_ms 有声──→ talking ──连续 hang_ms 无声──→ end
      ↑                                                          │
      └──────────────────────────────────────────────────────────┘

`end` 那一刻 `buffer` 里就是完整的一段话（前后各留一点 padding）。
pipeline 拿到 `end` 就把它交给 ASR。
"""

from __future__ import annotations

import math
from typing import Any

SAMPLE_RATE = 16000


def rms(block: Any) -> float:
    """一块的均方根。numpy 在就用 numpy，不在就退回纯 Python ——
    这个函数每秒调 33 次，纯 Python 也扛得住（480 个 float 求和）。"""
    try:
        import numpy as np
        a = np.asarray(block, dtype="float32")
        if a.size == 0:
            return 0.0
        return float(np.sqrt(np.mean(a * a)))
    except Exception:
        n = len(block) if hasattr(block, "__len__") else 0
        if not n:
            return 0.0
        s = 0.0
        for v in block:
            s += float(v) * float(v)
        return math.sqrt(s / n)


class EnergyVad:
    """能量阈值断句器。

    参数全部以毫秒给，内部换算成块数 —— 因为"30 块"这种说法
    在 block_ms 改了之后就不再是同一个时长，而"900 毫秒"永远是 900 毫秒。
    """

    def __init__(self, *, sample_rate: int = SAMPLE_RATE, block_ms: int = 30,
                 mult: float = 2.6, start_ms: int = 90, hang_ms: int = 620,
                 min_ms: int = 320, max_ms: int = 20000,
                 pad_ms: int = 180, floor_min: float = 0.0016) -> None:
        self.sample_rate = int(sample_rate)
        self.block_ms = max(1, int(block_ms))
        self.mult = float(mult)
        # 底噪下限。安静房间里 RMS 可能低到 0.0002，这时候任何一点声音
        # 都是"10 倍底噪"，会把键盘声判成语音。给一个地板值挡住它。
        self.floor_min = float(floor_min)

        self._start_blocks = max(1, int(start_ms / self.block_ms))
        self._hang_blocks = max(1, int(hang_ms / self.block_ms))
        self._min_blocks = max(1, int(min_ms / self.block_ms))
        self._max_blocks = max(self._min_blocks, int(max_ms / self.block_ms))
        self._pad_blocks = max(0, int(pad_ms / self.block_ms))

        self.floor = self.floor_min
        self._warm = 0              # 底噪估计用了几块
        self._loud_run = 0          # 连续有声块数
        self._quiet_run = 0         # 连续无声块数
        self.state = "idle"
        self.buffer: list[Any] = []
        self._pre: list[Any] = []   # 开始说话之前的几块，留着当 padding
        self.peak = 0.0
        self.reason = ""

    # ------------------------------------------------------------ 参数
    def threshold(self) -> float:
        return max(self.floor * self.mult, self.floor_min * self.mult)

    def reset(self) -> None:
        self.state = "idle"
        self.buffer = []
        self._pre = []
        self._loud_run = 0
        self._quiet_run = 0
        self.peak = 0.0
        self.reason = ""

    # ------------------------------------------------------------ 主循环
    def push(self, block: Any) -> str:
        """喂一块，返回状态。

        返回值只有四种：
            idle     还没开始（这句话不归你管）
            start    刚开始（第一块进 buffer，界面可以把灯点亮）
            talking  说着呢
            end      说完了，`buffer` 里是完整的一段
        """
        e = rms(block)
        thr = self.threshold()

        # 底噪估计：**只在安静的时候更新，而且只往下跟得快**。
        # 一直按双向 EMA 跟的话，用户连续说 10 秒，底噪会被语音拉高，
        # 说到第 8 秒时阈值已经高到判不出"还在说"，提前断句。
        if self._warm < 12:
            # 前 12 块（约 360ms）快速收敛：取最小值，
            # 因为"用户按下说话的第一瞬间"通常还没开口
            self.floor = max(self.floor_min, min(self.floor, e) if self._warm else e)
            self._warm += 1
        elif self.state == "idle":
            if e < self.floor:
                self.floor = 0.75 * self.floor + 0.25 * e      # 变安静：跟
            elif e < self.floor * 1.8:
                self.floor = 0.98 * self.floor + 0.02 * e      # 慢慢变吵：慢慢跟
            # 突然变吵（> 1.8 倍）不跟 —— 那大概率就是人在说话

        loud = e > thr

        if self.state == "idle":
            if loud:
                self._loud_run += 1
                self._pre.append(block)
                if len(self._pre) > self._pad_blocks:
                    self._pre.pop(0)
                if self._loud_run >= self._start_blocks:
                    self.state = "talking"
                    self.buffer = list(self._pre)
                    self._pre = []
                    self.peak = max(self.peak, e)
                    return "start"
            else:
                self._loud_run = 0
                self._pre.append(block)
                if len(self._pre) > self._pad_blocks:
                    self._pre.pop(0)
            return "idle"

        # talking
        self.buffer.append(block)
        self.peak = max(self.peak, e)
        if loud:
            self._quiet_run = 0
        else:
            self._quiet_run += 1

        if self._quiet_run >= self._hang_blocks:
            # 尾部 padding：把刚才那几块静音也带上，ASR 对截断的尾音更敏感
            self.reason = "silence"
            return self._finish()
        if len(self.buffer) >= self._max_blocks:
            # 说太久了。**不能无限攒** —— 内存和 ASR 的延迟都扛不住。
            # 强制断一句，剩下的继续听。
            self.reason = "max_len"
            return self._finish()
        return "talking"

    def _finish(self) -> str:
        if len(self.buffer) < self._min_blocks:
            # 太短：咳嗽、敲键盘、关门声。丢掉，但**不丢底噪学习** ——
            # 这些声音恰恰是底噪的一部分。
            self.reset()
            self.reason = "too_short"
            return "idle"
        self.state = "idle"
        return "end"

    # ------------------------------------------------------------ 取结果
    def take(self):
        """把 buffer 取走并清空。返回 (音频, 时长毫秒)。

        音频是一个 list of blocks，交给 asr 前由 asr 自己拼 ——
        这里不 import numpy，保持"VAD 只做判断"的边界。
        """
        blocks, self.buffer = self.buffer, []
        ms = len(blocks) * self.block_ms
        self.reset()
        return blocks, ms

    def snapshot(self) -> dict:
        return {
            "state": self.state,
            "floor": round(self.floor, 6),
            "threshold": round(self.threshold(), 6),
            "buffered_ms": len(self.buffer) * self.block_ms,
            "peak": round(self.peak, 4),
            "reason": self.reason,
        }


__all__ = ["EnergyVad", "rms", "SAMPLE_RATE"]
