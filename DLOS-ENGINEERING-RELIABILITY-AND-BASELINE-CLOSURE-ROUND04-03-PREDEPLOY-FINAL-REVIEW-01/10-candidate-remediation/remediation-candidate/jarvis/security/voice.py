"""声纹因子：Windows 原生录音 + MFCC 特征 + 余弦相似度。

不依赖 sounddevice / librosa / torch：
- 录音走 `winmm.dll` 的 waveIn 系列（系统自带，无需任何包）；
- 特征走 numpy 实现的 MFCC（预加重 → 分帧 → 汉明窗 → FFT → Mel 滤波器组 → log → DCT）。

声纹不是"听清你在说什么"，而是"你的声道形状长什么样"。
所以特征只看频谱包络（MFCC），不看内容 —— 说不同的字也能认出来。

安全边界要说清楚：这是**说话人验证**，不是工业级反欺诈。
录音回放（用你的录音骗过它）无法防御，所以它只作为密码之上的第二因子，
不单独承担"绝对安全"的责任。
"""

from __future__ import annotations

import ctypes
import struct
import sys
from ctypes import wintypes

from .deps import ensure_deps

# 必须先挂上 E 盘依赖目录，再 import numpy
ensure_deps()

import numpy as np  # noqa: E402

SR = 16000
CHANNELS = 1
BITS = 16
FRAME_LEN = 400      # 25 ms
HOP = 160            # 10 ms
N_FFT = 512
N_MELS = 26
N_MFCC = 13
MIN_SECONDS = 1.5


class VoiceError(Exception):
    pass


# ------------------------------------------------------------------ 录音

if sys.platform == "win32":
    _winmm = ctypes.windll.winmm
else:
    _winmm = None

WAVE_MAPPER = -1
WAVE_FORMAT_PCM = 1
CALLBACK_NULL = 0
WHDR_DONE = 0x00000001


class _WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


class _WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_void_p),
        ("dwBufferLength", wintypes.DWORD),
        ("dwBytesRecorded", wintypes.DWORD),
        ("dwUser", ctypes.c_void_p),
        ("dwFlags", wintypes.DWORD),
        ("dwLoops", wintypes.DWORD),
        ("lpNext", ctypes.c_void_p),
        ("reserved", ctypes.c_void_p),
    ]


def mic_count() -> int:
    if _winmm is None:
        return 0
    try:
        return int(_winmm.waveInGetNumDevs())
    except Exception:
        return 0


def record(seconds: float = 2.5) -> np.ndarray:
    """录一段音频，返回 [-1,1] 的 float32 波形。"""
    if _winmm is None:
        raise VoiceError("当前系统不支持原生录音（仅 Windows）")
    if mic_count() == 0:
        raise VoiceError("没有检测到麦克风")

    n_samples = int(SR * seconds)
    n_bytes = n_samples * 2  # 16-bit mono

    wfx = _WAVEFORMATEX(
        WAVE_FORMAT_PCM, CHANNELS, SR,
        SR * CHANNELS * BITS // 8, CHANNELS * BITS // 8, BITS, 0,
    )
    hwi = ctypes.c_void_p()
    rc = _winmm.waveInOpen(ctypes.byref(hwi), WAVE_MAPPER, ctypes.byref(wfx), 0, 0, CALLBACK_NULL)
    if rc != 0:
        raise VoiceError(f"打开麦克风失败（错误码 {rc}）。请在系统设置里允许应用访问麦克风")

    buf = ctypes.create_string_buffer(n_bytes)
    hdr = _WAVEHDR(ctypes.cast(buf, ctypes.c_void_p), n_bytes, 0, None, 0, 0, None, None)

    try:
        if _winmm.waveInPrepareHeader(hwi, ctypes.byref(hdr), ctypes.sizeof(hdr)) != 0:
            raise VoiceError("准备录音缓冲失败")
        if _winmm.waveInAddBuffer(hwi, ctypes.byref(hdr), ctypes.sizeof(hdr)) != 0:
            raise VoiceError("挂载录音缓冲失败")
        if _winmm.waveInStart(hwi) != 0:
            raise VoiceError("启动录音失败")

        import time
        time.sleep(seconds + 0.15)  # 等缓冲填满
        _winmm.waveInReset(hwi)

        got = int(hdr.dwBytesRecorded) or n_bytes
        raw = buf.raw[:got]
    finally:
        try:
            _winmm.waveInUnprepareHeader(hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
        except Exception:
            pass
        _winmm.waveInClose(hwi)

    if len(raw) < SR * 2 * MIN_SECONDS:
        raise VoiceError(f"录音太短（{len(raw)/2/SR:.1f} 秒），至少需要 {MIN_SECONDS} 秒")

    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if samples.size < 64:
        raise VoiceError("录音数据异常")
    return samples


# ------------------------------------------------------------------ 特征

def _mel_filterbank(n_mels: int = N_MELS, n_fft: int = N_FFT, sr: int = SR) -> np.ndarray:
    def hz2mel(hz):
        return 2595.0 * np.log10(1.0 + hz / 700.0)

    def mel2hz(mel):
        return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)

    mel_pts = np.linspace(hz2mel(20), hz2mel(sr / 2), n_mels + 2)
    hz_pts = mel2hz(mel_pts)
    bins = np.floor((n_fft + 1) * hz_pts / sr).astype(int)
    bins = np.clip(bins, 0, n_fft // 2)

    fb = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float32)
    for m in range(1, n_mels + 1):
        lo, mid, hi = bins[m - 1], bins[m], bins[m + 1]
        if mid == lo:
            mid = lo + 1
        if hi == mid:
            hi = mid + 1
        for k in range(lo, min(mid, fb.shape[1])):
            fb[m - 1, k] = (k - lo) / max(mid - lo, 1)
        for k in range(mid, min(hi, fb.shape[1])):
            fb[m - 1, k] = (hi - k) / max(hi - mid, 1)
    return fb


_FB = _mel_filterbank()


def _dct_matrix(n_out: int, n_in: int) -> np.ndarray:
    k = np.arange(n_out)[:, None]
    n = np.arange(n_in)[None, :]
    m = np.cos(np.pi * k * (2 * n + 1) / (2 * n_in)) * np.sqrt(2.0 / n_in)
    m[0, :] *= np.sqrt(0.5)
    return m.astype(np.float32)


_DCT = _dct_matrix(N_MFCC, N_MELS)


def mfcc(signal: np.ndarray) -> np.ndarray:
    """返回 (帧数, N_MFCC) 的 MFCC 矩阵。"""
    if signal.size < FRAME_LEN:
        raise VoiceError("音频太短，无法提取特征")

    # 预加重：补偿高频衰减
    pre = np.append(signal[0], signal[1:] - 0.97 * signal[:-1])

    n_frames = 1 + (pre.size - FRAME_LEN) // HOP
    idx = np.arange(FRAME_LEN)[None, :] + HOP * np.arange(n_frames)[:, None]
    frames = pre[idx]

    # 汉明窗
    frames = frames * np.hamming(FRAME_LEN)[None, :]

    spec = np.abs(np.fft.rfft(frames, n=N_FFT)) ** 2
    mel = spec @ _FB.T
    mel = np.maximum(mel, 1e-10)
    logmel = np.log(mel)

    return logmel @ _DCT.T


def embed(signal: np.ndarray) -> np.ndarray:
    """把一段语音压成一个固定长度向量（用于比对）。

    用 MFCC 的一阶差分统计量而不是原始帧：说话人身份更多体现在
    频谱包络的**变化模式**上，取均值+标准差能抹掉"这次说了什么"的影响。
    """
    m = mfcc(signal)
    # 去掉静音帧：能量过低的对身份没有信息量，只会引入噪声
    energy = m[:, 1:].std(axis=1)
    keep = energy > (energy.mean() * 0.35)
    if keep.sum() >= 8:
        m = m[keep]

    delta = np.diff(m, axis=0) if m.shape[0] > 1 else np.zeros_like(m)

    feat = np.concatenate([
        m.mean(axis=0),
        m.std(axis=0),
        np.abs(delta).mean(axis=0),
    ]).astype(np.float32)

    # L2 归一化，后续用点积即余弦相似度
    n = np.linalg.norm(feat)
    if n < 1e-8:
        raise VoiceError("语音特征过弱，请靠近麦克风重试")
    return feat / n


def similarity(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.clip(np.dot(a, b), -1.0, 1.0))


# ------------------------------------------------------------------ 序列化

def to_bytes(vec: np.ndarray) -> bytes:
    return vec.astype(np.float32).tobytes()


def from_bytes(raw: bytes) -> np.ndarray:
    return np.frombuffer(raw, dtype=np.float32).copy()


DEFAULT_THRESHOLD = 0.82
