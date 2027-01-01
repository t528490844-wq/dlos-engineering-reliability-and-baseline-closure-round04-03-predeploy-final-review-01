/* ============================================================
 * 形态插件：nebula（星云） — 顶层 ID 04
 *
 * R2.1 / V3 第一版：扩散、旋臂、深空感。
 *   - 5 条主旋臂 + 细丝缕；外径 ≥ 0.60u（实测主体外径 ~1.84u）；
 *   - 弱中心：中心 r < 0.14 几乎留空（仅极稀疏暗丝），中心亮度 ≤ 0.8× 旋臂峰；
 *   - 无白热核、无向心坍缩；金色粒子只沿旋臂分布；
 *   - anim 模式 3：差速慢转（内快外慢）+ 缓慢扩散呼吸。
 * 只返回纯数据；不接触 renderer / DOM / THREE。
 * ============================================================ */
import * as base from "./base.js";
const { clamp, smoothstep, fillSea } = base;

const T_CONTOUR = 1;
const T_STRUCT = 2;
const T_INNER = 3;
const T_NODE = 4;
const T_FLOW = 5;
const T_SEA = 6;

const ARMS = 5;
const R_IN = 0.16;
const R_OUT = 0.92;

function mulberry32(a) {
  return function () {
    a |= 0;
    a = (a + 0x6D2B79F5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function buildNebula(n, gold, seed) {
  const r = mulberry32(((seed == null ? 1 : seed) * 1597334677) ^ 0x85ebca6b);
  const SEA_START = n - Math.round(n * base.SEA_FRAC);
  const pos = new Float32Array(n * 3);
  const role = new Float32Array(n);
  const warm = new Float32Array(n);
  const tier = new Float32Array(n);
  const anim = new Float32Array(n * 4);
  const aux = new Float32Array(n * 3);

  const N_ARM = Math.round(SEA_START * 0.70);
  const N_FIL = Math.round(SEA_START * 0.22);
  let i = 0;

  const put = (x, y, z, rl, tr, wm, ph, rn, aux0) => {
    pos[i * 3] = x; pos[i * 3 + 1] = y; pos[i * 3 + 2] = z;
    role[i] = rl; tier[i] = tr; warm[i] = wm || 0;
    anim[i * 4] = ph; anim[i * 4 + 1] = rn; anim[i * 4 + 2] = 0; anim[i * 4 + 3] = 0;
    aux[i * 3] = aux0 || 0; aux[i * 3 + 1] = 0; aux[i * 3 + 2] = 0;
    i++;
  };

  /* ---- 1. 5 条主旋臂：对数螺旋，r 0.16 → 0.92；外缘变宽变淡 ---- */
  for (let k = 0; k < N_ARM; k++) {
    const arm = k % ARMS;
    const t = Math.pow(r(), 0.72);
    const rad = R_IN + t * (R_OUT - R_IN);
    const twist = 1.55 * Math.log(rad / R_IN);
    const ang = arm * (Math.PI * 2 / ARMS) + twist + 0.10 * Math.sin(t * 6 + arm * 1.3);
    const width = 0.018 + 0.070 * t;
    const g1 = (r() + r() + r() - 1.5) / 1.5;
    const g2 = (r() + r() + r() - 1.5) / 1.5;
    const g3 = (r() + r() + r() - 1.5) / 1.5;
    const ca = Math.cos(ang), sa = Math.sin(ang);
    const rr = rad + g1 * width;
    const x = ca * rr - sa * g2 * width * 0.7;
    const y = (sa * rr + ca * g2 * width * 0.7) * 0.84;
    const z = g3 * width * 0.55 + 0.05 * Math.sin(ang * 2.0 + arm);
    const rn = rad / R_OUT;
    /* 臂上密度越靠内越弱（弱中心）；金色仅沿臂中段零星 */
    const wm = (t > 0.30 && r() < 0.10) ? 0.35 + 0.35 * r() : 0;
    put(x, y, z, 0.12 + 0.34 * t, r() < 0.30 ? T_CONTOUR : (r() < 0.86 ? T_STRUCT : T_INNER),
        wm, r(), rn, arm);
  }

  /* ---- 2. 细丝缕：沿旋臂的细长偏移股 + 臂间桥接（暗、细、稀疏） ---- */
  for (let k = 0; k < N_FIL; k++) {
    const arm = k % ARMS;
    const t = Math.pow(r(), 0.80);
    const rad = R_IN * 0.9 + t * (R_OUT * 0.96 - R_IN * 0.9);
    const twist = 1.55 * Math.log(Math.max(0.08, rad) / R_IN);
    const sub = (k % 3) * 0.42 - 0.42;
    const ang = arm * (Math.PI * 2 / ARMS) + twist + sub * 0.55 + 0.16 * Math.sin(t * 11 + k);
    const off = (r() - 0.5) * (0.012 + 0.03 * t);
    const x = Math.cos(ang) * (rad + off);
    const y = Math.sin(ang) * (rad + off) * 0.84;
    const z = (r() - 0.5) * (0.02 + 0.05 * t);
    const rn = rad / R_OUT;
    put(x, y, z, 0.20 + 0.30 * t, T_INNER, 0, r(), rn, arm);
  }

  /* ---- 2b. 补足主体预算（避免取整留空） ---- */
  for (let k = 0; i < SEA_START; k++) {
    const arm = k % ARMS;
    const rad = 0.30 + r() * 0.55;
    const ang = arm * (Math.PI * 2 / ARMS) + 1.55 * Math.log(rad / R_IN) + (r() - 0.5) * 0.3;
    put(Math.cos(ang) * rad, Math.sin(ang) * rad * 0.84, (r() - 0.5) * 0.06, 0.24, T_INNER, 0, r(), rad / R_OUT, arm);
  }

  /* ---- 3. 环境星海 ---- */
  fillSea(pos, SEA_START, n);
  for (let k = SEA_START; k < n; k++) {
    role[k] = 0.05; tier[k] = T_SEA; warm[k] = 0;
    anim[k * 4] = r(); anim[k * 4 + 1] = 1; anim[k * 4 + 2] = 0; anim[k * 4 + 3] = 0;
  }

  /* ---- 4. 金色粒子：只沿旋臂中段（r 0.32–0.86），中心绝不出现 ---- */
  for (let g = 0; g < gold.length; g++) {
    const idx = gold[g];
    const arm = Math.floor(r() * ARMS);
    const rad = 0.34 + r() * 0.50;
    const twist = 1.55 * Math.log(rad / R_IN);
    const ang = arm * (Math.PI * 2 / ARMS) + twist + (r() - 0.5) * 0.12;
    const off = (r() - 0.5) * 0.05;
    pos[idx * 3] = Math.cos(ang) * (rad + off);
    pos[idx * 3 + 1] = Math.sin(ang) * (rad + off) * 0.84;
    pos[idx * 3 + 2] = (r() - 0.5) * 0.05;
    role[idx] = 0.18; tier[idx] = T_NODE; warm[idx] = 0.62 + 0.25 * r();
    anim[idx * 4] = r(); anim[idx * 4 + 1] = rad / R_OUT; anim[idx * 4 + 2] = 0; anim[idx * 4 + 3] = 0;
    aux[idx * 3] = arm;
  }
  return { pos, role, warm, tier, anim, aux };
}

export const nebula = {
  id: "nebula",
  name: "星云",
  variants: null,
  generate(count, seed, gold) { return buildNebula(count, gold || [], seed); },
  generateTargets(count, seed) { return buildNebula(count, [], seed).pos; },
  resolveVariant() { return null; },
  getMotionProfile() {
    return { body: 0, core: 0, drift: 0.34, flow: 0.72, gain: 0.92, ripple: 0, spin: 0.0, breath: 0.30, calm: 0, flowGate: 0, goldK: 0.75, anim: 3 };
  },
  getFieldProfile() {
    return { gravity: 0.10, swirl: 0.65, turbulence: 0.95, beatLift: 0.10, focal: [0, 0, 0] };
  },
  getVisualLayers() {
    return [{ layer: "L2", kind: "nebula_filaments", params: { arms: ARMS, outerRadius: R_OUT } }];
  },
  getMeasureProfile() {
    return { kind: "nebula", arms: ARMS, innerRadius: R_IN, outerRadius: R_OUT, outerDiameter: R_OUT * 2, centerHoleRadius: 0.14, excludeSea: true };
  },
  getTransitionRecipe() {
    return { arc: 0.48, swirl: 0.36, noise: 0.10, ySpread: 0.10, trail: 0.62, duration: 0.46, stagger: 0.50 };
  },
};
