/* ============================================================
 * 形态插件：stardust（星尘） — 顶层 ID 01
 *
 * R2.1 / 实现任务单第一版：独立性格 = 漂浮、聚散、呼吸、安静。
 *   - 无中心亮核、无轨道环、无旋臂（不是"能量核换皮"）；
 *   - 2–4 个松散聚团（实现 3 团），整体半径 0.5–1.1u；
 *   - 缓慢漂移 0.02–0.06 u/s；聚团周期 6–10s 聚散（8s）；整体呼吸 ±8%（7.5s）；
 *   - 低频闪烁；暖金只作零星星点，不成核。
 *   - anim 模式 1：aAux = 聚团中心；aPh = (相位, 漂移相位 xyz)。
 * ============================================================ */
import * as base from "./base.js";
const { clamp, rnd, fillSea } = base;

function mulberry32(a) {
  return function () {
    a |= 0;
    a = (a + 0x6D2B79F5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/* 3 个松散聚团（中心 + 半径） */
const CLUMPS = [
  { c: [-0.38, 0.22, 0.06], r: 0.34 },
  { c: [0.34, -0.12, 0.10], r: 0.36 },
  { c: [0.04, 0.36, -0.14], r: 0.30 },
];

function buildStardust(n, gold, seed) {
  const r = mulberry32(((seed == null ? 1 : seed) * 2246822519) ^ 0x27d4eb2f);
  const SEA_START = n - Math.round(n * base.SEA_FRAC);
  const pos = new Float32Array(n * 3);
  const role = new Float32Array(n);
  const warm = new Float32Array(n);
  const anim = new Float32Array(n * 4);
  const aux = new Float32Array(n * 3);
  let i = 0;

  for (; i < SEA_START; i++) {
    const cl = CLUMPS[i % CLUMPS.length];
    /* 团内高斯散布 + 少量外围散点（整体半径 0.5–1.1u） */
    const g1 = (r() + r() + r() + r() - 2.0) / 2.0;
    const g2 = (r() + r() + r() + r() - 2.0) / 2.0;
    const g3 = (r() + r() + r() + r() - 2.0) / 2.0;
    const halo = r() < 0.16 ? 1.0 + 0.42 * r() : 1.0;
    const x = cl.c[0] + g1 * cl.r * 1.06 * halo;
    const y = cl.c[1] + g2 * cl.r * 0.98 * halo;
    const z = cl.c[2] + g3 * cl.r * 1.02 * halo;
    pos[i * 3] = x; pos[i * 3 + 1] = y; pos[i * 3 + 2] = z;
    role[i] = 0.12 + 0.22 * r();
    warm[i] = 0;
    anim[i * 4] = r();                                 // 聚散相位（0..1）
    anim[i * 4 + 1] = r(); anim[i * 4 + 2] = r(); anim[i * 4 + 3] = r();
    aux[i * 3] = cl.c[0]; aux[i * 3 + 1] = cl.c[1]; aux[i * 3 + 2] = cl.c[2];
  }

  fillSea(pos, SEA_START, n);
  for (let k = SEA_START; k < n; k++) { role[k] = 0.05; warm[k] = 0; }

  /* 金色：零星星点落在聚团外缘，不形成中心亮核 */
  for (let k = 0; k < gold.length; k++) {
    const idx = gold[k];
    const cl = CLUMPS[k % CLUMPS.length];
    const a = r() * Math.PI * 2, u = r() * 2 - 1, s = Math.sqrt(1 - u * u);
    const rad = cl.r * (0.75 + 0.55 * r());
    pos[idx * 3] = cl.c[0] + s * Math.cos(a) * rad;
    pos[idx * 3 + 1] = cl.c[1] + u * rad * 0.9;
    pos[idx * 3 + 2] = cl.c[2] + s * Math.sin(a) * rad;
    role[idx] = 0.12;
    warm[idx] = 0;
    anim[idx * 4] = r();
    anim[idx * 4 + 1] = r(); anim[idx * 4 + 2] = r(); anim[idx * 4 + 3] = r();
    aux[idx * 3] = cl.c[0]; aux[idx * 3 + 1] = cl.c[1]; aux[idx * 3 + 2] = cl.c[2];
  }
  return { pos, role, warm, anim, aux };
}

const DEFAULT_RECIPE = { arc: 0.50, swirl: 0.34, noise: 0.09, ySpread: 0.10, trail: 0.62, duration: 0.42, stagger: 0.50 };

export const stardust = {
  id: "stardust",
  name: "星尘",
  variants: null,
  generate(count, seed, gold) { return buildStardust(count, gold || [], seed); },
  generateTargets(count, seed) { return buildStardust(count, [], seed).pos; },
  resolveVariant() { return null; },
  getMotionProfile() {
    return { body: 0, core: 0, drift: 1.00, flow: 0.55, gain: 1.00, ripple: 0, spin: 0.08, breath: 0.50, anim: 1 };
  },
  getFieldProfile() {
    return { gravity: 0.22, swirl: 0.55, turbulence: 0.55, beatLift: 0.18, focal: [0, 0, 0] };
  },
  getVisualLayers() {
    return [{ layer: "L2", kind: "drift_haze", params: { clumps: CLUMPS.length, radius: 0.90 } }];
  },
  getMeasureProfile() {
    return { kind: "stardust", clumps: CLUMPS.map((c) => ({ c: c.c.slice(), r: c.r })), radiusRange: [0.5, 1.1], gatherPeriodS: 8.0, breathPeriodS: 7.5 };
  },
  getTransitionRecipe() { return Object.assign({}, DEFAULT_RECIPE); },
};
