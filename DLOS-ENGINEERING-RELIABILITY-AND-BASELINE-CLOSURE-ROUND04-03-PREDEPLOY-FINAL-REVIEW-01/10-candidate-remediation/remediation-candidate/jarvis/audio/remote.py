"""把浏览器推来的 PCM 当成麦克风。

## 为什么要有这个

`capture.Recorder` 开的是本机声卡。但语音的采集点有两个候选：

| 采集点 | 好处 | 坏处 |
|---|---|---|
| 客户端（浏览器） | 不用给 Python 装音频驱动；用户在网页上点一下就能说话 | 得走 WebSocket 传 PCM |
| 服务端（sounddevice） | 延迟最低 | 要装 sounddevice；只有一个进程能占麦克风 |

两种都要，所以这里做一个**接口完全一致**的替身：上层 `VoicePipeline`
只认 `read(timeout)` / `level` / `running` / `block_ms`，它不该知道
音频是从声卡来的还是从 WebSocket 来的。差别只在"谁来填这个队列" ——
`Recorder` 由 PortAudio 的回调填，这里由 `feed()` 填。

## 帧边界 ≠ 音频边界

WS 的帧边界是**发送方决定的**，和 30ms 的音频块没有任何关系：
一个 20ms 的块可能被拆进两个帧，三个块也可能挤进一个帧。所以这里
必须自己攒 —— 收进来的字节进 `_resid`，攒够 `block_frames` 个样本
才切一块入队，剩下的留着等下一批。直接按帧入队的话，VAD 的能量窗口
会忽长忽短，断句时机跟着抖。

## 格式

只认一种：**16kHz / 单声道 / 16-bit 小端 PCM**。
不做格式协商 —— 采样率不对时识别结果会是乱码而不是报错，那种 bug
查起来极贵。浏览器端负责重采样到 16k（`AudioContext({sampleRate:16000})`
让浏览器自己做，比自己写插值准）。
"""

from __future__ import annotations

import queue
import threading

SAMPLE_RATE = 16000
BLOCK_MS = 30


class RemoteRecorder:
    """和 `Recorder` 同接口，数据来自 `feed()` 而不是声卡。"""

    def __init__(self, *, sample_rate: int = SAMPLE_RATE,
                 block_ms: int = BLOCK_MS, max_blocks: int = 200) -> None:
        self.sample_rate = int(sample_rate)
        self.block_ms = int(block_ms)
        self.device = None
        self.block_frames = max(1, int(self.sample_rate * self.block_ms / 1000))
        self._q: queue.Queue = queue.Queue(maxsize=max_blocks)
        self._lock = threading.Lock()
        self._resid: list[float] = []
        self._running = False
        self._level = 0.0
        self._blocks = 0
        self._bytes = 0
        self._overflow = 0
        self._last_error = ""

    # ------------------------------------------------------------ 状态
    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def level(self) -> float:
        return self._level

    def stats(self) -> dict:
        return {
            "running": self.running,
            "sample_rate": self.sample_rate,
            "block_ms": self.block_ms,
            "blocks": self._blocks,
            "overflow": self._overflow,
            "bytes": self._bytes,
            "source": "remote",
            "device": None,
            "error": self._last_error,
        }

    # ------------------------------------------------------------ 开关
    def start(self) -> None:
        """**不开任何设备**。只是把 running 置真，让上层以为麦开了。

        队列要清空：上一轮残留的音频如果还在，用户一按说话键，
        ASR 会先识别到几十秒前的半句话。
        """
        self.drain()
        with self._lock:
            self._running = True
            self._resid = []

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._resid = []

    # ------------------------------------------------------------ 喂数据
    def feed(self, data: bytes) -> int:
        """收一段 int16le PCM，切块入队。返回这一批切出了几块。

        **收数据不要求 running** —— 前端可能在 `start` 之前就开始推
        （它不知道服务端什么时候处理完），丢掉那些字节等于吃掉用户第一句话。
        """
        if not data:
            return 0
        self._bytes += len(data)
        # 奇数长度：最后一个字节是半个样本，留着和下一批拼
        if len(data) % 2:
            data = data[:-1]
        try:
            import numpy as np
        except Exception:                        # 没有 numpy 时走纯 Python
            n = len(data) // 2
            vals = [int.from_bytes(data[i * 2:i * 2 + 2], "little", signed=True) / 32768.0
                    for i in range(n)]
        else:
            vals = (np.frombuffer(data, dtype="<i2").astype("float32") / 32768.0).tolist()

        with self._lock:
            self._resid.extend(vals)
            out: list[list[float]] = []
            while len(self._resid) >= self.block_frames:
                out.append(self._resid[:self.block_frames])
                del self._resid[:self.block_frames]

        for blk in out:
            self._push(blk)
        return len(out)

    def _push(self, blk: list[float]) -> None:
        self._blocks += 1
        try:
            import numpy as np
            arr = np.asarray(blk, dtype="float32")
            self._level = float(np.sqrt(np.mean(arr * arr)))
        except Exception:
            self._level = 0.0
        try:
            self._q.put_nowait(blk)
        except queue.Full:
            # 和 Recorder 一样丢最旧的：积压的旧音频已经没意义了
            self._overflow += 1
            try:
                self._q.get_nowait()
                self._q.put_nowait(blk)
            except Exception:
                pass

    # ------------------------------------------------------------ 取块
    def read(self, timeout: float = 0.5):
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return None

    def drain(self) -> int:
        n = 0
        while True:
            try:
                self._q.get_nowait()
                n += 1
            except queue.Empty:
                return n

    # ------------------------------------------------------------ 兼容
    @staticmethod
    def list_inputs() -> list[dict]:
        """浏览器采集不需要设备列表。返回空表而不是抛异常 ——
        界面上"没有可选设备"比"设备列表报错"诚实。"""
        return []

    def __enter__(self) -> "RemoteRecorder":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()


__all__ = ["RemoteRecorder", "SAMPLE_RATE", "BLOCK_MS"]
