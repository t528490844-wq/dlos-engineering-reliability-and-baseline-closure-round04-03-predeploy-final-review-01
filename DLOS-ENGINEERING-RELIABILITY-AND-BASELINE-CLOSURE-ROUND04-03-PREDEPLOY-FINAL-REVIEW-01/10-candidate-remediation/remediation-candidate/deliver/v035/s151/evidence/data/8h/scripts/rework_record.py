"""v0.35.1 返工连续录屏（GPU 无头 9335 tab 捕获，MediaRecorder MP4，不剪辑/不预渲染）。

时间线（约 10.6s，全程同一个页面、真实引擎渲染）：
  0.0s  星尘（DORMANT / stardust，页面首屏形态）
  0.6s  聆听核心（LISTENING / energy_core）
  2.6s  显形人形（SPEAKING / abstract_humanoid）→ 约 3.3s 完成显形
  3.3s–8.3s  稳态保持 5.0s（其中 5.5s–7.9s 用 ECHO.level() 喂入说话包络：
             局部节点脉动/亮度响应，不破坏人形）
  8.3s  汇报（STAGE.onReport → PRESENTATION / hologram_array + L4 全息卡 + 执行汇报）
 10.4s  停止录制

用法: python .uishot/rework_record.py [tag] [port]
输出: .uishot/<tag>.mp4 + 控制台每步 ECHO.dbg()
"""
import base64
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, ".uishot")
import rec_probe as R  # noqa: E402

TAG = sys.argv[1] if len(sys.argv) > 1 else "rw-demo"
PORT = sys.argv[2] if len(sys.argv) > 2 else "8843"
URL = f"http://127.0.0.1:{PORT}/?space=presence"

REC_INSTALL = r"""
(() => {
  if (window.__recStart) return 'already';
  window.__recStart = async function () {
    const s = await navigator.mediaDevices.getDisplayMedia({
      video: { displaySurface: 'browser', frameRate: 30,
               width: { ideal: 1440 }, height: { ideal: 900 } },
      audio: false, preferCurrentTab: true
    });
    const t = s.getVideoTracks()[0];
    const st = t.getSettings();
    if (st.displaySurface !== 'browser') { t.stop(); return 'ERR not-browser:' + st.displaySurface; }
    const cands = ['video/mp4;codecs=avc1.42E01E', 'video/mp4;codecs=avc1', 'video/mp4',
                   'video/webm;codecs=vp9', 'video/webm'];
    const mime = cands.find(m => MediaRecorder.isTypeSupported(m)) || '';
    const rec = new MediaRecorder(s, mime ? { mimeType: mime, videoBitsPerSecond: 14000000 }
                                          : { videoBitsPerSecond: 14000000 });
    window.__recChunks = [];
    rec.ondataavailable = e => { if (e.data && e.data.size) window.__recChunks.push(e.data); };
    window.__recDone = new Promise(res => { rec.onstop = res; });
    window.__recObj = { rec, s, t, mime };
    rec.start(400);
    return JSON.stringify({ mime: rec.mimeType || mime, w: st.width, h: st.height,
                            fps: st.frameRate, surface: st.displaySurface });
  };
  window.__recStop = async function () {
    const o = window.__recObj;
    o.rec.stop();
    await window.__recDone;
    o.t.stop();
    const blob = new Blob(window.__recChunks, { type: o.rec.mimeType || o.mime });
    const buf = await blob.arrayBuffer();
    const u8 = new Uint8Array(buf);
    let bin = '';
    const step = 0x8000;
    for (let i = 0; i < u8.length; i += step) bin += String.fromCharCode.apply(null, u8.subarray(i, i + step));
    window.__rec = btoa(bin);
    return JSON.stringify({ mime: o.rec.mimeType || o.mime, size: u8.length });
  };
  return 'installed';
})()
"""

SEQ_JS = r"""
(() => {
  const t0 = performance.now();
  window.__seq = [];
  const at = (ms, fn) => setTimeout(() => {
    let r = 'ok';
    try { r = fn(); } catch (e) { r = 'ERR ' + e.message; }
    window.__seq.push([Math.round(performance.now() - t0), String(r), ECHO.dbg().state + '/' + ECHO.dbg().formKey]);
  }, ms);
  ECHO.level(0);                       // 首屏即 DORMANT / stardust 稳态（不再重设形态，避免多余过渡）
  at(600, () => { ECHO.setState('LISTENING', { form: 'energy_core', autonomy: 'DIRECT' }); return 'energy_core'; });
  at(2600, () => { ECHO.setState('SPEAKING', { form: 'abstract_humanoid', autonomy: 'DIRECT' }); return 'humanoid'; });
  window.__lv = setInterval(() => {
    const t = (performance.now() - t0) / 1000;
    if (t > 5.5 && t < 7.9) {
      const v = 0.42 + 0.30 * Math.sin(t * 13.0) * Math.sin(t * 4.1) + 0.10 * Math.sin(t * 31.0);
      ECHO.level(Math.max(0.06, Math.min(0.85, v)));
    } else {
      ECHO.level(0);
    }
  }, 40);
  at(8300, () => {
    STAGE.onReport({ action: 'memory.search', status: 'verified', duration_ms: 142, level: 0, undo_available: false });
    return 'report';
  });
  return 'started';
})()
"""


def main():
    R.TITLE = "回声 · Digital Life OS"
    c = R.connect(timeout=120)
    c.call("Log.enable")
    t0 = time.time()
    c.call("Page.navigate", {"url": URL + "&t=%d" % int(time.time() * 1000)})
    for _ in range(200):
        if R.ev(c, "!!(window.ECHO && ECHO.dbg && window.STAGE && window.LIFE && JARVIS.snap)"):
            break
        time.sleep(0.1)
    for _ in range(120):
        if R.ev(c, "document.getElementById('boot') && document.getElementById('boot').classList.contains('done')"):
            break
        time.sleep(0.1)
    time.sleep(0.7)                     # 等首屏星尘/界面稳定后再开录（录屏首帧即星尘，不是启动遮罩）
    r = R.ev(c, REC_INSTALL)
    started = R.ev(c, "window.__recStart()", timeout=30) if r in ("installed", "already") else r
    print(f"[{time.time()-t0:5.2f}] rec:", started)
    if not started or str(started).startswith("ERR"):
        raise SystemExit("录制启动失败: %s" % started)
    c.events.clear()
    time.sleep(0.5)                     # 让首屏星尘稳定呈现后开始时间线
    R.ev(c, SEQ_JS)
    t_seq = time.time()
    for ms, label in ((200, "start"), (1200, "energy"), (3000, "humanoid-morph"), (4600, "humanoid-steady"),
                      (6600, "speaking"), (8400, "report-in"), (9600, "report-hold")):
        while time.time() - t_seq < ms / 1000.0:
            time.sleep(0.02)
        d = json.loads(R.ev(c, "JSON.stringify(ECHO.dbg())") or "{}")
        print(f"  [{ms/1000:4.1f}s] {label:15s} {d.get('state')}/{d.get('formKey')} morph={d.get('morph')} "
              f"calm={d.get('calm')} lines={d.get('lines')} lineOp={d.get('lineOp')} bloom={d.get('bloom')} "
              f"level={d.get('level')} fps={d.get('fps')} calls={d.get('calls')} cards={R.ev(c, 'window.HOLO ? HOLO.visible : -1')}")
    while time.time() - t_seq < 10.4:
        time.sleep(0.02)
    print("  seq:", R.ev(c, "JSON.stringify(window.__seq)"))
    R.ev(c, "clearInterval(window.__lv); 1")
    info = R.ev(c, "window.__recStop()", timeout=120)
    print("  rec stop:", info)
    total = int(R.ev(c, "window.__rec.length"))
    parts = []
    step = 2_000_000
    for a in range(0, total, step):
        parts.append(R.ev(c, f"window.__rec.slice({a},{a + step})", timeout=90))
    data = base64.b64decode("".join(parts))
    out = Path(f".uishot/{TAG}.bin")
    out.write_bytes(data)
    head = data[:12]
    ext = "mp4" if b"ftyp" in head else ("webm" if head[:4] == b"\x1a\x45\xdf\xa3" else "bin")
    final = out.with_suffix("." + ext)
    out.replace(final)
    print("saved", final, len(data), "bytes")

    for e in list(c.events):
        m = e.get("method")
        if m == "Runtime.exceptionThrown":
            d = e["params"]["exceptionDetails"]
            print("EXC:", d.get("text"), str(d.get("exception", {}).get("description", ""))[:200])
        elif m == "Log.entryAdded":
            en = e["params"]["entry"]
            if en.get("level") == "error":
                print("LOG-ERR:", en.get("text")[:200])
    c.close()


if __name__ == "__main__":
    main()
