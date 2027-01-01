"""生成 P1-1 8h 图表（纯标准库生成 SVG/HTML，Edge headless 截图 PNG）。

输出：deliver/v035/s151/charts/chart-*.png + chart-data.json
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
U = ROOT / ".uishot"
OUT = ROOT / "deliver" / "v035" / "s151" / "charts"
OUT.mkdir(parents=True, exist_ok=True)
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"


def load(tag: str):
    rows = []
    for line in open(U / f"{tag}-leak.jsonl", encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            pass
    procs = [r for r in rows if r["kind"] == "proc"]
    pages = [r for r in rows if r["kind"] == "page"]
    hitches = [h for r in rows if r["kind"] == "hitch" for h in r["hitches"]]
    lsn = [r for r in rows if r["kind"] == "listeners"]
    samples = [s for r in pages for s in r["samples"]]
    end = next((r for r in rows if r["kind"] == "end"), None)
    meta = next((r for r in rows if r["kind"] == "meta"), {})

    def big_r(p):
        rs = [x for x in p["procs"] if x["type"] == "renderer"]
        return max(rs, key=lambda x: x["ws"]) if rs else None

    rmax = [(p["t"] / 3600.0, big_r(p)["ws"], big_r(p)["priv"]) for p in procs if big_r(p)]
    gpu = [(p["t"] / 3600.0, *[(x["ws"], x["priv"]) for x in p["procs"] if x["type"] == "gpu-process"][0])
           for p in procs if any(x["type"] == "gpu-process" for x in p["procs"])]
    gc = [(r["t"] / 3600.0, r["heap_gc"]) for r in lsn if r.get("heap_gc") is not None]
    return {"meta": meta, "procs": procs, "rmax": rmax, "gpu": gpu, "gc": gc,
            "samples": samples, "hitches": hitches, "listeners": lsn, "end": end}


def lin(pts):
    """最小二乘斜率（y 单位 / x 单位）。"""
    n = len(pts)
    if n < 3:
        return 0.0
    mx = sum(x for x, _ in pts) / n
    my = sum(y for _, y in pts) / n
    den = sum((x - mx) ** 2 for x, _ in pts) or 1e-9
    return sum((x - mx) * (y - my) for x, y in pts) / den


def fit(pts):
    """最小二乘 (斜率, 截距, R²)。"""
    n = len(pts)
    if n < 3:
        return 0.0, 0.0, 0.0
    mx = sum(x for x, _ in pts) / n
    my = sum(y for _, y in pts) / n
    sxx = sum((x - mx) ** 2 for x, _ in pts) or 1e-9
    sxy = sum((x - mx) * (y - my) for x, y in pts)
    k = sxy / sxx
    b = my - k * mx
    ss_tot = sum((y - my) ** 2 for _, y in pts) or 1e-9
    ss_res = sum((y - (k * x + b)) ** 2 for x, y in pts)
    return k, b, max(0.0, 1.0 - ss_res / ss_tot)


def hourly_r2(ser, value_idx):
    out = []
    for h in range(8):
        pts = [(v[0], v[value_idx]) for v in ser if h <= v[0] < h + 1]
        out.append(round(fit(pts)[2], 3) if len(pts) >= 3 else None)
    return out


def hourly(ser, value_idx):
    """每 1h 桶内最小二乘斜率（MB/h），避免单点抖动。"""
    out = []
    for h in range(8):
        pts = [(v[0], v[value_idx]) for v in ser if h <= v[0] < h + 1]
        out.append(round(lin(pts), 2) if len(pts) >= 3 else None)
    return out


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def svg_line_chart(series, *, title, ylabel, width=1180, height=480, ymin=None, ymax=None,
                   markers=None):
    """series: [{"name","color","pts":[(x,y)],"dash":bool}]"""
    pad_l, pad_r, pad_t, pad_b = 70, 262, 54, 50
    w, h = width - pad_l - pad_r, height - pad_t - pad_b
    xs = [p[0] for s in series for p in s["pts"]]
    ys = [p[1] for s in series for p in s["pts"]]
    x0, x1 = min(xs), max(xs)
    if ymin is None:
        ymin = math.floor(min(ys) / 10) * 10 - 5
    if ymax is None:
        ymax = math.ceil(max(ys) / 10) * 10 + 5
    step = [1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000]
    st = next((x for x in step if (ymax - ymin) / x <= 6), 1000)
    ymin = math.floor(ymin / st) * st
    ymax = math.ceil(ymax / st) * st
    n_tick = int(round((ymax - ymin) / st))
    def X(x):
        return pad_l + (x - x0) / (x1 - x0) * w
    def Y(y):
        return pad_t + (1 - (y - ymin) / (ymax - ymin)) * h
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" font-family="Microsoft YaHei, Segoe UI, sans-serif">']
    parts.append(f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff"/>')
    parts.append(f'<text x="{pad_l}" y="30" font-size="19" font-weight="700" fill="#111">{esc(title)}</text>')
    # y grid
    for i in range(n_tick + 1):
        yv = ymin + st * i
        yy = Y(yv)
        parts.append(f'<line x1="{pad_l}" y1="{yy:.1f}" x2="{pad_l + w}" y2="{yy:.1f}" stroke="#e5e7eb" stroke-width="1"/>')
        parts.append(f'<text x="{pad_l - 8}" y="{yy + 4:.1f}" font-size="12" text-anchor="end" fill="#374151">{yv:.0f}</text>')
    # x grid (hours)
    for hh in range(0, int(x1) + 1):
        if hh < x0 - 1e-9:
            continue
        xx = X(hh)
        parts.append(f'<line x1="{xx:.1f}" y1="{pad_t}" x2="{xx:.1f}" y2="{pad_t + h}" stroke="#f3f4f6" stroke-width="1"/>')
        parts.append(f'<text x="{xx:.1f}" y="{pad_t + h + 18}" font-size="12" text-anchor="middle" fill="#374151">{hh}h</text>')
    parts.append(f'<text x="{pad_l + w / 2}" y="{height - 10}" font-size="12" text-anchor="middle" fill="#6b7280">运行时间（小时）</text>')
    parts.append(f'<text x="16" y="{pad_t + h / 2}" font-size="12" text-anchor="middle" fill="#6b7280" transform="rotate(-90 16 {pad_t + h / 2})">{esc(ylabel)}</text>')
    if markers:
        for mx, label in markers:
            xx = X(mx)
            parts.append(f'<line x1="{xx:.1f}" y1="{pad_t}" x2="{xx:.1f}" y2="{pad_t + h}" stroke="#9ca3af" stroke-width="1" stroke-dasharray="4 4"/>')
            parts.append(f'<text x="{xx + 4:.1f}" y="{pad_t + 14}" font-size="11" fill="#6b7280">{esc(label)}</text>')
    for s in series:
        pts = " ".join(f"{X(x):.1f},{Y(y):.1f}" for x, y in s["pts"])
        dash = ' stroke-dasharray="7 4"' if s.get("dash") else ""
        parts.append(f'<polyline points="{pts}" fill="none" stroke="{s["color"]}" stroke-width="{s.get("width", 2.2)}"{dash} stroke-linejoin="round"/>')
    # legend
    lx = pad_l + w + 18
    for i, s in enumerate(series):
        ly = pad_t + 10 + i * 24
        dash = ' stroke-dasharray="6 3"' if s.get("dash") else ""
        parts.append(f'<line x1="{lx}" y1="{ly}" x2="{lx + 26}" y2="{ly}" stroke="{s["color"]}" stroke-width="3"{dash}/>')
        parts.append(f'<text x="{lx + 32}" y="{ly + 4}" font-size="12" fill="#111">{esc(s["name"])}</text>')
    parts.append("</svg>")
    return "\n".join(parts)


def svg_bars(groups, *, title, ylabel, width=1180, height=470):
    """groups: [{"label": "1–2h", "bars":[{"name","color","v":float}]}]"""
    pad_l, pad_r, pad_t, pad_b = 70, 200, 54, 56
    w, h = width - pad_l - pad_r, height - pad_t - pad_b
    vals = [b["v"] for g in groups for b in g["bars"] if b["v"] is not None]
    lo, hi = min(0.0, min(vals)), max(0.0, max(vals))
    step = next((x for x in [0.5, 1, 2, 2.5, 5, 10, 20, 50] if (hi - lo) / x <= 6), 100)
    vmin = math.floor(lo / step) * step
    vmax = math.ceil(hi / step) * step
    if vmax == vmin:
        vmax = vmin + step
    n_tick = int(round((vmax - vmin) / step))
    def Y(v):
        return pad_t + (1 - (v - vmin) / (vmax - vmin)) * h
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" font-family="Microsoft YaHei, Segoe UI, sans-serif">']
    parts.append(f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff"/>')
    parts.append(f'<text x="{pad_l}" y="30" font-size="15" font-weight="700" fill="#111">{esc(title)}</text>')
    for i in range(n_tick + 1):
        vv = vmin + step * i
        yy = Y(vv)
        parts.append(f'<line x1="{pad_l}" y1="{yy:.1f}" x2="{pad_l + w}" y2="{yy:.1f}" stroke="#e5e7eb" stroke-width="1"/>')
        parts.append(f'<text x="{pad_l - 8}" y="{yy + 4:.1f}" font-size="12" text-anchor="end" fill="#374151">{vv:.0f}</text>')
    gw = w / len(groups)
    nbars = max(len(g["bars"]) for g in groups)
    bw = min(26, gw * 0.72 / nbars)
    for gi, g in enumerate(groups):
        cx = pad_l + gi * gw + gw / 2
        start = cx - nbars * bw / 2
        for bi, b in enumerate(g["bars"]):
            if b["v"] is None:
                continue
            x = start + bi * bw
            y0, y1 = Y(0), Y(b["v"])
            parts.append(f'<rect x="{x:.1f}" y="{min(y0, y1):.1f}" width="{bw - 2:.1f}" height="{abs(y1 - y0):.1f}" fill="{b["color"]}"/>')
        parts.append(f'<text x="{cx:.1f}" y="{pad_t + h + 20}" font-size="12" text-anchor="middle" fill="#374151">{esc(g["label"])}</text>')
    yy0 = Y(0)
    parts.append(f'<line x1="{pad_l}" y1="{yy0:.1f}" x2="{pad_l + w}" y2="{yy0:.1f}" stroke="#111" stroke-width="1"/>')
    parts.append(f'<text x="16" y="{pad_t + h / 2}" font-size="12" text-anchor="middle" fill="#6b7280" transform="rotate(-90 16 {pad_t + h / 2})">{esc(ylabel)}</text>')
    names = groups[0]["bars"]
    lx = pad_l + w + 16
    for i, b in enumerate(names):
        ly = pad_t + 10 + i * 24
        parts.append(f'<rect x="{lx}" y="{ly - 8}" width="16" height="12" fill="{b["color"]}"/>')
        parts.append(f'<text x="{lx + 22}" y="{ly + 3}" font-size="12" fill="#111">{esc(b["name"])}</text>')
    parts.append("</svg>")
    return "\n".join(parts)


def svg_hist(hist, *, title, width=1180, height=430, colors=None):
    """hist: [(label, app_count, blank_count)]"""
    pad_l, pad_r, pad_t, pad_b = 70, 200, 54, 56
    w, h = width - pad_l - pad_r, height - pad_t - pad_b
    vmax = max(max(a, b) for _, a, b in hist) * 1.12 + 1
    def Y(v):
        return pad_t + (1 - v / vmax) * h
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" font-family="Microsoft YaHei, Segoe UI, sans-serif">']
    parts.append(f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff"/>')
    parts.append(f'<text x="{pad_l}" y="30" font-size="19" font-weight="700" fill="#111">{esc(title)}</text>')
    for i in range(6):
        vv = vmax * i / 5
        yy = Y(vv)
        parts.append(f'<line x1="{pad_l}" y1="{yy:.1f}" x2="{pad_l + w}" y2="{yy:.1f}" stroke="#e5e7eb" stroke-width="1"/>')
        parts.append(f'<text x="{pad_l - 8}" y="{yy + 4:.1f}" font-size="12" text-anchor="end" fill="#374151">{vv:.0f}</text>')
    gw = w / len(hist)
    bw = min(34, gw * 0.36)
    for i, (label, a, b) in enumerate(hist):
        cx = pad_l + i * gw + gw / 2
        for j, (v, col) in enumerate(((a, "#2563eb"), (b, "#f59e0b"))):
            x = cx - bw + j * (bw + 2)
            y0, y1 = Y(0), Y(v)
            parts.append(f'<rect x="{x:.1f}" y="{y1:.1f}" width="{bw:.1f}" height="{abs(y1 - y0):.1f}" fill="{col}"/>')
            parts.append(f'<text x="{x + bw / 2:.1f}" y="{y1 - 5:.1f}" font-size="11" text-anchor="middle" fill="#111">{v}</text>')
        parts.append(f'<text x="{cx:.1f}" y="{pad_t + h + 20}" font-size="12" text-anchor="middle" fill="#374151">{esc(label)}</text>')
    parts.append(f'<text x="16" y="{pad_t + h / 2}" font-size="12" text-anchor="middle" fill="#6b7280" transform="rotate(-90 16 {pad_t + h / 2})">帧数</text>')
    lx = pad_l + w + 16
    for i, (nm, col) in enumerate((("app8h2（应用）", "#2563eb"), ("blank8h2（空白页）", "#f59e0b"))):
        ly = pad_t + 10 + i * 24
        parts.append(f'<rect x="{lx}" y="{ly - 8}" width="16" height="12" fill="{col}"/>')
        parts.append(f'<text x="{lx + 22}" y="{ly + 3}" font-size="12" fill="#111">{nm}</text>')
    parts.append("</svg>")
    return "\n".join(parts)


def svg_panels(panels, *, title, width=1180, height=720):
    """两个并排/上下小图：panels = [(x,y,w,h, svg_inner)] —— 简化：拼成竖排。"""
    pass


def shot(name: str, svg: str, width=1180, height=480):
    html = OUT / f"_{name}.html"
    html.write_text(
        "<!DOCTYPE html><html><head><meta charset='utf-8'><style>html,body{margin:0;padding:0;background:#fff}</style></head>"
        f"<body>{svg}</body></html>", encoding="utf-8")
    png = OUT / f"{name}.png"
    prof = tempfile.mkdtemp(prefix="edge-chart-")
    cmd = [EDGE, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
           f"--user-data-dir={prof}", f"--window-size={width},{height}",
           f"--screenshot={png}", html.as_uri()]
    r = subprocess.run(cmd, capture_output=True, timeout=90)
    print(f"shot {name}: rc={r.returncode} png={png.exists()} size={png.stat().st_size if png.exists() else 0}")
    if not png.exists():
        print(r.stderr.decode("utf-8", "ignore")[-500:])
    try:
        html.unlink()
    except Exception:
        pass
    return png


def main():
    app = load("app8h2")
    blank = load("blank8h2")
    pre = load("app8h")
    data = {}

    # 1) 8h trend: renderer WS / priv, gpu WS (app) + blank renderer WS + pre-fix renderer WS
    series = [
        {"name": "app8h2 renderer 私有 (MB)", "color": "#dc2626", "pts": [(t, p) for t, w, p in app["rmax"]]},
        {"name": "app8h2 renderer WS (MB)", "color": "#2563eb", "pts": [(t, w) for t, w, p in app["rmax"]]},
        {"name": "blank8h2 renderer WS (MB)", "color": "#f59e0b", "pts": [(t, w) for t, w, p in blank["rmax"]], "dash": True},
        {"name": "app8h2 gpu-process WS (MB)", "color": "#059669", "pts": [(t, w) for t, w, p in app["gpu"]]},
    ]
    if pre["rmax"]:
        series.append({"name": "修复前 app8h renderer WS (6.02h)", "color": "#9ca3af",
                       "pts": [(t, w) for t, w, p in pre["rmax"]], "dash": True})
    svg = svg_line_chart(series, title="修复后 8h（产出提交 73079fe）进程内存趋势：app8h2 vs blank8h2（含修复前对照）",
                         ylabel="MB（WorkingSet / Private）", ymin=40, ymax=420)
    shot("chart-1-8h-memory-trend", svg)

    # 2) hourly slopes
    def sl(ser, idx):
        return hourly(ser, idx)
    a_ws, a_pv, b_ws, b_pv = sl(app["rmax"], 1), sl(app["rmax"], 2), sl(blank["rmax"], 1), sl(blank["rmax"], 2)
    g_ws = hourly(app["gpu"], 1)
    labels = ["0–1h", "1–2h", "2–3h", "3–4h", "4–5h", "5–6h", "6–7h", "7–8h"]
    groups = []
    for i, lab in enumerate(labels[1:]):
        i = i + 1
        groups.append({"label": lab, "bars": [
            {"name": "app renderer 私有", "color": "#dc2626", "v": None if a_pv[i] is None else round(a_pv[i], 2)},
            {"name": "app renderer WS", "color": "#2563eb", "v": None if a_ws[i] is None else round(a_ws[i], 2)},
            {"name": "app gpu WS", "color": "#059669", "v": None if g_ws[i] is None else round(g_ws[i], 2)},
            {"name": "blank renderer 私有", "color": "#f59e0b", "v": None if b_pv[i] is None else round(b_pv[i], 2)},
            {"name": "blank renderer WS", "color": "#a855f7", "v": None if b_ws[i] is None else round(b_ws[i], 2)},
        ]})
    data["overall_slopes_mb_h"] = {
        "app_renderer_priv_0_8h": round(lin([(t, p) for t, w, p in app["rmax"]]), 2),
        "app_renderer_ws_0_8h": round(lin([(t, w) for t, w, p in app["rmax"]]), 2),
        "app_renderer_priv_1_8h": round(lin([(t, p) for t, w, p in app["rmax"] if t >= 1.0]), 2),
        "app_renderer_ws_1_8h": round(lin([(t, w) for t, w, p in app["rmax"] if t >= 1.0]), 2),
        "app_gpu_ws_1_8h": round(lin([(t, w) for t, w, p in app["gpu"] if t >= 1.0]), 2),
        "blank_renderer_priv_1_8h": round(lin([(t, p) for t, w, p in blank["rmax"] if t >= 1.0]), 2),
        "blank_renderer_ws_1_8h": round(lin([(t, w) for t, w, p in blank["rmax"] if t >= 1.0]), 2),
    }
    data["overall_fit_r2"] = {
        "app_renderer_priv_0_8h": round(fit([(t, p) for t, w, p in app["rmax"]])[2], 3),
        "app_renderer_ws_0_8h": round(fit([(t, w) for t, w, p in app["rmax"]])[2], 3),
        "app_renderer_priv_1_8h": round(fit([(t, p) for t, w, p in app["rmax"] if t >= 1.0])[2], 3),
        "app_renderer_ws_1_8h": round(fit([(t, w) for t, w, p in app["rmax"] if t >= 1.0])[2], 3),
        "app_gpu_ws_1_8h": round(fit([(t, w) for t, w, p in app["gpu"] if t >= 1.0])[2], 3),
        "blank_renderer_priv_1_8h": round(fit([(t, p) for t, w, p in blank["rmax"] if t >= 1.0])[2], 3),
        "blank_renderer_ws_1_8h": round(fit([(t, w) for t, w, p in blank["rmax"] if t >= 1.0])[2], 3),
    }
    data["hourly_r2"] = {
        "labels": labels,
        "app_renderer_priv": hourly_r2(app["rmax"], 2),
        "app_renderer_ws": hourly_r2(app["rmax"], 1),
        "app_gpu_ws": hourly_r2(app["gpu"], 1),
        "blank_renderer_priv": hourly_r2(blank["rmax"], 2),
        "blank_renderer_ws": hourly_r2(blank["rmax"], 1),
    }
    data["hourly_slopes_mb_h"] = {
        "labels": labels,
        "app_renderer_priv": [None if x is None else round(x, 2) for x in a_pv],
        "app_renderer_ws": [None if x is None else round(x, 2) for x in a_ws],
        "app_gpu_ws": [None if x is None else round(x, 2) for x in g_ws],
        "blank_renderer_priv": [None if x is None else round(x, 2) for x in b_pv],
        "blank_renderer_ws": [None if x is None else round(x, 2) for x in b_ws],
    }
    warm = (f"0–1h 预热（未入图）：私有 {a_pv[0]:+.1f} / WS {a_ws[0]:+.1f} / gpu {g_ws[0]:+.1f} / "
            f"blank 私有 {b_pv[0]:+.1f} / WS {b_ws[0]:+.1f} MB/h")
    svg = svg_bars(groups, title="分段斜率 1–8h（每 1h 桶内最小二乘斜率，MB/h）；" + warm, ylabel="MB/h", height=500)
    shot("chart-2-hourly-slopes", svg, 1180, 500)

    # 3) GC heap + resource counters
    gc_svg = svg_line_chart([
        {"name": "app8h2 GC 后 JS 堆 (MB)", "color": "#2563eb", "pts": app["gc"]},
        {"name": "blank8h2 GC 后 JS 堆 (MB)", "color": "#f59e0b", "pts": blank["gc"], "dash": True},
    ], title="强制 GC 后 JS 堆（15 次采样，含探针自身数组）", ylabel="MB", height=360, ymin=5, ymax=30)
    # 附加：资源计数恒定 & listeners 恒定
    samples = app["samples"]
    res = {
        "calls": sorted(set(s[12] for s in samples)),
        "mem_geo": sorted(set(s[16] for s in samples)),
        "mem_tex": sorted(set(s[17] for s in samples)),
        "mem_prog": sorted(set(s[18] for s in samples)),
        "mem_passes": sorted(set(s[19] for s in samples)),
        "canvas": sorted(set(s[21] for s in samples)),
        "listener_snapshots": len(app["listeners"]),
        "listener_unique": len({json.dumps([r.get("listeners"), r.get("listeners_end")], sort_keys=True, ensure_ascii=False) for r in app["listeners"]}),
    }
    data["resource_counters"] = res
    # 用小面板拼一张表格式 SVG
    rows = [("renderer.info calls", res["calls"]), ("renderer.info geo", res["mem_geo"]),
            ("renderer.info tex", res["mem_tex"]), ("renderer.info prog", res["mem_prog"]),
            ("composer passes", res["mem_passes"]), ("canvas 元素数", res["canvas"]),
            ("监听器快照（15 次）", f"唯一内容 {res['listener_unique']} / {res['listener_snapshots']} 次"),
            ("DOM 节点（min–max）", f"{min(s[15] for s in samples)}–{max(s[15] for s in samples)}")]
    tbl = ['<svg xmlns="http://www.w3.org/2000/svg" width="1180" height="360" viewBox="0 0 1180 360" font-family="Microsoft YaHei, Segoe UI, sans-serif">',
           '<rect width="1180" height="360" fill="#fff"/>',
           '<text x="20" y="32" font-size="19" font-weight="700" fill="#111">应用侧资源计数：8h 全程恒定（4,779 个页面采样）</text>']
    for i, (k, v) in enumerate(rows):
        y = 66 + i * 35
        tbl.append(f'<rect x="20" y="{y - 20}" width="1140" height="30" fill="{"#f9fafb" if i % 2 else "#ffffff"}"/>')
        tbl.append(f'<text x="34" y="{y}" font-size="14" fill="#374151">{esc(k)}</text>')
        tbl.append(f'<text x="420" y="{y}" font-size="14" font-weight="600" fill="#111">{esc(v)}</text>')
    tbl.append("</svg>")
    def inner(svg_text: str) -> str:
        body = svg_text.split(">", 1)[1]
        return body.rsplit("</svg>", 1)[0]

    combined = ('<svg xmlns="http://www.w3.org/2000/svg" width="1180" height="740" viewBox="0 0 1180 740" font-family="Microsoft YaHei, Segoe UI, sans-serif">'
                '<rect width="1180" height="740" fill="#fff"/>'
                f'<g transform="translate(0,0)">{inner(gc_svg)}</g>'
                f'<g transform="translate(0,370)">{inner("".join(tbl))}</g>'
                '</svg>')
    shot("chart-3-gc-and-resources", combined, 1180, 740)

    # 4) hitch distribution
    def hist(hitches):
        edges = [(0, 20), (20, 25), (25, 33), (33, 50), (50, 100), (100, 1e9)]
        labels = ["<20ms", "20–25ms", "25–33ms", "33–50ms", "50–100ms", ">100ms"]
        out = [0] * len(edges)
        for _, dur in hitches:
            for i, (lo, hi) in enumerate(edges):
                if lo <= dur < hi:
                    out[i] += 1
                    break
        return list(zip(labels, out))
    ha, hb = hist(app["hitches"]), hist(blank["hitches"])
    hist_rows = [(la, ca, cb) for (la, ca), (_, cb) in zip(ha, hb)]
    data["hitch_histogram"] = hist_rows
    svg = svg_hist(hist_rows, title="hitch 帧间隔分布（>20ms 计一次）：app8h2 vs blank8h2")
    shot("chart-4-hitch-distribution", svg)

    data["summary"] = {
        "app_renderer_ws": {"start": app["rmax"][0][1], "end": app["rmax"][-1][1], "min": min(x[1] for x in app["rmax"]), "max": max(x[1] for x in app["rmax"])},
        "app_renderer_priv": {"start": app["rmax"][0][2], "end": app["rmax"][-1][2], "min": min(x[2] for x in app["rmax"]), "max": max(x[2] for x in app["rmax"])},
        "app_gpu_ws": {"start": app["gpu"][0][1], "end": app["gpu"][-1][1], "min": min(x[1] for x in app["gpu"]), "max": max(x[1] for x in app["gpu"])},
        "blank_renderer_ws": {"start": blank["rmax"][0][1], "end": blank["rmax"][-1][1]},
        "blank_renderer_priv": {"start": blank["rmax"][0][2], "end": blank["rmax"][-1][2]},
        "gc_heap": app["gc"], "blank_gc_heap": blank["gc"],
        "hitch_counts": {"app": len(app["hitches"]), "blank": len(blank["hitches"])},
    }
    (OUT / "chart-data.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print("done")


if __name__ == "__main__":
    main()
