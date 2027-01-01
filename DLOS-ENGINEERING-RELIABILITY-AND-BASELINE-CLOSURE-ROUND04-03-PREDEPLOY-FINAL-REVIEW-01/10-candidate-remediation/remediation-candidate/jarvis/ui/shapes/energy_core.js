/* ============================================================
 * 形态插件：energy_core（能量核） — 顶层 ID 02
 *
 * R2.1 / V3 第一版：紧凑、锐利、向心、强能量。
 *   - 外径 ≤ 0.22u（旋臂设计外缘 0.092u，可见几何并集外径实测 ≈ 0.21u；星海为共用环境层，不计入形态外径）；
 *   - 白热内核 r ≤ 0.055u（warm≈1 → 白热暖金）+ 暖金核壳（r 0.040–0.072）；
 *   - 3 条紧密对数旋臂（r 0.046–0.092，紧缠绕 ~0.85 圈）：旋臂根暖金、外段冷青；
 *   - 向心流入（anim 模式 2）：径向周期收缩 + 高速整体旋转；中心不闪（无时间抖动）；
 *   - 金色粒子集中在核 / 核壳 / 旋臂根部。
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

const R_CORE = 0.044;     // 白热内核半径（≤0.06）
const R_SHELL = 0.064;    // 暖金核壳外缘
const R_IN = 0.062;       // 旋臂内端（从暖金壳外缘伸出）
const R_OUT = 0.092;      // 旋臂设计外缘（可见几何并集外径实测 ≈ 0.21u ≤ 0.22）
const ARMS = 3;

function mulberry32(a) {
  return function () {
    a |= 0;
    a = (a + 0x6D2B79F5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function buildCore(n, gold, seed) {
  const r = mulberry32(((seed == null ? 1 : seed) * 3266489917) ^ 0x1b873593);
  const SEA_START = n - Math.round(n * base.SEA_FRAC);
  const pos = new Float32Array(n * 3);
  const role = new Float32Array(n);
  const warm = new Float32Array(n);
  const tier = new Float32Array(n);
  const anim = new Float32Array(n * 4);
  const aux = new Float32Array(n * 3);

  const N_CORE = Math.round(SEA_START * 0.080);
  const N_SHELL = Math.round(SEA_START * 0.200);
  const N_ARM = Math.round(SEA_START * 0.720);
  let i = 0;

  const put = (x, y, z, rl, tr, wm, ph, rn) => {
    pos[i * 3] = x; pos[i * 3 + 1] = y; pos[i * 3 + 2] = z;
    role[i] = rl; tier[i] = tr; warm[i] = wm || 0;
    anim[i * 4] = ph; anim[i * 4 + 1] = rn; anim[i * 4 + 2] = 0; anim[i * 4 + 3] = 0;
    i++;
  };

  /* ---- 1. 白热内核：r ≤ 0.050，密、锐、稳（无随机闪烁） ---- */
  for (let k = 0; k < N_CORE; k++) {
    const u = r() * 2 - 1, a = r() * Math.PI * 2, s = Math.sqrt(Math.max(0, 1 - u * u));
    const rad = Math.pow(r(), 1.30) * R_CORE;
    const x = s * Math.cos(a) * rad, y = u * rad, z = s * Math.sin(a) * rad;
    const rn = rad / R_OUT;
    put(x, y, z, 0.12, r() < 0.30 ? T_NODE : T_INNER, 0.96 + 0.04 * r(), r(), rn);
  }

  /* ---- 2. 暖金核壳：r 0.040–0.072 薄壳（略扁），与内核衔接 ---- */
  for (let k = 0; k < N_SHELL; k++) {
    const u = r() * 2 - 1, a = r() * Math.PI * 2, s = Math.sqrt(Math.max(0, 1 - u * u));
    const rad = 0.030 + Math.pow(r(), 0.80) * (R_SHELL - 0.030);
    const x = s * Math.cos(a) * rad, y = u * rad, z = s * Math.sin(a) * rad * 0.58;
    const rn = rad / R_OUT;
    put(x, y, z, 0.14, r() < 0.22 ? T_CONTOUR : T_INNER, 0.60 + 0.14 * (1 - (rad - 0.030) / 0.034), r(), rn);
  }

  /* ---- 3. 3 条紧密旋臂：对数螺旋，r 0.046–0.092，紧缠绕 ~0.85 圈；根暖金 → 外段冷青 ---- */
  for (let k = 0; k < N_ARM; k++) {
    const arm = k % ARMS;
    const t = Math.pow(r(), 0.90);
    const rad = R_IN + t * (R_OUT - R_IN);
    const twist = 5.4 * Math.log(rad / R_IN);
    const ang = arm * (Math.PI * 2 / ARMS) + twist + 0.05 * Math.sin(t * 7 + arm);
    const thick = 0.0016 + 0.0030 * t;
    const g1 = (r() + r() + r()) / 1.5 - 1, g2 = (r() + r() + r()) / 1.5 - 1, g3 = r() * 2 - 1;
    /* 旋臂位于 x-y 平面（正面可见 3 条旋臂），z 为厚度方向 */
    const x = Math.cos(ang) * rad + g1 * thick;
    const y = Math.sin(ang) * rad * 0.96 + g2 * thick * 0.55 + 0.004 * Math.sin(ang * 2 + arm);
    const z = g3 * thick * 0.90 + 0.006 * Math.sin(ang * 2 + arm);
    const rn = rad / R_OUT;
    const wm = Math.max(0, 0.55 - 2.20 * t);
    put(x, y, z, 0.17 + 0.20 * t, r() < 0.18 ? T_CONTOUR : (r() < 0.62 ? T_STRUCT : T_INNER), wm, r(), rn);
  }

  /* ---- 3b. 补足主体预算（避免取整留空） ---- */
  for (let k = 0; i < SEA_START; k++) {
    const arm = k % ARMS;
    const rad = R_IN + r() * (R_OUT - 0.004 - R_IN);
    const ang = arm * (Math.PI * 2 / ARMS) + 5.4 * Math.log(rad / R_IN) + r() * 0.12;
    const tt = (rad - R_IN) / (R_OUT - R_IN);
    put(Math.cos(ang) * rad, Math.sin(ang) * rad * 0.96, (r() - 0.5) * 0.006, 0.18,
        r() < 0.45 ? T_CONTOUR : T_STRUCT, Math.max(0, 0.55 - 2.2 * tt), r(), rad / R_OUT);
  }

  /* ---- 4. 环境星海 ---- */
  fillSea(pos, SEA_START, n);
  for (let k = SEA_START; k < n; k++) {
    role[k] = 0.05; tier[k] = T_SEA; warm[k] = 0;
    anim[k * 4] = r(); anim[k * 4 + 1] = 1; anim[k * 4 + 2] = 0; anim[k * 4 + 3] = 0;
  }

  /* ---- 5. 金色粒子：核 30% / 核壳 32% / 旋臂根 38%（不散到外缘） ---- */
  for (let g = 0; g < gold.length; g++) {
    const idx = gold[g];
    const roll = r();
    let x, y, z, rn, wm;
    if (roll < 0.30) {
      const u = r() * 2 - 1, a = r() * Math.PI * 2, s = Math.sqrt(1 - u * u);
      const rad = Math.pow(r(), 0.70) * R_CORE * 0.95;
      x = s * Math.cos(a) * rad; y = u * rad; z = s * Math.sin(a) * rad;
      rn = rad / R_OUT; wm = 1.0;
    } else if (roll < 0.62) {
      const u = r() * 2 - 1, a = r() * Math.PI * 2, s = Math.sqrt(1 - u * u);
      const rad = 0.032 + r() * (R_SHELL - 0.032);
      x = s * Math.cos(a) * rad; y = u * rad; z = s * Math.sin(a) * rad * 0.58;
      rn = rad / R_OUT; wm = 0.80;
    } else {
      const arm = Math.floor(r() * ARMS);
      const rad = 0.062 + r() * (0.070 - 0.062);
      const ang = arm * (Math.PI * 2 / ARMS) + 5.4 * Math.log(rad / R_IN);
      x = Math.cos(ang) * rad; y = Math.sin(ang) * rad * 0.96; z = (r() - 0.5) * 0.005;
      rn = rad / R_OUT; wm = 0.62;
    }
    pos[idx * 3] = x; pos[idx * 3 + 1] = y; pos[idx * 3 + 2] = z;
    role[idx] = wm === 0.62 ? 0.19 : 0.12; tier[idx] = T_NODE; warm[idx] = wm;
    anim[idx * 4] = r(); anim[idx * 4 + 1] = rn; anim[idx * 4 + 2] = 0; anim[idx * 4 + 3] = 0;
  }
  return { pos, role, warm, tier, anim, aux };
}

export const energy_core = {
  id: "energy_core",
  name: "能量核",
  variants: null,
  generate(count, seed, gold) { return buildCore(count, gold || [], seed); },
  generateTargets(count, seed) { return buildCore(count, [], seed).pos; },
  resolveVariant() { return null; },
  getMotionProfile() {
    return { body: 0, core: 1, drift: 0.10, flow: 0.35, gain: 0.55, ripple: 0, spin: 0.0, breath: 0.0, calm: 1, flowGate: 0, goldK: 0.38, anim: 2 };
  },
  getFieldProfile() {
    return { gravity: 0.95, swirl: 0.85, turbulence: 0.30, beatLift: 0.10, focal: [0, 0, 0] };
  },
  getVisualLayers() {
    return [{ layer: "L2", kind: "core_shell", params: { radius: R_SHELL, arms: ARMS } }];
  },
  getMeasureProfile() {
    return {
      kind: "energy_core", coreRadius: R_CORE, shellRadius: R_SHELL, outerRadius: R_OUT,
      outerDiameter: R_OUT * 2, arms: ARMS, excludeSea: true,
    };
  },
  getTransitionRecipe() {
    return { arc: 0.34, swirl: 0.22, noise: 0.06, ySpread: 0.05, trail: 0.60, duration: 0.38, stagger: 0.45 };
  },
};
