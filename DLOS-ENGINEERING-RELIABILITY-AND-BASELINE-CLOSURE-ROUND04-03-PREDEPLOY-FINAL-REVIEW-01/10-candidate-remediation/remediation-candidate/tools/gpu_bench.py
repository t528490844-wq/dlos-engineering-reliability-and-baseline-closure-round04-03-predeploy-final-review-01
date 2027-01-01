"""真实显卡性能基准（GPU / 帧率 / 帧时间分布 / 内存 / 降级情况）。

为什么单独写一个：之前的截图探针一律用 `--disable-gpu` 跑无头 Edge，
那是 SwiftShader 软件光栅，18~21 fps 的数字**不能**代表桌面表现。
这个脚本用 GPU 加速的无头实例打开 `/life`（独立生命视图），按真实
分辨率跑满指定秒数，采 rAF 帧间隔 + 引擎内部计数。

用法：
    python tools/gpu_bench.py --url http://127.0.0.1:8843/life --seconds 60
    python tools/gpu_bench.py --matrix          # 720p/1080p/1440p 三档
    python tools/gpu_bench.py --state idle

输出：
    控制台摘要 + deliver/gpu-bench/<时间戳>.md 与同名 .json
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT))

from ui_shot import BROWSERS, CDP  # noqa: E402

BENCH_PORT = 9334

PROBE_GPU = """(() => {
  try {
    const c = document.createElement('canvas');
    const gl = c.getContext('webgl2');
    if (!gl) return { ok: false, reason: 'no webgl2' };
    const ext = gl.getExtension('WEBGL_debug_renderer_info');
    return {
      ok: true,
      renderer: ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER),
      vendor:   ext ? gl.getParameter(ext.UNMASKED_VENDOR_WEBGL)   : gl.getParameter(gl.VENDOR),
      version:  gl.getParameter(gl.VERSION),
      maxTex:   gl.getParameter(gl.MAX_TEXTURE_SIZE),
      maxRb:    gl.getParameter(gl.MAX_RENDERBUFFER_SIZE),
    };
  } catch (e) { return { ok: false, reason: String(e) }; }
})()"""

SAMPLER = """(async () => {
  const dur = __DUR__;
  const state = __STATE__;
  if (window.LIFE && window.LIFE.set) window.LIFE.set(state);
  await new Promise(r => setTimeout(r, 800));          // 让状态权重先收敛
  const times = [], snaps = [];
  let last = performance.now(), t0 = last, nextSnap = 0;
  const mem0 = performance.memory ? performance.memory.usedJSHeapSize : 0;
  await new Promise(res => {
    function tick(now) {
      times.push(now - last);
      last = now;
      if (now - t0 >= nextSnap) {
        const d = window.ECHO && window.ECHO.dbg ? window.ECHO.dbg() : null;
        if (d) snaps.push({ t: +((now - t0) / 1000).toFixed(1), fps: d.fps,
                            ms: d.renderMs, count: d.count, total: d.total });
        nextSnap += 500;
      }
      if (now - t0 >= dur) { res(); return; }
      requestAnimationFrame(tick);
    }
    requestAnimationFrame(tick);
  });
  const mem1 = performance.memory ? performance.memory.usedJSHeapSize : 0;
  return { times, snaps, mem0, mem1,
           dpr: window.devicePixelRatio,
           w: window.ECHO.dbg().w, h: window.ECHO.dbg().h };
})()"""


def _free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def launch_browser(width: int, height: int, angle: str, visible: bool = False) -> None:
    """起一个**带 GPU** 的浏览器实例（独立 profile 与端口，不干扰截图探针）。"""
    if not _free(BENCH_PORT):
        return
    exe = next((b for b in BROWSERS if Path(b).exists()), None)
    if exe is None:
        raise SystemExit("找不到 Edge/Chrome")
    profile = Path(os.environ.get("TEMP", "/tmp")) / "jarvis-bench-gpu"
    args = [
        exe,
        "--no-first-run", "--no-default-browser-check",
        "--enable-gpu", f"--use-angle={angle}", "--ignore-gpu-blocklist",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
        f"--window-size={width},{height}",
        f"--user-data-dir={profile}",
        f"--remote-debugging-port={BENCH_PORT}",
    ]
    if visible:
        # 有窗口模式：GPU 路径最真实，但会弹窗。窗口挪到屏幕外避免干扰。
        args += ["--window-position=-32000,-32000"]
    else:
        args += ["--headless=new"]
    args += ["about:blank"]
    subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(120):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{BENCH_PORT}/json/version", timeout=1)
            return
        except Exception:
            time.sleep(0.25)
    raise SystemExit("GPU 浏览器调试端口没起来")


def _page_ws() -> str:
    with urllib.request.urlopen(f"http://127.0.0.1:{BENCH_PORT}/json/list", timeout=5) as r:
        items = json.loads(r.read().decode())
    for it in items:
        if it.get("type") == "page" and it.get("webSocketDebuggerUrl"):
            return it["webSocketDebuggerUrl"]
    raise SystemExit("没有可用的页面目标")


def _system_info() -> dict:
    """浏览器级 CDP 的 GPU 设备信息（型号/驱动）。拿不到就返回空。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{BENCH_PORT}/json/version", timeout=5) as r:
            ws_url = json.loads(r.read().decode()).get("webSocketDebuggerUrl")
        if not ws_url:
            return {}
        b = CDP(ws_url)
        try:
            info = b.call("SystemInfo.getInfo")
            gpu = info.get("gpu", {})
            devs = []
            for d in gpu.get("devices", []):
                devs.append({
                    "vendor": d.get("vendorString") or d.get("vendorId"),
                    "device": d.get("deviceString") or d.get("deviceId"),
                    "driver": d.get("driverVendor") or d.get("driverVersion"),
                })
            return {"devices": devs, "aux": gpu.get("auxAttributes", {})}
        finally:
            b.close()
    except Exception as e:
        return {"error": str(e)}


def _eval(c: CDP, expr: str, await_promise: bool = False):
    r = c.call("Runtime.evaluate", {
        "expression": expr, "returnByValue": True, "awaitPromise": await_promise,
    })
    if "exceptionDetails" in r:
        raise SystemExit("页面求值失败：" + json.dumps(r["exceptionDetails"], ensure_ascii=False)[:400])
    return r.get("result", {}).get("value")


def _pct(sorted_arr: list[float], p: float) -> float:
    if not sorted_arr:
        return 0.0
    i = min(len(sorted_arr) - 1, max(0, int(round((len(sorted_arr) - 1) * p))))
    return sorted_arr[i]


def measure(c: CDP, url: str, width: int, height: int, seconds: int, state: str) -> dict:
    c.call("Page.enable")
    c.call("Runtime.enable")
    c.call("Emulation.setDeviceMetricsOverride", {
        "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False,
    })
    c.call("Page.navigate", {"url": url})
    # 等 echo.js（1.3MB 的 three）加载完并跑起来
    ready = False
    for _ in range(240):
        try:
            if _eval(c, "!!(window.ECHO && window.ECHO.dbg && window.LIFE)"):
                ready = True
                break
        except SystemExit:
            pass
        time.sleep(0.25)
    if not ready:
        raise SystemExit("页面 60s 内没就绪（ECHO 未定义）")

    gpu = _eval(c, PROBE_GPU)
    js = SAMPLER.replace("__DUR__", str(seconds * 1000)).replace("__STATE__", json.dumps(state))
    c.sock.settimeout(max(60, seconds + 60))
    data = _eval(c, js, await_promise=True)

    times = [t for t in data["times"] if t > 0]
    ts = sorted(times)
    n = len(ts)
    mean = sum(ts) / n if n else 0
    snaps = data["snaps"] or []
    counts = [s["count"] for s in snaps] or [0]
    totals = [s["total"] for s in snaps] or [0]
    ms_list = [s["ms"] for s in snaps if s.get("ms")]
    # 前后 10 秒对比（稳定性 / 热降频粗查）
    win = int(10000 / max(mean, 1)) if mean else 0
    head = ts[:win] if win and win < n else ts
    tail = ts[-win:] if win and win < n else ts
    head_avg = sum(head) / len(head) if head else 0
    tail_avg = sum(tail) / len(tail) if tail else 0

    return {
        "width": width, "height": height,
        "canvas": [data.get("w"), data.get("h")], "dpr": data.get("dpr"),
        "seconds": seconds, "state": state,
        "gpu": gpu,
        "frames": n,
        "fps_avg": round(1000 / mean, 2) if mean else 0,
        "fps_min_1s": round(min((s["fps"] for s in snaps), default=0), 1),
        "fps_max_1s": round(max((s["fps"] for s in snaps), default=0), 1),
        "frame_ms": {
            "mean": round(mean, 2),
            "p50": round(_pct(ts, 0.50), 2),
            "p95": round(_pct(ts, 0.95), 2),
            "p99": round(_pct(ts, 0.99), 2),
            "max": round(ts[-1], 2) if ts else 0,
        },
        "jank": {
            "over_20ms": sum(1 for t in ts if t > 20),
            "over_33ms": sum(1 for t in ts if t > 33.4),
            "over_50ms": sum(1 for t in ts if t > 50),
        },
        "render_ms": {
            "avg": round(sum(ms_list) / len(ms_list), 2) if ms_list else 0,
            "max": round(max(ms_list), 2) if ms_list else 0,
        },
        "particles": {"min": min(counts), "max": max(counts), "total": max(totals)},
        "degraded": max(counts) < max(totals),
        "heap_mb": {
            "before": round(data["mem0"] / 1048576, 1),
            "after": round(data["mem1"] / 1048576, 1),
        },
        "drift_ms": round(tail_avg - head_avg, 2),
        "snaps": snaps,
    }


def _temp_c() -> float | None:
    """尽力拿 CPU/主板温度（AMD 桌面常不暴露 WMI 热区）。"""
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-CimInstance -Namespace root/WMI -ClassName MSAcpi_ThermalZoneTemperature "
             "-ErrorAction SilentlyContinue | Select-Object -First 1).CurrentTemperature"],
            capture_output=True, text=True, timeout=8)
        v = out.stdout.strip()
        if v.isdigit():
            return round((int(v) / 10.0) - 273.15, 1)
    except Exception:
        pass
    return None


def to_markdown(runs: list[dict], sysinfo: dict, temp: float | None, url: str) -> str:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    g = runs[0]["gpu"]
    L = [
        f"# 真实显卡性能基准 · {ts}",
        "",
        f"- 页面：`{url}`",
        f"- 渲染器：`{g.get('renderer', '?')}` / `{g.get('vendor', '?')}`",
        f"- WebGL：`{g.get('version', '?')}` ｜ 最大纹理 {g.get('maxTex', '?')}",
        f"- 设备：{json.dumps(sysinfo.get('devices', []), ensure_ascii=False)}",
        f"- 温度：{str(temp) + ' °C' if temp is not None else '不可用（驱动未暴露 WMI 热区）'}",
        "",
        "| 分辨率 | 画布(×dpr) | 状态 | 平均 FPS | 最低 1s FPS | 帧时 p50 | p95 | p99 | 最大 | >33ms | >50ms | 提交均值 | 粒子 | 降级 | 堆(前→后) | 漂移 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in runs:
        f = r["frame_ms"]
        L.append(
            f"| {r['width']}×{r['height']} | {r['canvas'][0]}×{r['canvas'][1]}@{r['dpr']} | {r['state']} | "
            f"**{r['fps_avg']}** | {r['fps_min_1s']} | {f['p50']} | {f['p95']} | {f['p99']} | {f['max']} | "
            f"{r['jank']['over_33ms']} | {r['jank']['over_50ms']} | {r['render_ms']['avg']} ms | "
            f"{r['particles']['max']}/{r['particles']['total']} | {'是' if r['degraded'] else '否'} | "
            f"{r['heap_mb']['before']}→{r['heap_mb']['after']} MB | {r['drift_ms']:+.2f} ms |"
        )
    L += [
        "",
        "> 说明：帧时间取 rAF 间隔；`>33ms` 即掉一帧（60Hz 下 16.7ms 一帧）。",
        "> `提交均值` 是 `composer.render()` 的 CPU 耗时（WebGL2 拿不到 GPU 侧时间）。",
        "> 降级=自适应降级触发了（粒子数被砍）；为「否」表示全程满粒子。",
        "",
        "时长：" + " / ".join(f"{r['width']}×{r['height']} {r['seconds']}s" for r in runs) +
        " 连续运行；8 小时长稳测试尚未做（另跑）。",
    ]
    return "\n".join(L) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="真实显卡粒子基准")
    ap.add_argument("--url", default="http://127.0.0.1:8843/life")
    ap.add_argument("--seconds", type=int, default=60)
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--height", type=int, default=1080)
    ap.add_argument("--state", default="speaking",
                    choices=["idle", "listening", "thinking", "speaking", "confirm"])
    ap.add_argument("--angle", default="d3d11", help="ANGLE 后端：d3d11 / gl / vulkan")
    ap.add_argument("--visible", action="store_true", help="用有窗口模式（最真实，会弹窗）")
    ap.add_argument("--matrix", action="store_true",
                    help="三档分辨率：720p 20s / 1080p --seconds / 1440p 20s")
    ap.add_argument("--out", default="deliver/gpu-bench")
    args = ap.parse_args()

    # 主分辨率先起浏览器，尺寸由 device metrics 控制；窗口大小给个够大的值
    launch_browser(args.width, args.height, args.angle, args.visible)
    sysinfo = _system_info()

    c = CDP(_page_ws())
    runs = []
    try:
        if args.matrix:
            plan = [(1280, 720, 20), (1920, 1080, args.seconds), (2560, 1440, 20)]
        else:
            plan = [(args.width, args.height, args.seconds)]
        for w, h, sec in plan:
            r = measure(c, args.url, w, h, sec, args.state)
            runs.append(r)
            print(f"{w}x{h}  {r['fps_avg']} fps  p95={r['frame_ms']['p95']}ms "
                  f"p99={r['frame_ms']['p99']}ms  max={r['frame_ms']['max']}ms  "
                  f"render={r['render_ms']['avg']}ms  particles={r['particles']['max']}  "
                  f"degraded={r['degraded']}  heap={r['heap_mb']['after']}MB")
    finally:
        c.close()

    temp = _temp_c()
    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    md = to_markdown(runs, sysinfo, temp, args.url)
    (out_dir / f"{stamp}.md").write_text(md, encoding="utf-8")
    (out_dir / f"{stamp}.json").write_text(
        json.dumps({"when": stamp, "url": args.url, "system": sysinfo,
                    "temp_c": temp, "runs": runs}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    print(f"\n报告：{out_dir / (stamp + '.md')}")
    print(f"渲染器：{runs[0]['gpu'].get('renderer')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
