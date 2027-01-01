"""v0.35.1 返工形态探针：逐形态稳态截图（GPU 无头 9334 / 8843）。

用法: python .uishot/rework_shot.py <tag> [port]
输出: .uishot/<tag>-<form>.png + 控制台报错
"""
import base64
import importlib.util
import json
import sys
import time

sys.path.insert(0, "tools")
from ui_shot import CDP  # noqa: E402

spec = importlib.util.spec_from_file_location("fs", ".uishot/forms_shot.py")
fs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fs)

tag = sys.argv[1] if len(sys.argv) > 1 else "rw"
PORT = sys.argv[2] if len(sys.argv) > 2 else "8843"
W, H = 1440, 900

fs.ensure_browser()
c = CDP(fs.page_ws())
c.sock.settimeout(90)
c.call("Page.enable")
c.call("Runtime.enable")
c.call("Log.enable")
c.call("Emulation.setDeviceMetricsOverride", {"width": W, "height": H, "deviceScaleFactor": 1, "mobile": False})


def ev(expr):
    r = c.call("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
    if "exceptionDetails" in r:
        return "EXC " + json.dumps(r["exceptionDetails"].get("exception", {}).get("description", ""))[:400]
    return r.get("result", {}).get("value")


def shot(name):
    s = c.call("Page.captureScreenshot", {"format": "png"})
    open(f".uishot/{tag}-{name}.png", "wb").write(base64.b64decode(s["data"]))


def dump_err(t):
    for e in list(c.events):
        m = e.get("method")
        if m == "Runtime.exceptionThrown":
            d = e["params"]["exceptionDetails"]
            print(f"  [{t}] EXC:", d.get("text"), str(d.get("exception", {}).get("description", ""))[:500])
        elif m == "Log.entryAdded":
            en = e["params"]["entry"]
            if en.get("level") == "error":
                print(f"  [{t}] LOG-ERR:", en.get("text")[:300])
        elif m == "Runtime.consoleAPICalled" and e["params"].get("type") == "error":
            args = [str(a.get("value", a.get("description", "")))[:240] for a in e["params"].get("args", [])]
            print(f"  [{t}] CONSOLE-ERR:", args[:2])
    c.events.clear()


c.call("Page.navigate", {"url": f"http://127.0.0.1:{PORT}/?space=presence&t={int(time.time())}"})
c.events.clear()
for _ in range(160):
    if ev("!!(window.ECHO && ECHO.dbg && window.LIFE)"):
        break
    time.sleep(0.25)
time.sleep(2.5)
print("dbg0:", ev("JSON.stringify(ECHO.dbg())"))
dump_err("boot")

STEPS = [
    ("stardust", "ECHO.setForm('stardust', true)", 1.2),
    ("energy_core", "ECHO.setState('LISTENING', {form:'energy_core', autonomy:'DIRECT'})", 3.2),
    ("humanoid", "ECHO.setState('SPEAKING', {form:'abstract_humanoid', autonomy:'DIRECT'})", 4.8),
    ("humanoid_b", "1", 0.0),
    ("nebula", "ECHO.setState('MORPHING', {form:'nebula'})", 3.2),
    ("ring", "ECHO.setState('MORPHING', {form:'ring_ribbon:ring'})", 3.2),
    ("ribbon", "ECHO.setState('MORPHING', {form:'ring_ribbon:ribbon'})", 3.2),
    ("hologram", "ECHO.setState('PRESENTATION', {form:'hologram_array', autonomy:'DIRECT'})", 4.2),
]
for name, expr, wait in STEPS:
    if expr != "1":
        ev(expr)
    if wait:
        time.sleep(wait)
    shot(name)
    d = ev("JSON.stringify(ECHO.dbg())")
    print(f"{name}: {d}")
    dump_err(name)
c.close()
print("done")
