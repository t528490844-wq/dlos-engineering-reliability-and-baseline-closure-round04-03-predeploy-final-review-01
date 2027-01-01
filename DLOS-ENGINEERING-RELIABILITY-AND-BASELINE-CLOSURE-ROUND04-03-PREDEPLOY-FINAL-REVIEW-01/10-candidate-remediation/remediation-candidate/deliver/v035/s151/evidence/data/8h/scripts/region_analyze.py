"""分析 .uishot/region-*.json：按提交类别算斜率（MB/h），并按大区段基址追踪出现/消失/增长。

用法: python .uishot/region_analyze.py <tag> [<tag2> ...]
"""
import json
import sys


def slope(xs, ys):
    n = len(xs)
    if n < 3:
        return 0.0
    mx, my = sum(xs) / n, sum(ys) / n
    den = sum((x - mx) ** 2 for x in xs) or 1e-9
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den


def analyze(tag):
    d = json.load(open(f".uishot/region-{tag}.json", encoding="utf-8"))
    ss = d["samples"]
    print(f"\n===== {tag}  role={d['role']}  samples={len(ss)}  span={ss[0]['t']:.0f}..{ss[-1]['t']:.0f}s =====")
    if len(ss) < 3:
        return
    xs = [s["t"] / 3600.0 for s in ss]
    keys = sorted({k for s in ss for k in s["committed"]})
    print("-- committed 类别（MB，首→末，斜率 MB/h）")
    for k in keys:
        ys = [s["committed"].get(k, 0.0) for s in ss]
        sl = slope(xs, ys)
        if abs(ys[-1] - ys[0]) >= 0.05 or abs(sl) >= 0.5:
            print(f"  {k:16s} {ys[0]:9.2f} -> {ys[-1]:9.2f}  Δ{ys[-1]-ys[0]:+8.2f}  {sl:+8.1f} MB/h")
    print(f"  {'committed_total':16s} {ss[0]['committed_total_mb']:9.2f} -> {ss[-1]['committed_total_mb']:9.2f}  Δ{ss[-1]['committed_total_mb']-ss[0]['committed_total_mb']:+8.2f}  {slope(xs, [s['committed_total_mb'] for s in ss]):+8.1f} MB/h")
    print("-- 工作集（MB）")
    for k in ("ws_total_mb", "ws_shared_mb", "ws_private_only_mb"):
        ys = [s[k] for s in ss]
        print(f"  {k:18s} {ys[0]:8.2f} -> {ys[-1]:8.2f}  min={min(ys):.1f} max={max(ys):.1f}  {slope(xs, ys):+8.1f} MB/h")
    for k in ("private", "mapped", "image"):
        ys = [s["ws_by_type_mb"][k] for s in ss]
        print(f"  ws_{k:15s} {ys[0]:8.2f} -> {ys[-1]:8.2f}  min={min(ys):.1f} max={max(ys):.1f}  {slope(xs, ys):+8.1f} MB/h")

    # 大区段追踪：按 (type, base) 聚合
    print("-- 大区段（top12 条目中：后半段新出现的 / 尺寸变化 >=1MB 的 / 持续存在的）")
    reg = {}
    for i, s in enumerate(ss):
        for b in s["big_regions"]:
            key = (b["type"], b["base"])
            r = reg.setdefault(key, {"sizes": [], "first": i, "last": i, "name": b["name"], "prot": b["prot"]})
            r["sizes"].append(b["size_mb"])
            r["last"] = i
    rows = sorted(reg.items(), key=lambda kv: (kv[1]["first"], -max(kv[1]["sizes"])))
    for (t, base), r in rows:
        span = r["last"] - r["first"] + 1
        grow = max(r["sizes"]) - min(r["sizes"])
        if r["first"] > 0 or grow >= 1.0 or span >= 0.8 * len(ss):
            print(f"  {t:7s} {r['prot']:5s} {base:16s} first={r['first']:2d} last={r['last']:2d} n={len(r['sizes']):2d} size {min(r['sizes']):6.1f}..{max(r['sizes']):6.1f} MB  {r['name'][:70]}")


if __name__ == "__main__":
    for t in sys.argv[1:]:
        analyze(t)
