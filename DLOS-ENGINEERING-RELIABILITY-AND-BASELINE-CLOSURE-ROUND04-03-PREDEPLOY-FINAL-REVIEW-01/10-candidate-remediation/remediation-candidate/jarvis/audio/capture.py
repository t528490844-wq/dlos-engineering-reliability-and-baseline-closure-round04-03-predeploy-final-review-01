"""从麦克风拿 PCM 块。

只做一件事：**开一条流，把块按顺序吐出来。** 不判断有没有人说话（那是 vad），
不转文字（那是 asr）。这样它可以单独测 —— "能录到声音"和"能听懂"是两件事，
混在一个类里的时候，录不到和听不懂在日志里长得一样。

## 为什么固定 16k 单声道

ASR 模型基本都吃 16k 单声道。麦克风通常给 44.1k / 48k 双声道。
`sounddevice` 传 `samplerate=16000 channels=1` 时 PortAudio 会在驱动层
做转换（WASAPI 共享模式下系统自己重采样），拿到的就是 16k 单声道 float32。

**不在 Python 里重采样** —— 用 numpy 手写一个线性插值只要十行，
但它的质量不如驱动层，而且会在每块之间产生接缝（重采样需要跨块的尾部样本）。
让 PortAudio 做，它是连续的。

## 块大小

`block_ms=30` → 16k × 0.03 = 480 个样本。30ms 是 VAD 的常用粒度：
更细会让"能量"抖动得厉害，更粗会让断句延迟到 100ms 以上。
"""

from __future__ import annotations

import queue
import threading
import time
from typing import Any

SAMPLE_RATE = 16000
BLOCK_MS = 30


class RecorderError(RuntimeError):
    """录音开不起来。**消息要能直接给用户看** —— 它多半会显示在界面上。"""


class Recorder:
    """麦克风。可以反复 start/stop，每次 start 是一条新流。"""

    def __init__(self, *, sample_rate: int = SAMPLE_RATE,
                 block_ms: int = BLOCK_MS, device: int | None = None,
                 max_blocks: int = 200) -> None:
        self.sample_rate = int(sample_rate)
        self.block_ms = int(block_ms)
        self.device = device
        self.block_frames = max(1, int(self.sample_rate * self.block_ms / 1000))
        # 队列满时**丢最旧的**，不是丢最新的。语音是实时的：
        # 积压的旧音频已经没有意义，而丢掉最新的会让"刚说的话"缺失。
        self._q: queue.Queue = queue.Queue(maxsize=max_blocks)
        self._stream: Any = None
        self._lock = threading.Lock()
        self._overflow = 0
        self._blocks = 0
        self._level = 0.0
        self._last_error = ""

    # ------------------------------------------------------------ 状态
    @property
    def running(self) -> bool:
        with self._lock:
            return self._stream is not None

    @property
    def level(self) -> float:
        """最近一块的 RMS 电平，0..1。界面用它画麦克风波形。"""
        return self._level

    def stats(self) -> dict:
        return {
            "running": self.running,
            "sample_rate": self.sample_rate,
            "block_ms": self.block_ms,
            "blocks": self._blocks,
            "overflow": self._overflow,
            "device": self.device,
            "error": self._last_error,
        }

    # ------------------------------------------------------------ 设备
    @staticmethod
    def list_inputs() -> list[dict]:
        """列出可用输入设备。**失败返回空表，不抛异常** ——
        没有麦克风的机器上，界面只是没有可选设备，不该因此崩掉。"""
        try:
            import sounddevice as sd
        except Exception:
            return []
        out: list[dict] = []
        try:
            for i, d in enumerate(sd.query_devices()):
                if int(d.get("max_input_channels") or 0) <= 0:
                    continue
                out.append({
                    "index": i,
                    "name": str(d.get("name") or ""),
                    "channels": int(d.get("max_input_channels") or 0),
                    "samplerate": int(float(d.get("default_samplerate") or 0)),
                    "default": False,
                })
            try:
                default = sd.query_devices(kind="input")
                name = str(default.get("name") or "")
                for d in out:
                    if d["name"] == name:
                        d["default"] = True
                        break
            except Exception:
                pass
        except Exception:
            return out
        return out

    # ------------------------------------------------------------ 开关
    def start(self) -> None:
        """开流。已经在跑就什么也不做（幂等）。"""
        with self._lock:
            if self._stream is not None:
                return
        try:
            import sounddevice as sd
        except Exception as e:
            raise RecorderError(
                "录音不可用：没装 sounddevice（pip install sounddevice）"
            ) from e

        # 清掉上一轮的残留。不清的话，重新开麦时第一块可能是几十秒前的音频。
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                break

        def _cb(indata, frames, time_info, status):  # noqa: ANN001
            # 这个函数在 PortAudio 的线程里跑，**必须立刻返回**。
            # 任何耗时操作（包括 print）都会让音频回调超时，表现是爆音和丢块。
            try:
                self._blocks += 1
                if status:
                    self._last_error = str(status)
                # indata 是 (frames, channels) 的 float32，单声道取第 0 列
                mono = indata[:, 0] if getattr(indata, "ndim", 1) > 1 else indata
                # 电平：RMS。用 numpy 是因为这里每秒要算 33 次，
                # 纯 Python 的 sum/len 在这个频率下会成为可感知的开销。
                try:
                    import numpy as np
                    self._level = float(np.sqrt(np.mean(mono * mono)))
                except Exception:
                    self._level = 0.0
                self._q.put_nowait(mono.copy())
            except queue.Full:
                self._overflow += 1
                try:
                    self._q.get_nowait()
                    self._q.put_nowait(mono.copy())
                except Exception:
                    pass
            except Exception as e:
                self._last_error = f"回调：{type(e).__name__}: {e}"

        try:
            stream = sd.InputStream(
                samplerate=self.sample_rate,
                blocksize=self.block_frames,
                channels=1,
                dtype="float32",
                device=self.device,
                callback=_cb,
            )
            stream.start()
        except Exception as e:
            raise RecorderError(f"打不开麦克风：{type(e).__name__}: {e}") from e

        with self._lock:
            self._stream = stream
        self._last_error = ""

    def stop(self) -> None:
        with self._lock:
            stream, self._stream = self._stream, None
        if stream is None:
            return
        try:
            stream.stop()
            stream.close()
        except Exception:
            pass

    # ------------------------------------------------------------ 取块
    def read(self, timeout: float = 0.5):
        """拿一块。超时返回 None（**不是抛异常** —— 主循环靠它做心跳）。"""
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return None

    def drain(self) -> int:
        """清空队列，返回丢掉几块。PTT 松开后要丢掉尾部噪声时用。"""
        n = 0
        while True:
            try:
                self._q.get_nowait()
                n += 1
            except queue.Empty:
                return n

    def __enter__(self) -> "Recorder":
        self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop()


def probe(seconds: float = 2.0) -> dict:
    """录一小段，报"有没有声音"。给自检用 —— 用户问"麦克风到底通不通"时，
    这是唯一能给出确定答案的东西（看电平，不看设备列表）。"""
    r = Recorder()
    out = {"ok": False, "peak": 0.0, "blocks": 0, "error": ""}
    try:
        r.start()
        t0 = time.time()
        peak = 0.0
        while time.time() - t0 < seconds:
            blk = r.read(timeout=0.3)
            if blk is None:
                continue
            out["blocks"] += 1
            try:
                import numpy as np
                peak = max(peak, float(np.max(np.abs(blk))))
            except Exception:
                pass
        out["peak"] = peak
        out["ok"] = peak > 0.005
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    finally:
        r.stop()
    return out


__all__ = ["Recorder", "RecorderError", "SAMPLE_RATE", "probe"]
