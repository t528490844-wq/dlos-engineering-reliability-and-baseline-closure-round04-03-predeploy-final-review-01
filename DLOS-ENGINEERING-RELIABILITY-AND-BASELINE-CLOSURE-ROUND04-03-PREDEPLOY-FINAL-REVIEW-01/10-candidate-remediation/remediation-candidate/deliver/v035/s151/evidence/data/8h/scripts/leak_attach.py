"""8h 长稳探针的接管驱动：原 leak_soak.py 驱动进程在 19:26 被宿主会话重启清理，但 Edge 实例与页面未中断
（页面内 window.__L 仍在按 2s 采样、按 30s 轮换形态/打断）。本脚本**不导航、不重载、不改视口**，
只连上已有页面把 window.__L 的累积样本（含空档期）拉出来，续写同一个 <tag>-leak.jsonl，直到页面时间达到 8h。

用法: python .uishot/leak_attach.py <tag> <app|blank> <port> <total_hours> [profile_suffix]
输出: 追加写入 .uishot/<tag>-leak.jsonl；结束时写 kind=end 行
"""
import json
import sys
import time

sys.path.insert(0, "tools")
from ui_shot import CDP  # noqa: E402

TAG = sys.argv[1] if len(sys.argv) > 1 else "app8h"
MODE = sys.argv[2] if len(sys.argv) > 2 else "app"
PORT = int(sys.argv[3]) if len(sys.argv) > 3 else 9336
TOTAL_H = float(sys.argv[4]) if len(sys.argv) > 4 else 8.0
SUF = sys.argv[5] if len(sys.argv) > 5 else ("app" if MODE == "app" else "blank")
PROFILE = f"jarvis-leak-{SUF}"
IS_APP = MODE == "app"
OUT = f".uishot/{TAG}-leak.jsonl"
DUR = TOTAL_H * 3600.0

import subprocess  # noqa: E402
import urllib.request  # noqa: E402


def ps(cmd, timeout=40):
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
                           capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "").strip()
    except Exception as e:
        return "ERR " + str(e)


def proc_tree(profile_sub):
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


def page_ws():
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list", timeout=5) as r:
        items = json.loads(r.read().decode())
    for it in items:
        if it.get("type") == "page" and it.get("webSocketDebuggerUrl"):
            return it["webSocketDebuggerUrl"], it.get("url")
    raise SystemExit("no page")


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
    url, page_url = page_ws()
    print("attach page:", page_url, flush=True)
    c = CDP(url)
    c.sock.settimeout(120)
    c.call("Runtime.enable")
    # 原驱动被杀后设备指标覆盖随会话失效，视口回落到窗口内尺寸 1416x808；这里恢复统一口径 1440x900 dpr=1
    try:
        c.call("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})
    except Exception as e:
        print("setDeviceMetricsOverride err", e, flush=True)
    time.sleep(1.0)

    def ev(expr, cli=False):
        args = {"expression": expr, "returnByValue": True, "awaitPromise": True}
        if cli:
            args["includeCommandLineAPI"] = True
        r = c.call("Runtime.evaluate", args)
        if "exceptionDetails" in r:
            raise RuntimeError(str(r["exceptionDetails"])[:300])
        return r.get("result", {}).get("value")

    def listeners():
        try:
            js = """(() => { const g = (t) => { try { const l = getEventListeners(t); const o = {}; for (const k in l) o[k] = l[k].length; return o; } catch (e) { return {}; } };
              return JSON.stringify({ window: g(window), document: g(document), body: g(document.body), t: performance.now() }); })()"""
            return json.loads(ev(js, cli=True))
        except Exception as e:
            return {"err": str(e)[:120]}

    def gc_heap():
        try:
            c.call("HeapProfiler.collectGarbage")
            time.sleep(0.3)
            return ev("performance.memory ? +(performance.memory.usedJSHeapSize/1048576).toFixed(2) : 0")
        except Exception:
            return None

    def raw_heap():
        try:
            return ev("performance.memory ? +(performance.memory.usedJSHeapSize/1048576).toFixed(2) : 0")
        except Exception:
            return None

    has_l = ev("!!window.__L")
    print("window.__L present:", has_l, "page t:", ev("window.__L ? +( (performance.now()-window.__L.t0)/1000 ).toFixed(1) : null"), flush=True)
    if not has_l:
        raise SystemExit("window.__L 不存在：页面已被重载，无法接管（需重跑 8h）")

    f = open(OUT, "a", encoding="utf-8")

    def w(rec):
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        f.flush()

    root, tree, gpu = proc_tree(PROFILE)
    w({"kind": "reattach", "t": round(ev("(performance.now()-window.__L.t0)/1000"), 1),
       "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
       "note": "driver process was killed by host session restart at 19:26; page/Edge kept running; in-page __L buffer drained, gap backfilled for page/hitch samples; proc rows during gap are missing",
       "root_pid": root, "gpu_pid": gpu, "gpu_mem_mb": gpu_mem_mb(gpu), "ram": sys_ram()})
    print("root", root, "gpu", gpu, flush=True)

    last_proc = -1e9
    last_list = time.time()
    hitches = 0
    samples = 0
    errs = 0
    total_frames = 0
    total_sum = 0.0
    while True:
        try:
            d = json.loads(ev(PULL))
            if "err" in d:
                raise RuntimeError(d["err"])
            tsec = d["t"] / 1000.0
            if d.get("samples"):
                w({"kind": "page", "t": round(tsec, 1), "samples": d["samples"]})
                samples += len(d["samples"])
            if d.get("hitches"):
                w({"kind": "hitch", "t": round(tsec, 1), "hitches": d["hitches"]})
                hitches += len(d["hitches"])
            total_frames = d.get("frames", total_frames)
            total_sum = d.get("sum", total_sum)
        except Exception as e:
            errs += 1
            print("pull err", str(e)[:120], flush=True)
            tsec = 0.0
            try:
                tsec = ev("(performance.now()-window.__L.t0)/1000")
            except Exception:
                pass
        if tsec - last_proc >= 300.0:
            last_proc = tsec
            root, tree, gpu = proc_tree(PROFILE) or (root, tree, gpu)
            gm = gpu_mem_mb(gpu)
            w({"kind": "proc", "t": round(tsec, 1), "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
               "procs": [{"pid": p["pid"], "type": p["type"], "ws": p["ws"], "priv": p["priv"]} for p in tree],
               "gpu_mem_mb": gm, "ram": sys_ram()})
            print(f"[{tsec/3600:.2f}h] proc: " + " ".join(f"{p['type']}:{p['ws']:.0f}MB" for p in tree) + f" gpu={gm}MB", flush=True)
        if time.time() - last_list >= 1800:
            last_list = time.time()
            w({"kind": "listeners", "t": round(tsec, 1), "listeners": listeners() if IS_APP else None,
               "heap_gc": gc_heap(), "heap_raw": raw_heap()})
        if tsec >= DUR:
            break
        time.sleep(min(60.0, max(1.0, DUR - tsec)))

    # 收尾
    try:
        d = json.loads(ev(PULL))
        tsec = d["t"] / 1000.0
        if d.get("samples"):
            w({"kind": "page", "t": round(tsec, 1), "samples": d["samples"]})
            samples += len(d["samples"])
        if d.get("hitches"):
            w({"kind": "hitch", "t": round(tsec, 1), "hitches": d["hitches"]})
            hitches += len(d["hitches"])
        total_frames = d.get("frames", total_frames)
        total_sum = d.get("sum", total_sum)
    except Exception as e:
        print("final pull err", str(e)[:120])
    root, tree, gpu = proc_tree(PROFILE) or (root, tree, gpu)
    end = {"kind": "end", "t": round(tsec, 1), "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
           "frames": total_frames, "sum_ms": round(total_sum, 1), "errs": errs,
           "hitches": hitches, "samples": samples,
           "listeners_end": listeners() if IS_APP else None,
           "gpu_mem_mb": gpu_mem_mb(gpu), "ram": sys_ram()}
    w(end)
    f.close()
    print("done", json.dumps({k: end[k] for k in ("t", "frames", "sum_ms", "hitches", "samples", "errs")}), flush=True)
    c.close()


if __name__ == "__main__":
    main()
