"""64KB 共享映射增长源消融 · 第二轮：区分 WebGL / 2D canvas / rAF 驱动。

用法: python .uishot/chunk_ablate2.py [app_port] [phase_seconds]
输出: .uishot/chunk-ablate2.json
"""
import ctypes
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, "tools")
sys.path.insert(0, ".uishot")
from ui_shot import CDP, BROWSERS  # noqa: E402
import mem_region_probe as m  # noqa: E402

APP_PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8843
PHASE_S = float(sys.argv[2]) if len(sys.argv) > 2 else 60.0
PORT = 9344
PROFILE = "jarvis-ablate3"
W, H = 1440, 900
k32 = m.k32


def alive():
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/version", timeout=2)
        return True
    except Exception:
        return False


def ensure_browser():
    if alive():
        return
    exe = next((b for b in BROWSERS if Path(b).exists()), None)
    prof = Path(os.environ.get("TEMP", "/tmp")) / PROFILE
    args = [exe, "--no-first-run", "--no-default-browser-check", "--headless=new",
            "--enable-gpu", "--use-angle=d3d11", "--ignore-gpu-blocklist",
            "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            f"--window-size={W},{H}", f"--user-data-dir={prof}", f"--remote-debugging-port={PORT}", "about:blank"]
    subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(160):
        if alive():
            return
        time.sleep(0.25)
    raise SystemExit("browser failed")


def page_ws():
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list", timeout=5) as r:
        items = json.loads(r.read().decode())
    for it in items:
        if it.get("type") == "page" and it.get("webSocketDebuggerUrl"):
            return it["webSocketDebuggerUrl"]
    raise SystemExit("no page")


def find_pids():
    out = m.ps("Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | ForEach-Object { "
               "$c=$_.CommandLine; $p=''; if ($c -match '--user-data-dir=([^ ]+)') { $p=$Matches[1] }; "
               "$t='browser'; if ($c -match '--type=([a-z-]+)') { $t=$Matches[1] }; "
               "try { $pr = Get-Process -Id $_.ProcessId -ErrorAction Stop; $ws=[math]::Round($pr.WorkingSet64/1MB,1) } catch { $ws=-1 }; "
               "\"{0}|{1}|{2}|{3}|{4}\" -f $_.ProcessId,$_.ParentProcessId,$t,$p,$ws }")
    procs = []
    for ln in out.splitlines():
        parts = ln.split("|")
        if len(parts) == 5:
            try:
                procs.append({"pid": int(parts[0]), "ppid": int(parts[1]), "type": parts[2], "prof": parts[3], "ws": float(parts[4])})
            except ValueError:
                pass
    root = next((p["pid"] for p in procs if p["type"] == "browser" and PROFILE in p["prof"]), None)
    tree = [p for p in procs if p["pid"] == root or p["ppid"] == root]
    rs = sorted([p for p in tree if p["type"] == "renderer"], key=lambda x: -x["ws"])
    g = next((p["pid"] for p in tree if p["type"] == "gpu-process"), None)
    return (rs[0]["pid"] if rs else None), g, [(p["pid"], p["ws"]) for p in rs]


def count64(pid):
    if not pid:
        return -1
    h = k32.OpenProcess(m.PROCESS_QUERY_INFORMATION | m.PROCESS_VM_READ, False, pid)
    if not h:
        return -1
    mbi = m.MBI64(); addr = 0; n = 0
    while addr < m.MAX_ADDR:
        r = k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi))
        if not r:
            break
        if mbi.State == m.MEM_COMMIT and m.TYPE_NAME.get(mbi.Type) == "mapped" and m.prot_name(mbi.Protect) == "RW" and mbi.RegionSize == 65536:
            n += 1
        nxt = mbi.BaseAddress + mbi.RegionSize
        if nxt <= addr:
            break
        addr = nxt
    k32.CloseHandle(h)
    return n


GL_DRAW_PATCH = r"""
(() => {
  const P = WebGL2RenderingContext.prototype;
  window.__o = window.__o || {};
  const names = ['drawArrays','drawElements','drawArraysInstanced','drawElementsInstanced','clear','clearBufferfv','clearBufferiv','clearBufferuiv','blitFramebuffer'];
  for (const n of names) { if (typeof P[n] === 'function' && !window.__o['gl_'+n]) { window.__o['gl_'+n] = P[n]; P[n] = function(){}; } }
  return 'gl draw patched: ' + names.length;
})()
"""

GL_ALL_PATCH = r"""
(() => {
  const P = WebGL2RenderingContext.prototype;
  window.__o = window.__o || {};
  const names = [];
  for (const k of Object.getOwnPropertyNames(P)) {
    if (k === 'constructor') continue;
    if (/^(get|is|check|create|delete)/.test(k)) continue;
    let d; try { d = Object.getOwnPropertyDescriptor(P, k); } catch(e) { continue; }
    if (d && typeof d.value === 'function') names.push(k);
  }
  let n = 0;
  for (const k of names) { if (window.__o['gl_'+k]) continue; window.__o['gl_'+k] = P[k]; try { P[k] = function(){ return null; }; n++; } catch(e) {} }
  return 'gl work methods patched: ' + n;
})()
"""

GL_RESTORE = r"""
(() => {
  const P = WebGL2RenderingContext.prototype; let n = 0;
  for (const k in (window.__o || {})) { if (k.startsWith('gl_')) { P[k.slice(3)] = window.__o[k]; n++; } }
  return 'gl restored: ' + n;
})()
"""

C2D_PATCH = r"""
(() => {
  const P = CanvasRenderingContext2D.prototype;
  window.__o = window.__o || {};
  let n = 0;
  for (const k of Object.getOwnPropertyNames(P)) {
    if (k === 'constructor' || k === 'canvas' || k === 'measureText' || k === 'getImageData' || window.__o['c2d_'+k]) continue;
    let d; try { d = Object.getOwnPropertyDescriptor(P, k); } catch(e) { continue; }
    if (d && typeof d.value === 'function') { window.__o['c2d_'+k] = d.value; try { P[k] = function(){ return undefined; }; n++; } catch(e) {} }
  }
  return 'c2d patched: ' + n;
})()
"""


def main():
    ensure_browser()
    c = CDP(page_ws())
    c.sock.settimeout(60)
    c.call("Page.enable")
    c.call("Runtime.enable")
    c.call("Emulation.setDeviceMetricsOverride", {"width": W, "height": H, "deviceScaleFactor": 1, "mobile": False})

    def ev(expr):
        r = c.call("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
        if "exceptionDetails" in r:
            return "EXC " + str(r["exceptionDetails"])[:200]
        return r.get("result", {}).get("value")

    c.call("Page.navigate", {"url": f"http://127.0.0.1:{APP_PORT}/?space=presence&t={int(time.time()*1000)}"})
    for _ in range(200):
        if ev("!!(window.ECHO && ECHO.dbg && document.getElementById('boot') && document.getElementById('boot').classList.contains('done'))") is True:
            break
        time.sleep(0.2)
    time.sleep(3.0)
    rpid, gpid, rs = find_pids()
    print("pids:", rpid, gpid, "renderers:", rs, "dbg:", ev("JSON.stringify({form:ECHO.dbg().formKey, fps:ECHO.dbg().fps, w:ECHO.dbg().w, h:ECHO.dbg().h, calls:ECHO.dbg().calls})"), flush=True)
    out = {"phases": []}

    def phase(name, js=None):
        if js:
            print(f"  apply[{name}]:", str(ev(js))[:160], flush=True)
            time.sleep(2.0)
        r0, g0 = count64(rpid), count64(gpid)
        t0 = time.time()
        time.sleep(PHASE_S)
        r1, g1 = count64(rpid), count64(gpid)
        dt = (time.time() - t0) / 60.0
        raf_ok = ev("new Promise(res => { let done=false; requestAnimationFrame(() => { done=true; res('raf-ok'); }); setTimeout(() => { if (!done) res('raf-timeout'); }, 800); })")
        rec = {"phase": name, "sec": round(time.time() - t0, 1), "raf": raf_ok, "renderer_64k": [r0, r1], "gpu_64k": [g0, g1],
               "rate_per_min": round((r1 - r0) / dt, 2), "gpu_rate_per_min": round((g1 - g0) / dt, 2),
               "dbg": ev("JSON.stringify({form:ECHO.dbg().formKey, fps:ECHO.dbg().fps, morph:ECHO.dbg().morph, calls:ECHO.dbg().calls, renderMs:ECHO.dbg().renderMs})")}
        out["phases"].append(rec)
        print("PHASE", json.dumps(rec, ensure_ascii=False), flush=True)

    PATCH_ALL = "['clearRect','fillRect','strokeRect','beginPath','closePath','moveTo','lineTo','arc','arcTo','ellipse','rect','roundRect','fill','stroke','clip','fillText','strokeText','drawImage','save','restore','translate','rotate','scale','setTransform','resetTransform','putImageData','createLinearGradient','createRadialGradient','createPattern','setLineDash']"

    def js_patch(ids, methods_expr):
        return ("(() => { const ids = %s; const ms = %s; let n = 0; for (const id of ids) { const cv = document.getElementById(id); if (!cv) continue; "
                "const ctx = cv.getContext('2d'); if (!ctx) continue; for (const m of ms) { try { if (typeof ctx[m] === 'function' && !Object.prototype.hasOwnProperty.call(ctx, m)) { ctx[m] = function(){}; n++; } } catch(e) {} } } return 'patched ' + n; })()" % (json.dumps(ids), methods_expr))

    def js_restore(ids):
        return ("(() => { const ids = %s; let n = 0; for (const id of ids) { const cv = document.getElementById(id); if (!cv) continue; const ctx = cv.getContext('2d'); if (!ctx) continue; "
                "for (const k of Object.getOwnPropertyNames(ctx)) { if (k !== 'canvas') { try { delete ctx[k]; n++; } catch(e) {} } } } return 'restored ' + n; })()" % json.dumps(ids))

    phase("A_baseline")
    phase("B_bg_all_noop", js_patch(["bg"], PATCH_ALL))
    phase("C_rings_all_noop", js_restore(["bg"]) + "; " + js_patch(["rings"], PATCH_ALL))
    phase("D_rings_only_filltext_noop", js_restore(["rings"]) + "; " + js_patch(["rings"], "['fillText','strokeText']"))
    phase("E_rings_all_again_control", js_restore(["rings"]) + "; " + js_patch(["rings"], PATCH_ALL))
    phase("F_stop_raf", "(() => { window.requestAnimationFrame = () => 0; return 'raf stopped'; })()")

    json.dump(out, open(".uishot/chunk-ablate3.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("saved .uishot/chunk-ablate3.json")
    c.close()


if __name__ == "__main__":
    main()
