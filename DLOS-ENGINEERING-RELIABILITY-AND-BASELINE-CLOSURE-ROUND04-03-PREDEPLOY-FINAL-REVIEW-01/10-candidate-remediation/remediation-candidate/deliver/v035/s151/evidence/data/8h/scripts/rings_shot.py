"""在独立实例上以 reduced-motion 冻结帧抓取 #rings canvas（PNG），用于修复前后像素对比。
用法: python .uishot/rings_shot.py <out.png> [app_port] [cdp_port]
"""
import base64, json, os, subprocess, sys, time, urllib.request
from pathlib import Path
sys.path.insert(0, "tools")
from ui_shot import CDP, BROWSERS

out = sys.argv[1] if len(sys.argv) > 1 else ".uishot/rings.png"
APP_PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8843
PORT = int(sys.argv[3]) if len(sys.argv) > 3 else 9345
PROF = "jarvis-ablate4"

def alive():
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/version", timeout=2); return True
    except Exception:
        return False

if not alive():
    exe = next((b for b in BROWSERS if Path(b).exists()), None)
    prof = Path(os.environ.get("TEMP", "/tmp")) / PROF
    args = [exe, "--no-first-run", "--no-default-browser-check", "--headless=new", "--enable-gpu", "--use-angle=d3d11",
            "--ignore-gpu-blocklist", "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows", "--window-size=1440,900", f"--user-data-dir={prof}",
            f"--remote-debugging-port={PORT}", "about:blank"]
    subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(160):
        if alive(): break
        time.sleep(0.25)

items = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list", timeout=5).read().decode())
ws = next(it["webSocketDebuggerUrl"] for it in items if it.get("type") == "page")
c = CDP(ws); c.sock.settimeout(60)
c.call("Page.enable"); c.call("Runtime.enable"); c.call("Network.enable"); c.call("Network.setCacheDisabled", {"cacheDisabled": True})
c.call("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})
c.call("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]})
c.call("Page.navigate", {"url": f"http://127.0.0.1:{APP_PORT}/?space=presence&t={int(time.time()*1000)}"})
def ev(x):
    r = c.call("Runtime.evaluate", {"expression": x, "returnByValue": True, "awaitPromise": True})
    if "exceptionDetails" in r:
        return "EXC " + str(r["exceptionDetails"])[:300]
    return r.get("result", {}).get("value")
for _ in range(200):
    if ev("!!(window.ECHO && ECHO.dbg && document.getElementById('boot') && document.getElementById('boot').classList.contains('done'))") is True:
        break
    time.sleep(0.2)
time.sleep(2.5)
print("dbg:", ev("JSON.stringify({form:ECHO.dbg().formKey, fps:ECHO.dbg().fps, w:ECHO.dbg().w, h:ECHO.dbg().h, calls:ECHO.dbg().calls, reduced: matchMedia('(prefers-reduced-motion: reduce)').matches})"))
durl = ev("document.getElementById('rings').toDataURL('image/png')")
open(out, "wb").write(base64.b64decode(durl.split(",", 1)[1]))
print("saved", out, len(durl))
c.close()
