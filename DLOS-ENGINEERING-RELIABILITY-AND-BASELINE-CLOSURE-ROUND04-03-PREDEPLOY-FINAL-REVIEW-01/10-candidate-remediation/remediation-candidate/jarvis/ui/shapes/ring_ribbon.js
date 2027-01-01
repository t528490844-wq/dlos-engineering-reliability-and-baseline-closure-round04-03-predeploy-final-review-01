/* ============================================================
 * 形态插件：ring_ribbon（环带） — 顶层 ID 05
 * 对外一个插件 ID；内部两个子形态：
 *   ring   —— 稳定、轨道、秩序、空间结构：
 *             3 条同心轨道 r = 0.55 / 0.78 / 0.95（轻微 3D 倾角 20.6°），
 *             8 个暖金轨道节点，中心留空（r < 0.50 无主体粒子），轨道间刻度/连接；
 *             anim 模式 4：各轨道不同角速度/方向绕倾斜轴稳定旋转。
 *   ribbon —— 流动、连接、连续能量：
 *             3 条闭合环路光带（主带 r 0.72 + 金带 0.88 + 青带 0.60），
 *             12 个暖金节点，沿带连续相位流动；
 *             anim 模式 5：沿闭合环路连续推进（无跳变/无重置）。
 * 只返回纯数据；不接触 renderer / DOM / THREE。
 * ============================================================ */
import * as base from "./base.js";
const { clamp, fillSea } = base;

const T_CONTOUR = 1;
const T_STRUCT = 2;
const T_INNER = 3;
const T_NODE = 4;
const T_FLOW = 5;
const T_SEA = 6;

/* 与 echo.js 顶点着色器保持同一公式的常量 */
const RING_TILT = 0.36;                         // 绕 x 轴倾斜（rad，约 20.6°）
const RING_Y = 0.02;
const RING_ORBITS = [0.55, 0.78, 0.95];
const RING_SPD = [0.62, -0.44, 0.30, 0.20];     // 轨道 0/1/2 + 微尘
const RING_NODES = [
  { ring: 0, a: 0.30 }, { ring: 0, a: 2.40 }, { ring: 0, a: 4.50 },
  { ring: 1, a: 1.10 }, { ring: 1, a: 3.30 }, { ring: 1, a: 5.40 },
  { ring: 2, a: 0.80 }, { ring: 2, a: 3.90 },
];

const RIBBON_BANDS = [0.72, 0.88, 0.60];
const RIBBON_WARM = [0.00, 0.86, 0.18];
const RIBBON_LINKS = 12;

function mulberry32(a) {
  return function () {
    a |= 0;
    a = (a + 0x6D2B79F5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/* ================================================================ ring */
function buildRing(n, gold, seed) {
  const r = mulberry32(((seed == null ? 1 : seed) * 2654435761) ^ 0x7f4a7c15);
  const SEA_START = n - Math.round(n * base.SEA_FRAC);
  const pos = new Float32Array(n * 3);
  const role = new Float32Array(n);
  const warm = new Float32Array(n);
  const tier = new Float32Array(n);
  const anim = new Float32Array(n * 4);
  const aux = new Float32Array(n * 3);
  const ct = Math.cos(RING_TILT), st = Math.sin(RING_TILT);

  const place = (i, th, rid, rad, ly, rl, tr, wm) => {
    pos[i * 3] = Math.cos(th) * rad;
    pos[i * 3 + 1] = ly * ct - Math.sin(th) * rad * st + RING_Y;
    pos[i * 3 + 2] = ly * st + Math.sin(th) * rad * ct;
    role[i] = rl; tier[i] = tr; warm[i] = wm || 0;
    anim[i * 4] = th; anim[i * 4 + 1] = rid; anim[i * 4 + 2] = rad; anim[i * 4 + 3] = 1;
  };

  const N_ORB = Math.round(SEA_START * 0.74);
  const N_TICK = Math.round(SEA_START * 0.14);
  let i = 0;

  /* ---- 1. 三条同心轨道：r 0.55 / 0.78 / 0.95（带宽 ±0.012） ---- */
  for (let k = 0; k < N_ORB; k++, i++) {
    const rid = k % 3;
    const rad = RING_ORBITS[rid] + (r() + r() - 1) * 0.012;
    const th = r() * Math.PI * 2;
    const ly = (r() + r() - 1) * 0.010;
    const wm = rid === 2 ? 0.30 * r() : (rid === 0 ? 0.14 * r() : 0.08 * r());
    place(i, th, rid, rad, ly, 0.14 + 0.10 * r(), r() < 0.44 ? T_CONTOUR : T_STRUCT, wm);
  }

  /* ---- 2. 轨道间刻度 / 径向连接（跟随内环旋转；中心 r < 0.50 留空） ---- */
  for (let k = 0; k < N_TICK; k++, i++) {
    const seg = k % 6;
    const r0 = RING_ORBITS[seg % 3];
    const r1 = RING_ORBITS[(seg + 1) % 3];
    const th = (k / 6) * 0.52 + (k % 6) * 1.047;
    const rad = r0 + (r1 - r0) * r();
    place(i, th, seg % 3, rad, (r() - 0.5) * 0.004, 0.20 + 0.08 * r(),
          r() < 0.35 ? T_CONTOUR : T_STRUCT, 0.10 + 0.10 * r());
  }

  /* ---- 3. 轨道外微尘（跟随微尘环缓慢旋转，保持中心留空） ---- */
  for (; i < SEA_START; i++) {
    const rid = 3;
    const rad = 0.52 + Math.pow(r(), 0.72) * 0.58;
    const th = r() * Math.PI * 2;
    place(i, th, rid, rad, (r() - 0.5) * 0.03, 0.55 + 0.28 * r(),
          r() < 0.30 ? T_INNER : T_STRUCT, 0);
  }

  /* ---- 4. 环境星海 ---- */
  fillSea(pos, SEA_START, n);
  for (let k = SEA_START; k < n; k++) {
    role[k] = 0.05; tier[k] = T_SEA; warm[k] = 0;
    anim[k * 4] = r(); anim[k * 4 + 1] = 3; anim[k * 4 + 2] = 0; anim[k * 4 + 3] = 0;
  }

  /* ---- 5. 金色粒子：8 个轨道节点（小核心 r 0.028）+ 轨道上零星 ---- */
  const nodeCnt = Math.round(gold.length * 0.72);
  for (let g = 0; g < gold.length; g++) {
    const idx = gold[g];
    if (g < nodeCnt) {
      const nd = RING_NODES[g % RING_NODES.length];
      const rad = RING_ORBITS[nd.ring];
      const u = r() * 2 - 1, a = r() * Math.PI * 2, s = Math.sqrt(1 - u * u);
      const rr = Math.pow(r(), 0.62) * 0.028;
      const th = nd.a;
      const nx = Math.cos(th) * rad, nz = Math.sin(th) * rad;
      const cx = nx, cy = -nz * st + RING_Y, cz = nz * ct;
      pos[idx * 3] = cx + s * Math.cos(a) * rr;
      pos[idx * 3 + 1] = cy + u * rr;
      pos[idx * 3 + 2] = cz + s * Math.sin(a) * rr;
      role[idx] = 0.06; tier[idx] = T_NODE; warm[idx] = 0.95;
      anim[idx * 4] = th; anim[idx * 4 + 1] = nd.ring; anim[idx * 4 + 2] = rad; anim[idx * 4 + 3] = 1;
    } else {
      const rid = g % 3;
      const rad = RING_ORBITS[rid] + (r() - 0.5) * 0.02;
      const th = r() * Math.PI * 2;
      place(idx, th, rid, rad, (r() - 0.5) * 0.008, 0.10, T_NODE, 0.90);
    }
  }
  return { pos, role, warm, tier, anim, aux };
}

/* ================================================================ ribbon
   3 条闭合环路光带（主带 0.72 冷青 + 金带 0.88 + 青带 0.60），
   每条带为倾斜波浪闭合环：x=cosθ·R, z=sinθ·R·0.70, y=0.26·sin(2θ+ph)+0.05·sin(3θ)。
   VS 模式 5 用同一公式沿 θ 连续推进（aAnim.x=θ0, y=bandId, z=R, w=tubeRadius；z<0 为浮尘）。 */
function bandCenter(th, bandId) {
  const R = RIBBON_BANDS[bandId];
  const ph = bandId * 1.7;
  return [
    Math.cos(th) * R,
    0.26 * Math.sin(2 * th + ph) + 0.05 * Math.sin(3 * th),
    Math.sin(th) * R * 0.70,
  ];
}

function buildRibbon(n, gold, seed) {
  const r = mulberry32(((seed == null ? 1 : seed) * 2246822519) ^ 0x165667b1);
  const SEA_START = n - Math.round(n * base.SEA_FRAC);
  const pos = new Float32Array(n * 3);
  const role = new Float32Array(n);
  const warm = new Float32Array(n);
  const tier = new Float32Array(n);
  const anim = new Float32Array(n * 4);
  const aux = new Float32Array(n * 3);

  const N_BAND = Math.round(SEA_START * 0.72);
  const N_DUST = Math.round(SEA_START * 0.18);
  const N_LINK = SEA_START - N_BAND - N_DUST;
  let i = 0;

  /* ---- 1. 3 条闭合光带（含带内粒子 + 带外光晕） ---- */
  for (let k = 0; k < N_BAND; k++, i++) {
    const band = k % 3;
    const th = r() * Math.PI * 2;
    const c = bandCenter(th, band);
    const isAura = r() < 0.22;
    const tube = isAura ? 0.045 : (0.011 + 0.014 * r());
    const ox = (r() + r() - 1) * tube;
    const oy = (r() + r() - 1) * tube;
    const oz = (r() + r() - 1) * tube * 0.9;
    pos[i * 3] = c[0] + ox; pos[i * 3 + 1] = c[1] + oy; pos[i * 3 + 2] = c[2] + oz;
    role[i] = isAura ? 0.50 + 0.25 * r() : 0.22 + 0.16 * r();
    tier[i] = isAura ? T_FLOW : (r() < 0.42 ? T_CONTOUR : T_STRUCT);
    warm[i] = RIBBON_WARM[band] > 0 ? clamp(RIBBON_WARM[band] * (0.82 + 0.26 * r()), 0, 1) : 0;
    anim[i * 4] = th; anim[i * 4 + 1] = band; anim[i * 4 + 2] = RIBBON_BANDS[band]; anim[i * 4 + 3] = tube;
  }

  /* ---- 2. 带外浮尘（静态漂移，不参与环路重建：aAnim.z = -1） ---- */
  for (let k = 0; k < N_DUST; k++, i++) {
    const band = k % 3;
    const th = r() * Math.PI * 2;
    const c = bandCenter(th, band);
    const w = 0.04 + 0.10 * r();
    pos[i * 3] = c[0] + (r() - 0.5) * w * 1.8;
    pos[i * 3 + 1] = c[1] + (r() - 0.5) * w * 1.4;
    pos[i * 3 + 2] = c[2] + (r() - 0.5) * w * 1.6;
    role[i] = 0.55 + 0.28 * r();
    tier[i] = T_INNER;
    warm[i] = RIBBON_WARM[band] * 0.35;
    anim[i * 4] = r(); anim[i * 4 + 1] = band; anim[i * 4 + 2] = -1; anim[i * 4 + 3] = 0;
  }

  /* ---- 3. 星座连线：12 条短弧把相邻带连起来（静态细线粒子，aAnim.z=-1） ---- */
  for (let k = 0; k < N_LINK; k++, i++) {
    const j = k % RIBBON_LINKS;
    const th = (j / RIBBON_LINKS) * Math.PI * 2;
    const band = j % 2 ? 0 : 1;
    const c = bandCenter(th, band);
    const c2 = bandCenter(th + 0.10, band === 0 ? 1 : 2);
    const t = r();
    const sag = Math.sin(Math.PI * t);
    pos[i * 3] = c[0] + (c2[0] - c[0]) * t;
    pos[i * 3 + 1] = c[1] + (c2[1] - c[1]) * t - sag * 0.03;
    pos[i * 3 + 2] = c[2] + (c2[2] - c[2]) * t;
    role[i] = 0.20 + 0.16 * sag;
    tier[i] = T_STRUCT;
    warm[i] = 0.30 + 0.30 * sag;
    anim[i * 4] = r(); anim[i * 4 + 1] = band; anim[i * 4 + 2] = -1; anim[i * 4 + 3] = 0;
  }

  /* ---- 4. 环境星海 ---- */
  fillSea(pos, SEA_START, n);
  for (let k = SEA_START; k < n; k++) {
    role[k] = 0.05; tier[k] = T_SEA; warm[k] = 0;
    anim[k * 4] = r(); anim[k * 4 + 1] = 0; anim[k * 4 + 2] = -1; anim[k * 4 + 3] = 0;
  }

  /* ---- 5. 金色粒子：12 个带节点（在环路上随带流动）+ 沿金带 ---- */
  const nodeCnt = Math.round(gold.length * 0.50);
  for (let g = 0; g < gold.length; g++) {
    const idx = gold[g];
    if (g < nodeCnt) {
      const j = g % RIBBON_LINKS;
      const band = j % 3;
      const th = (j / RIBBON_LINKS) * Math.PI * 2 + 0.15;
      const c = bandCenter(th, band);
      const u = r() * 2 - 1, a = r() * Math.PI * 2, s = Math.sqrt(1 - u * u);
      const rr = Math.pow(r(), 0.62) * 0.030;
      pos[idx * 3] = c[0] + s * Math.cos(a) * rr;
      pos[idx * 3 + 1] = c[1] + u * rr;
      pos[idx * 3 + 2] = c[2] + s * Math.sin(a) * rr;
      role[idx] = 0.10; tier[idx] = T_NODE; warm[idx] = 0.92;
      anim[idx * 4] = th; anim[idx * 4 + 1] = band; anim[idx * 4 + 2] = RIBBON_BANDS[band]; anim[idx * 4 + 3] = 0.030;
    } else {
      const band = 1;
      const th = r() * Math.PI * 2;
      const c = bandCenter(th, band);
      pos[idx * 3] = c[0] + (r() - 0.5) * 0.02;
      pos[idx * 3 + 1] = c[1] + (r() - 0.5) * 0.02;
      pos[idx * 3 + 2] = c[2] + (r() - 0.5) * 0.02;
      role[idx] = 0.16; tier[idx] = T_NODE; warm[idx] = 0.86;
      anim[idx * 4] = th; anim[idx * 4 + 1] = band; anim[idx * 4 + 2] = RIBBON_BANDS[band]; anim[idx * 4 + 3] = 0.012;
    }
  }
  return { pos, role, warm, tier, anim, aux };
}

/* ================================================================ 插件对象 */
const RECIPE = {
  ring:   { arc: 0.54, swirl: 0.36, noise: 0.09, ySpread: 0.10, trail: 0.62, duration: 0.46, stagger: 0.50 },
  ribbon: { arc: 0.58, swirl: 0.42, noise: 0.11, ySpread: 0.12, trail: 0.62, duration: 0.48, stagger: 0.55 },
};

export const ring_ribbon = {
  id: "ring_ribbon",
  name: "环带",
  variants: ["ring", "ribbon"],

  resolveVariant(motion) {
    if (motion === "spin_to_ring") return "ring";
    if (motion === "speak_emphasize" || motion === "present_expand") return "ribbon";
    return "ring";
  },

  generate(count, seed, gold, variant) {
    const v = variant === "ribbon" ? "ribbon" : "ring";
    return v === "ribbon" ? buildRibbon(count, gold || [], seed) : buildRing(count, gold || [], seed);
  },

  generateTargets(count, seed, variant) {
    return this.generate(count, seed, [], variant).pos;
  },

  getMotionProfile(variant) {
    if (variant === "ribbon") {
      return { body: 0, core: 0, drift: 0.26, flow: 0.55, gain: 0.92, ripple: 0, spin: 0.0, breath: 0.25, calm: 0, flowGate: 0, goldK: 0.85, anim: 5 };
    }
    return { body: 0, core: 0, drift: 0.16, flow: 0.30, gain: 1.00, ripple: 0, spin: 0.0, breath: 0.20, calm: 0, flowGate: 0, goldK: 0.88, anim: 4 };
  },

  getFieldProfile(variant) {
    if (variant === "ribbon") {
      return { gravity: 0.20, swirl: 0.55, turbulence: 0.75, beatLift: 0.16, focal: [0, 0, 0] };
    }
    return { gravity: 0.35, swirl: 0.55, turbulence: 0.35, beatLift: 0.14, focal: [0, 0, 0] };
  },

  getVisualLayers(variant) {
    if (variant === "ribbon") {
      return [{ layer: "L2", kind: "ribbon_loop", params: { bands: RIBBON_BANDS.slice(), nodes: RIBBON_LINKS } }];
    }
    return [{ layer: "L2", kind: "orbit_ring", params: { orbits: RING_ORBITS.slice(), nodes: RING_NODES.length } }];
  },

  getMeasureProfile(variant) {
    if (variant === "ribbon") {
      return { kind: "ribbon", bands: RIBBON_BANDS.slice(), nodes: RIBBON_LINKS, closedLoop: true, flowSpeed: 0.50, excludeSea: true };
    }
    return { kind: "ring", orbits: RING_ORBITS.slice(), nodes: RING_NODES.length, centerEmptyRadius: 0.50, tiltRad: RING_TILT, excludeSea: true };
  },

  getTransitionRecipe(from, to, variant) {
    const v = variant === "ribbon" ? "ribbon" : "ring";
    const r = Object.assign({}, RECIPE[v]);
    if (typeof to === "string" && to.indexOf("ribbon") >= 0) r.duration = 0.50;
    return r;
  },
};
