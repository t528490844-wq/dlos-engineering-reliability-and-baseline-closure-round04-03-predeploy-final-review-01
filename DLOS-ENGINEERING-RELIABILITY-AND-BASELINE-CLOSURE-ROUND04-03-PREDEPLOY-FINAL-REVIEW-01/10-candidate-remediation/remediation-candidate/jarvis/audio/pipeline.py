"""语音链路的状态机：把录音、断句、识别、朗读串起来。

## 一个状态机，两个入口

    idle ──按下 PTT / VAD 听到人声──→ listen ──说完──→ think ──出结果──→ talk
      ↑                                                                  │
      └──────────────── 说完 / 被打断 / 出错 ────────────────────────────┘

`listen` 是"麦克风开着，正在收"，`think` 是"收到了，正在转写"。
**这两件事必须分开报**：用户按住说话时看到灯是亮的，松开后灯应该变成
"在想"，而不是直接灭掉 —— 后者会让人以为"它没听见"。

## 两条输入路径

| 模式 | 怎么开始 | 怎么结束 | 适合 |
|---|---|---|---|
| `ptt` | 按住某个键/按钮 | 松开 | 短指令，环境吵 |
| `vad` | 直接说话 | 静音 600ms 自动断 | 长句，双手占着 |

**PTT 不走 VAD。** 按住说话时用户已经用动作表达了"我在说"，
再让 VAD 判一次"这是不是人声"只会引入误判：他按住了但还没开口，
VAD 判成静音，于是开头两个字被吃掉。PTT 模式直接累积所有块。

## 唤醒分流

`vad` 模式下麦克风是**常开**的，于是每一段人声都会进 ASR。这带来一个
必须回答的问题：**这段话是说给 Jarvis 的，还是它在旁边听到的？**

分流规则（`wake` 不为空且 `mode != "ptt"` 时生效）：

    人声 → ASR → 文本里有唤醒词？
                      ├─ 有 → 去掉唤醒词 → Brain（主动对话，会出声）
                      └─ 没有 → 静默转写 → 提纯管道（只记，不调主模型）

**为什么按文本判而不是按声音判**：专用 KWS 模型能省一次 ASR，但
"这句话到底说了什么"最终还是要 ASR 给答案。而背景音转写本来就要跑 ASR
（提纯管道要原文），所以按文本判等于零额外成本。理由详见 `kws.py`。

PTT 模式**不判唤醒词** —— 用户按下按钮这个动作本身就是唤醒。

## 打断

用户一开口就停朗读。这是语音助手最基本的一条 —— 他说话就是因为
不想听了。所以采集线程在 `talk` 状态下检测到能量超过阈值时，
立刻 `speaker.stop()`，而不是等 VAD 判完一句话。
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

from .asr import Asr, SAMPLE_RATE
from .capture import Recorder, RecorderError
from .kws import WakeWord
from .tts import Speaker
from .vad import EnergyVad

# 状态。和 index.html 的 `#presence[data-tone]`、desktop/ball.py 的
# STATE_COLOR 一一对应 —— 三处不一致，用户会看到"界面青色、桌面灰色"。
STATES = ("idle", "listen", "think", "talk", "confirm")

# 电平推送间隔。界面要画波形，但快照是几十 KB 的 JSON ——
# 33 次/秒推快照会把主线程占满，2 次/秒画一条能看的波形足够了。
LEVEL_GAP = 0.5

# 喊醒之后等指令的窗口（秒）。太短：喊完想一下就被收回去了；
# 太长：喊一声之后所有闲话都被当成指令。8 秒是"说完'贾维斯'，
# 顿一下，再把事说完"的自然长度。
WAKE_WINDOW = 8.0


class VoicePipeline:
    """语音总线。**所有线程都在这里收口**，外面只看到状态和文本。"""

    def __init__(self, *, on_text: Callable[[str], Any] | None = None,
                 on_background: Callable[[str], Any] | None = None,
                 bus: Any = None, asr: Asr | None = None,
                 tts: Speaker | None = None, recorder: Any = None,
                 vad: EnergyVad | None = None, mode: str = "ptt",
                 tts_enabled: bool = True, device: int | None = None,
                 source: str = "local", wake: WakeWord | None = None,
                 kws: Any = None) -> None:
        self.on_text = on_text
        # 背景音的落点（提纯管道）。**不给就当没有** —— 语音仍然能用，
        # 只是听到的闲话不记账。
        self.on_background = on_background
        self.bus = bus
        self.source = source if source in ("local", "remote") else "local"
        self.asr = asr or Asr(None)
        self.tts = tts or Speaker()
        if recorder is not None:
            self.recorder = recorder
        elif self.source == "remote":
            # 采集在浏览器端：服务端不开声卡，只收 WebSocket 推来的 PCM
            from .remote import RemoteRecorder
            self.recorder = RemoteRecorder()
        else:
            self.recorder = Recorder(device=device)
        self.vad = vad or EnergyVad()
        self.mode = mode if mode in ("ptt", "vad") else "ptt"
        self.tts_enabled = bool(tts_enabled)
        self.wake = wake
        # 离线唤醒（KWS）。**有它就不用等整句 ASR** —— 音频流直接进
        # KeywordSpotter，命中就切 listen。没有它就走文本匹配那条老路。
        self.kws = kws

        self._state = "idle"
        self._state_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._busy = False
        # 正在朗读的段数（say() 起线程前置 +1，线程读完 -1）。`_transcribe_async`
        # 的 finally 和 say() 是两条线程，只看 tts.speaking 有竞态：线程还没
        # 进 speak() 时 speaking 仍是 False，finally 就把 talk 打回 idle 了。
        self._say_pending = 0
        self._last_text = ""
        self._last_bg = ""
        self._last_error = ""
        self._level = 0.0
        self._level_ts = 0.0
        self._ptt = False
        self._ptt_buf: list[Any] = []
        self._turns = 0
        self._backgrounds = 0
        # KWS 命中后的"听话窗口"。在这个窗口内结束的那句话**不用再带唤醒词** ——
        # 用户已经喊过了，再说一遍"贾维斯"是折磨。
        self._woken_until = 0.0
        self._wakes = 0

    @property
    def wake_active(self) -> bool:
        """唤醒分流是否生效。PTT 不判 —— 按键就是唤醒。"""
        return bool(self.wake is not None and self.wake.enabled and self.mode != "ptt")

    @property
    def kws_active(self) -> bool:
        """离线唤醒是否真的在跑。`ready` 为假（没模型/没依赖）就当没有。"""
        try:
            return bool(self.mode == "vad" and self.kws is not None
                        and getattr(self.kws, "ready", False))
        except Exception:
            return False

    # ------------------------------------------------------------ 状态
    @property
    def state(self) -> str:
        return self._state

    def _set(self, st: str, **extra: Any) -> None:
        if st not in STATES:
            return
        with self._state_lock:
            if self._state == st:
                return
            self._state = st
        self._emit(st, **extra)

    def _emit(self, st: str, **extra: Any) -> None:
        """推一条语音事件。**失败不抛** —— 事件推不出去不该让麦克风停掉。

        `bus.publish(kind, **data)` 的**第一个参数是事件类型，不是 Event**：
        它自己会构造 Event 并编号入历史。这里以前写成
        `publish(Event(EventKind.VOICE, data=...))`，于是 Event 被当成 kind
        塞进了另一个 Event 里 —— 线上一切正常，直到断线重连补发历史时
        `to_dict()` 里 `self.kind.value` 才炸（`Event` 没有 `.value`）。
        """
        if self.bus is None:
            return
        try:
            from ..contracts import EventKind
            self.bus.publish(EventKind.VOICE, **{
                "state": st, "mode": self.mode,
                "level": round(self._level, 4),
                "text": self._last_text,
                **extra,
            })
        except Exception:
            pass

    def snapshot(self) -> dict:
        return {
            "available": True,
            "state": self._state,
            "mode": self.mode,
            "source": self.source,
            "listening": self.recorder.running,
            "level": round(self._level, 4),
            "last_text": self._last_text,
            "last_background": self._last_bg,
            "last_error": self._last_error,
            "turns": self._turns,
            "backgrounds": self._backgrounds,
            # 唤醒分流。前端据此显示"说'贾维斯'开始"的提示条 ——
            # 没有这个字段时，用户不知道要在常开模式下怎么叫醒它。
            "wake": dict(self.wake.snapshot(), active=self.wake_active)
                    if self.wake is not None else {"enabled": False, "active": False},
            # 离线唤醒。界面要能回答"为什么我喊它没反应" ——
            # state 是 ok/no-model/no-deps/off 之一，why 里写着原因。
            "kws": dict(self.kws.snapshot(), active=self.kws_active)
                   if self.kws is not None else {"enabled": False, "active": False},
            "wakes": self._wakes,
            "asr": self.asr.snapshot(),
            "tts": self.tts.snapshot(),
            "vad": self.vad.snapshot(),
            "recorder": self.recorder.stats(),
        }

    # ------------------------------------------------------------ 远端喂数据
    def feed(self, data: bytes) -> int:
        """把一段 PCM（16k/mono/int16le）喂进采集队列。

        **只有远端采集才用得到。** 本机声卡模式下调它返回 0 ——
        两种采集方式不能同时喂同一个队列，否则块会交错，VAD 判出来的
        "一句话"是两路音频的碎片拼的，识别结果必然是乱码。
        """
        fn = getattr(self.recorder, "feed", None)
        if fn is None:
            return 0
        try:
            return int(fn(data) or 0)
        except Exception as e:
            self._last_error = f"喂音频失败：{type(e).__name__}: {e}"
            return 0

    # ------------------------------------------------------------ 生命周期
    def start(self) -> dict:
        """开麦。返回 {ok, error}。

        **失败要能说清为什么** —— "麦克风打不开"和"模型没下载"
        在用户看来都是"它不理我"，但修法完全不同。
        """
        if self._thread is not None and self._thread.is_alive():
            return {"ok": True, "error": ""}
        try:
            self.recorder.start()
        except RecorderError as e:
            self._last_error = str(e)
            return {"ok": False, "error": str(e)}
        except Exception as e:
            self._last_error = f"{type(e).__name__}: {e}"
            return {"ok": False, "error": self._last_error}

        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="voice", daemon=True)
        self._thread.start()
        self._set("listen")
        return {"ok": True, "error": ""}

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None:
            t.join(timeout=1.5)
        self._thread = None
        self.recorder.stop()
        self.vad.reset()
        self._set("idle")

    def shutdown(self) -> None:
        self.stop()
        try:
            self.tts.shutdown()
        except Exception:
            pass

    # ------------------------------------------------------------ PTT
    def ptt_down(self) -> None:
        """按下说话。**不用 VAD** —— 理由见模块文档。"""
        self.barge_in()
        self._ptt = True
        self._ptt_buf = []
        self.vad.reset()
        self.recorder.drain()
        if not self.recorder.running:
            self.start()
        self._set("listen")

    def ptt_up(self) -> None:
        """松开：把攒的块交给转写。"""
        if not self._ptt:
            return
        self._ptt = False
        buf, self._ptt_buf = self._ptt_buf, []
        if not buf:
            self._set("idle")
            return
        self._transcribe_async(buf, reason="ptt")

    # ------------------------------------------------------------ 主循环
    def _loop(self) -> None:
        while not self._stop.is_set():
            blk = self.recorder.read(timeout=0.25)
            if blk is None:
                continue
            self._level = self.recorder.level
            self._maybe_level()

            # 打断：在说的时候听到声音就停。
            # **在 VAD 之前判** —— 等 VAD 判完一句再停，用户已经重复两遍了。
            if self._state == "talk" and self._level > max(self.vad.threshold(), 0.01):
                self.barge_in()

            if self._ptt:
                self._ptt_buf.append(blk)
                # 兜底：PTT 卡住（按键事件丢了）不能无限攒
                if len(self._ptt_buf) > int(60000 / max(1, self.recorder.block_ms)):
                    self.ptt_up()
                continue

            if self.mode != "vad":
                continue

            # 离线唤醒：**每一块都喂**，但只有命中才切状态。
            # 3.3M 的模型在 CPU 上跑一块 30ms 音频不到 1ms —— 常开聆听
            # 的代价就是这个，比一直跑 ASR 便宜两个数量级。
            if self.kws_active:
                hit = self.kws.push(blk)          # type: ignore[union-attr]
                if hit:
                    self._wake(hit)

            # 窗口过期：喊了它一声，但接下来几秒什么都没说 —— 收回 listen，
            # 否则界面会一直停在"在听"，看起来像卡住了
            if self._woken_until and time.time() > self._woken_until:
                self._woken_until = 0.0
                if self._state == "listen":
                    self._set("idle")

            ev = self.vad.push(blk)
            if ev == "start":
                self._set("listen")
            elif ev == "end":
                blocks, ms = self.vad.take()
                if blocks:
                    self._transcribe_async(blocks, reason=f"vad:{ms}ms")

    # ------------------------------------------------------------ 唤醒
    def _wake(self, word: str) -> None:
        """KWS 命中：**立刻**切 listen 并把 wake 事件推出去。

        这里不调 ASR、不调主模型 —— 用户只喊了一声名字，还没说事。
        真正的指令在下面 VAD 断句之后才转写。
        """
        self._wakes += 1
        self._woken_until = time.time() + WAKE_WINDOW
        # 先 set 再 emit：set 在"状态没变化"时会直接 return，
        # 而这条事件必须到前端（那一圈水波全靠它）
        self._set("listen")
        self._emit("listen", wake=True, text=word)

    def _consume_wake(self) -> bool:
        """取用一次唤醒资格。**只能用一次** —— 否则喊一声之后，
        接下来所有闲话都会被当成指令塞给主模型。"""
        if self._woken_until and time.time() <= self._woken_until:
            self._woken_until = 0.0
            return True
        self._woken_until = 0.0
        return False

    # ------------------------------------------------------------ 电平
    def _maybe_level(self) -> None:
        """节流推电平。**只在听的时候推** —— 闲着的时候电平没有意义，
        推它只会让界面上一根没人看的条一直抖。"""
        if self._state != "listen":
            return
        now = time.time()
        if now - self._level_ts < LEVEL_GAP:
            return
        self._level_ts = now
        self._emit(self._state)

    # ------------------------------------------------------------ 转写
    def _transcribe_async(self, blocks: list[Any], *, reason: str = "") -> None:
        """转写放后台。**不能占着采集线程** —— 转写要几百毫秒，
        期间麦克风会积压，下一次说话的开头就丢了。"""
        if self._busy:
            # 上一句还在转。丢掉这一句，而不是排队 ——
            # 排队的话用户会听到"它把我上一句又回了一遍"。
            self._emit("think", dropped=True, reason="busy")
            return
        self._busy = True
        # 新的一句开始转写：先清掉上一句的文本。_emit 会把 _last_text 当
        # "刚说的话"带上 —— 不清的话这一帧 think 推的是上一句，前端会把它
        # 补成一条用户消息（"我在"之后紧接着冒出一条"回声"）。
        self._last_text = ""
        self._set("think", reason=reason)

        def work() -> None:
            try:
                text = self.asr.transcribe(blocks)
                if text:
                    # ---- 唤醒分流（见模块文档）
                    if self.wake_active and self._consume_wake():
                        # 离线 KWS 已经喊醒过：这句就是指令。三种情况：
                        #   a) 整句只有唤醒词（"回声"被 ASR 写成"回生"）→ 回"我在"，
                        #      并把听话窗口续上 —— 用户是"喊一声、停一下、再说事"
                        #   b) 唤醒词和指令连在一起（"回声把音量调到三十"）→ 切掉开头
                        #   c) 没带唤醒词 → 整句就是指令
                        hit, cmd = self.wake.check(text)      # type: ignore[union-attr]
                        if hit and not cmd:
                            self._last_text = text
                            # 续窗：不续的话下一句会被当成背景音只记账
                            self._woken_until = time.time() + WAKE_WINDOW
                            # 不重复带 wake=True：KWS 命中那一帧已经闪过水波了
                            self._emit("idle", text=text)
                            self._last_text = ""   # "我在"那帧 talk 不该带出唤醒词
                            self.say("我在")
                            return
                        if hit and cmd:
                            text = cmd
                        self._last_text = text
                        # 把用户这句话补成对话里的一条消息（前端只认 think/talk 的文本）
                        self._emit("think", text=text)
                    elif self.wake_active:
                        hit, cmd = self.wake.check(text)      # type: ignore[union-attr]
                        if not hit:
                            # 背景音：只记账，不调主模型，也不出声。
                            self._last_bg = text
                            self._backgrounds += 1
                            if self.on_background is not None:
                                try:
                                    self.on_background(text)
                                except Exception as e:
                                    self._last_error = (
                                        f"背景转写落库失败：{type(e).__name__}: {e}")
                            # **直接 emit 而不是 _set** —— 状态还是 idle，
                            # _set 会因为"没变化"直接返回，界面就永远收不到
                            # 这条背景文本。
                            self._emit("idle", background=True, text=text)
                            return
                        if not cmd:
                            # 只叫了名字。回一句"我在"，然后把状态收回去。
                            # **不调主模型** —— 一句"贾维斯"不是指令，
                            # 拿它去问模型只会换来一句"你想让我做什么"。
                            self._last_text = text
                            # 续窗：名字喊完，接下来那句才是事
                            self._woken_until = time.time() + WAKE_WINDOW
                            self._emit("idle", wake=True, text=text)
                            self._last_text = ""
                            self.say("我在")
                            return
                        # 带指令的唤醒：**这一支同样要发 wake**。
                        # 界面那一圈水波和一声晶体音是"我听见了"的唯一凭据；
                        # 只叫名字时发、带指令时不发，用户会觉得这东西
                        # "喊它有时应、有时不应"，其实是同一件事的两个分支。
                        # 用 _emit 而不是 _set —— 此刻状态已经是 think，
                        # _set 会因为"没变化"把这条事件直接吞掉。
                        self._emit("think", wake=True, text=cmd)
                        text = cmd
                self._last_text = text or ""
                if text:
                    self._turns += 1
                    if self.on_text is not None:
                        try:
                            self.on_text(text)
                        except Exception as e:
                            self._last_error = f"交给主流程失败：{type(e).__name__}: {e}"
                else:
                    self._last_error = "没听清"
            except Exception as e:
                self._last_error = f"{type(e).__name__}: {e}"
            finally:
                self._busy = False
                if not self.tts.speaking:
                    self._rest()

        threading.Thread(target=work, name="voice-asr", daemon=True).start()

    # ------------------------------------------------------------ 朗读
    def say(self, text: str, *, block: bool = False) -> bool:
        """朗读一段。**不阻塞调用方** —— 界面推消息不该等它说完。"""
        if not self.tts_enabled or not self.tts.ready or not (text or "").strip():
            return False
        self._set("talk")
        self._say_pending += 1
        if block:
            try:
                ok = self.tts.speak(text, block=True)
            finally:
                self._say_pending = max(0, self._say_pending - 1)
            if not self._busy:
                self._rest()
            return ok

        def work() -> None:
            try:
                self.tts.speak(text, block=True)
            finally:
                self._say_pending = max(0, self._say_pending - 1)
                if not self._busy:
                    self._rest()

        threading.Thread(target=work, name="voice-tts", daemon=True).start()
        return True

    def _rest(self) -> None:
        """说完 / 转写完之后的落点。

        还在"听话窗口"里（刚喊过名字、窗口还没过期）就回到 listen ——
        用户听到"我在"之后看到的是继续在听，而不是散回 idle 再等他开口；
        窗口到期由 `_loop` 里那段超时逻辑收回 idle。
        朗读还没结束（或已排队但线程尚未开读）时保持 talk，别把说话状态压掉。
        """
        if self._say_pending > 0:
            return
        if self._woken_until and time.time() <= self._woken_until:
            self._set("listen")
        else:
            self._set("idle")

    def barge_in(self) -> None:
        """立刻停朗读。"""
        try:
            if self.tts.speaking:
                self.tts.stop()
        except Exception:
            pass

    # ------------------------------------------------------------ 配置
    def set_mode(self, mode: str) -> str:
        if mode in ("ptt", "vad"):
            self.mode = mode
            self.vad.reset()
            # **必须推一条事件。** 快照是"有事件才推"的，改了模式不推的话，
            # 前端那份 mode 会一直停在旧值 —— 界面上"按住说话"和
            # "点一下常开"是两种交互，模式没同步过去，用户按下去的行为
            # 和他看到的提示就对不上。
            self._emit(self._state)
        return self.mode

    def set_tts(self, on: bool) -> bool:
        self.tts_enabled = bool(on)
        if not self.tts_enabled:
            self.barge_in()
        self._emit(self._state)
        return self.tts_enabled


def probe(device: int | None = None) -> dict:
    """全链路自检：设备、录音、模型、朗读，逐项报。"""
    out: dict = {"recorder": {}, "asr": {}, "tts": {}}
    try:
        from .capture import probe as cap_probe
        out["recorder"] = cap_probe(1.2)
    except Exception as e:
        out["recorder"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    try:
        from .asr import probe as asr_probe
        out["asr"] = asr_probe(None)
    except Exception as e:
        out["asr"] = {"error": f"{type(e).__name__}: {e}"}
    try:
        s = Speaker()
        out["tts"] = s.snapshot()
    except Exception as e:
        out["tts"] = {"ready": False, "error": f"{type(e).__name__}: {e}"}
    return out


__all__ = ["VoicePipeline", "STATES", "probe"]
