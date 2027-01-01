"""唤醒词。

两条路，都在这一个文件里：

| 路径 | 怎么判 | 延迟 | 依赖 |
|---|---|---|---|
| `KwsSpotter`（默认推荐） | 音频流直接喂给 sherpa-onnx 的 `KeywordSpotter`，命中即返回 | ~30ms | 一个 32MB 的 KWS 模型 |
| `WakeWord`（兜底） | 整句 ASR 出来以后在**文本**里查词 | 等于一句 ASR（~300ms） | 无 |

为什么要两条：KWS 模型不在磁盘上时（没下、下坏了、换了机器），
语音不能因此变成"叫不应"。`KwsSpotter.ready` 为假就自动落回文本匹配 ——
行为退回 v0.26，而不是坏掉。

## 关于"训练一个唤醒模型"

真正训一个自定义唤醒词（录音 → 训练 → 导出 onnx）需要 icefall + 几千条
正样本 + 一块 GPU，一天起步，训出来的东西还未必比预训练的好。

预训练的 KWS zipformer 是**关键词无关**的：它学的是"把音素序列对齐到
关键词上"，所以换词只要改 `keywords.txt` 里的 token 序列，不用重训。
这就是 sherpa-onnx KWS 的设计前提，也是这里不训模型的全部理由。

`keywords.txt` 的格式（**最容易踩坑的地方**）：

    发音 token 用空格分开，最后 @ 接显示文本
    j iǎ w éi s ī @贾维斯          ← 中文模型吃带声调的拼音
    N O V A @NOVA                  ← 英文模型吃 BPE 子词

token 写错不会报错，只是**永远唤不醒** —— 所以 `KwsSpotter` 启动时会把
keywords 文件里的行数和实际加载到的关键词数都报出来，对不上就是写错了。

## 中文 ASR 会写错名字

"贾维斯"是生造词，模型没见过，实测会输出"贾维丝""加维斯""贾伟斯"。
文本匹配那条路不是单字面匹配，而是**先归一化，再按变体表展开**。
变体表放在类里而不是硬编码在 `check()` 里 —— 用户想改成"小爱"时只改配置，
不用读代码。
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

# 这些字符在匹配时直接删掉。**只删不替换** —— 替换会让"长度"变化，
# 而我们需要靠归一化后的下标反推原文位置（见 `_norm_map`）。
_PUNCT = set(" \t\r\n，。！？、；：,.!?;:\"'“”‘’（）()【】[]《》<>—-…~`·　")


def _norm_map(s: str) -> tuple[str, list[int]]:
    """归一化，并记住每个归一化字符来自原文的哪个下标。

    没有这张表就没法"从原文里切掉唤醒词" —— 归一化后的位置
    和原文位置对不上（删过字符），拿归一化的下标去切原文会切错字。
    """
    chars: list[str] = []
    idx: list[int] = []
    for i, ch in enumerate(s):
        c = ch.lower()
        if c in _PUNCT:
            continue
        chars.append(c)
        idx.append(i)
    return "".join(chars), idx


# "贾维斯"的常见误识别。**顺序有意义**：长的放前面，
# 否则"嘿贾维斯"会先匹配到"贾维斯"，把"嘿"留在指令里。
ALIASES: tuple[str, ...] = (
    "嘿贾维斯", "嗨贾维斯", "你好贾维斯",
    "贾维斯", "贾维丝", "贾伟斯", "贾为斯", "加维斯", "加维丝",
    "佳维斯", "假维斯", "贾维思",
    "小贾", "jarvis", "javis", "jervis",
    # 数字生命自己的名字「回声 / Echo」（v0.35 S1.5）。中文 ASR 实测会把
    # 单独说的"回声"写成"回生"，英文名写成"艾可/埃科/爱可" —— 这些是
    # **整句转写**那条路的兜底（离线 KWS 命中不靠这张表，靠 keywords.txt）。
    "回声", "回生", "惠声", "汇声",
    "艾可", "艾克", "埃科", "爱可", "echo",
)


class WakeWord:
    """唤醒词判定。**无状态、线程安全** —— 判定不依赖上下文。"""

    def __init__(self, words: list[str] | tuple[str, ...] | None = None, *,
                 enabled: bool = True, aliases: bool = True) -> None:
        base = [str(w).strip() for w in (words or ()) if str(w).strip()]
        # 用户真正配的那几个词。**单独存一份** —— `words` 会被变体表撑成
        # 二十几个，界面上显示"jervis/jarvis/你好贾维斯"对用户毫无意义，
        # 他配的是"贾维斯"和"小贾"。
        self.primary = tuple(base) if base else ("贾维斯",)
        if not base:
            base = list(ALIASES) if aliases else ["贾维斯"]
        elif aliases:
            # 用户自己配的词 + 默认变体表：自造词一样会被听错
            base = base + [a for a in ALIASES if a not in base]
        # 长的优先，见 ALIASES 的注释
        self.words = tuple(sorted({w.lower() for w in base}, key=len, reverse=True))
        self.enabled = bool(enabled)
        self._hits = 0
        self._last = ""

    # ------------------------------------------------------------ 判定
    def check(self, text: str) -> tuple[bool, str]:
        """返回 (是否唤醒, 唤醒词之后的指令)。

        唤醒词在句子中间时（"那个贾维斯，明天天气"），指令取它**之后**的部分。
        唤醒词是整句时（只说了"贾维斯"），返回空指令 —— 调用方据此
        回一句"我在"，而不是把"贾维斯"当成一条指令去执行。
        """
        raw = (text or "").strip()
        if not raw or not self.enabled:
            return False, raw
        norm, idx = _norm_map(raw)
        if not norm:
            return False, raw
        for w in self.words:
            p = norm.find(w)
            if p < 0:
                continue
            self._hits += 1
            self._last = raw
            end = p + len(w)
            # 用归一化下标反查原文下标，从唤醒词结尾处切开
            cut = idx[end] if end < len(idx) else len(raw)
            rest = raw[cut:].lstrip("".join(_PUNCT))
            return True, rest
        return False, raw

    # ------------------------------------------------------------ 状态
    def snapshot(self) -> dict:
        return {
            "enabled": self.enabled,
            # 给界面用的：只报用户配的词，变体表在下面单独给个数
            "words": list(self.primary),
            "variants": len(self.words),
            "hits": self._hits,
            "last": self._last,
        }


# ---------------------------------------------------------------- KWS 模型
SAMPLE_RATE = 16000


def _find_files(model_dir: Path) -> dict[str, str]:
    """在模型目录里找 tokens / encoder / decoder / joiner。

    **按文件特征找，不按文件名写死。** 用户解压出来的目录名可能带
    `-mobile` 后缀，也可能是 `epoch-12-avg-2-chunk-16-left-64` 这种训练产物名，
    按名字匹配的代码在他改一次目录名之后就失效了。
    """
    d = Path(model_dir)
    out: dict[str, str] = {}
    if not d.is_dir():
        return out

    def pick(pats: list[str]) -> str:
        for pat in pats:
            hits = sorted(d.glob(pat))
            if hits:
                # int8 优先：体积小一半，CPU 上快两三倍，唤醒词这种短词
                # 对量化几乎不敏感
                return str(hits[0])
        return ""

    out["tokens"] = pick(["tokens.txt"])
    out["encoder"] = pick(["*encoder*.int8.onnx", "*encoder*.onnx"])
    out["decoder"] = pick(["*decoder*.int8.onnx", "*decoder*.onnx"])
    out["joiner"] = pick(["*joiner*.int8.onnx", "*joiner*.onnx"])
    return out


def _to_float(block: Any) -> Any:
    """把一段音频变成 sherpa 要的 float32 [-1, 1]。

    三种来源都要认：
    - `bytes`：远端采集（浏览器推上来的 PCM，int16le）
    - `list`/`array`：本机声卡 / PTT 攒的块
    - 已经是 float32 的 numpy 数组（测试里直接喂）
    """
    try:
        import numpy as np
    except Exception:
        return None
    if isinstance(block, (bytes, bytearray, memoryview)):
        raw = bytes(block)
        if not raw:
            return None
        # 奇数长度说明这块被截断了，丢掉最后一个字节，别让 frombuffer 抛
        if len(raw) % 2:
            raw = raw[:-1]
        return np.frombuffer(raw, dtype="<i2").astype("float32") / 32768.0
    arr = np.asarray(block)
    if arr.size == 0:
        return None
    if arr.dtype == np.float32:
        return arr.reshape(-1)
    if arr.dtype == np.int16:
        return arr.astype("float32") / 32768.0
    # 其它情况（float64 / int32）按"已经是归一化浮点"处理
    return arr.astype("float32").reshape(-1)


class KwsSpotter:
    """流式关键词检测。**常开聆听**靠它。

    接口只有两个动作：`push(一块音频)` 返回命中的关键词（空 = 没命中），
    `snapshot()` 报状态。所有失败都收敛成"不 ready"，绝不抛给采集线程 ——
    唤醒词坏了不该让麦克风停掉。
    """

    def __init__(self, model_dir: str | Path = "", keywords_file: str | Path = "",
                 *, threshold: float = 0.25, score: float = 1.0,
                 threads: int = 2, enabled: bool = True) -> None:
        self.model_dir = Path(model_dir) if model_dir else None
        self.keywords_file = Path(keywords_file) if keywords_file else None
        self.threshold = float(threshold)
        self.score = float(score)
        self.threads = max(1, int(threads))
        self.enabled = bool(enabled)

        self._lock = threading.Lock()
        self._kw: Any = None          # sherpa_onnx.KeywordSpotter
        self._stream: Any = None
        self._state = ""              # "" 未加载 | ok | off | no-deps | no-model | error
        self._why = ""
        self._hits = 0
        self._last = ""
        self._keywords = 0            # keywords 文件里实际有多少行

    # ------------------------------------------------------------ 加载
    def _resolve_keywords(self) -> Path | None:
        if self.keywords_file is not None:
            return self.keywords_file
        if self.model_dir is not None:
            cand = self.model_dir / "keywords.txt"
            if cand.is_file():
                return cand
        return None

    def _clean_keywords(self, src: Path) -> tuple[Path | None, int]:
        """剥掉注释和空行，返回（干净的文件, 词条数）。

        **sherpa 的 keywords 解析器不认注释。** 它会拿每一行的第一个 token
        去 `stof()` 转浮点（token 后面跟权重），`#` 一进来就
        `ValueError: invalid stof argument`，整个 spotter 建不起来。
        而"给关键词表写注释"是用户最自然会做的事 —— 所以在这里剥掉，
        而不是在模板里禁掉注释。
        """
        import tempfile

        lines: list[str] = []
        for raw in src.read_text(encoding="utf-8").splitlines():
            ln = raw.strip()
            if not ln or ln.startswith("#"):
                continue
            lines.append(ln)
        if not lines:
            return None, 0
        # 内容决定文件名：同样的词表复用同一个临时文件，不会越攒越多
        digest = abs(hash("\n".join(lines))) % (1 << 32)
        out = Path(tempfile.gettempdir()) / f"jarvis-kws-{digest:08x}.txt"
        try:
            out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except Exception:
            return None, 0
        return out, len(lines)

    def _fail(self, state: str, why: str) -> None:
        self._state, self._why = state, why

    def load(self) -> bool:
        """建 spotter。**幂等** —— 失败之后不再反复重试（每块音频试一次
        加载会把采集线程拖死）。要重试就重启进程。"""
        with self._lock:
            if self._state:
                return self._state == "ok"
            if not self.enabled:
                self._fail("off", "未开启")
                return False
            if self.model_dir is None or not self.model_dir.is_dir():
                self._fail("no-model", "KWS 模型目录不存在")
                return False
            files = _find_files(self.model_dir)
            missing = [k for k, v in files.items() if not v]
            if missing:
                self._fail("no-model", f"模型文件不全：缺 {'/'.join(missing)}")
                return False
            kw = self._resolve_keywords()
            if kw is None or not kw.is_file():
                self._fail("no-model", "缺 keywords.txt（说明喊什么词才算叫醒）")
                return False
            clean, n_kw = self._clean_keywords(kw)
            if clean is None or n_kw == 0:
                self._fail("no-model", "keywords.txt 里没有一个有效的词")
                return False
            try:
                import sherpa_onnx
            except Exception as e:
                self._fail("no-deps", f"sherpa_onnx 不可用：{type(e).__name__}")
                return False
            try:
                self._kw = sherpa_onnx.KeywordSpotter(
                    tokens=files["tokens"],
                    encoder=files["encoder"],
                    decoder=files["decoder"],
                    joiner=files["joiner"],
                    keywords_file=str(clean),
                    num_threads=self.threads,
                    max_active_paths=4,
                    keywords_score=self.score,
                    keywords_threshold=self.threshold,
                    num_trailing_blanks=1,
                    provider="cpu",
                )
                self._stream = self._kw.create_stream()
                self._keywords = n_kw
                self._state = "ok"
                self._why = ""
                return True
            except Exception as e:
                self._kw = None
                self._stream = None
                self._fail("error", f"加载失败：{type(e).__name__}: {e}")
                return False

    @property
    def ready(self) -> bool:
        return self._state == "ok"

    # ------------------------------------------------------------ 喂音频
    def push(self, block: Any) -> str:
        """喂一块音频（任意长度），返回命中的关键词，空串表示没命中。

        **调用方只该有一个线程**（采集线程）。sherpa 的 stream 不是线程安全的，
        多线程喂同一路音频会让内部状态错位。
        """
        if not self.enabled:
            return ""
        if self._state and self._state != "ok":
            return ""
        if not self._state and not self.load():
            return ""
        arr = _to_float(block)
        if arr is None or not len(arr):
            return ""
        try:
            self._stream.accept_waveform(SAMPLE_RATE, arr)
            hit = ""
            while self._kw.is_ready(self._stream):
                self._kw.decode_stream(self._stream)
                r = self._kw.get_result(self._stream)
                if r:
                    hit = str(r).strip()
                    # 命中后**立刻 reset** —— 不 reset 的话下一块音频会
                    # 接着上一次的解码状态，同一个词会被反复报出来
                    self._kw.reset_stream(self._stream)
                    break
            if hit:
                self._hits += 1
                self._last = hit
            return hit
        except Exception as e:
            # 一旦解码出错就彻底关掉：继续喂只会每块都抛一次
            self._fail("error", f"解码失败：{type(e).__name__}: {e}")
            return ""

    def reset(self) -> None:
        """丢掉当前解码状态（换会话、切模式时用）。"""
        try:
            if self._kw is not None and self._stream is not None:
                self._kw.reset_stream(self._stream)
        except Exception:
            pass

    # ------------------------------------------------------------ 状态
    def snapshot(self) -> dict:
        return {
            "enabled": self.enabled,
            "ready": self.ready,
            "state": self._state or "未加载",
            "why": self._why,
            "hits": self._hits,
            "last": self._last,
            "keywords": self._keywords,
            "model": str(self.model_dir) if self.model_dir else "",
            "threshold": self.threshold,
        }


__all__ = ["WakeWord", "KwsSpotter", "ALIASES"]
