"""v0.35.1 返工稳态量化探针：显形稳态连续 ≥2s 采帧，量化头/肩/腰/双手 ROI 的
质心漂移与轮廓方差（客观判定，不靠肉眼挑帧）。

用法: python .uishot/rework_steady.py [tag] [port] [seconds]
输出: .uishot/<tag>-steady.json + .uishot/<tag>-steady-sheet.jpg
口径:
  - 视口 1440x900 dpr=1；相机 z=2.75 fov45 → z=0 平面 1 世界单位 = 395.1 px，屏幕中心 (720,450)
  - 亮度 L = 0.114B + 0.587G + 0.299R（BGR）；ROI 内取 L > 阈值(55) 的粒子像素，权重 w = L^2
  - 质心 (cx,cy) = Σw·p / Σw；轮廓半径 = sqrt(Σw·((x-cx)^2+(y-cy)^2)/Σw)（加权均方根半径）
  - 漂移 = 连续帧质心相对时间均值的最大位移（px 与世界单位）
  - 轮廓方差 = 轮廓半径的时间标准差 / 均值（%），面积方差 = 粒子像素数的时间标准差 / 均值（%）
"""
import base64
import importlib.util
import json
import sys
import time

sys.path.insert(0, "E:/0/pydeps")
import numpy as np  # noqa: E402
import cv2  # noqa: E402

sys.path.insert(0, "tools")
from ui_shot import CDP  # noqa: E402

spec = importlib.util.spec_from_file_location("fs", ".uishot/forms_shot.py")
fs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fs)

TAG = sys.argv[1] if len(sys.argv) > 1 else "rw"
PORT = sys.argv[2] if len(sys.argv) > 2 else "8843"
SECS = float(sys.argv[3]) if len(sys.argv) > 3 else 2.6
W, H = 1440, 900
PXU = (H / 2.0) / (2.75 * np.tan(np.radians(22.5)))      # 395.1 px / world unit @ z=0
CX, CY = W / 2.0, H / 2.0


def w2s(x, y):
    return CX + x * PXU, CY - y * PXU


# ROI（世界坐标范围 → 像素框 [x0,y0,x1,y1]）
ROIS = {}
for name, (x0, y0, x1, y1) in {
    "head": (-0.15, 0.70, 0.15, 1.03),
    "shoulders": (-0.42, 0.33, 0.42, 0.55),
    "waist": (-0.20, -0.09, 0.20, 0.14),
    "handL": (-0.47, -0.29, -0.29, -0.12),
    "handR": (0.29, -0.29, 0.47, -0.12),
    "waterfall": (-0.26, -1.15, 0.26, -0.26),
}.items():
    ax, ay = w2s(x0, y1)      # 左上（y 大在上）
    bx, by = w2s(x1, y0)
    ROIS[name] = (int(ax), int(ay), int(bx), int(by))

fs.ensure_browser()
c = CDP(fs.page_ws())
c.sock.settimeout(60)
c.call("Page.enable")
c.call("Runtime.enable")
c.call("Log.enable")
c.call("Emulation.setDeviceMetricsOverride", {"width": W, "height": H, "deviceScaleFactor": 1, "mobile": False})


def ev(expr):
    r = c.call("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
    if "exceptionDetails" in r:
        raise RuntimeError(str(r["exceptionDetails"])[:300])
    return r.get("result", {}).get("value")


c.call("Page.navigate", {"url": f"http://127.0.0.1:{PORT}/?space=presence&t={int(time.time())}"})
for _ in range(160):
    if ev("!!(window.ECHO && ECHO.dbg && window.STAGE)"):
        break
    time.sleep(0.25)
time.sleep(1.5)
ev("ECHO.setState('SPEAKING', {form:'abstract_humanoid', autonomy:'DIRECT'}); 1")
# 等显形完成（morph=1 且 calm=1），再多等 0.8s 让 Bloom/尺寸插值收敛
t_m = time.time()
for _ in range(120):
    d = json.loads(ev("JSON.stringify(ECHO.dbg())"))
    if d.get("morph", 0) >= 1 and d.get("calm", 0) >= 0.999 and d.get("formKey") == "abstract_humanoid":
        break
    time.sleep(0.1)
t_steady = time.time()
print(f"morph settled in {t_steady - t_m:.2f}s; dbg={d}")
time.sleep(0.8)

frames = []
dbgs = []
t0 = time.time()
while time.time() - t0 < SECS:
    s = c.call("Page.captureScreenshot", {"format": "jpeg", "quality": 92})
    buf = np.frombuffer(base64.b64decode(s["data"]), dtype=np.uint8)
    img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    frames.append((time.time() - t0, img))
    dbgs.append(json.loads(ev("JSON.stringify(ECHO.dbg())")))

print(f"captured {len(frames)} frames over {frames[-1][0]:.2f}s")


def analyze(img, roi, thr=55.0):
    x0, y0, x1, y1 = roi
    sub = img[y0:y1, x0:x1].astype(np.float32)
    L = 0.114 * sub[:, :, 0] + 0.587 * sub[:, :, 1] + 0.299 * sub[:, :, 2]
    m = L > thr
    w = np.where(m, L * L, 0.0)
    s = float(w.sum())
    if s <= 0:
        return None
    ys, xs = np.mgrid[0:sub.shape[0], 0:sub.shape[1]]
    xs = xs + x0
    ys = ys + y0
    cx = float((w * xs).sum() / s)
    cy = float((w * ys).sum() / s)
    rad = float(np.sqrt((w * ((xs - cx) ** 2 + (ys - cy) ** 2)).sum() / s))
    area = int(m.sum())
    # 轮廓方差：二阶矩 x/y 的标准差（px）
    sx = float(np.sqrt((w * (xs - cx) ** 2).sum() / s))
    sy = float(np.sqrt((w * (ys - cy) ** 2).sum() / s))
    return {"cx": cx, "cy": cy, "rad": rad, "sx": sx, "sy": sy, "area": area, "lum": s}


res = {}
for name, roi in ROIS.items():
    rows = []
    for (t, img) in frames:
        a = analyze(img, roi)
        if a:
            rows.append(a)
    if len(rows) < 4:
        res[name] = {"n": len(rows), "error": "too few frames"}
        continue
    cx = np.array([r["cx"] for r in rows])
    cy = np.array([r["cy"] for r in rows])
    rad = np.array([r["rad"] for r in rows])
    area = np.array([r["area"] for r in rows], dtype=np.float64)
    mx, my = cx.mean(), cy.mean()
    drift = np.sqrt((cx - mx) ** 2 + (cy - my) ** 2)
    res[name] = {
        "n": len(rows),
        "roi_px": roi,
        "centroid_mean_px": [round(float(mx), 2), round(float(my), 2)],
        "drift_max_px": round(float(drift.max()), 2),
        "drift_max_world": round(float(drift.max() / PXU), 4),
        "drift_rms_px": round(float(np.sqrt((drift ** 2).mean())), 2),
        "radius_mean_px": round(float(rad.mean()), 2),
        "radius_std_pct": round(float(rad.std() / rad.mean() * 100), 2),
        "area_mean_px": int(area.mean()),
        "area_std_pct": round(float(area.std() / area.mean() * 100), 2),
        "lum_std_pct": round(float(np.std([r["lum"] for r in rows]) / np.mean([r["lum"] for r in rows]) * 100), 2),
    }

# 阈值判定（2s 稳态）：头/肩/腰（结构区）严格；手端短拖尾/腰下瀑布（局部流场区）放宽
LIM = {"drift_max_px": 4.0, "drift_max_world": 0.012, "radius_std_pct": 4.0, "area_std_pct": 6.0}
LIM_FLOW = {"drift_max_px": 9.0, "drift_max_world": 0.024, "radius_std_pct": 8.0, "area_std_pct": 8.0}
FLOW_ZONES = {"handL", "handR", "waterfall"}
allok = True
for name, r in res.items():
    if "error" in r:
        allok = False
        continue
    lim = LIM_FLOW if name in FLOW_ZONES else LIM
    r["flow_zone"] = name in FLOW_ZONES
    ok = (r["drift_max_px"] <= lim["drift_max_px"] and r["radius_std_pct"] <= lim["radius_std_pct"]
          and r["area_std_pct"] <= lim["area_std_pct"])
    r["pass"] = bool(ok)
    allok = allok and ok

out = {
    "tag": TAG, "seconds": round(frames[-1][0], 2), "frames": len(frames),
    "window_s": round(frames[-1][0] - frames[0][0], 2),
    "viewport": [W, H], "dpr": 1, "px_per_world_unit": round(PXU, 1),
    "dbg_first": dbgs[0], "dbg_last": dbgs[-1],
    "fps_min": min(d["fps"] for d in dbgs), "fps_max": max(d["fps"] for d in dbgs),
    "limits": LIM, "limits_flow_zone": LIM_FLOW, "rois": res, "pass": bool(allok),
}
json.dump(out, open(f".uishot/{TAG}-steady.json", "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print(json.dumps({k: out[k] for k in ("seconds", "frames", "window_s", "fps_min", "fps_max", "pass")}, ensure_ascii=False))
for name, r in res.items():
    print(f"  {name:10s} drift={r.get('drift_max_px')}px/{r.get('drift_max_world')}u rms={r.get('drift_rms_px')}px "
          f"radius={r.get('radius_mean_px')}px±{r.get('radius_std_pct')}% area={r.get('area_mean_px')}±{r.get('area_std_pct')}% "
          f"lum±{r.get('lum_std_pct')}% pass={r.get('pass')}")

# 抽 4 帧拼图（稳态 0/0.8/1.6/2.4s）
idx = [int(len(frames) * k / 4) for k in range(4)]
tiles = []
for i in idx:
    t, img = frames[i]
    tile = cv2.resize(img, (720, 450), interpolation=cv2.INTER_AREA)
    cv2.putText(tile, f"{t:.2f}s", (12, 34), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 255, 255), 2)
    tiles.append(tile)
sheet = np.vstack([np.hstack(tiles[:2]), np.hstack(tiles[2:])])
cv2.imwrite(f".uishot/{TAG}-steady-sheet.jpg", sheet, [cv2.IMWRITE_JPEG_QUALITY, 86])
c.close()
print("done", "PASS" if allok else "FAIL")
