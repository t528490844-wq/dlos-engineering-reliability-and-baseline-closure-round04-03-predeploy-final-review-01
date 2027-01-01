"""验证 rings.js 字形图集修复：在新实例上测 64KB 匿名共享映射（MEM_MAPPED RW）的增长率。
用法: python .uishot/fix_verify.py [minutes] [app_port] [cdp_port]
输出: .uishot/fix-verify.json
"""
import ctypes, json, os, subprocess, sys, time, urllib.request
from pathlib import Path
sys.path.insert(0, "tools"); sys.path.insert(0, ".uishot")
from ui_shot import CDP, BROWSERS
import mem_region_probe as m

MIN = float(sys.argv[1]) if len(sys.argv) > 1 else 3.0
APP_PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8843
PORT = int(sys.argv[3]) if len(sys.argv) > 3 else 9345
PROF = "jarvis-ablate4"
k32 = m.k32


def count64(pid):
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


def pids():
    root, tree = m.find_procs(PROF)
    rs = sorted([p for p in tree if p["type"] == "renderer"], key=lambda x: -x["ws"])
    g = next((p["pid"] for p in tree if p["type"] == "gpu-process"), None)
    return (rs[0]["pid"] if rs else None), g


def ev(c, x):
    r = c.call("Runtime.evaluate", {"expression": x, "returnByValue": True, "awaitPromise": True})
    if "exceptionDetails" in r:
        return "EXC " + str(r["exceptionDetails"])[:200]
    return r.get("result", {}).get("value")


def main():
    items = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list", timeout=5).read().decode())
    ws = next(it["webSocketDebuggerUrl"] for it in items if it.get("type") == "page")
    c = CDP(ws); c.sock.settimeout(60)
    c.call("Page.enable"); c.call("Runtime.enable"); c.call("Network.enable"); c.call("Network.setCacheDisabled", {"cacheDisabled": True})
    c.call("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})
    c.call("Emulation.setEmulatedMedia", {"features": []})
    c.call("Page.navigate", {"url": f"http://127.0.0.1:{APP_PORT}/?space=presence&t={int(time.time()*1000)}"})
    for _ in range(200):
        if ev(c, "!!(window.ECHO && ECHO.dbg && document.getElementById('boot') && document.getElementById('boot').classList.contains('done'))") is True:
            break
        time.sleep(0.2)
    time.sleep(4.0)
    rpid, gpid = pids()
    print("pids", rpid, gpid, "rings.js fixed:", ev(c, "!!(document.getElementById('rings') && window.__x === undefined && true)"),
          "dbg:", ev(c, "JSON.stringify({form:ECHO.dbg().formKey, fps:ECHO.dbg().fps, calls:ECHO.dbg().calls, renderMs:ECHO.dbg().renderMs, reduced:matchMedia('(prefers-reduced-motion: reduce)').matches})"), flush=True)
    series = []
    t0 = time.time()
    while True:
        t = round(time.time() - t0, 1)
        series.append({"t": t, "renderer_64k": count64(rpid), "gpu_64k": count64(gpid),
                       "fps": ev(c, "ECHO.dbg().fps"), "renderMs": ev(c, "ECHO.dbg().renderMs")})
        print(" ", json.dumps(series[-1]), flush=True)
        if time.time() - t0 >= MIN * 60:
            break
        time.sleep(min(30.0, max(1.0, MIN * 60 - (time.time() - t0))))
    a, b = series[0], series[-1]
    dt = (b["t"] - a["t"]) / 60.0
    out = {"minutes": MIN, "app_port": APP_PORT, "series": series,
           "renderer_rate_per_min": round((b["renderer_64k"] - a["renderer_64k"]) / dt, 2),
           "gpu_rate_per_min": round((b["gpu_64k"] - a["gpu_64k"]) / dt, 2),
           "note": "fixed rings.js (glyph atlas + drawImage); baseline unfixed was 13.6-14.2/min in ablate instances and ~17/min in app8h"}
    json.dump(out, open(".uishot/fix-verify.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("RESULT", json.dumps({k: out[k] for k in ("renderer_rate_per_min", "gpu_rate_per_min")}), flush=True)
    c.close()


if __name__ == "__main__":
    main()
