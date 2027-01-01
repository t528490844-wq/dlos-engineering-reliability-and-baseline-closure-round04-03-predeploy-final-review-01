"""v0.35.1 返工性能 / 稳定性采样（RX 9070 XT，GPU 无头 Edge 9334，1440x900 dpr=1）。

口径（务实标注，禁止编造）：
  - FPS 平均：页面内 requestAnimationFrame 相邻帧间隔 dt 序列 → 帧数 / 总时长
  - 1% Low FPS：最慢 1% 帧的帧间隔平均值 → 1000 / mean(最慢 1% dt)（同时给出 P99 dt 换算值）
  - 卡顿计数：dt > 20ms（掉 1 帧）与 dt > 33ms（掉 2 帧以上）的帧数
  - renderMs：引擎 CPU 提交耗时（renderer.info.reset + composer.render 的 performance.now 差，EMA），
    由 ECHO.dbg() 每 0.5s 采样 → 平均 / 最大
  - draw calls：renderer.info.render.calls（每帧统计，ECHO.dbg().calls）
  - GPU 渲染器：WEBGL_debug_renderer_info UNMASKED_RENDERER_WEBGL（ECHO.dbg().gpu）
  - GPU 显存：WebGL2 无显存查询 API → 用 Windows 性能计数器
    \\GPU Process Memory(pid_*)\\Dedicated Usage（Edge GPU 进程专用显存，经 PowerShell Get-Counter 读取）
  - 系统内存：/api/state → snap.system.ram（服务端 psutil 口径）+ Edge GPU 进程工作集（Get-Process）

用法: python .uishot/rework_perf.py [tag] [port] [seconds]
输出: .uishot/<tag>-perf.json + .uishot/<tag>-reduced-humanoid.png
"""
import base64
import importlib.util
import json
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, "tools")
from ui_shot import CDP  # noqa: E402

spec = importlib.util.spec_from_file_location("fs", ".uishot/forms_shot.py")
fs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fs)

TAG = sys.argv[1] if len(sys.argv) > 1 else "rw"
PORT = sys.argv[2] if len(sys.argv) > 2 else "8843"
SECS = float(sys.argv[3]) if len(sys.argv) > 3 else 60.0
W, H = 1440, 900


def ps(cmd, timeout=40):
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
                           capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "").strip()
    except Exception as e:
        return "ERR " + str(e)


def gpu_proc(profile_sub):
    """返回 (gpu_pid, [renderer_pids], browser_pid) —— 按 profile 精确定位无头 Edge 实例的进程树"""
    out = ps("Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | ForEach-Object { "
             "$c=$_.CommandLine; $p=''; if ($c -match '--user-data-dir=([^ ]+)') { $p=$Matches[1] }; "
             "$t='browser'; if ($c -match '--type=([a-z-]+)') { $t=$Matches[1] }; "
             "\"{0}|{1}|{2}|{3}\" -f $_.ProcessId, $_.ParentProcessId, $t, $p }")
    procs = []
    for ln in out.splitlines():
        parts = ln.split("|", 3)
        if len(parts) < 4:
            continue
        try:
            procs.append((int(parts[0]), int(parts[1]), parts[2], parts[3]))
        except ValueError:
            pass
    brw = None
    for pid, ppid, kind, prof in procs:
        if kind == "browser" and profile_sub in prof and "gpu2" not in prof:
            brw = pid
            break
    if not brw:
        return None, [], None
    gpu = None
    ren = []
    for pid, ppid, kind, prof in procs:
        if ppid != brw:
            continue
        if kind == "gpu-process":
            gpu = pid
        elif kind == "renderer":
            ren.append(pid)
    return gpu, ren, brw


def gpu_mem_mb(pid):
    if not pid:
        return None
    out = ps("$s = (Get-Counter '\\GPU Process Memory(*)\\Dedicated Usage' -ErrorAction SilentlyContinue).CounterSamples "
             "| Where-Object { $_.InstanceName -like 'pid_%d_*' }; if ($s) { [math]::Round(($s | Measure-Object CookedValue -Sum).Sum / 1MB, 1) } else { '' }" % pid)
    try:
        return float(out)
    except Exception:
        return None


def proc_ws_mb(pids):
    if not pids:
        return None
    ids = ",".join(str(p) for p in pids)
    out = ps("(Get-Process -Id %s -ErrorAction SilentlyContinue | Measure-Object WorkingSet64 -Sum).Sum / 1MB" % ids)
    try:
        return round(float(out), 1)
    except Exception:
        return None


def api_state(port):
    try:
        d = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=4).read().decode())
        return d.get("snap", {})
    except Exception as e:
        return {"error": str(e)}


fs.ensure_browser()
c = CDP(fs.page_ws())
c.sock.settimeout(120)
c.call("Page.enable")
c.call("Runtime.enable")
c.call("Log.enable")
c.call("Emulation.setDeviceMetricsOverride", {"width": W, "height": H, "deviceScaleFactor": 1, "mobile": False})


def ev(expr, timeout=None):
    if timeout:
        c.sock.settimeout(timeout)
    r = c.call("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
    if "exceptionDetails" in r:
        raise RuntimeError(str(r["exceptionDetails"])[:300])
    return r.get("result", {}).get("value")


def wait_ready():
    for _ in range(200):
        if ev("!!(window.ECHO && ECHO.dbg && window.STAGE && window.JARVIS && JARVIS.snap)"):
            break
        time.sleep(0.2)
    for _ in range(100):
        if ev("document.getElementById('boot') && document.getElementById('boot').classList.contains('done')"):
            break
        time.sleep(0.1)
    time.sleep(0.6)


SAMPLER_START = r"""
(() => {
  const P = window.__perf = { dts: [], samples: [], t0: performance.now(), run: true };
  let last = performance.now();
  function tick(now) {
    if (!P.run) return;
    P.dts.push(now - last); last = now;
    requestAnimationFrame(tick);
  }
  requestAnimationFrame(tick);
  P.timer = setInterval(() => {
    const d = ECHO.dbg();
    P.samples.push({ t: Math.round(performance.now() - P.t0), fps: d.fps, renderMs: d.renderMs,
                     calls: d.calls, morph: d.morph, calm: d.calm, state: d.state, form: d.formKey,
                     heap: (performance.memory ? performance.memory.usedJSHeapSize : 0) });
  }, 500);
  return 'ok';
})()
"""
SAMPLER_STOP = r"""
(() => {
  const P = window.__perf; P.run = false; clearInterval(P.timer);
  return JSON.stringify({ dur: performance.now() - P.t0, dts: P.dts, samples: P.samples });
})()
"""


def summarize(blob):
    dts = blob["dts"][2:]                      # 丢掉头两帧
    if not dts:
        return {}
    s = sorted(dts)
    n = len(s)
    dur = sum(dts) / 1000.0
    mean_dt = sum(dts) / n
    p50 = s[int(n * 0.50)]
    p95 = s[int(n * 0.95)]
    p99 = s[int(n * 0.99)]
    worst = s[max(0, int(n * 0.99)):]
    low1 = 1000.0 / (sum(worst) / len(worst))
    # 1 秒窗口最低 FPS
    acc, t_acc, min1 = 0, 0.0, 1e9
    for d in dts:
        acc += 1
        t_acc += d / 1000.0
        if t_acc >= 1.0:
            min1 = min(min1, acc / t_acc)
            acc, t_acc = 0, 0.0
    samples = blob["samples"]
    rms = [x["renderMs"] for x in samples if x.get("renderMs") is not None]
    calls = sorted(set(x["calls"] for x in samples))
    heaps = [x["heap"] for x in samples if x.get("heap")]
    return {
        "frames": n, "duration_s": round(dur, 2),
        "fps_avg": round(n / dur, 2),
        "frame_ms": {"mean": round(mean_dt, 2), "p50": round(p50, 2), "p95": round(p95, 2), "p99": round(p99, 2),
                     "max": round(s[-1], 2)},
        "fps_1pct_low": round(low1, 2),
        "fps_1pct_low_p99": round(1000.0 / p99, 2),
        "fps_min_1s_window": round(min1, 2),
        "jank_gt20ms": sum(1 for d in dts if d > 20.0),
        "jank_gt33ms": sum(1 for d in dts if d > 33.0),
        "renderMs_avg": round(sum(rms) / len(rms), 3) if rms else None,
        "renderMs_max": round(max(rms), 3) if rms else None,
        "calls": calls,
        "js_heap_mb_start": round(heaps[0] / 1048576, 1) if heaps else None,
        "js_heap_mb_end": round(heaps[-1] / 1048576, 1) if heaps else None,
        "engine_fps_samples_min": min(x["fps"] for x in samples) if samples else None,
    }


def run_scenario(setup_expr, seconds, settle=2.2):
    ev(setup_expr)
    time.sleep(settle)
    ev(SAMPLER_START)
    time.sleep(seconds)
    blob = json.loads(ev(SAMPLER_STOP, timeout=60))
    return summarize(blob)


report = {"tag": TAG, "viewport": [W, H], "dpr": 1, "count": 46000, "ts": time.strftime("%Y-%m-%d %H:%M:%S")}

c.call("Page.navigate", {"url": f"http://127.0.0.1:{PORT}/?space=presence&t={int(time.time())}"})
wait_ready()
report["gpu"] = ev("ECHO.dbg().gpu")
gpu_pid, ren_pids, brw_pid = gpu_proc("jarvis-bench-gpu")  # 9334 实例 profile（排除 jarvis-bench-gpu2）
report["gpu_process_pid"] = gpu_pid
report["renderer_pids"] = ren_pids
report["gpu_mem_mb_start"] = gpu_mem_mb(gpu_pid)
report["gpu_proc_ws_mb_start"] = proc_ws_mb(ren_pids + ([gpu_pid] if gpu_pid else []) + ([brw_pid] if brw_pid else []))
st = api_state(PORT)
report["system_ram"] = st.get("system", {}).get("ram")

# 1) 人形稳态 60s
print("== humanoid 60s ==")
h = run_scenario("ECHO.setState('SPEAKING', {form:'abstract_humanoid', autonomy:'DIRECT'}); 1", SECS, settle=3.2)
h["dbg_end"] = json.loads(ev("JSON.stringify(ECHO.dbg())"))
report["humanoid_60s"] = h
report["gpu_mem_mb_end"] = gpu_mem_mb(gpu_pid)
report["gpu_proc_ws_mb_end"] = proc_ws_mb(ren_pids + ([gpu_pid] if gpu_pid else []) + ([brw_pid] if brw_pid else []))
st = api_state(PORT)
report["system_ram_end"] = st.get("system", {}).get("ram")
print(json.dumps({k: h[k] for k in ("frames", "duration_s", "fps_avg", "fps_1pct_low", "fps_min_1s_window",
                                     "jank_gt20ms", "jank_gt33ms", "renderMs_avg", "renderMs_max", "calls",
                                     "js_heap_mb_start", "js_heap_mb_end")}, ensure_ascii=False))

# 2) 多形态各 8s
report["forms"] = {}
for name, expr in [
    ("stardust", "ECHO.setState('DORMANT', {form:'stardust', autonomy:'DIRECT'}); 1"),
    ("energy_core", "ECHO.setState('LISTENING', {form:'energy_core', autonomy:'DIRECT'}); 1"),
    ("nebula", "ECHO.setState('MORPHING', {form:'nebula'}); 1"),
    ("ring_ribbon:ring", "ECHO.setState('MORPHING', {form:'ring_ribbon:ring'}); 1"),
    ("ring_ribbon:ribbon", "ECHO.setState('MORPHING', {form:'ring_ribbon:ribbon'}); 1"),
    ("hologram_array", "ECHO.setState('PRESENTATION', {form:'hologram_array', autonomy:'DIRECT'}); 1"),
]:
    r = run_scenario(expr, 8.0, settle=2.6)
    report["forms"][name] = {k: r.get(k) for k in ("frames", "duration_s", "fps_avg", "fps_1pct_low", "fps_min_1s_window",
                                                   "jank_gt20ms", "jank_gt33ms", "renderMs_avg", "renderMs_max", "calls")}
    print(f"  {name:20s} fps={r['fps_avg']} 1%low={r['fps_1pct_low']} min1s={r['fps_min_1s_window']} "
          f"jank20={r['jank_gt20ms']} jank33={r['jank_gt33ms']} renderMs={r['renderMs_avg']}/{r['renderMs_max']} calls={r['calls']}")

# 3) 减少动效：prefers-reduced-motion: reduce（页面加载时读取 → 先设媒体再重载）
c.call("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]})
c.call("Page.navigate", {"url": f"http://127.0.0.1:{PORT}/?space=presence&t={int(time.time())}"})
wait_ready()
red = run_scenario("ECHO.setState('SPEAKING', {form:'abstract_humanoid', autonomy:'DIRECT'}); 1", 10.0, settle=2.0)
red["dbg"] = json.loads(ev("JSON.stringify(ECHO.dbg())"))
red["count_instances"] = ev("ECHO.dbg().count")
report["reduced_motion"] = red
s = c.call("Page.captureScreenshot", {"format": "png"})
open(f".uishot/{TAG}-reduced-humanoid.png", "wb").write(base64.b64decode(s["data"]))
print("== reduced motion ==", json.dumps({k: red[k] for k in ("fps_avg", "fps_1pct_low", "renderMs_avg", "calls")},
                                         ensure_ascii=False), "count=", red["count_instances"])
c.call("Emulation.setEmulatedMedia", {"features": []})

json.dump(report, open(f".uishot/{TAG}-perf.json", "w", encoding="utf-8"), ensure_ascii=False, indent=2)
errs = [e for e in c.events if e.get("method") in ("Runtime.exceptionThrown",)]
print("errors:", len(errs))
c.close()
print("done")
