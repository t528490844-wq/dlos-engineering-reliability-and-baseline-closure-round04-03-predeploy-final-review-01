/* ============================================================
 * A. 小工具 + 人形隐式场 SDF + 关节表
 * 摘自 jarvis/ui/echo.js 第 52–156 行（共 1424 行）
 * hash3/fbm/clamp/rnd/smoothstep、sdSphere/sdBall/sdCapsule/sdTorso/sdfBody、JOINTS
 * ============================================================ */

  /* ============================================================ 小工具 */
  const clamp = (v, a, b) => (v < a ? a : v > b ? b : v);
  const rnd = (a, b) => a + Math.random() * (b - a);
  const smoothstep = (e0, e1, x) => {
    const t = clamp((x - e0) / (e1 - e0), 0, 1);
    return t * t * (3 - 2 * t);
  };

  function hash3(x, y, z) {
    let h = Math.imul(x | 0, 374761393) + Math.imul(y | 0, 668265263) +
            Math.imul(z | 0, 1274126177);
    h = Math.imul(h ^ (h >>> 13), 1274126177);
    return ((h ^ (h >>> 16)) >>> 0) / 4294967296;
  }

  function noise3(x, y, z) {
    const xi = Math.floor(x), yi = Math.floor(y), zi = Math.floor(z);
    const xf = x - xi, yf = y - yi, zf = z - zi;
    const u = xf * xf * (3 - 2 * xf);
    const v = yf * yf * (3 - 2 * yf);
    const w = zf * zf * (3 - 2 * zf);
    const c000 = hash3(xi, yi, zi), c100 = hash3(xi + 1, yi, zi);
    const c010 = hash3(xi, yi + 1, zi), c110 = hash3(xi + 1, yi + 1, zi);
    const c001 = hash3(xi, yi, zi + 1), c101 = hash3(xi + 1, yi, zi + 1);
    const c011 = hash3(xi, yi + 1, zi + 1), c111 = hash3(xi + 1, yi + 1, zi + 1);
    const x00 = c000 + (c100 - c000) * u, x10 = c010 + (c110 - c010) * u;
    const x01 = c001 + (c101 - c001) * u, x11 = c011 + (c111 - c011) * u;
    const y0 = x00 + (x10 - x00) * v, y1 = x01 + (x11 - x01) * v;
    return y0 + (y1 - y0) * w;
  }

  function fbm(x, y, z, oct) {
    let amp = 0.5, f = 1, sum = 0, norm = 0;
    const n = oct || 3;
    for (let i = 0; i < n; i++) {
      sum += amp * noise3(x * f, y * f, z * f);
      norm += amp;
      amp *= 0.5;
      f *= 2.03;
    }
    return sum / norm;
  }

  /* ======================================================== 隐式场（人形）
     姿态（v0.34）：去 T-pose。手臂自然微垂微曲 —— 肩 → 肘向外下，
     肘 → 腕向内下，手落在胯侧。没有水平光剑。 */
  const smin = (a, b, k) => {
    const h = clamp(0.5 + 0.5 * (b - a) / k, 0, 1);
    return b * (1 - h) + a * h - k * h * (1 - h);
  };

  function sdSphere(x, y, z, cy, r) {
    return Math.sqrt(x * x + (y - cy) * (y - cy) + z * z) - r;
  }

  function sdBall(x, y, z, cx, cy, cz, r) {
    const dx = x - cx, dy = y - cy, dz = z - cz;
    return Math.sqrt(dx * dx + dy * dy + dz * dz) - r;
  }

  function sdCapsule(x, y, z, ax, ay, az, bx, by, bz, r) {
    const px = x - ax, py = y - ay, pz = z - az;
    const dx0 = bx - ax, dy0 = by - ay, dz0 = bz - az;
    const h = clamp((px * dx0 + py * dy0 + pz * dz0) /
                    (dx0 * dx0 + dy0 * dy0 + dz0 * dz0), 0, 1);
    const dx = px - dx0 * h, dy = py - dy0 * h, dz = pz - dz0 * h;
    return Math.sqrt(dx * dx + dy * dy + dz * dz) - r;
  }

  function sdTorso(x, y, z) {
    const cy = 0.16, hh = 0.31;
    const t = clamp((y - (cy - hh)) / (2 * hh), 0, 1);
    const r = 0.305 + (0.150 - 0.305) * t;
    const rho = Math.sqrt(x * x + (z / 0.62) * (z / 0.62));
    return Math.max(rho - r, Math.abs(y - cy) - hh);
  }

  /* 关节位置（金色亮簇）：[x, y, z, 半径, 权重] */
  const JOINTS = [
    [0.000, 0.860, 0.040, 0.095, 1.00],   // 头心
    [0.000, 0.300, 0.070, 0.105, 1.10],   // 胸心（胸口能量核）
    [-0.300, 0.440, 0.010, 0.050, 0.75],  // 左肩
    [ 0.300, 0.440, 0.010, 0.050, 0.75],  // 右肩
    [-0.405, 0.200, 0.030, 0.044, 0.70],  // 左肘
    [ 0.405, 0.200, 0.030, 0.044, 0.70],  // 右肘
    [-0.350, -0.050, 0.070, 0.044, 0.90], // 左腕
    [ 0.350, -0.050, 0.070, 0.044, 0.90], // 右腕
  ];

  function sdfBody(x, y, z) {
    let d = sdSphere(x, y, z, 0.86, 0.190);
    d = smin(d, sdCapsule(x, y, z, 0, 0.48, 0, 0, 0.70, 0, 0.055), 0.05);
    d = smin(d, sdCapsule(x, y, z, -0.30, 0.44, 0, 0.30, 0.44, 0, 0.100), 0.08);
    d = smin(d, sdTorso(x, y, z), 0.08);
    /* 左臂：肩 → 肘（向外下）→ 腕（向内下）→ 手 */
    d = smin(d, sdCapsule(x, y, z, -0.300, 0.440, 0.000, -0.405, 0.200, 0.030, 0.050), 0.05);
    d = smin(d, sdCapsule(x, y, z, -0.405, 0.200, 0.030, -0.350, -0.050, 0.070, 0.042), 0.045);
    d = smin(d, sdBall(x, y, z, -0.335, -0.100, 0.085, 0.042), 0.04);
    /* 右臂 */
    d = smin(d, sdCapsule(x, y, z, 0.300, 0.440, 0.000, 0.405, 0.200, 0.030, 0.050), 0.05);
    d = smin(d, sdCapsule(x, y, z, 0.405, 0.200, 0.030, 0.350, -0.050, 0.070, 0.042), 0.045);
    d = smin(d, sdBall(x, y, z, 0.335, -0.100, 0.085, 0.042), 0.04);
    return d;
  }

