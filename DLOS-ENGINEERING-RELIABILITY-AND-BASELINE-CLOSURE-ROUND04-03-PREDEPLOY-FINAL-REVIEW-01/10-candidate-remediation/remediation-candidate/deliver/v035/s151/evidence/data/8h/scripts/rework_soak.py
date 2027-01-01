"""v0.35.1 长稳测试（默认 8 小时）：持续形态切换 + 指标落盘 JSONL。

每 30s 切换一次形态（stardust → energy_core → abstract_humanoid → nebula →
ring_ribbon:ring → ring_ribbon:ribbon → hologram_array → …），每 60s 采样：
  - ECHO.dbg(): fps / renderMs / calls / morph / state / formKey
  - performance.memory.usedJSHeapSize（JS 堆，泄漏观察）
  - GPU 进程专用显存（Windows 计数器 \\GPU Process Memory(pid_*)\\Dedicated Usage，每 5 分钟）
  - Edge 进程工作集（Get-Process WorkingSet64，每 5 分钟）
  - 系统内存（/api/state → snap.system.ram，每 5 分钟）
  - 页面异常/console.error 计数
独立实例：9335（profile jarvis-bench-gpu2），不占用截图用的 9334。

用法: python .uishot/rework_soak.py [tag] [hours] [port]
输出: .uishot/<tag>-soak.jsonl（每行一条记录，实时 flush）
"""
import json
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, ".uishot")
import rec_probe as R  # noqa: E402

TAG = sys.argv[1] if len(sys.argv) > 1 else "soak"
HOURS = float(sys.argv[2]) if len(sys.argv) > 2 else 8.0
PORT = sys.argv[3] if len(sys.argv) > 3 else "8843"
DUR = HOURS * 3600.0
URL = f"http://127.0.0.1:{PORT}/?space=presence"

CYCLE = [
    ("DORMANT", "stardust"),
    ("LISTENING", "energy_core"),
    ("SPEAKING", "abstract_humanoid"),
    ("MORPHING", "nebula"),
    ("MORPHING", "ring_ribbon:ring"),
    ("MORPHING", "ring_ribbon:ribbon"),
    ("PRESENTATION", "hologram_array"),
]


def ps(cmd, timeout=30):
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
                           capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "").strip()
    except Exception as e:
        return "ERR " + str(e)


def gpu_pid_for(profile_sub):
    out = ps("Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | ForEach-Object { "
             "$c=$_.CommandLine; $p=''; if ($c -match '--user-data-dir=([^ ]+)') { $p=$Matches[1] }; "
             "$t='browser'; if ($c -match '--type=([a-z-]+)') { $t=$Matches[1] }; "
             "\"{0}|{1}|{2}|{3}\" -f $_.ProcessId, $_.ParentProcessId, $t, $p }")
    procs = []
    for ln in out.splitlines():
        parts = ln.split("|", 3)
        if len(parts) == 4:
            try:
                procs.append((int(parts[0]), int(parts[1]), parts[2], parts[3]))
            except ValueError:
                pass
    brw = None
    for pid, ppid, kind, prof in procs:
        if kind == "browser" and profile_sub in prof and "gpu2" not in prof.replace(profile_sub, ""):
            brw = pid
    if not brw:
        return None, []
    pids = [brw] + [p for p, pp, k, _ in procs if pp == brw and k in ("gpu-process", "renderer")]
    gpu = next((p for p, pp, k, _ in procs if pp == brw and k == "gpu-process"), None)
    return gpu, pids


def gpu_mem_mb(pid):
    if not pid:
        return None
    out = ps("$s = (Get-Counter '\\GPU Process Memory(*)\\Dedicated Usage' -ErrorAction SilentlyContinue).CounterSamples "
             "| Where-Object { $_.InstanceName -like 'pid_%d_*' }; if ($s) { [math]::Round(($s | Measure-Object CookedValue -Sum).Sum / 1MB, 1) } else { '' }" % pid)
    try:
        return float(out)
    except Exception:
        return None


def ws_mb(pids):
    if not pids:
        return None
    out = ps("(Get-Process -Id %s -ErrorAction SilentlyContinue | Measure-Object WorkingSet64 -Sum).Sum / 1MB" % ",".join(map(str, pids)))
    try:
        return round(float(out), 1)
    except Exception:
        return None


def sys_ram():
    try:
        d = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/state", timeout=4).read().decode())
        return d.get("snap", {}).get("system", {}).get("ram")
    except Exception:
        return None


def main():
    R.TITLE = "回声 · Digital Life OS"
    c = R.connect(timeout=60)
    c.call("Log.enable")
    c.call("Page.navigate", {"url": URL + "&t=%d" % int(time.time() * 1000)})
    for _ in range(200):
        if R.ev(c, "!!(window.ECHO && ECHO.dbg && window.STAGE && window.JARVIS && JARVIS.snap)"):
            break
        time.sleep(0.2)
    for _ in range(100):
        if R.ev(c, "document.getElementById('boot') && document.getElementById('boot').classList.contains('done')"):
            break
        time.sleep(0.1)
    time.sleep(1.0)
    f = open(f".uishot/{TAG}-soak.jsonl", "a", encoding="utf-8")
    t0 = time.time()
    last_heavy = -1e9
    last_cycle = -1e9
    step = 0
    errs = 0
    gpu_pid, pids = gpu_pid_for("jarvis-bench-gpu2")
    boot = {"t": 0.0, "kind": "boot", "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "gpu": R.ev(c, "ECHO.dbg().gpu"),
            "gpu_pid": gpu_pid, "pids": pids, "viewport": [R.W, R.H], "duration_h": HOURS,
            "gpu_mem_mb": gpu_mem_mb(gpu_pid), "ws_mb": ws_mb(pids), "ram": sys_ram()}
    f.write(json.dumps(boot, ensure_ascii=False) + "\n")
    f.flush()
    print(json.dumps(boot, ensure_ascii=False), flush=True)

    while time.time() - t0 < DUR:
        now = time.time() - t0
        # 形态循环：每 30s 切一次（含中途打断：不等过渡完成就切下一个）
        if now - last_cycle >= 30.0:
            st, form = CYCLE[step % len(CYCLE)]
            R.ev(c, f"ECHO.setState('{st}', {{form:'{form}', autonomy:'{('AUTO' if st == 'MORPHING' else 'DIRECT')}'}}); 1")
            step += 1
            last_cycle = now
        # 周期采样
        try:
            d = json.loads(R.ev(c, "JSON.stringify(Object.assign(ECHO.dbg(), {heap: (performance.memory ? performance.memory.usedJSHeapSize : 0), t: performance.now()}))"))
        except Exception as e:
            d = {"error": str(e)}
        rec = {"t": round(now, 1), "kind": "sample", "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
               "step": step, "state": d.get("state"), "form": d.get("formKey"), "morph": d.get("morph"),
               "calm": d.get("calm"), "fps": d.get("fps"), "renderMs": d.get("renderMs"), "calls": d.get("calls"),
               "lines": d.get("lines"), "bloom": d.get("bloom"),
               "heap_mb": round((d.get("heap") or 0) / 1048576, 2)}
        if now - last_heavy >= 300.0:
            last_heavy = now
            gpu_pid, pids = gpu_pid_for("jarvis-bench-gpu2") or (gpu_pid, pids)
            rec["gpu_mem_mb"] = gpu_mem_mb(gpu_pid)
            rec["ws_mb"] = ws_mb(pids)
            rec["ram"] = sys_ram()
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        f.flush()
        if int(now) % 60 < 2:
            print(json.dumps(rec, ensure_ascii=False), flush=True)
        for e in list(c.events):
            m = e.get("method")
            if m == "Runtime.exceptionThrown":
                errs += 1
                print("EXC:", str(e["params"]["exceptionDetails"])[:300], flush=True)
            elif m == "Log.entryAdded" and e["params"]["entry"].get("level") == "error":
                errs += 1
                print("LOG-ERR:", e["params"]["entry"].get("text")[:200], flush=True)
        c.events.clear()
        if errs >= 20:
            print("too many errors, abort", flush=True)
            break
        time.sleep(2.0)
    f.write(json.dumps({"t": round(time.time() - t0, 1), "kind": "end", "steps": step, "errors": errs,
                        "ts": time.strftime("%Y-%m-%d %H:%M:%S")}, ensure_ascii=False) + "\n")
    f.close()
    print("soak done", flush=True)


if __name__ == "__main__":
    main()
