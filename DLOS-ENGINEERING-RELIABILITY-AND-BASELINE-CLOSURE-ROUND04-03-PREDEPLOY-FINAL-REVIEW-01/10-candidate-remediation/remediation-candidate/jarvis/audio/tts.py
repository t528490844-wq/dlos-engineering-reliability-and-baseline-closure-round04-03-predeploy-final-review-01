"""文字转语音。

## 为什么用系统 SAPI 而不是自带模型

TTS 是**唯一**可以零依赖的一块：Windows 从 Win7 起就带 SAPI，中文语音
（Huihui / Kangkang / Yaoyao）随系统语言包装好。音色确实偏机械，
但它的延迟是几十毫秒，而任何神经 TTS（piper / edge-tts / GPT-SoVITS）
要么多下一个几百 MB 的模型，要么要联网。

**"能出声"和"好听"是两件事，先解决前者。** 想换音色时改一个配置项就行，
不用动这条链路。

## 三条路，按快慢排

1. `pywin32`（`win32com.client`）—— 进程内 COM，最快，无启动开销
2. PowerShell + `System.Speech` —— 起一个子进程，约 300-600ms 启动，
   但**系统自带**，不装任何东西也能用
3. 都没有 —— `ready=False`，界面把朗读开关置灰并说明原因

## 打断（barge-in）

用户一开口就必须停。这里用两件事保证：
- pywin32 路：`Speak("", SPF_PURGEBEFORESPEAK)` 清空队列
- 子进程路：直接 kill

**"停下来"必须是立刻的。** 等它把当前这句说完再停，用户体验上等于没停 ——
他说话就是因为不想听了。
"""

from __future__ import annotations

import base64
import subprocess
import threading
import time
from typing import Any

# 中文语音的候选名（子串匹配）。**顺序就是偏好顺序** ——
# Huihui 是女声，语速和清晰度在中文 SAPI 里最好；Kangkang 男声偏闷。
PREFERRED = ("Huihui", "Yaoyao", "Kangkang", "Xiaoxiao")

# 语速。-10..10，0 是正常。中文 SAPI 的默认语速偏慢，
# 提到 1 更接近日常说话；再快就开始吞字。
DEFAULT_RATE = 1


def _ps_quote(s: str) -> str:
    """把文本塞进 PowerShell 单引号字符串。单引号里只有 ' 需要转义（写成 ''）。"""
    return "'" + (s or "").replace("'", "''") + "'"


class Speaker:
    """文字转语音。可以反复 speak，`stop()` 打断。"""

    def __init__(self, *, rate: int = DEFAULT_RATE, volume: int = 100,
                 voice: str = "") -> None:
        self.rate = max(-10, min(10, int(rate)))
        self.volume = max(0, min(100, int(volume)))
        self.want_voice = voice
        self.voice_name = ""
        self.backend = ""          # pywin32 / powershell / ""
        self._voice: Any = None
        # SAPI 的 SpVoice 是 STA COM 对象：在哪个线程创建就只能由那个线程调。
        # 朗读跑在 pipeline 的 `voice-tts` 后台线程里，直接拿主线程的
        # self._voice 去 Speak 会抛 CO_E_NOTINITIALIZED（0x800401F0）——
        # 结果是"回复有字、没声、状态一闪就回静默"。所以每个线程各自
        # CoInitialize 并持有自己的 SpVoice（按同样的语速/音量/音色配置）。
        self._tl = threading.local()
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._speaking = False
        self._stop = threading.Event()
        self._last_error = ""
        self._spoken = 0
        self._init()

    # ------------------------------------------------------------ 初始化
    def _init(self) -> None:
        if self._init_com():
            return
        if self._has_powershell():
            self.backend = "powershell"
            self.voice_name = self.want_voice or "系统默认"
            return
        self.backend = ""
        self._last_error = "系统没有可用的语音合成引擎"

    def _init_com(self) -> bool:
        try:
            import win32com.client as wc
        except Exception:
            return False
        try:
            v = wc.Dispatch("SAPI.SpVoice")
            v.Rate = self.rate
            v.Volume = self.volume
            names = []
            try:
                for tok in v.GetVoices():
                    names.append(str(tok.GetDescription()))
            except Exception:
                pass
            # 挑中文语音：先按偏好名找，找不到就用第一个带 Chinese 的
            chosen = ""
            for want in ([self.want_voice] if self.want_voice else []) + list(PREFERRED):
                for n in names:
                    if want and want.lower() in n.lower():
                        chosen = n
                        break
                if chosen:
                    break
            if not chosen:
                for n in names:
                    if "chinese" in n.lower() or "zh" in n.lower():
                        chosen = n
                        break
            if chosen:
                try:
                    for tok in v.GetVoices():
                        if str(tok.GetDescription()) == chosen:
                            v.Voice = tok
                            break
                except Exception:
                    pass
            self._voice = v
            self.backend = "pywin32"
            self.voice_name = chosen or (names[0] if names else "系统默认")
            return True
        except Exception as e:
            self._last_error = f"SAPI 初始化失败：{type(e).__name__}: {e}"
            return False

    @staticmethod
    def _has_powershell() -> bool:
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-Command", "exit 0"],
                               capture_output=True, timeout=8)
            return r.returncode == 0
        except Exception:
            return False

    # ------------------------------------------------------------ 状态
    @property
    def ready(self) -> bool:
        return bool(self.backend)

    @property
    def speaking(self) -> bool:
        return self._speaking

    def snapshot(self) -> dict:
        return {
            "ready": self.ready,
            "backend": self.backend,
            "voice": self.voice_name,
            "rate": self.rate,
            "volume": self.volume,
            "speaking": self._speaking,
            "spoken": self._spoken,
            "error": self._last_error,
        }

    def voices(self) -> list[str]:
        if self.backend == "pywin32" and self._voice is not None:
            try:
                return [str(t.GetDescription()) for t in self._voice.GetVoices()]
            except Exception:
                pass
        return []

    # ------------------------------------------------------------ 说话
    def speak(self, text: str, *, block: bool = True) -> bool:
        """朗读一段。`block=True` 等说完（pipeline 会在后台线程里调它）。

        **返回 False 只表示"没出声"，不抛异常** —— 朗读失败不该让
        回复本身失败。用户看不到文字回复才是大问题，听不到是小事。
        """
        t = (text or "").strip()
        if not t or not self.ready:
            return False
        self._stop.clear()
        if self.backend == "pywin32":
            return self._speak_com(t, block=block)
        if self.backend == "powershell":
            return self._speak_ps(t, block=block)
        return False

    def _com_voice(self) -> Any:
        """取当前线程专属的 SpVoice（首次调用时初始化本线程的 COM）。"""
        v = getattr(self._tl, "voice", None)
        if v is not None:
            return v
        import pythoncom
        import win32com.client as wc
        pythoncom.CoInitialize()
        v = wc.Dispatch("SAPI.SpVoice")
        v.Rate = self.rate
        v.Volume = self.volume
        if self.voice_name and self.voice_name != "系统默认":
            try:
                for tok in v.GetVoices():
                    if str(tok.GetDescription()) == self.voice_name:
                        v.Voice = tok
                        break
            except Exception:
                pass
        self._tl.voice = v
        return v

    def _speak_com(self, text: str, *, block: bool) -> bool:
        # 1 = SPF_ASYNC。**必须异步** —— 同步 Speak 会把调用线程卡住
        # 直到整段读完，那期间 stop() 根本进不来，打断就失效了。
        try:
            v = self._com_voice()
            self._speaking = True
            self._spoken += 1
            v.Speak(text, 1)
            if block:
                while not self._stop.is_set():
                    try:
                        if not v.WaitUntilDone(80):
                            continue
                    except Exception:
                        break
                    break
                if self._stop.is_set():
                    try:
                        # 2 = SPF_PURGEBEFORESPEAK：清空队列，立刻停
                        v.Speak("", 2)
                    except Exception:
                        pass
            return True
        except Exception as e:
            self._last_error = f"{type(e).__name__}: {e}"
            return False
        finally:
            self._speaking = False

    def _speak_ps(self, text: str, *, block: bool) -> bool:
        # 文本走 base64 传，**不走引号拼接** —— 中文、换行、单引号
        # 在 PowerShell 字符串里各有各的坑，而 base64 只有一个坑：编码必须是 UTF-8。
        b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        script = (
            "Add-Type -AssemblyName System.Speech;"
            "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
            f"$s.Rate={self.rate};$s.Volume={self.volume};"
            f"$t=[System.Text.Encoding]::UTF8.GetString("
            f"[System.Convert]::FromBase64String('{b64}'));"
            "$s.Speak($t);"
        )
        try:
            with self._lock:
                self._proc = subprocess.Popen(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                proc = self._proc
            self._speaking = True
            self._spoken += 1
            if block:
                proc.wait(timeout=180)
            return True
        except Exception as e:
            self._last_error = f"{type(e).__name__}: {e}"
            return False
        finally:
            self._speaking = False
            with self._lock:
                self._proc = None

    # ------------------------------------------------------------ 打断
    def stop(self) -> None:
        """立刻停。可以随时调，没在说就什么也不做。"""
        self._stop.set()
        if self.backend == "pywin32":
            # 只碰**本线程自己的** SpVoice —— 跨线程调主线程的 COM 对象会抛
            # CO_E_NOTINITIALIZED。阻塞朗读的线程在 WaitUntilDone 循环里
            # 看到 _stop 后会自己 Speak("",2) 清队列（≤80ms）。
            v = getattr(self._tl, "voice", None)
            if v is not None:
                try:
                    v.Speak("", 2)
                except Exception:
                    pass
        with self._lock:
            proc, self._proc = self._proc, None
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
        self._speaking = False

    def shutdown(self) -> None:
        self.stop()


__all__ = ["Speaker", "PREFERRED"]
