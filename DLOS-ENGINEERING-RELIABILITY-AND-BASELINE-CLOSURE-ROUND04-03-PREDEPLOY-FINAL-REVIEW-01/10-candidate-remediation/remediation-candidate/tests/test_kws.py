"""离线唤醒（KWS）测试。

三段：

    1. 降级 —— 没模型 / 没依赖 / 没 keywords 时必须**安静地不 ready**，
              而不是抛异常把采集线程打死
    2. 唤醒窗口 —— 命中后切 listen、窗口内那句话不用再带唤醒词、
              且"唤醒资格"只能用一次
    3. 真模型 —— 磁盘上有模型时，喂一段真音频看能不能唤出来

第 3 段没有模型就跳过（打印 SKIP）。前两段是纯逻辑，任何机器都能跑。

## 为什么第 2 段要单独测

"喊一声之后所有闲话都被当成指令"是个很容易犯的错：`_woken_until`
如果只判时间不消耗，接下来 8 秒里用户跟别人说的每句话都会进主模型。
这个 bug 在界面上表现为"它突然开始乱回答"，很难追到语音层。
"""

from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.security.deps import ensure_deps  # noqa: E402

ensure_deps()

from jarvis.audio.kws import KwsSpotter, WakeWord  # noqa: E402
from jarvis.audio.pipeline import VoicePipeline  # noqa: E402

ok_all = True


def check(name, cond, extra=""):
    global ok_all
    ok_all = ok_all and bool(cond)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('  ' + str(extra)) if extra else ''}")


# ==================================================================== 1. 降级
print("=" * 66)
print("1. 降级：拿不到模型时不许抛")
print("=" * 66)

k = KwsSpotter("")
check("没配模型目录 → not ready", not k.ready)
check("没配模型 → push 返回空串", k.push(b"\x00" * 640) == "")
check("原因写得出来", bool(k.snapshot()["why"]), k.snapshot()["why"])

with tempfile.TemporaryDirectory() as td:
    k2 = KwsSpotter(td)          # 目录存在，但里面什么都没有
    k2.load()                    # 懒加载：不调 push/load 就还是"未加载"
    check("空目录 → not ready", not k2.ready)
    check("空目录 → 缺文件说清楚了", "缺" in k2.snapshot()["why"], k2.snapshot()["why"])

    # 文件凑齐但没 keywords.txt
    for n in ("tokens.txt", "encoder-x.int8.onnx", "decoder-x.onnx", "joiner-x.int8.onnx"):
        (Path(td) / n).write_bytes(b"x")
    k3 = KwsSpotter(td)
    k3.load()
    check("有模型没 keywords → not ready", not k3.ready)
    check("缺 keywords 说清楚了", "keywords" in k3.snapshot()["why"], k3.snapshot()["why"])

k4 = KwsSpotter("", enabled=False)
check("关掉时 push 直接返回", k4.push(b"\x00\x00" * 320) == "")

# 唤醒词文本匹配那条老路必须还能用（KWS 挂了它就是唯一的路）
w = WakeWord()
check("文本兜底仍然认得出", w.check("贾维斯，帮我记一下")[0])


# ==================================================================== 2. 窗口
print("=" * 66)
print("2. 唤醒窗口：命中一次，只放一句话进去")
print("=" * 66)


class FakeKws:
    """假的 spotter：第 n 次 push 时命中。"""
    def __init__(self, word="贾维斯", on_call=1):
        self.word, self.on_call, self.calls = word, on_call, 0
        self.ready = True

    def push(self, blk):
        self.calls += 1
        return self.word if self.calls == self.on_call else ""

    def snapshot(self):
        return {"ready": True, "state": "ok", "hits": 1 if self.calls else 0}


class FakeRec:
    running = False
    block_ms = 30
    level = 0.0

    def read(self, timeout=0.25):
        time.sleep(0.01)
        return b"\x00\x00" * 480          # 30ms @16k

    def stop(self):
        pass

    def start(self):
        pass

    def stats(self):
        return {}


class FakeVad:
    def __init__(self):
        self.n = 0

    def push(self, blk):
        self.n += 1
        # 第 2 块开始说话、第 4 块结束
        return "start" if self.n == 2 else ("end" if self.n == 4 else None)

    def take(self):
        return [b"\x00\x00" * 480], 60

    def threshold(self):
        return 0.02

    def reset(self):
        pass

    def snapshot(self):
        return {}


class FakeAsr:
    kind = "fake"

    def __init__(self):
        self.calls = 0

    def transcribe(self, blocks):
        self.calls += 1
        return "把灯关掉"           # **故意不带唤醒词** —— KWS 已经喊过了

    def snapshot(self):
        return {}


class FakeTts:
    speaking = False
    backend = "fake"
    voice_name = ""

    def snapshot(self):
        return {}

    def shutdown(self):
        pass


got = []
p = VoicePipeline(
    on_text=lambda t: got.append(t), bus=None,
    asr=FakeAsr(), tts=FakeTts(), recorder=FakeRec(), vad=FakeVad(),
    mode="vad", wake=WakeWord(["贾维斯"]), kws=FakeKws(),
)
check("kws_active 为真", p.kws_active)

p.start()
t0 = time.time()
while time.time() - t0 < 2.0 and not got:
    time.sleep(0.02)
p.stop()

check("唤醒后那句话进了主流程（不带唤醒词也认）", got == ["把灯关掉"], got)
check("状态回到 idle", p.state in ("idle", "talk"), p.state)
check("唤醒次数记了 1 次", p._wakes == 1, p._wakes)
check("唤醒资格已经用掉", p._consume_wake() is False)

# 关键：窗口只能用一次。再调一次必须拒绝，否则接下来 8 秒的闲话全会进模型
p._woken_until = time.time() + 8
check("窗口内第一次放行", p._consume_wake() is True)
check("窗口内第二次拒绝", p._consume_wake() is False)
check("过期后拒绝", (setattr(p, "_woken_until", time.time() - 1),
                   p._consume_wake() is False)[1])


# ==================================================================== 3. 真模型
print("=" * 66)
print("3. 真模型（没有就跳过）")
print("=" * 66)

from jarvis.config import load  # noqa: E402

try:
    vc = load(ROOT).voice
    model = Path(vc.kws_model or "")
except Exception:
    model = Path("")

if not model.is_dir():
    print(f"  SKIP  磁盘上没有 KWS 模型（{model}）")
    print("        下模型：python tools/fetch_kws.py --model zh")
else:
    sp = KwsSpotter(model, vc.kws_keywords, threshold=vc.kws_threshold)
    ok = sp.load()
    check("模型能加载", ok, sp.snapshot()["why"])
    if ok:
        sn = sp.snapshot()
        check("keywords 文件里的词数 > 0", sn["keywords"] > 0, sn["keywords"])

        import wave as _w

        def read_wav(path):
            import numpy as np
            with _w.open(str(path), "rb") as f:
                sr = f.getframerate()
                raw = f.readframes(f.getnframes())
            return sr, np.frombuffer(raw, dtype="<i2").astype("float32") / 32768.0

        def spot(spotter, x, sr):
            """按 30ms 一块喂，模拟真实采集；末尾补 1 秒静音。

            **喂的是 int16 字节，不是 float 数组** —— 采集线程拿到的是
            `RemoteRecorder` 切出来的 bytes，走的就是 `_to_float` 那条路。
            这里用 float 数组测等于绕过了真正要测的那段代码。
            """
            import numpy as np
            x = np.concatenate([x, np.zeros(int(1.0 * sr), dtype=np.float32)])
            pcm = np.clip(x * 32768.0, -32768, 32767).astype("<i2").tobytes()
            step = int(0.03 * sr) * 2          # 30ms 的 int16 字节数
            for i in range(0, len(pcm), step):
                r = spotter.push(pcm[i:i + step])
                if r:
                    return r
            return ""

        # 配置里那几个词（贾维斯/小贾）没有对应音频，只能验"编码得过"。
        # **真正的检出要拿模型自带的 test_wavs**：它和 test_keywords.txt
        # 是配套的，那是唯一一组能证明"这条路真的能唤出来"的样本。
        tw = model / "test_wavs"
        tk = tw / "test_keywords.txt"
        if not tk.is_file():
            print("  SKIP  没有 test_wavs/test_keywords.txt，跳过「真音频」这一条")
        else:
            sp2 = KwsSpotter(model, tk, threshold=vc.kws_threshold)
            sp2.load()
            hits = []
            for wf in sorted(tw.glob("*.wav")):
                sr, x = read_wav(wf)
                r = spot(sp2, x, sr)
                if r:
                    hits.append((wf.name, r))
            # 7 条样本里至少中 3 条才算"能用"。实测 4 条命中；
            # 门槛放在 3 是给不同机器/采样留余量。
            check("真音频能唤出来（≥3/7）", len(hits) >= 3, hits)


print()
print("=" * 66)
print("全部通过" if ok_all else "有失败项")
print("=" * 66)
raise SystemExit(0 if ok_all else 1)
