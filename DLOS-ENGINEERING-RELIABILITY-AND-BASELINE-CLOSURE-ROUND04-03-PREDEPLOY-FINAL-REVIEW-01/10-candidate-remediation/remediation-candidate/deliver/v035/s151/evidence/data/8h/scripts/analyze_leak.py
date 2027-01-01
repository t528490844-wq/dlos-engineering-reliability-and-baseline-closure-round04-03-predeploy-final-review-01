"""汇总 leak_soak.py 的 JSONL：进程级内存斜率、页面采样统计、hitch 统计、资源计数、监听器。

用法: python .uishot/analyze_leak.py <tag1> [<tag2> ...]
输出: .uishot/<tag>-leak-summary.json + 控制台表
"""
import json
import sys


def lin(xs, ys):
    n = len(xs)
    if n < 3:
        return 0.0
    mx, my = sum(xs) / n, sum(ys) / n
    den = sum((x - mx) ** 2 for x in xs) or 1e-9
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den


def pct(a, p):
    a = sorted(a)
    if not a:
        return 0.0
    return a[min(len(a) - 1, int(round((len(a) - 1) * p)))]


def proc_gap(procs):
    """proc 行的缺口（相邻采样间隔 > 15 分钟，例如宿主重启导致探针驱动中断）。"""
    gaps = []
    for a, b in zip(procs, procs[1:]):
        d = b["t"] - a["t"]
        if d > 900:
            gaps.append([round(a["t"] / 3600.0, 3), round(b["t"] / 3600.0, 3), round(d / 60.0, 1)])
    return gaps


def summarize(tag):
    path = f".uishot/{tag}-leak.jsonl"
    rows = []
    for l in open(path, encoding="utf-8"):
        if not l.strip():
            continue
        try:
            rows.append(json.loads(l))
        except Exception:
            pass  # 探针仍在写入时最后一行可能被截断
    meta = next(r for r in rows if r["kind"] == "meta")
    end = next((r for r in rows if r["kind"] == "end"), None)
    procs = [r for r in rows if r["kind"] == "proc"]
    pages = [r for r in rows if r["kind"] == "page"]
    hitches = [h for r in rows if r["kind"] == "hitch" for h in r["hitches"]]
    samples = [s for r in pages for s in r["samples"]]

    # 进程级：按类型汇总 WorkingSet 与 Private
    def series(pid=None, typ=None):
        out = []
        for p in procs:
            if pid is not None:
                m = [x for x in p["procs"] if x["pid"] == pid]
            else:
                m = [x for x in p["procs"] if x["type"] == typ]
            if not m:
                continue
            out.append((p["t"] / 3600.0, sum(x["ws"] for x in m), sum(x["priv"] for x in m)))
        return out

    def slope_stats(ser):
        if len(ser) < 2:
            return None
        ts = [x[0] for x in ser]
        ws = [x[1] for x in ser]
        pv = [x[2] for x in ser]
        return {"n": len(ser), "ws_start": round(ws[0], 1), "ws_end": round(ws[-1], 1),
                "ws_min": round(min(ws), 1), "ws_max": round(max(ws), 1),
                "ws_slope_mb_h": round(lin(ts, ws), 2), "ws_delta": round(ws[-1] - ws[0], 1),
                "priv_start": round(pv[0], 1), "priv_end": round(pv[-1], 1),
                "priv_slope_mb_h": round(lin(ts, pv), 2), "priv_delta": round(pv[-1] - pv[0], 1)}

    proc_sum = {}
    types = sorted(set(x["type"] for p in procs for x in p["procs"]))
    for t in types:
        proc_sum[t] = slope_stats(series(typ=t))
    # 目标 renderer = WS 最大的 renderer 序列（逐采样取最大）
    big_r = []
    for p in procs:
        rs = [x for x in p["procs"] if x["type"] == "renderer"]
        if rs:
            m = max(rs, key=lambda x: x["ws"])
            big_r.append((p["t"] / 3600.0, m["ws"], m["priv"]))
    proc_sum["renderer_max"] = slope_stats(big_r)
    # 合计（排除 crashpad-handler）
    tot = []
    for p in procs:
        xs = [x for x in p["procs"] if x["type"] != "crashpad-handler"]
        tot.append((p["t"] / 3600.0, sum(x["ws"] for x in xs), sum(x["priv"] for x in xs)))
    proc_sum["total_no_crashpad"] = slope_stats(tot)
    # GPU dedicated
    gm = [(p["t"] / 3600.0, p["gpu_mem_mb"]) for p in procs if p.get("gpu_mem_mb") is not None]
    if len(gm) >= 2:
        proc_sum["gpu_dedicated_mb"] = {"n": len(gm), "start": gm[0][1], "end": gm[-1][1],
                                        "min": min(x[1] for x in gm), "max": max(x[1] for x in gm),
                                        "slope_mb_h": round(lin([x[0] for x in gm], [x[1] for x in gm]), 2)}
    ram = [(p["t"] / 3600.0, p["ram"]["used_pct"]) for p in procs if p.get("ram")]
    if len(ram) >= 2:
        proc_sum["ram_used_pct"] = {"start": ram[0][1], "end": ram[-1][1], "min": min(x[1] for x in ram),
                                    "max": max(x[1] for x in ram), "slope_pct_h": round(lin([x[0] for x in ram], [x[1] for x in ram]), 2)}

    # 页面采样
    is_app = meta["mode"] in ("app", "appvis")
    page = {}
    if samples:
        t_end = samples[-1][0] / 1000.0
        page["samples"] = len(samples)
        page["duration_s"] = round(t_end, 1)
        if is_app:
            fps = [s[1] for s in samples if s[1]]
            page["fps_min"] = min(fps) if fps else None
            page["fps_p50"] = pct(fps, 0.5)
            page["fps_p05"] = pct(fps, 0.05)
            page["fps_mean"] = round(sum(fps) / len(fps), 3) if fps else None
            page["fps_below59"] = sum(1 for x in fps if x < 59)
            page["renderMs_max"] = max(s[2] for s in samples)
            page["frameMaxMs_max"] = max(s[3] for s in samples)
            page["calls"] = sorted(set(s[12] for s in samples))
            page["lines"] = sorted(set(s[13] for s in samples))
            page["mem_geo"] = sorted(set(s[16] for s in samples))
            page["mem_tex"] = sorted(set(s[17] for s in samples))
            page["mem_prog"] = sorted(set(s[18] for s in samples))
            page["mem_passes"] = sorted(set(s[19] for s in samples))
            page["canvas"] = sorted(set(s[21] for s in samples))
            page["hc_cards"] = sorted(set(s[22] for s in samples))
            page["hc_lines"] = sorted(set(s[23] for s in samples))
            page["heap_mb"] = {"min": min(s[14] for s in samples), "max": max(s[14] for s in samples),
                               "start": samples[0][14], "end": samples[-1][14]}
            page["dom"] = {"min": min(s[15] for s in samples), "max": max(s[15] for s in samples),
                           "start": samples[0][15], "end": samples[-1][15]}
            page["switches"] = max(s[20] for s in samples)
            page["interrupts"] = max((s[24] for s in samples if len(s) > 24), default=0)
        else:
            page["heap_mb"] = {"min": min(s[14] for s in samples), "max": max(s[14] for s in samples),
                               "start": samples[0][14], "end": samples[-1][14]}
            page["dom"] = {"min": min(s[15] for s in samples), "max": max(s[15] for s in samples)}

    frames = end["frames"] if end else (samples[-1][4] if samples else 0)
    dur_s = (end["t"] if end else samples[-1][0] / 1000.0) if samples else 0
    hitch_stats = None
    if hitches:
        dts = sorted(h[1] for h in hitches)
        hitch_stats = {"n": len(hitches), "per_min": round(len(hitches) / (dur_s / 60.0), 2) if dur_s else None,
                       "p50_ms": pct(dts, 0.5), "p90_ms": pct(dts, 0.9), "max_ms": dts[-1],
                       "gt33": sum(1 for d in dts if d > 33), "gt50": sum(1 for d in dts if d > 50),
                       "frames": frames, "frame_avg_ms": round(end["sum_ms"] / frames, 2) if end and frames else None,
                       "frame_fps": round(1000.0 * frames / end["sum_ms"], 2) if end and end["sum_ms"] else None,
                       "hitch_pct": round(100.0 * len(hitches) / frames, 2) if frames else None}
    else:
        hitch_stats = {"n": 0, "frames": frames,
                       "frame_avg_ms": round(end["sum_ms"] / frames, 2) if end and frames else None,
                       "frame_fps": round(1000.0 * frames / end["sum_ms"], 2) if end and end["sum_ms"] else None}

    # 强制 GC 后的 JS 堆（MB）：meta 起点 + 每 30 分钟 listeners 记录
    gc_series = []
    if meta.get("heap_gc_start") is not None:
        gc_series.append([0.0, meta["heap_gc_start"]])
    for r in rows:
        if r["kind"] == "listeners" and r.get("heap_gc") is not None:
            gc_series.append([round(r["t"] / 3600.0, 3), r["heap_gc"]])
    lsn = [{"t": r["t"], "listeners": r["listeners"]} for r in rows if r["kind"] == "listeners" and r.get("listeners")]

    # 探针接管记录（宿主重启后 leak_attach.py 续写，不导航/不重载）
    reattach = [{"t": r["t"], "t_h": round(r["t"] / 3600.0, 3)} for r in rows if r["kind"] == "reattach"]
    out = {"tag": tag, "mode": meta["mode"], "meta": {k: meta.get(k) for k in ("ts", "url", "ua", "gpu", "viewport", "headless", "screen", "visibility", "listeners_start")},
           "reattach": reattach, "proc_rows": len(procs), "proc_gap_h": proc_gap(procs),
           "gc_heap": gc_series, "listeners": lsn,
           "end": {k: end.get(k) for k in ("t", "frames", "sum_ms", "hitches", "samples", "errs", "listeners_end")} if end else None,
           "proc": proc_sum, "page": page, "hitch": hitch_stats}
    json.dump(out, open(f".uishot/{tag}-leak-summary.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return out


def main():
    for tag in sys.argv[1:]:
        o = summarize(tag)
        print(f"== {tag} [{o['mode']}] ==")
        print("  page:", json.dumps(o["page"], ensure_ascii=False))
        print("  hitch:", json.dumps(o["hitch"], ensure_ascii=False))
        print("  gc_heap:", json.dumps(o["gc_heap"], ensure_ascii=False))
        if o.get("reattach"):
            print("  reattach:", json.dumps(o["reattach"], ensure_ascii=False), "proc_rows:", o["proc_rows"], "proc_gap:", json.dumps(o["proc_gap_h"], ensure_ascii=False))
        if o["listeners"]:
            print("  listeners:", json.dumps([(x["t"], x["listeners"].get("window"), x["listeners"].get("document")) for x in o["listeners"]], ensure_ascii=False))
        for k, v in o["proc"].items():
            if v:
                print(f"  proc {k:18s}:", json.dumps(v, ensure_ascii=False))


if __name__ == "__main__":
    main()
