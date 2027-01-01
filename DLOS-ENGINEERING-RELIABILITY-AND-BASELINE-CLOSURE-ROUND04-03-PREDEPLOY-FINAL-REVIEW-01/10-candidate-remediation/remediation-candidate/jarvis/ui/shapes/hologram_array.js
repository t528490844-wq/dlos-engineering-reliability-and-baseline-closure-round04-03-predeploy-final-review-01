/* ============================================================
 * 形态插件：hologram_array（全息阵列） — 顶层 ID 06
 *
 * R2.1 / V3 第一版：智能、信息、悬浮、空间交互。
 *   - 2 层 3D 弧形卡片阵列：后排 4 张（z 0.37–0.43，小 0.24×0.18）
 *     + 前排 3 张（z 1.03–1.08，大 0.30×0.21）；前后深度差 ≥ 0.60u（≥0.50），
 *     尺寸差 1.25×（≥15%）；7 张卡片 id 齐全；
 *   - ≥ 7 条能量连接线：14 条（7 卡 × 2 锚点，L2 折线 + 粒子光线）；
 *   - 粒子只负责卡片边框 / 连接光线 / 核心光丝 / 浮尘；文字由 L4 DOM 卡片承担；
 *   - anim 模式 6：卡片轻微悬浮/倾斜呼吸 + 扫描高亮在卡片间传递。
 * 只返回纯数据；不接触 renderer / DOM / THREE。
 * ============================================================ */
import * as base from "./base.js";
const { clamp, fillSea, inBall } = base;

const T_CONTOUR = 1;
const T_STRUCT = 2;
const T_INNER = 3;
const T_NODE = 4;
const T_FLOW = 5;
const T_SEA = 6;

const SEA_FRAC_H = 0.34;
const CORE = [-0.405, 0.02, 0.06];
const X0 = -0.405;                      // 阵列整体左移：避开右侧固定汇报面板，7 卡全部落在可读区域

/* 两层弧形卡片布局（弧形围绕 CORE，前后两排）：
   layer "back"  rad 0.44（z≈0.37–0.43），w 0.24 h 0.18；
   layer "front" rad 1.08（z≈1.03–1.08），w 0.28 h 0.17。 */
const LAYOUT = [
  { id: "report",   layer: "front", ang: -17, rad: 1.08, y:  0.20, w: 0.30, h: 0.21, tone: "warm" },
  { id: "model",    layer: "front", ang:   0, rad: 1.08, y: -0.18, w: 0.30, h: 0.21, tone: "warm" },
  { id: "security", layer: "front", ang:  17, rad: 1.08, y:  0.16, w: 0.30, h: 0.21, tone: "cool" },
  { id: "memory",   layer: "back",  ang: -34, rad: 0.44, y:  0.26, w: 0.24, h: 0.18, tone: "cool" },
  { id: "tasks",    layer: "back",  ang: -11, rad: 0.44, y:  0.02, w: 0.24, h: 0.18, tone: "cool" },
  { id: "system",   layer: "back",  ang:  24, rad: 0.44, y: -0.36, w: 0.24, h: 0.18, tone: "cool" },
  { id: "voice",    layer: "back",  ang:  33, rad: 0.44, y: -0.06, w: 0.24, h: 0.18, tone: "cool" },
];

function buildCards() {
  const cards = [];
  for (const L of LAYOUT) {
    const a = L.ang * Math.PI / 180;
    const x = X0 + Math.sin(a) * L.rad;
    const z = Math.cos(a) * L.rad;
    const yaw = a * 0.62;                      // 卡片内收朝向弧心
    const rx = Math.cos(yaw), rz = -Math.sin(yaw);
    const c = [x, L.y, z];
    const al = [c[0] - rx * L.w * 0.34, c[1] - L.h * 0.50, c[2] - rz * L.w * 0.34];
    const ar = [c[0] + rx * L.w * 0.34, c[1] - L.h * 0.50, c[2] + rz * L.w * 0.34];
    cards.push({
      id: L.id, layer: L.layer, tone: L.tone,
      x: c[0], y: c[1], z: c[2], w: L.w, h: L.h,
      right: [rx, 0, rz],
      anchors: [al, ar],
    });
  }
  return cards;
}

function bezier(p0, p1, p2, t) {
  const u = 1 - t;
  return [
    u * u * p0[0] + 2 * u * t * p1[0] + t * t * p2[0],
    u * u * p0[1] + 2 * u * t * p1[1] + t * t * p2[1],
    u * u * p0[2] + 2 * u * t * p1[2] + t * t * p2[2],
  ];
}

function rayCtrl(anchor) {
  return [
    (CORE[0] + anchor[0]) * 0.5,
    Math.min(CORE[1], anchor[1]) * 0.5 - 0.05,
    (CORE[2] + anchor[2]) * 0.5 + 0.10,
  ];
}

function mulberry32(a) {
  return function () {
    a |= 0;
    a = (a + 0x6D2B79F5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function buildHologramArray(n, gold, seed) {
  const r = mulberry32(((seed == null ? 1 : seed) * 374761393) ^ 0x2545f491);
  const SEA_START = n - Math.round(n * SEA_FRAC_H);
  const pos = new Float32Array(n * 3);
  const role = new Float32Array(n);
  const warm = new Float32Array(n);
  const tier = new Float32Array(n);
  const anim = new Float32Array(n * 4);
  const aux = new Float32Array(n * 3);
  const cards = buildCards();
  const NC = cards.length;

  const BORDER = Math.round(SEA_START * 0.44);
  const RAYS = Math.round(SEA_START * 0.20);
  const CORE_P = Math.round(SEA_START * 0.12);
  const DUST = SEA_START - BORDER - RAYS - CORE_P;
  let i = 0;

  const put = (x, y, z, rl, tr, wm, ph, ly) => {
    pos[i * 3] = x; pos[i * 3 + 1] = y; pos[i * 3 + 2] = z;
    role[i] = rl; tier[i] = tr; warm[i] = wm || 0;
    anim[i * 4] = ph; anim[i * 4 + 1] = ly; anim[i * 4 + 2] = 0; anim[i * 4 + 3] = 0;
    i++;
  };

  /* ---- 1. 卡片边框：四边 + 角标 ---- */
  for (let k = 0; k < BORDER; k++) {
    const cd = cards[Math.floor(r() * NC)];
    const edge = Math.floor(r() * 4);
    let t = r();
    if (r() < 0.30) t = r() < 0.5 ? r() * 0.10 : 1 - r() * 0.10;
    let uu, vv;
    if (edge === 0) { uu = (t - 0.5) * cd.w; vv = cd.h * 0.5; }
    else if (edge === 1) { uu = (t - 0.5) * cd.w; vv = -cd.h * 0.5; }
    else if (edge === 2) { uu = -cd.w * 0.5; vv = (t - 0.5) * cd.h; }
    else { uu = cd.w * 0.5; vv = (t - 0.5) * cd.h; }
    const jit = 0.0018;
    const corner = Math.abs(t - 0.5) > 0.43;
    put(cd.x + cd.right[0] * uu + (r() - 0.5) * jit,
        cd.y + vv + (r() - 0.5) * jit,
        cd.z + cd.right[2] * uu + (r() - 0.5) * jit,
        0.10 + r() * 0.05, r() < 0.58 ? T_CONTOUR : T_STRUCT,
        corner ? 0.42 : 0.20 + 0.10 * r(), r(), cd.layer === "front" ? 1 : 0);
  }

  /* ---- 2. 连接光线：核心 → 每张卡片下缘两个锚点 ---- */
  for (let k = 0; k < RAYS; k++) {
    const cd = cards[Math.floor(r() * NC)];
    const anchor = cd.anchors[Math.floor(r() * 2)];
    const ctrl = rayCtrl(anchor);
    const t = Math.pow(r(), 0.85);
    const p = bezier(CORE, ctrl, anchor, t);
    const j = 0.0032 * (0.4 + t);
    put(p[0] + (r() - 0.5) * j, p[1] + (r() - 0.5) * j, p[2] + (r() - 0.5) * j,
        0.22 + 0.08 * t, r() < 0.45 ? T_CONTOUR : T_STRUCT,
        0.10 + 0.26 * t, r(), cd.layer === "front" ? 1 : 0);
  }

  /* ---- 3. 核心光丝：6 股短螺旋 ---- */
  for (let k0 = 0; k0 < CORE_P; k0++) {
    const k = k0 % 6;
    const s = r();
    const ang = s * 2.8 + k * (Math.PI * 2 / 6) + 0.3;
    const rad = 0.036 + 0.052 * Math.sin(Math.PI * s) + 0.012 * Math.sin(s * 7 + k);
    const y = -0.10 + s * 0.20 + 0.022 * Math.sin(s * 5 + k * 1.3);
    put(CORE[0] + Math.cos(ang) * rad, CORE[1] + y, CORE[2] + Math.sin(ang) * rad * 0.8,
        0.08, r() < 0.5 ? T_CONTOUR : T_STRUCT, 0.55 + 0.30 * Math.sin(Math.PI * s), r(), 0);
  }

  /* ---- 4. 浮尘：阵列空间微尘 ---- */
  for (let k = 0; k < DUST; k++) {
    const a = (-56 + r() * 86) * Math.PI / 180;
    const rad = 0.48 + Math.pow(r(), 0.7) * 0.72;
    put(Math.sin(a) * rad, -0.56 + r() * 1.18, Math.cos(a) * rad,
        0.62 + r() * 0.26, T_FLOW, r() < 0.08 ? 0.30 : 0, r(), 0);
  }

  /* ---- 5. 星海 ---- */
  fillSea(pos, SEA_START, n);
  for (let k = SEA_START; k < n; k++) {
    role[k] = 0.05; tier[k] = T_SEA; warm[k] = 0;
    anim[k * 4] = r(); anim[k * 4 + 1] = 0; anim[k * 4 + 2] = 0; anim[k * 4 + 3] = 0;
  }

  /* ---- 6. 金色节点：卡片角点 / 光线锚点 / 核心 ---- */
  for (let g = 0; g < gold.length; g++) {
    const idx = gold[g];
    const roll = r();
    let q, ph = r(), ly = 0;
    if (roll < 0.56) {
      const cd = cards[g % NC];
      const su = (g & 1) ? 1 : -1;
      const sv = ((g >> 1) & 1) ? 1 : -1;
      q = inBall(cd.x + cd.right[0] * su * cd.w * 0.5, cd.y + sv * cd.h * 0.5,
                 cd.z + cd.right[2] * su * cd.w * 0.5, 0.012);
      role[idx] = 0.10; warm[idx] = 0.90; ly = cd.layer === "front" ? 1 : 0;
    } else if (roll < 0.80) {
      const cd = cards[(g + 3) % NC];
      const a = cd.anchors[g & 1];
      q = inBall(a[0], a[1], a[2], 0.014);
      role[idx] = 0.14; warm[idx] = 0.80; ly = cd.layer === "front" ? 1 : 0;
    } else {
      q = inBall(CORE[0], CORE[1], CORE[2], 0.044);
      role[idx] = 0.10; warm[idx] = 0.95; ly = 0;
    }
    pos[idx * 3] = q[0]; pos[idx * 3 + 1] = q[1]; pos[idx * 3 + 2] = q[2];
    tier[idx] = T_NODE;
    anim[idx * 4] = ph; anim[idx * 4 + 1] = ly; anim[idx * 4 + 2] = 0; anim[idx * 4 + 3] = 0;
  }
  return { pos, role, warm, tier, anim, aux, cards };
}

function circuitLines(cards) {
  const lines = [];
  for (const cd of cards) {
    for (const a of cd.anchors) {
      const ctrl = rayCtrl(a);
      const pts = [];
      for (let j = 0; j <= 7; j++) pts.push(bezier(CORE, ctrl, a, j / 7));
      lines.push({ pts, warm: 0.15, flow: 1.6 });
    }
  }
  return lines;
}

function cardData(cards) {
  return cards.map((cd) => ({
    id: cd.id, layer: cd.layer, tone: cd.tone,
    x: +cd.x.toFixed(4), y: +cd.y.toFixed(4), z: +cd.z.toFixed(4),
    w: cd.w, h: cd.h,
    right: [+cd.right[0].toFixed(4), 0, +cd.right[2].toFixed(4)],
    anchor: cd.anchors[0].map((v) => +v.toFixed(4)),
  }));
}

export const hologram_array = {
  id: "hologram_array",
  name: "全息阵列",
  variants: null,

  generate(count, seed, gold) {
    const r = buildHologramArray(count, gold || [], seed);
    return { pos: r.pos, role: r.role, warm: r.warm, tier: r.tier, anim: r.anim, aux: r.aux };
  },
  generateTargets(count, seed) { return buildHologramArray(count, [], seed).pos; },
  resolveVariant() { return null; },

  getMotionProfile() {
    return { body: 0, core: 0, drift: 0.18, flow: 0.50, gain: 0.94, ripple: 0, spin: 0.0, breath: 0.25, calm: 0, flowGate: 0, goldK: 0.86, anim: 6 };
  },
  getFieldProfile() {
    return { gravity: 0.15, swirl: 0.25, turbulence: 0.45, beatLift: 0.12, focal: [0, 0.10, 0.50] };
  },
  getVisualLayers() {
    const cards = buildCards();
    return [
      { layer: "L4", kind: "holo_card", params: { count: cards.length, cards: cardData(cards), core: CORE.slice(),
        layers: [{ id: "back", zRange: [0.36, 0.44], cardSize: [0.24, 0.18], count: 4 },
                 { id: "front", zRange: [1.02, 1.09], cardSize: [0.30, 0.21], count: 3 }] } },
      { layer: "L2", kind: "circuit_lines", params: { lines: circuitLines(cards), nodes: cards.length * 2 } },
    ];
  },
  getMeasureProfile() {
    const cards = buildCards();
    const back = cards.filter((c) => c.layer === "back");
    const front = cards.filter((c) => c.layer === "front");
    const zminB = Math.min.apply(null, back.map((c) => c.z));
    const zmaxB = Math.max.apply(null, back.map((c) => c.z));
    const zminF = Math.min.apply(null, front.map((c) => c.z));
    const zmaxF = Math.max.apply(null, front.map((c) => c.z));
    return {
      kind: "hologram_array", cards: cardData(cards), links: cards.length * 2,
      layers: [
        { id: "back", zRange: [zminB, zmaxB], size: [0.24, 0.18], count: back.length },
        { id: "front", zRange: [zminF, zmaxF], size: [0.30, 0.21], count: front.length },
      ],
      minDepthGap: +(zminF - zmaxB).toFixed(4),
      sizeRatio: +(0.30 / 0.24).toFixed(4),
      heightRatio: +(0.21 / 0.18).toFixed(4),
      excludeSea: true,
    };
  },
  getTransitionRecipe() {
    return { arc: 0.30, swirl: 0.20, noise: 0.07, ySpread: 0.06, trail: 0.60, duration: 0.44, stagger: 0.50 };
  },
};
