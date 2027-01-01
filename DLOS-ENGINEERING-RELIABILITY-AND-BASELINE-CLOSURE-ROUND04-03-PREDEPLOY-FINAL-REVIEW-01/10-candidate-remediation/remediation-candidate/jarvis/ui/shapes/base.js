/* ============================================================
 * Digital Life Engine v0.35 · 形态插件公共底座（shapes/base.js）
 * 纯函数与常量：噪声 / 采样 / 星海 / 金色分配。
 * 插件只返回数据与配方 —— 不接触 renderer / geometry / composer（R1 / R7）。
 * ============================================================ */

/* ============================================================ 小工具 */
export const clamp = (v, a, b) => (v < a ? a : v > b ? b : v);
export const rnd = (a, b) => a + Math.random() * (b - a);
export const smoothstep = (e0, e1, x) => {
  const t = clamp((x - e0) / (e1 - e0), 0, 1);
  return t * t * (3 - 2 * t);
};

export function hash3(x, y, z) {
  let h = Math.imul(x | 0, 374761393) + Math.imul(y | 0, 668265263) +
          Math.imul(z | 0, 1274126177);
  h = Math.imul(h ^ (h >>> 13), 1274126177);
  return ((h ^ (h >>> 16)) >>> 0) / 4294967296;
}

export function noise3(x, y, z) {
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

export function fbm(x, y, z, oct) {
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

export const SEA_FRAC = 0.44;

export function fillSea(pos, from, to) {
  for (let i = from; i < to; i++) {
    const h1 = hash3(i, 7, 13), h2 = hash3(i, 29, 41), h3 = hash3(i, 53, 71);
    const a = h1 * Math.PI * 2;
    const u = h2 * 2 - 1;
    const s = Math.sqrt(1 - u * u);
    const r = 0.72 + Math.pow(h3, 0.62) * 1.30;
    pos[i * 3] = s * Math.cos(a) * r * 1.12;
    pos[i * 3 + 1] = u * r * 0.92;
    pos[i * 3 + 2] = s * Math.sin(a) * r * 0.78;
  }
}

/* 绕 x 轴倾斜：让旋臂盘从正面看是斜椭圆（有 3D 纵深），不是水平条 */
export function tiltX(x, y, z, ang) {
  const c = Math.cos(ang), sn = Math.sin(ang);
  return [x, y * c - z * sn, y * sn + z * c];
}

/* 球内均匀采样 */
export function inBall(cx, cy, cz, rad) {
  const a = rnd(0, Math.PI * 2), u = rnd(-1, 1), s = Math.sqrt(1 - u * u);
  const rr = Math.pow(Math.random(), 0.62) * rad;
  return [cx + s * Math.cos(a) * rr, cy + u * rr, cz + s * Math.sin(a) * rr];
}

/* 把金色粒子按权重分配到若干簇：clusters = [{c:[x,y,z], r, w}]。
   halo > 0 时，一部分金粒被放到簇外的壳层（r..2.1r），让关节亮簇
   呈现"白热核 + 暖金光晕"——否则金粒全挤在核里，叠加后会被冲成白色。 */
export function goldClusters(pos, role, gold, clusters, from, to, halo) {
  const a = from == null ? 0 : from;
  const b = to == null ? gold.length : to;
  const hf = halo == null ? 0 : halo;
  let wsum = 0;
  for (const c of clusters) wsum += c.w;
  let gi = a;
  for (let k = 0; k < clusters.length; k++) {
    const c = clusters[k];
    const cnt = (k === clusters.length - 1)
      ? (b - gi)
      : Math.round((b - a) * c.w / wsum);
    for (let j = 0; j < cnt && gi < b; j++, gi++) {
      const i = gold[gi];
      let p;
      if (hf > 0 && Math.random() < hf) {
        const ang = rnd(0, Math.PI * 2), u = rnd(-1, 1), s = Math.sqrt(1 - u * u);
        const rr = c.r * rnd(1.10, 2.15);
        p = [c.c[0] + s * Math.cos(ang) * rr,
             c.c[1] + u * rr * 0.92,
             c.c[2] + s * Math.sin(ang) * rr];
      } else {
        p = inBall(c.c[0], c.c[1], c.c[2], c.r);
      }
      pos[i * 3] = p[0]; pos[i * 3 + 1] = p[1]; pos[i * 3 + 2] = p[2];
      role[i] = 0.02;
    }
  }
}
