"""语音转文字（sherpa-onnx）。

## 为什么是 sherpa-onnx

三个候选：whisper.cpp、faster-whisper、sherpa-onnx。

- `whisper.cpp` 要单独编译或下 exe，且中文标点和专有名词弱
- `faster-whisper` 走 CTranslate2，**只支持 CUDA**，这台机器是 AMD，用不了
- `sherpa-onnx` 纯 CPU、pip 装、自带中文 Paraformer / Zipformer / SenseVoice

AMD 卡这一点是决定性的：faster-whisper 在 AMD 上只能跑 CPU int8，
而它 CPU 模式的速度不如 sherpa-onnx 的 zipformer-14M —— 参数量差两个数量级。

## 两种模型都认

| 类型 | 目录里长什么样 | 用哪个 API |
|---|---|---|
| 流式 zipformer | encoder/decoder/joiner 三个 onnx | `OnlineRecognizer` |
| 非流式 paraformer | 单个 `model.onnx` + `tokens.txt` | `OfflineRecognizer` |

流式的用 `OnlineRecognizer` 但**按整段喂**：录完一句话，把整段音频
切成 chunk 一次性喂进去，最后取结果。这样接口和非流式完全一样，
而流式模型还额外获得一个能力 —— 将来要做"边说边出字"时，
同一套模型不用换。

## 懒加载

模型加载要 1-3 秒、占 200MB 内存。**启动时不加载** —— 没人用语音的会话
不该为它付这个代价。第一次 `transcribe()` 时才 load，之后常驻。
`ready` 报的是"模型文件在不在"，不是"加载完了没"，两者分开：
文件不在是配置问题（要报错），没加载只是还没轮到（正常）。
"""

from __future__ import annotations

import glob
import os
import threading
import time
from pathlib import Path
from typing import Any

SAMPLE_RATE = 16000


def _find(model_dir: Path) -> dict:
    """扫目录，判断是哪一种模型，返回它需要的文件。

    **不靠目录名判断，靠文件特征。** 用户可能把模型解压成任意名字，
    按名字匹配的代码在他改一次目录名之后就失效了，而按文件特征
    （有没有 encoder/joiner、有没有单独的 model.onnx）永远不会错。
    """
    d = Path(model_dir)
    out: dict[str, Any] = {"kind": "", "files": {}, "dir": str(d)}
    if not d.is_dir():
        return out

    def pick(patterns: list[str]) -> str:
        for pat in patterns:
            # int8 优先：体积小一半，中文识别率几乎无损，
            # 而在纯 CPU 上 int8 的推理速度是 fp32 的两三倍
            hits = sorted(glob.glob(str(d / pat)))
            if hits:
                return hits[0]
        return ""

    tokens = pick(["tokens.txt"])
    enc = pick(["*encoder*.int8.onnx", "*encoder*.onnx"])
    dec = pick(["*decoder*.int8.onnx", "*decoder*.onnx"])
    joi = pick(["*joiner*.int8.onnx", "*joiner*.onnx"])

    if enc and dec and joi and tokens:
        out["kind"] = "online"
        out["files"] = {"encoder": enc, "decoder": dec, "joiner": joi, "tokens": tokens}
        return out

    # 非流式：paraformer / sensevoice / nemo-ctc 都是一个 model.onnx
    single = pick(["model.int8.onnx", "model.onnx", "*paraformer*.onnx", "*.onnx"])
    if single and tokens:
        name = Path(single).name.lower()
        if "sense" in name or (d / "sensevoice").is_dir():
            out["kind"] = "sensevoice"
        elif "paraformer" in name or "paraformer" in str(d).lower():
            out["kind"] = "paraformer"
        else:
            out["kind"] = "offline"
        out["files"] = {"model": single, "tokens": tokens}
        return out
    return out


class Asr:
    """语音识别。一个实例一条模型，线程安全（内部串行化 decode）。"""

    def __init__(self, model_dir: str | Path | None = None, *,
                 threads: int = 2, sample_rate: int = SAMPLE_RATE) -> None:
        self.model_dir = Path(model_dir) if model_dir else None
        self.threads = max(1, int(threads))
        self.sample_rate = int(sample_rate)
        self._rec: Any = None
        self._kind = ""
        self._lock = threading.Lock()
        self._load_lock = threading.Lock()
        self._last_error = ""
        self._loaded_at = 0.0
        self._count = 0
        self._total_ms = 0
        self._last_text = ""
        self._probe = _find(self.model_dir) if self.model_dir else {"kind": "", "files": {}}

    # ------------------------------------------------------------ 状态
    @property
    def files_ok(self) -> bool:
        return bool(self._probe.get("kind"))

    @property
    def ready(self) -> bool:
        return self._rec is not None

    @property
    def kind(self) -> str:
        return self._kind or str(self._probe.get("kind") or "")

    def snapshot(self) -> dict:
        return {
            "ready": self.ready,
            "files_ok": self.files_ok,
            "kind": self.kind,
            "model": Path(str(self._probe.get("files", {}).get("tokens") or "")).parent.name
                     if self.files_ok else "",
            "dir": str(self.model_dir or ""),
            "count": self._count,
            "avg_ms": int(self._total_ms / self._count) if self._count else 0,
            "last_text": self._last_text,
            "error": self._last_error,
            "loaded_at": self._loaded_at,
        }

    # ------------------------------------------------------------ 加载
    def load(self) -> bool:
        """加载模型。已经在跑就返回 True（幂等）。失败返回 False，不抛 ——
        语音不可用不该让服务起不来。"""
        with self._load_lock:
            if self._rec is not None:
                return True
            if not self.files_ok:
                if self.model_dir is None:
                    self._last_error = "没配 ASR 模型目录"
                elif not Path(self.model_dir).is_dir():
                    self._last_error = f"模型目录不存在：{self.model_dir}"
                else:
                    self._last_error = (
                        f"模型目录里没找到可用文件（需要 tokens.txt + "
                        f"encoder/decoder/joiner 或 model.onnx）：{self.model_dir}")
                return False
            try:
                import sherpa_onnx
            except Exception as e:
                self._last_error = (
                    f"没装 sherpa-onnx（pip install sherpa-onnx）：{type(e).__name__}")
                return False

            f = self._probe.get("files") or {}
            kind = self._probe.get("kind")
            try:
                if kind == "online":
                    self._rec = sherpa_onnx.OnlineRecognizer.from_transducer(
                        tokens=f["tokens"],
                        encoder=f["encoder"],
                        decoder=f["decoder"],
                        joiner=f["joiner"],
                        num_threads=self.threads,
                        sample_rate=self.sample_rate,
                        feature_dim=80,
                        decoding_method="greedy_search",
                    )
                elif kind in ("paraformer", "offline"):
                    self._rec = sherpa_onnx.OfflineRecognizer.from_paraformer(
                        paraformer=f["model"],
                        tokens=f["tokens"],
                        num_threads=self.threads,
                        sample_rate=self.sample_rate,
                        feature_dim=80,
                        decoding_method="greedy_search",
                    )
                elif kind == "sensevoice":
                    self._rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                        model=f["model"],
                        tokens=f["tokens"],
                        num_threads=self.threads,
                        use_itn=True,
                    )
                else:
                    self._last_error = f"不认识的模型类型：{kind}"
                    return False
            except Exception as e:
                self._last_error = f"加载失败：{type(e).__name__}: {e}"
                self._rec = None
                return False

            self._kind = str(kind)
            self._loaded_at = time.time()
            self._last_error = ""
            return True

    def unload(self) -> None:
        with self._load_lock:
            self._rec = None
            self._kind = ""

    # ------------------------------------------------------------ 识别
    def transcribe(self, audio: Any) -> str:
        """识别一段音频。

        `audio` 可以是：list of float32 blocks、一个 numpy 数组、
        或者一段已经是 float32 的 sequence。**空音频返回空串，不抛。**
        """
        samples = self._flatten(audio)
        if samples is None or len(samples) == 0:
            return ""
        if not self.load():
            return ""
        t0 = time.perf_counter()
        try:
            with self._lock:
                text = self._decode(samples)
        except Exception as e:
            self._last_error = f"识别失败：{type(e).__name__}: {e}"
            return ""
        ms = int((time.perf_counter() - t0) * 1000)
        self._count += 1
        self._total_ms += ms
        self._last_text = text
        return text

    def _text_of(self, rec: Any, stream: Any) -> str:
        """取一条流的结果。**两个 API 都认。**

        sherpa-onnx 2.x 把取结果从 `stream.result.text` 挪到了
        `recognizer.get_result(stream)`，旧属性直接消失（不是废弃，是没了）。
        只写新接口的话，用户装了 1.x 会得到 AttributeError；
        只写旧的，装 2.x 就是现在这样。两个都试，成本一次 try。
        """
        fn = getattr(rec, "get_result", None)
        if fn is not None:
            try:
                r = fn(stream)
                if isinstance(r, str):
                    return r.strip()
                return str(getattr(r, "text", r) or "").strip()
            except Exception:
                pass
        res = getattr(stream, "result", None)
        return str(getattr(res, "text", res) or "").strip()

    def _decode(self, samples: Any) -> str:
        rec = self._rec
        if self._kind == "online":
            # 流式模型按整段喂：切成 0.5s 的 chunk，喂完再取结果。
            # 一次性全喂也行，但 zipformer 的 chunk 长度是训练时定死的，
            # 超长输入会让内部的 feature cache 出问题。
            stream = rec.create_stream()
            step = self.sample_rate // 2
            n = len(samples)
            for i in range(0, n, step):
                stream.accept_waveform(self.sample_rate, samples[i:i + step])
                while rec.is_ready(stream):
                    rec.decode_stream(stream)
            # 补一个尾块，把最后的尾音推出去
            stream.accept_waveform(self.sample_rate, [0.0] * int(self.sample_rate * 0.3))
            stream.input_finished()
            while rec.is_ready(stream):
                rec.decode_stream(stream)
            return self._text_of(rec, stream)

        stream = rec.create_stream()
        stream.accept_waveform(self.sample_rate, samples)
        rec.decode_stream(stream)
        return self._text_of(rec, stream)

    def _flatten(self, audio: Any):
        """把各种形状的输入压成一维 float32 list。

        **统一在入口做，不在 decode 里做** —— 三个 decode 分支各写一遍
        拼接逻辑，迟早有一个分支忘了处理"list of blocks"。
        """
        if audio is None:
            return None
        try:
            import numpy as np
        except Exception:
            np = None

        if np is not None:
            if isinstance(audio, np.ndarray):
                a = audio.astype("float32", copy=False).reshape(-1)
                return a
            if isinstance(audio, (list, tuple)) and audio and hasattr(audio[0], "shape"):
                try:
                    return np.concatenate([np.asarray(b, dtype="float32").reshape(-1)
                                           for b in audio])
                except Exception:
                    pass

        # 纯 Python 路径
        if isinstance(audio, (list, tuple)):
            if not audio:
                return None
            if isinstance(audio[0], (int, float)):
                return [float(x) for x in audio]
            flat: list[float] = []
            for b in audio:
                try:
                    flat.extend(float(x) for x in b)
                except TypeError:
                    flat.append(float(b))
            return flat
        return None


def probe(model_dir: str | Path | None) -> dict:
    """自检：目录里有什么、能不能加载、识别一段静音要多久。"""
    out: dict = {"dir": str(model_dir or ""), "kind": "", "load_ok": False,
                 "files": [], "error": ""}
    if not model_dir:
        out["error"] = "没配模型目录"
        return out
    d = Path(model_dir)
    if not d.is_dir():
        out["error"] = f"目录不存在：{d}"
        return out
    info = _find(d)
    out["kind"] = info.get("kind", "")
    out["files"] = [os.path.basename(p) for p in (info.get("files") or {}).values()]
    if not info.get("kind"):
        out["error"] = "没找到可用模型文件"
        return out
    a = Asr(d)
    out["load_ok"] = a.load()
    out["error"] = a._last_error
    if out["load_ok"]:
        silence = [0.0] * int(SAMPLE_RATE * 0.5)
        t0 = time.perf_counter()
        a.transcribe(silence)
        out["decode_ms"] = int((time.perf_counter() - t0) * 1000)
    return out


__all__ = ["Asr", "probe", "SAMPLE_RATE"]
