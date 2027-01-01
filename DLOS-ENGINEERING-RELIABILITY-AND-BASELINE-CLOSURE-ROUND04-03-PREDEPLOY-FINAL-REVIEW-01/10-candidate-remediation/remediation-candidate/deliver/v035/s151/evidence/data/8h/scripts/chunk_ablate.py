"""64KB 匿名共享映射（mapped RW, 64KB）增长源的开关实验（独立实例，不触碰 8h 实例）。

背景：app8h 的 renderer 与 gpu-process 各有 4000+ 个 64KB 匿名 MEM_MAPPED RW 区段（全部零填充），
      以 ~17 个/分钟 同步增长（renderer 与 gpu 各 +1），合计 ~+64MB/h —— 与旧口径 renderer/gpu WS 斜率一致。
本脚本在独立 Edge 实例（9342，profile jarvis-ablate）打开应用页，逐相位做消融并统计 64KB 区段速率：
  A 基线 → B 隐藏 2D canvas(#bg/#starfield/#rings) → C 隐藏带 backdrop-filter/filter 的 DOM
  → D 停掉所有 requestAnimationFrame → E 清空 body
用法: python .uishot/chunk_ablate.py [app_port] [phase_seconds]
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
PHASE_S = float(sys.argv[2]) if len(sys.argv) > 2 else 75.0
PORT = 9342
PROFILE = "jarvis-ablate"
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
               "\"{0}|{1}|{2}|{3}\" -f $_.ProcessId,$_.ParentProcessId,$t,$p }")
    procs = []
    for ln in out.splitlines():
        parts = ln.split("|")
        if len(parts) == 4:
            try:
                procs.append({"pid": int(parts[0]), "ppid": int(parts[1]), "type": parts[2], "prof": parts[3]})
            except ValueError:
                pass
    root = next((p["pid"] for p in procs if p["type"] == "browser" and PROFILE in p["prof"]), None)
    tree = [p for p in procs if p["pid"] == root or p["ppid"] == root]
    r = next((p["pid"] for p in tree if p["type"] == "renderer"), None)
    g = next((p["pid"] for p in tree if p["type"] == "gpu-process"), None)
    return r, g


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
    rpid, gpid = find_pids()
    print("pids:", rpid, gpid, "dbg:", ev("JSON.stringify({form:ECHO.dbg().formKey, fps:ECHO.dbg().fps, w:ECHO.dbg().w, h:ECHO.dbg().h})"), flush=True)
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
        rec = {"phase": name, "sec": round(time.time() - t0, 1), "renderer_64k": [r0, r1], "gpu_64k": [g0, g1],
               "rate_per_min": round((r1 - r0) / dt, 2), "gpu_rate_per_min": round((g1 - g0) / dt, 2),
               "dbg": ev("JSON.stringify({form:ECHO.dbg().formKey, fps:ECHO.dbg().fps, morph:ECHO.dbg().morph, calls:ECHO.dbg().calls})")}
        out["phases"].append(rec)
        print("PHASE", json.dumps(rec, ensure_ascii=False), flush=True)

    phase("A_baseline")
    phase("B_hide_2d_canvases", "(() => { let n=0; for (const id of ['bg','starfield','rings']) { const e=document.getElementById(id); if (e) { e.style.display='none'; n++; } } return n; })()")
    phase("C_hide_backdrop_filter_dom", r"""(() => { let n=0; for (const e of document.querySelectorAll('*')) { try { const cs=getComputedStyle(e); const bf=cs.backdropFilter||cs.webkitBackdropFilter||'none'; const f=cs.filter||'none'; if ((bf && bf!=='none') || (f && f!=='none')) { e.style.display='none'; n++; } } catch(x){} } return n; })()""")
    phase("D_stop_raf", "(() => { window.requestAnimationFrame = () => 0; return 'raf stopped'; })()")
    phase("E_clear_body", "(() => { document.body.innerHTML=''; return 'cleared'; })()")

    json.dump(out, open(".uishot/chunk-ablate.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("saved .uishot/chunk-ablate.json")
    c.close()


if __name__ == "__main__":
    main()
