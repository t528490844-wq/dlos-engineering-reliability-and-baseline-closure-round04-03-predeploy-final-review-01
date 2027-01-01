"""语音链路测试（D 阶段）。

分三段，从零件到整机：

    1. 唤醒词  —— 变体、标点、句中唤醒、只叫名字
    2. 远端采集 —— int16 PCM 喂进去，切块对不对（帧边界 ≠ 音频边界）
    3. 真实服务 —— 裸 socket 升级 WS，**发二进制帧**，走完整条链路

第三段是重点：它证明"浏览器推 PCM → 服务端切块 → ASR → 交给主流程"
这条路真的通。前两段证明零件对，第三段证明装上能用。

## 为什么第三段把 on_text 换掉

真跑 `run_command` 要加载 4.7GB 的 Qwen3-8B（冷启 28 秒）。测试要的是
"音频到文本这一步对不对"，不是"模型答得好不好" —— 后者是 test_inference
的事。所以这里把出口换成一个记录器，**但换的是出口不是管道**：
二进制帧解析、切块、ASR、状态机全都走真实代码。
"""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.security.deps import ensure_deps  # noqa: E402

ensure_deps()

import numpy as np  # noqa: E402

from jarvis.audio.kws import WakeWord  # noqa: E402
from jarvis.audio.pipeline import VoicePipeline  # noqa: E402
from jarvis.audio.remote import RemoteRecorder  # noqa: E402

ok_all = True


def check(name, cond, extra=""):
    global ok_all
    ok_all = ok_all and bool(cond)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('  ' + str(extra)) if extra else ''}")


# ==================================================================== 1. 唤醒词
print("=" * 66)
print("1. 唤醒词")
print("=" * 66)

w = WakeWord()
check("句首唤醒，指令被切出来", w.check("贾维斯，帮我看下天气") == (True, "帮我看下天气"))
check("同音错字也认（贾维丝）", w.check("贾维丝明天几点开会")[0])
check("变体（加维斯）", w.check("加维斯，打开浏览器") == (True, "打开浏览器"))
check("英文 jarvis", w.check("hello jarvis open chrome")[1] == "open chrome")
check("只叫名字时指令为空", w.check("贾维斯") == (True, ""))
check("没唤醒词不命中", w.check("我明天下午三点要跟张总开会") == (False, "我明天下午三点要跟张总开会"))
check("空串不炸", w.check("") == (False, ""))

w2 = WakeWord(enabled=False)
check("关掉之后一律不命中", w2.check("贾维斯")[0] is False)

w3 = WakeWord(["小助手"], aliases=False)
check("自定义词生效", w3.check("小助手，放首歌") == (True, "放首歌"))
check("aliases=False 时不再认变体", w3.check("贾维斯")[0] is False)


# ============================================================== 2. 远端采集
print()
print("=" * 66)
print("2. 远端采集（切块）")
print("=" * 66)

r = RemoteRecorder()
r.start()
check("start 不开设备也能 running", r.running)

# 30ms 一块 = 480 个样本 = 960 字节
r.feed(b"\x00\x00" * 480)
check("480 样本正好切一块", r._blocks == 1, r._blocks)

r.feed(b"\x00\x00" * 250)
check("半块不入队，先攒着", r._blocks == 1 and len(r._resid) == 250, len(r._resid))
r.feed(b"\x00\x00" * 230)
check("补齐后入队", r._blocks == 2 and not r._resid, r._blocks)

# 奇数长度：最后一个字节是半个样本，要丢掉而不是让 frombuffer 报错
r.feed(b"\x00\x00" * 480 + b"\x7f")
check("奇数长度不炸且仍切出一块", r._blocks == 3, r._blocks)

# 真正的数据要能还原成波形
tone = (np.sin(np.arange(16000) * 2 * np.pi * 440 / 16000) * 20000).astype("<i2")
r2 = RemoteRecorder()
r2.start()
r2.feed(tone.tobytes())
blk = r2.read(timeout=0.5)
check("能取到块", blk is not None and len(blk) == 480)
check("电平 > 0（有声音）", r2.level > 0.05, round(r2.level, 4))

r.stop()
check("stop 之后 running 为假", not r.running)
r2.stop()


# ============================================================== 3. 真实服务
print()
print("=" * 66)
print("3. 真实服务（WS 二进制帧）")
print("=" * 66)

from jarvis import config as config_mod  # noqa: E402
from jarvis.server import ws  # noqa: E402
from jarvis.server.app import build_state, serve  # noqa: E402

cfg = config_mod.load(ROOT)
cfg.voice.enabled = True
cfg.voice.source = "remote"
cfg.voice.mode = "ptt"
cfg.voice.tts = False                  # 测试不该出声

model_dir = Path(cfg.voice.asr_model)
has_model = (model_dir / "tokens.txt").exists()

tmp = Path(tempfile.mkdtemp(prefix="jarvis-voice-"))
state = build_state(tmp, cfg, None)
httpd, port = serve(state, 0)
threading.Thread(target=httpd.serve_forever, daemon=True).start()

got_text: list[str] = []
if state.voice is not None:
    # 换出口，不换管道（见模块文档）
    state.voice.on_text = lambda t: got_text.append(t)

check("语音管道已装配", state.voice is not None)
check("采集源是远端", getattr(state.voice, "source", "") == "remote")


class RawClient:
    """最小 WS 客户端。和 test_ws.py 里那个一样 —— 不引库。"""

    def __init__(self, port: int):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=15)
        self.sock.settimeout(15)
        import base64
        import os
        key = base64.b64encode(os.urandom(16)).decode()
        lines = [f"GET /ws HTTP/1.1", f"Host: 127.0.0.1:{port}",
                 "Upgrade: websocket", "Connection: Upgrade",
                 f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"]
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        self.rf = self.sock.makefile("rb")
        self.rf.readline()
        while True:
            line = self.rf.readline().decode("latin-1").strip()
            if not line:
                break

    def send(self, obj: dict) -> None:
        self.sock.sendall(ws.encode_json(obj, mask=True))

    def send_bytes(self, data: bytes) -> None:
        self.sock.sendall(ws.encode_frame(ws.OP_BINARY, data, mask=True))

    def recv(self) -> dict:
        fr = ws.read_frame(self.rf)
        if fr.opcode == ws.OP_PING:
            self.sock.sendall(ws.encode_frame(ws.OP_PONG, fr.payload, mask=True))
            return self.recv()
        if fr.opcode == ws.OP_CLOSE:
            return {"type": "__close__"}
        return json.loads(fr.payload.decode("utf-8"))

    def wait(self, want: str, limit: int = 60) -> dict:
        for _ in range(limit):
            m = self.recv()
            if m.get("type") == want or m.get("kind") == want:
                return m
            if m.get("type") == "__close__":
                raise AssertionError("连接被关闭")
        raise AssertionError(f"等 {want} 超时")

    def close(self) -> None:
        try:
            self.sock.sendall(ws.encode_close(1000, "", mask=True))
            self.rf.close()
        except OSError:
            pass


c = RawClient(port)
hello = c.wait("hello")
check("hello 里有版本", bool(hello.get("version")), hello.get("version"))
snap = c.wait("state")
v = (snap.get("data") or {}).get("voice") or {}
check("快照带 voice 域", "voice" in (snap.get("data") or {}), list((snap.get("data") or {}).keys()))
check("voice.source 透传到前端", v.get("source") == "remote", v.get("source"))
check("voice.wake 字段在", "wake" in v, list(v.keys()))

# --- 推音频
wav = model_dir / "test_wavs" / "1.wav"
pcm = b""
if wav.exists():
    with wave.open(str(wav), "rb") as f:
        pcm = f.readframes(f.getnframes())

c.send({"type": "voice", "action": "ptt_down", "id": "v1"})
ack = c.wait("voice_ack")
check("ptt_down 有回执", ack.get("ok") is True, ack.get("state"))

if pcm:
    step = 960                                # 30ms
    for i in range(0, len(pcm), step):
        c.send_bytes(pcm[i:i + step])
    # **等消费线程把队列吃干净**再松开。真实场景是实时推流，
    # 这里一次性推完，不等的话尾部块还在队列里就被 ptt_up 截断了。
    time.sleep(0.8)
    c.send({"type": "voice", "action": "ptt_up", "id": "v2"})
    c.wait("voice_ack")
    for _ in range(80):
        if got_text:
            break
        time.sleep(0.1)
    check("二进制帧被识别成文本", bool(got_text), got_text[:1])
    if got_text:
        check("文本长度合理", len(got_text[0]) >= 4, len(got_text[0]))
    check("快照里 last_text 已更新",
          bool((state.voice.snapshot().get("last_text") or "")), 
          state.voice.snapshot().get("last_text"))
else:
    print("  SKIP  没有 test_wavs/1.wav，跳过推流")

# --- 二进制帧不该把连接搞坏
c.send({"type": "ping", "id": "p1"})
check("推完音频连接还活着", c.wait("pong").get("type") == "pong")

# --- 空二进制帧
c.send_bytes(b"")
c.send({"type": "ping", "id": "p2"})
check("空二进制帧不炸", c.wait("pong").get("type") == "pong")

# --- 未知语音动作
c.send({"type": "voice", "action": "no_such_action", "id": "v3"})
check("未知动作回 error", c.wait("error").get("type") == "error")

c.close()
httpd.shutdown()
if state.voice is not None:
    state.voice.shutdown()

import shutil
shutil.rmtree(tmp, ignore_errors=True)


print()
print("=" * 66)
print("  全部通过" if ok_all else "  有失败项")
print("=" * 66)
sys.exit(0 if ok_all else 1)
