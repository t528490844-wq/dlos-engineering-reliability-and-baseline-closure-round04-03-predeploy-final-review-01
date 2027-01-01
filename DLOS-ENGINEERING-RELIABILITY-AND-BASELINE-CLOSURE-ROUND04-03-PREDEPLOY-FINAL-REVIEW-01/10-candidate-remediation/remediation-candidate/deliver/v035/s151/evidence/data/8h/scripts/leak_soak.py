"""S1.5.1 P1-1 长稳 / 泄漏对照探针（应用侧页面内驱动，不依赖 Python 高频轮询）。

用法:
  python .uishot/leak_soak.py <tag> <app|blank|appvis|blankvis|mini> <hours> <port> [profile_suffix]
    app = 无头 Edge 跑应用；blank = 无头空白页对照；appvis = 真实可见窗口（非无头）跑应用；blankvis = 真实可见窗口空白页对照；
    mini = 无头 Edge 跑 .uishot/minianim.html（同尺寸/同实例数/同上传节奏的最小 WebGL2+2D 动画，P1-1 归因对照，需 8850 静态服务）
输出:
  .uishot/<tag>-leak.jsonl   每行：kind=meta / proc（每 5 分钟进程拆解）/ page（每 60s 批量采样）/ end
  .uishot/<tag>-leak-summary.json
口径:
  - 独立 Edge 实例（同参数、同 1440x900、同 headless=new 口径）；app 跑 /?space=presence，blank 跑 about:blank
  - 页面内：rAF 逐帧 dt（记录 >20/33/50ms 的 hitch）、每 2s 采样 ECHO.dbg + renderer.info.memory + DOM 计数；
    app 模式每 30s 在页面内轮换 7 种形态（不经 CDP，避免探针自身扰动）
  - 进程级：browser 主进程 / gpu-process / renderer / utility 各自 WorkingSet64 与 PrivateMemorySize64，
    GPU 进程专用显存（\\GPU Process Memory(pid_*)\\Dedicated Usage）
"""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, "tools")
from ui_shot import CDP, BROWSERS  # noqa: E402

TAG = sys.argv[1] if len(sys.argv) > 1 else "leak"
MODE = sys.argv[2] if len(sys.argv) > 2 else "app"
HOURS = float(sys.argv[3]) if len(sys.argv) > 3 else 1.0
PORT = int(sys.argv[4]) if len(sys.argv) > 4 else (9336 if MODE == "app" else 9338 if MODE == "appvis" else 9337)
IS_APP = MODE in ("app", "appvis")
IS_VIS = MODE in ("appvis", "blankvis")
SUF = sys.argv[5] if len(sys.argv) > 5 else MODE
APP_URL = "http://127.0.0.1:8843/?space=presence"
PROFILE = f"jarvis-leak-{SUF}"
W, H = 1440, 900
DUR = HOURS * 3600.0
OUT = f".uishot/{TAG}-leak.jsonl"


def alive(port=PORT):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2)
        return True
    except Exception:
        return False


def ensure_browser():
    if alive():
        return
    exe = next((b for b in BROWSERS if Path(b).exists()), None)
    if not exe:
        raise SystemExit("找不到 Edge")
    prof = Path(os.environ.get("TEMP", "/tmp")) / PROFILE
    args = [
        exe, "--no-first-run", "--no-default-browser-check",
        "--enable-gpu", "--use-angle=d3d11", "--ignore-gpu-blocklist",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
        f"--window-size={W},{H}", f"--user-data-dir={prof}",
        f"--remote-debugging-port={PORT}", "about:blank",
    ]
    if not IS_VIS:
        args.insert(-1, "--headless=new")
    else:
        args[1:1] = ["--window-position=40,40"]
        args.insert(-1, "--disable-features=CalculateNativeWinOcclusion")
    subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(160):
        if alive():
            return
        time.sleep(0.25)
    raise SystemExit(f"浏览器 {PORT} 没起来")


def page_ws():
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list", timeout=5) as r:
        items = json.loads(r.read().decode())
    for it in items:
        if it.get("type") == "page" and it.get("webSocketDebuggerUrl"):
            return it["webSocketDebuggerUrl"]
    raise SystemExit("no page")


def ps(cmd, timeout=40):
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
                           capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "").strip()
    except Exception as e:
        return "ERR " + str(e)


def proc_tree(profile_sub):
    """返回该 profile 的浏览器根进程 + 所有子进程（pid, ppid, type, ws_mb, priv_mb）"""
    out = ps(
        "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | ForEach-Object { "
        "$c=$_.CommandLine; $p=''; if ($c -match '--user-data-dir=([^ ]+)') { $p=$Matches[1] }; "
        "$t='browser'; if ($c -match '--type=([a-z-]+)') { $t=$Matches[1] }; "
        "try { $pr = Get-Process -Id $_.ProcessId -ErrorAction Stop; "
        "$ws=[math]::Round($pr.WorkingSet64/1MB,1); $pv=[math]::Round($pr.PrivateMemorySize64/1MB,1) } catch { $ws=-1; $pv=-1 }; "
        "\"{0}|{1}|{2}|{3}|{4}|{5}\" -f $_.ProcessId,$_.ParentProcessId,$t,$p,$ws,$pv }")
    procs = []
    for ln in out.splitlines():
        parts = ln.split("|")
        if len(parts) == 6:
            try:
                procs.append({"pid": int(parts[0]), "ppid": int(parts[1]), "type": parts[2],
                              "prof": parts[3], "ws": float(parts[4]), "priv": float(parts[5])})
            except ValueError:
                pass
    root = None
    for p in procs:
        if p["type"] == "browser" and profile_sub in p["prof"]:
            root = p["pid"]
    if not root:
        return None, [], None
    tree = [p for p in procs if p["pid"] == root or p["ppid"] == root]
    gpu = next((p["pid"] for p in tree if p["type"] == "gpu-process"), None)
    return root, tree, gpu


def gpu_mem_mb(pid):
    if not pid:
        return None
    out = ps("$s = (Get-Counter '\\GPU Process Memory(*)\\Dedicated Usage' -ErrorAction SilentlyContinue).CounterSamples "
             "| Where-Object { $_.InstanceName -like 'pid_%d_*' }; if ($s) { [math]::Round(($s | Measure-Object CookedValue -Sum).Sum / 1MB, 1) } else { '' }" % pid)
    try:
        return float(out)
    except Exception:
        return None


def sys_ram():
    try:
        d = json.loads(urllib.request.urlopen("http://127.0.0.1:8843/api/state", timeout=4).read().decode())
        return d.get("snap", {}).get("system", {}).get("ram")
    except Exception:
        return None


INSTRUMENT = r"""
(() => {
  if (window.__L) return 'already';
  const APP = __APP__;
  const L = window.__L = { t0: performance.now(), frames: 0, sum: 0, hitches: [], samples: [], cursor: 0, cursorH: 0 };
  let last = performance.now();
  function f(t) {
    const dt = t - last; last = t;
    if (L.frames > 2) { L.sum += dt; if (dt > 20) L.hitches.push([+(t - L.t0).toFixed(0), +dt.toFixed(1)]); }
    L.frames++;
    requestAnimationFrame(f);
  }
  requestAnimationFrame(f);
  const CYCLE = [["DORMANT","stardust"],["LISTENING","energy_core"],["SPEAKING","abstract_humanoid"],
                 ["MORPHING","nebula"],["MORPHING","ring_ribbon:ring"],["MORPHING","ring_ribbon:ribbon"],
                 ["PRESENTATION","hologram_array"]];
  let step = 0, interrupts = 0;
  if (APP) {
    setInterval(() => {
      try {
        const st = CYCLE[step % CYCLE.length]; step++;
        ECHO.setState(st[0], { form: st[1], autonomy: st[0] === 'MORPHING' ? 'AUTO' : 'DIRECT' });
        /* 每 5 次切换后 1.0s 再切一次（过渡未完成即打断），模拟中途打断 */
        if (step % 5 === 0) {
          setTimeout(() => {
            try {
              const s2 = CYCLE[step % CYCLE.length]; step++; interrupts++;
              ECHO.setState(s2[0], { form: s2[1], autonomy: s2[0] === 'MORPHING' ? 'AUTO' : 'DIRECT' });
            } catch (e) {}
          }, 1000);
        }
      } catch (e) {}
    }, 30000);
  }
  setInterval(() => {
    const t = +(performance.now() - L.t0).toFixed(0);
    const heap = performance.memory ? +(performance.memory.usedJSHeapSize / 1048576).toFixed(2) : 0;
    const dom = document.getElementsByTagName('*').length;
    if (APP && window.ECHO) {
      try {
        const d = ECHO.dbg();
        L.samples.push([t, d.fps, d.renderMs, d.frameMaxMs, d.frameN, d.hitch[0], d.hitch[1], d.hitch[2],
          d.morph, d.calm, d.state, d.formKey, d.calls, d.lines, heap, dom,
          d.mem.geo, d.mem.tex, d.mem.prog, d.mem.passes, step,
          document.querySelectorAll('canvas').length,
          document.querySelectorAll('.hc-card').length,
          document.querySelectorAll('#holoLinks line').length, interrupts]);
      } catch (e) {}
    } else {
      L.samples.push([t, 0, 0, 0, L.frames, L.hitches.length, 0, 0, 0, 0, '', '', 0, 0, heap, dom, 0, 0, 0, 0, 0, 0, 0, 0]);
    }
  }, 2000);
  return 'installed';
})()
"""

PULL = r"""
(() => {
  const L = window.__L; if (!L) return '{"err":"no L"}';
  const out = { samples: L.samples.slice(L.cursor), hitches: L.hitches.slice(L.cursorH),
                frames: L.frames, sum: L.sum, t: +(performance.now() - L.t0).toFixed(0) };
  L.cursor = L.samples.length; L.cursorH = L.hitches.length;
  return JSON.stringify(out);
})()
"""


def main():
    ensure_browser()
    c = CDP(page_ws())
    c.sock.settimeout(120)
    c.call("Page.enable")
    c.call("Runtime.enable")
    c.call("Log.enable")
    c.call("Emulation.setDeviceMetricsOverride", {"width": W, "height": H, "deviceScaleFactor": 1, "mobile": False})

    def ev(expr, cli=False):
        args = {"expression": expr, "returnByValue": True, "awaitPromise": True}
        if cli:
            args["includeCommandLineAPI"] = True
        r = c.call("Runtime.evaluate", args)
        if "exceptionDetails" in r:
            raise RuntimeError(str(r["exceptionDetails"])[:300])
        return r.get("result", {}).get("value")

    url = (APP_URL if IS_APP else ("http://127.0.0.1:8850/minianim2.html" if MODE == "mini2" else "http://127.0.0.1:8850/minianim.html" if MODE == "mini" else "about:blank"))
    if IS_APP:
        url += "&t=%d" % int(time.time() * 1000)
    c.call("Page.navigate", {"url": url})
    time.sleep(1.5)
    if IS_APP:
        for _ in range(200):
            try:
                if ev("!!(window.ECHO && ECHO.dbg && document.getElementById('boot') && document.getElementById('boot').classList.contains('done'))"):
                    break
            except Exception:
                pass
            time.sleep(0.2)
        time.sleep(1.0)
    if MODE == "appvis":
        try:
            c.call("Page.bringToFront")
        except Exception:
            pass
        time.sleep(0.8)
    print("instrument:", ev(INSTRUMENT.replace("__APP__", "true" if IS_APP else "false")))

    def listeners():
        try:
            js = """(() => { const g = (t) => { try { const l = getEventListeners(t); const o = {}; for (const k in l) o[k] = l[k].length; return o; } catch (e) { return {}; } };
              return JSON.stringify({ window: g(window), document: g(document), body: g(document.body), t: performance.now() }); })()"""
            return json.loads(ev(js, cli=True))
        except Exception as e:
            return {"err": str(e)[:120]}

    def gc_heap():
        """CDP 强制 GC 后的 JS 堆（MB），用于区分"堆真增长"与"垃圾未回收" """
        try:
            c.call("HeapProfiler.collectGarbage")
            time.sleep(0.3)
            return ev("performance.memory ? +(performance.memory.usedJSHeapSize/1048576).toFixed(2) : 0")
        except Exception as e:
            return None

    def raw_heap():
        try:
            return ev("performance.memory ? +(performance.memory.usedJSHeapSize/1048576).toFixed(2) : 0")
        except Exception:
            return None

    f = open(OUT, "w", encoding="utf-8")

    def w(rec):
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        f.flush()

    root, tree, gpu = proc_tree(PROFILE)
    meta = {"kind": "meta", "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "tag": TAG, "mode": MODE,
            "hours": HOURS, "port": PORT, "profile": PROFILE, "url": url, "viewport": [W, H], "dpr": 1,
            "ua": ev("navigator.userAgent"),
            "gpu": (ev("(() => { try { const c=document.createElement('canvas').getContext('webgl2'); const e=c.getExtension('WEBGL_debug_renderer_info'); return c.getParameter(e.UNMASKED_RENDERER_WEBGL); } catch(e){ return ''; } })()") if IS_APP else "n/a (blank page, no WebGL)"),
            "headless": (not IS_VIS),
            "screen": ev("JSON.stringify({sw:screen.width, sh:screen.height, aw:screen.availWidth, ah:screen.availHeight, dpr:devicePixelRatio, iw:innerWidth, ih:innerHeight, sx:screenX, sy:screenY, ow:outerWidth, oh:outerHeight})"),
            "visibility": ev("JSON.stringify({vis:document.visibilityState, hid:document.hidden, focus:document.hasFocus()})"),
            "root_pid": root, "gpu_pid": gpu, "tree": tree,
            "gpu_mem_mb": gpu_mem_mb(gpu), "ram": sys_ram(),
            "listeners_start": listeners() if IS_APP else None,
            "heap_gc_start": gc_heap(), "heap_raw_start": raw_heap(),
            "dpr_screen": ev("window.devicePixelRatio"), "inner": ev("JSON.stringify([innerWidth, innerHeight])")}
    w(meta)
    print(json.dumps({k: meta[k] for k in ("ts", "mode", "root_pid", "gpu_pid", "gpu", "ua")}, ensure_ascii=False))

    t0 = time.time()
    last_proc = -1e9
    last_list = time.time()
    hitches = []
    samples = []
    total_frames = 0
    total_sum = 0.0
    errs = 0
    while time.time() - t0 < DUR:
        now = time.time() - t0
        # 进程拆解（启动 + 每 300s）
        if now - last_proc >= 300.0 or last_proc < 0:
            last_proc = now
            root, tree, gpu = proc_tree(PROFILE) or (root, tree, gpu)
            gm = gpu_mem_mb(gpu)
            rec = {"kind": "proc", "t": round(now, 1), "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "procs": [{"pid": p["pid"], "type": p["type"], "ws": p["ws"], "priv": p["priv"]} for p in tree],
                   "gpu_mem_mb": gm, "ram": sys_ram()}
            w(rec)
            print(f"[{now/3600:.2f}h] proc: " + " ".join(f"{p['type']}:{p['ws']:.0f}MB" for p in tree) + f" gpu={gm}MB", flush=True)
        # 页面批量拉取（每 60s）
        try:
            raw = ev(PULL)
            d = json.loads(raw)
            if d.get("samples"):
                w({"kind": "page", "t": round(now, 1), "samples": d["samples"]})
                samples.extend(d["samples"])
            if d.get("hitches"):
                w({"kind": "hitch", "t": round(now, 1), "hitches": d["hitches"]})
                hitches.extend(d["hitches"])
            total_frames = d.get("frames", total_frames)
            total_sum = d.get("sum", total_sum)
        except Exception as e:
            errs += 1
            print("pull err", str(e)[:120], flush=True)
        # 事件监听器（每 30 分钟）
        if time.time() - last_list >= 1800:
            last_list = time.time()
            w({"kind": "listeners", "t": round(now, 1), "listeners": listeners() if IS_APP else None,
               "heap_gc": gc_heap(), "heap_raw": raw_heap()})
        # 结束条件
        if now >= DUR:
            break
        time.sleep(min(60.0, max(1.0, DUR - now)))

    # 收尾
    try:
        raw = ev(PULL)
        d = json.loads(raw)
        if d.get("samples"):
            w({"kind": "page", "t": round(time.time() - t0, 1), "samples": d["samples"]})
            samples.extend(d["samples"])
        if d.get("hitches"):
            w({"kind": "hitch", "t": round(time.time() - t0, 1), "hitches": d["hitches"]})
            hitches.extend(d["hitches"])
        total_frames = d.get("frames", total_frames)
        total_sum = d.get("sum", total_sum)
    except Exception as e:
        print("final pull err", str(e)[:120])
    root, tree, gpu = proc_tree(PROFILE) or (root, tree, gpu)
    end = {"kind": "end", "t": round(time.time() - t0, 1), "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
           "frames": total_frames, "sum_ms": round(total_sum, 1), "errs": errs,
           "hitches": len(hitches), "samples": len(samples),
           "listeners_end": listeners() if IS_APP else None,
           "gpu_mem_mb": gpu_mem_mb(gpu), "ram": sys_ram()}
    w(end)
    f.close()
    print("done", json.dumps({k: end[k] for k in ("t", "frames", "sum_ms", "hitches", "samples", "errs")}), flush=True)
    c.close()


if __name__ == "__main__":
    main()
