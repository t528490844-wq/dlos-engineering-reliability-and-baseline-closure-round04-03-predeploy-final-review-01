/* ============================================================================
 * Echo —— 数字生命粒子场（Three.js r160 + EffectComposer 后处理）
 *
 *   RenderPass → AfterimagePass（拖影） → UnrealBloomPass（辉光） → 屏幕
 *
 * v0.34 架构：四维解耦 + 两槽 Morph
 *   State  （DORMANT/AWAKENING/LISTENING/THINKING/SPEAKING/PRESENTATION/MORPHING/ALERT）
 *   Form   （idle 星尘 / core 能量核 / humanoid 半身+瀑布 / nebula 星云 / ring 星环 / ribbon 光带）
 *   Theme  （deep_ocean 冷青 + 暖金点睛）
 *   Autonomy（AUTO 自主 / DIRECT 用户指定 / PRESENTATION 仪式）
 *
 *   State 决定"正在做什么"（动效/辉光/透明度/行波），Form 决定"以什么形态呈现"，
 *   Theme 决定"用什么材质颜色"，Autonomy 决定"谁选了形态"。四者互不焊死：
 *   SPEAKING 可以是人形，也可以是星云 —— 状态不再等于形态。
 *
 * 形态切换：两槽交叉（aA 当前 / aB 目标 / uMorph 进度）。切换时把当前插值位置
 * 固化进 aA，再把新形态写进 aB，进度归零收敛；中途打断就是从当前插值位置
 * 重新出发。GPU 只维护两套位置，形态数量不受槽数限制 —— 加星云/星环不再
 * 需要改着色器。过渡期用 sin(π·uMorph) 驱动弧线旋转 + 噪声湍流，不是直线平移。
 *
 * 金色：粒子身份里约 4% 是"暖金粒子"（aGold=1），各形态里集中到点睛位置
 * （人形：头心/胸心/肩肘腕关节簇；能量核：白热内核；星环：环上节点；
 * 星云：亮核）。冷青/电光蓝白做主体，暖金克制点睛。
 * ==========================================================================*/

import * as THREE from "three";
import { EffectComposer } from "./vendor/three/examples/jsm/postprocessing/EffectComposer.js";
import { RenderPass } from "./vendor/three/examples/jsm/postprocessing/RenderPass.js";
import { UnrealBloomPass } from "./vendor/three/examples/jsm/postprocessing/UnrealBloomPass.js";
import { AfterimagePass } from "./vendor/three/examples/jsm/postprocessing/AfterimagePass.js";

(function () {
  "use strict";

  const canvas = document.getElementById("orb");
  if (!canvas) return;

  /* 没有 WebGL2 就直接退出，并让 CSS 的 .no-gl 兜底。不要抛异常。 */
  const gl2 = (() => {
    try { return !!document.createElement("canvas").getContext("webgl2"); }
    catch (e) { return false; }
  })();
  if (!gl2) {
    const w = document.getElementById("orbWrap");
    if (w) w.classList.add("no-gl");
    console.warn("[Echo] 没有 WebGL2，退回 CSS 辉光");
    return;
  }

  const LOW = /[?&]eq=low/.test(location.search);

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

  /* ====================================================== 形态生成（CPU）
     六个形态：idle / core / humanoid / nebula / ring / ribbon。
     每个形态只用 [0, SEA_START) 做主体，[SEA_START, n) 是星海（确定性位置，
     所有形态共用 —— 形态切换时星海原地不动）。
     金色粒子（约 4% 身份）在每个形态里被重新分配到该形态的"点睛位置"。 */

  const SEA_FRAC = 0.44;

  function fillSea(pos, from, to) {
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
  function tiltX(x, y, z, ang) {
    const c = Math.cos(ang), sn = Math.sin(ang);
    return [x, y * c - z * sn, y * sn + z * c];
  }

  /* 球内均匀采样 */
  function inBall(cx, cy, cz, rad) {
    const a = rnd(0, Math.PI * 2), u = rnd(-1, 1), s = Math.sqrt(1 - u * u);
    const rr = Math.pow(Math.random(), 0.62) * rad;
    return [cx + s * Math.cos(a) * rr, cy + u * rr, cz + s * Math.sin(a) * rr];
  }

  /* 把金色粒子按权重分配到若干簇：clusters = [{c:[x,y,z], r, w}]。
     halo > 0 时，一部分金粒被放到簇外的壳层（r..2.1r），让关节亮簇
     呈现"白热核 + 暖金光晕"——否则金粒全挤在核里，叠加后会被冲成白色。 */
  function goldClusters(pos, role, gold, clusters, from, to, halo) {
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

  /* ---------------------------------------------------------------- 静默星尘
     星系尘埃：3 条旋臂 + 低频密度空洞 + 中心微核。不是均匀球团。 */
  function buildIdle(n, gold) {
    const SEA_START = n - Math.round(n * SEA_FRAC);
    const pos = new Float32Array(n * 3);
    const role = new Float32Array(n);
    let i = 0;
    /* 中心微核 8% */
    const coreN = Math.round(SEA_START * 0.08);
    for (; i < coreN; i++) {
      const a = rnd(0, Math.PI * 2), u = rnd(-1, 1), s = Math.sqrt(1 - u * u);
      const r = Math.pow(Math.random(), 0.8) * 0.20;
      pos[i * 3] = s * Math.cos(a) * r * 1.2;
      pos[i * 3 + 1] = u * r * 0.8;
      pos[i * 3 + 2] = s * Math.sin(a) * r;
      role[i] = 0.04;
    }
    /* 旋臂 92% */
    while (i < SEA_START) {
      const arm = i % 3;
      const r = 0.14 + Math.pow(Math.random(), 0.70) * 1.32;
      const th = arm * (Math.PI * 2 / 3) + r * 2.35 +
                 (fbm(r * 1.6, arm * 3.1, 0.5, 2) - 0.5) * 1.15;
      const spread = 0.07 + r * 0.24;
      const x = Math.cos(th) * r + (Math.random() - 0.5) * spread;
      const z = Math.sin(th) * r * 0.78 + (Math.random() - 0.5) * spread * 0.7;
      const y = (Math.random() - 0.5) * (0.07 + r * 0.24) +
                (fbm(x * 1.5 + 4.0, z * 1.5, 1.7, 2) - 0.5) * 0.26;
      /* 低频密度空洞：低于阈值只留 10%，露出黑底，形成丝缕/空隙 */
      const dens = fbm(x * 1.1 + 3.7, y * 1.1, z * 1.1 + 8.3, 2);
      if (dens < 0.50 && Math.random() > 0.10) continue;
      const q = tiltX(x, y, z, 0.95);
      pos[i * 3] = q[0]; pos[i * 3 + 1] = q[1]; pos[i * 3 + 2] = q[2];
      role[i] = 0.10 + r * 0.26;
      i++;
    }
    fillSea(pos, SEA_START, n);
    for (let k = SEA_START; k < n; k++) role[k] = 0.05;
    /* 金色：旋臂上的亮星 */
    for (let k = 0; k < gold.length; k++) {
      const idx = gold[k];
      const arm = k % 3;
      const r = 0.25 + Math.pow(Math.random(), 0.8) * 1.15;
      const th = arm * (Math.PI * 2 / 3) + r * 2.35 + rnd(-0.10, 0.10);
      const q = tiltX(Math.cos(th) * r, rnd(-0.04, 0.04), Math.sin(th) * r * 0.78, 0.95);
      pos[idx * 3] = q[0];
      pos[idx * 3 + 1] = q[1];
      pos[idx * 3 + 2] = q[2];
      role[idx] = 0.12;
    }
    return { pos, role };
  }

  /* ---------------------------------------------------------------- 聆听能量核
     白热内核 + 旋臂外层 + 边缘飞散。不是均匀球壳（"豆腐块/羊毛团"）。
     内核 12% / 旋臂外层 40% / 飞散 4% / 星海 44%。 */
  function buildCore(n, gold) {
    const SEA_START = n - Math.round(n * SEA_FRAC);
    const pos = new Float32Array(n * 3);
    const role = new Float32Array(n);
    const CORE = Math.round(SEA_START * 0.21);    // 12% of n
    const SPIRAL = Math.round(SEA_START * 0.72);  // 40% of n
    let i = 0;

    /* 白热内核：小半径高密度球 */
    for (; i < CORE; i++) {
      const a = rnd(0, Math.PI * 2), u = rnd(-1, 1), s = Math.sqrt(1 - u * u);
      const r = 0.015 + Math.pow(Math.random(), 0.85) * 0.135;
      pos[i * 3] = s * Math.cos(a) * r;
      pos[i * 3 + 1] = u * r;
      pos[i * 3 + 2] = s * Math.sin(a) * r;
      role[i] = 0.0;
    }

    /* 旋臂外层：4 条**球面**旋臂（贴着球面螺旋上升）——
       之前旋臂在 xz 平面（薄盘），从正面看被压成一条横着的白斑。
       球面旋臂从任何角度看都是球形，有旋臂纹理。 */
    for (; i < SPIRAL; i++) {
      const arm = i % 4;
      const r = 0.24 + Math.pow(Math.random(), 0.85) * 0.30;
      const u = rnd(-1, 1);
      const sp = Math.sqrt(1 - u * u);
      const th = arm * (Math.PI / 2) + r * 6.0 +
                 (fbm(r * 2.0, arm * 2.3, 4.1, 2) - 0.5) * 0.9;
      const spread = 0.02 + r * 0.08;
      const x = sp * Math.cos(th) * r + (Math.random() - 0.5) * spread;
      const y = u * r + (Math.random() - 0.5) * spread;
      const z = sp * Math.sin(th) * r + (Math.random() - 0.5) * spread;
      pos[i * 3] = x; pos[i * 3 + 1] = y; pos[i * 3 + 2] = z;
      role[i] = 0.25 + r * 0.55;
    }

    /* 边缘飞散：少量稀疏粒子飘在外围 */
    for (; i < SEA_START; i++) {
      const a = rnd(0, Math.PI * 2), u = rnd(-1, 1), s = Math.sqrt(1 - u * u);
      const r = 0.56 + Math.pow(Math.random(), 0.7) * 0.55;
      pos[i * 3] = s * Math.cos(a) * r;
      pos[i * 3 + 1] = u * r * 0.9;
      pos[i * 3 + 2] = s * Math.sin(a) * r;
      role[i] = 0.78 + Math.random() * 0.2;
    }

    fillSea(pos, SEA_START, n);
    for (let k = SEA_START; k < n; k++) role[k] = 0.05;

    /* 金色：65% 内核（白热核的暖金）+ 35% 旋臂节点 */
    const gCore = Math.round(gold.length * 0.65);
    for (let k = 0; k < gCore; k++) {
      const idx = gold[k];
      const p = inBall(0, 0, 0, 0.15);
      pos[idx * 3] = p[0]; pos[idx * 3 + 1] = p[1]; pos[idx * 3 + 2] = p[2];
      role[idx] = 0.0;
    }
    for (let k = gCore; k < gold.length; k++) {
      const idx = gold[k];
      const arm = k % 4;
      const r = 0.34 + rnd(-0.04, 0.04);
      const u = rnd(-0.7, 0.7);
      const sp = Math.sqrt(1 - u * u);
      const th = arm * (Math.PI / 2) + r * 6.0;
      pos[idx * 3] = sp * Math.cos(th) * r;
      pos[idx * 3 + 1] = u * r;
      pos[idx * 3 + 2] = sp * Math.sin(th) * r;
      role[idx] = 0.3;
    }
    return { pos, role };
  }

  /* ---------------------------------------------------------------- 显形半身
     头肩 + 自然下垂微曲的双臂 + 躯干 + 胯下粒子瀑布 + 手端弧形拖尾。
     金色：头心 / 胸心 / 肩 / 肘 / 腕 八个关节簇。 */
  function buildHumanoid(n, gold) {
    const SEA_START = n - Math.round(n * SEA_FRAC);
    const WATER = Math.round(n * 0.14);
    const STREAM = Math.round(n * 0.08);
    const solid = SEA_START - WATER - STREAM;      // 34% of n
    const pos = new Float32Array(n * 3);
    const role = new Float32Array(n);
    let i = 0;

    while (i < solid) {
      let tries = 0, ok = false;
      while (tries++ < 90) {
        const x = rnd(-0.62, 0.62), y = rnd(-1.85, 1.02), z = rnd(-0.40, 0.40);
        const d = sdfBody(x, y, z);
        if (d > 0.07) continue;

        /* 关节亮簇：簇心附近的冷色粒子几乎全部让位给金色粒子，
           否则金粒和冷粒叠在一起会饱和成纯白，看不出"暖金亮簇"。 */
        let nearJ = false;
        for (let j = 0; j < JOINTS.length; j++) {
          const J = JOINTS[j];
          const jx = x - J[0], jy = y - J[1], jz = z - J[2];
          const jr = J[3] * (J[3] > 0.08 ? 1.28 : 1.55);
          if (jx * jx + jy * jy + jz * jz < jr * jr) { nearJ = true; break; }
        }
        if (nearJ && Math.random() > 0.045) continue;

        /* 表面偏好：壳面密、内部只留 6% */
        const surf = Math.exp(-Math.pow((d + 0.045) / 0.062, 2));
        if (Math.random() > 0.06 + 0.94 * surf) continue;

        const t = clamp((0.42 - y) / 1.30, 0, 1);
        /* 噪声侵蚀：越往下越容易被吃掉 → 下半身散成雾 */
        const er = fbm(x * 3.1, y * 3.1, z * 3.1, 3);
        let keep = 1 - smoothstep(0.10, 0.85, t) * (0.22 + 1.35 * er);
        keep = Math.min(1, keep);
        /* 头部颗粒更细（平滑密度衰减） */
        keep *= 1.0 - 0.42 * smoothstep(0.64, 0.82, y);
        if (Math.random() > keep) continue;

        /* fbm 位移：腰线以下才起，像烟像水 */
        const amp = 0.014 + 0.50 * Math.pow(smoothstep(0.45, 1.0, t), 1.7);
        const fx = fbm(x * 2.0 + 13.1, y * 2.0, z * 2.0, 3) - 0.5;
        const fy = fbm(x * 2.0, y * 2.0 + 41.7, z * 2.0, 3) - 0.5;
        const fz = fbm(x * 2.0, y * 2.0, z * 2.0 + 77.3, 3) - 0.5;
        let px = x + fx * amp * 2.6;
        const py = y + fy * amp * 1.5 - t * t * 0.30;
        const pz = z + fz * amp * 2.1;

        /* 软包络：不比肩宽（0.475），超出留 25% */
        const maxX = 0.475 + 0.05 * t * t;
        const ax = Math.abs(px);
        if (ax > maxX) px = Math.sign(px) * (maxX + (ax - maxX) * 0.25);

        pos[i * 3] = px; pos[i * 3 + 1] = py; pos[i * 3 + 2] = pz;
        role[i] = t;
        i++;
        ok = true;
        break;
      }
      if (!ok) {
        const a = rnd(0, Math.PI * 2), r = rnd(0.55, 1.15);
        pos[i * 3] = Math.cos(a) * r;
        pos[i * 3 + 1] = rnd(-0.7, 0.9);
        pos[i * 3 + 2] = Math.sin(a) * r * 0.7;
        role[i] = 0.85;
        i++;
      }
    }

    /* ---- 手端弧形拖尾：从手腕向下/向外弯成弧，不是水平光剑 ---- */
    for (; i < solid + STREAM; i++) {
      const s = (i & 1) ? 1 : -1;
      const f = Math.pow(Math.random(), 1.35);          // 0 腕 → 1 尾端
      const ang = f * 1.25;
      /* 短而散的弧形星尘尾：从手腕向下/向外弯 0.4 个单位就消散，
         不要拖成两条长"腿"/触手。 */
      const x = s * (0.35 + Math.sin(ang) * 0.13 + f * 0.05) +
                (Math.random() - 0.5) * (0.04 + f * 0.16);
      const y = -0.05 - f * 0.34 - f * f * 0.06 +
                (fbm(x * 2.1, i * 0.011, 0.3, 2) - 0.5) * (0.04 + f * 0.16);
      const z = 0.07 + f * 0.08 + (Math.random() - 0.5) * (0.04 + f * 0.18);
      pos[i * 3] = x; pos[i * 3 + 1] = y; pos[i * 3 + 2] = z;
      role[i] = 0.45 + f * 0.50;
    }

    /* ---- 胯下粒子瀑布：真的往下落，上密下疏 ---- */
    for (; i < solid + STREAM + WATER; i++) {
      const a = rnd(0, Math.PI * 2);
      const rr = Math.sqrt(Math.random()) * 0.23;
      const x0 = Math.cos(a) * rr;
      const z0 = Math.sin(a) * rr * 0.62;
      const f = Math.pow(Math.random(), 1.15);
      const y = -0.12 - f * rnd(1.05, 1.58);
      const spread = 0.06 + f * 0.30;
      const nx = fbm(x0 * 2.4 + 5.1, y * 2.4, z0 * 2.4, 3) - 0.5;
      const nz = fbm(x0 * 2.4, y * 2.4 + 9.3, z0 * 2.4, 3) - 0.5;
      let px = x0 + nx * spread * 3.0;
      const pz = z0 + nz * spread * 1.9;
      const maxX = 0.34 + f * 0.14;
      const ax = Math.abs(px);
      if (ax > maxX) px = Math.sign(px) * (maxX + (ax - maxX) * 0.2);
      pos[i * 3] = px; pos[i * 3 + 1] = y; pos[i * 3 + 2] = pz;
      role[i] = 0.45 + f * 0.55;
    }

    fillSea(pos, SEA_START, n);
    for (let k = SEA_START; k < n; k++) role[k] = 0.05;

    /* 金色：八个关节簇（55% 在外壳成暖金光晕，45% 在核内） */
    goldClusters(pos, role, gold, JOINTS.map((j) => ({ c: [j[0], j[1], j[2]], r: j[3], w: j[4] })), 0, gold.length, 0.55);
    return { pos, role };
  }

  /* ---------------------------------------------------------------- 星云
     青 + 金丝状星云：3 条主旋臂 + fbm 丝缕 + 中心亮核（金色）。 */
  function buildNebula(n, gold) {
    const SEA_START = n - Math.round(n * SEA_FRAC);
    const pos = new Float32Array(n * 3);
    const role = new Float32Array(n);
    let i = 0;
    while (i < SEA_START) {
      const arm = i % 3;
      const r = 0.10 + Math.pow(Math.random(), 0.62) * 1.08;
      const u = rnd(-1, 1);
      const sp = Math.sqrt(1 - u * u);
      const th = arm * (Math.PI * 2 / 3) + r * 3.6 +
                 (fbm(r * 2.1, arm * 1.7, 2.3, 3) - 0.5) * 1.6;
      const spread = 0.05 + r * 0.26;
      const x = sp * Math.cos(th) * r + (Math.random() - 0.5) * spread;
      const z = sp * Math.sin(th) * r + (Math.random() - 0.5) * spread;
      const y = u * r * 0.88 + (fbm(x * 2.0, z * 2.0, 5.0, 2) - 0.5) * 0.30;
      /* 丝缕：fbm 密度场挖空，形成卷须与暗缝 */
      const dens = fbm(x * 1.6 + 7.1, y * 1.6, z * 1.6 + 2.9, 3);
      if (dens < 0.44 && Math.random() > 0.14) continue;
      pos[i * 3] = x; pos[i * 3 + 1] = y; pos[i * 3 + 2] = z;
      role[i] = 0.15 + r * 0.55;
      i++;
    }
    fillSea(pos, SEA_START, n);
    for (let k = SEA_START; k < n; k++) role[k] = 0.05;

    /* 金色：55% 亮核 + 45% 丝缕上的金点 */
    const gCore = Math.round(gold.length * 0.55);
    for (let k = 0; k < gCore; k++) {
      const idx = gold[k];
      const p = inBall(0, 0, 0, 0.20);
      pos[idx * 3] = p[0]; pos[idx * 3 + 1] = p[1] * 0.7; pos[idx * 3 + 2] = p[2];
      role[idx] = 0.05;
    }
    for (let k = gCore; k < gold.length; k++) {
      const idx = gold[k];
      const arm = k % 3;
      const r = 0.28 + Math.random() * 0.85;
      const u = rnd(-0.8, 0.8);
      const sp = Math.sqrt(1 - u * u);
      const th = arm * (Math.PI * 2 / 3) + r * 3.6;
      pos[idx * 3] = sp * Math.cos(th) * r + rnd(-0.06, 0.06);
      pos[idx * 3 + 1] = u * r * 0.88;
      pos[idx * 3 + 2] = sp * Math.sin(th) * r;
      role[idx] = 0.25 + r * 0.4;
    }
    return { pos, role };
  }

  /* ---------------------------------------------------------------- 3D 星环
     倾斜的 3D 圆环（有厚度、中心空、8 个金色节点 + 环外飞散）。 */
  function buildRing(n, gold) {
    const SEA_START = n - Math.round(n * SEA_FRAC);
    const pos = new Float32Array(n * 3);
    const role = new Float32Array(n);
    const TILT = 1.28;                    // 绕 x 轴倾斜 73°：接近正圆、略扁
    const ct = Math.cos(TILT), st = Math.sin(TILT);
    const RING_N = Math.round(SEA_START * 0.88);
    let i = 0;
    for (; i < RING_N; i++) {
      const a = rnd(0, Math.PI * 2);
      /* 半径带高斯分布（中密边疏）+ 低频噪声调厚度 */
      const r = 0.56 + Math.pow(Math.random(), 0.55) * 0.19 +
                (fbm(a * 1.6, 0.7, i * 0.002, 2) - 0.5) * 0.04;
      const w = (Math.random() - 0.5) * (0.045 + fbm(a * 2.0, 1.3, 0.2, 2) * 0.05);
      const X = Math.cos(a) * r;
      const Z0 = Math.sin(a) * r;
      pos[i * 3] = X;
      pos[i * 3 + 1] = -Z0 * st + w * ct + 0.02;
      pos[i * 3 + 2] = Z0 * ct + w * st;
      role[i] = 0.20 + Math.random() * 0.22;
    }
    /* 环外飞散 */
    for (; i < SEA_START; i++) {
      const a = rnd(0, Math.PI * 2);
      const r = 0.78 + Math.pow(Math.random(), 0.7) * 0.26;
      const X = Math.cos(a) * r, Z0 = Math.sin(a) * r;
      pos[i * 3] = X;
      pos[i * 3 + 1] = -Z0 * st + rnd(-0.04, 0.04) + 0.02;
      pos[i * 3 + 2] = Z0 * ct;
      role[i] = 0.60 + Math.random() * 0.25;
    }
    fillSea(pos, SEA_START, n);
    for (let k = SEA_START; k < n; k++) role[k] = 0.05;

    /* 金色：8 个环上节点 + 环带零星 */
    const NODES = 8;
    for (let k = 0; k < gold.length; k++) {
      const idx = gold[k];
      if (k < Math.round(gold.length * 0.7)) {
        const a = (k % NODES) * (Math.PI * 2 / NODES) + 0.15;
        const r = 0.665;
        const X = Math.cos(a) * r, Z0 = Math.sin(a) * r;
        const j = inBall(0, 0, 0, 0.035);
        pos[idx * 3] = X + j[0];
        pos[idx * 3 + 1] = -Z0 * st + 0.02 + j[1];
        pos[idx * 3 + 2] = Z0 * ct + j[2];
        role[idx] = 0.15;
      } else {
        const a = rnd(0, Math.PI * 2);
        const r = 0.56 + Math.random() * 0.19;
        const X = Math.cos(a) * r, Z0 = Math.sin(a) * r;
        pos[idx * 3] = X;
        pos[idx * 3 + 1] = -Z0 * st + 0.02;
        pos[idx * 3 + 2] = Z0 * ct;
        role[idx] = 0.22;
      }
    }
    return { pos, role };
  }

  /* ---------------------------------------------------------------- 光带
     一条从下往上飘的 S 形光带（有宽度、丝缕、金色中线点）。 */
  function buildRibbon(n, gold) {
    const SEA_START = n - Math.round(n * SEA_FRAC);
    const pos = new Float32Array(n * 3);
    const role = new Float32Array(n);
    let i = 0;
    while (i < SEA_START) {
      const s = Math.random();
      const y = -0.66 + s * 1.24;
      const cx = 0.46 * Math.sin(s * 3.2 + 0.5);
      const cz = 0.30 * Math.cos(s * 2.4 + 0.2);
      /* 34% 是带外的光晕/丝缕（宽、稀、跟着流场飘），其余是带体。
         光晕把带体的密度摊薄，避免整条带叠加过曝成白棒。 */
      const aura = Math.random() < 0.34;
      const wm = aura ? 3.6 : 1.0;
      /* 带宽随高度变化很小：下端不收成尖，免得底部叠成亮结 */
      const wb = 0.19 + s * 0.05;
      const w = (Math.random() - 0.5) * wb * wm;
      const w2 = (Math.random() - 0.5) * wb * 0.72 * wm;
      const nm = aura ? 0.46 : 0.20;
      const x = cx + w + (fbm(y * 2.6, 3.1, s * 4.0, 2) - 0.5) * nm;
      const z = cz + w2 + (fbm(y * 2.6, 8.7, s * 4.0, 2) - 0.5) * nm;
      const dens = fbm(x * 2.4 + 1.7, y * 2.4, z * 2.4 + 5.3, 2);
      if (dens < (aura ? 0.42 : 0.50) && Math.random() > 0.10) continue;
      pos[i * 3] = x; pos[i * 3 + 1] = y; pos[i * 3 + 2] = z;
      role[i] = aura ? 0.50 + s * 0.38 : 0.25 + s * 0.35;
      i++;
    }
    fillSea(pos, SEA_START, n);
    for (let k = SEA_START; k < n; k++) role[k] = 0.05;

    /* 金色：带中线上的金点 */
    for (let k = 0; k < gold.length; k++) {
      const idx = gold[k];
      const s = Math.random();
      const y = -0.66 + s * 1.24;
      pos[idx * 3] = 0.46 * Math.sin(s * 3.2 + 0.5) + rnd(-0.02, 0.02);
      pos[idx * 3 + 1] = y;
      pos[idx * 3 + 2] = 0.30 * Math.cos(s * 2.4 + 0.2) + rnd(-0.02, 0.02);
      role[idx] = 0.2;
    }
    return { pos, role };
  }

  /* ============================================================== 着色器 */
  const SNOISE = `
  vec3 mod289(vec3 x){return x-floor(x*(1.0/289.0))*289.0;}
  vec4 mod289(vec4 x){return x-floor(x*(1.0/289.0))*289.0;}
  vec4 permute(vec4 x){return mod289(((x*34.0)+1.0)*x);}
  vec4 taylorInvSqrt(vec4 r){return 1.79284291400159-0.85373472095314*r;}
  float snoise(vec3 v){
    const vec2 C=vec2(1.0/6.0,1.0/3.0);
    const vec4 D=vec4(0.0,0.5,1.0,2.0);
    vec3 i=floor(v+dot(v,C.yyy));
    vec3 x0=v-i+dot(i,C.xxx);
    vec3 g=step(x0.yzx,x0.xyz);
    vec3 l=1.0-g;
    vec3 i1=min(g.xyz,l.zxy);
    vec3 i2=max(g.xyz,l.zxy);
    vec3 x1=x0-i1+C.xxx;
    vec3 x2=x0-i2+C.yyy;
    vec3 x3=x0-D.yyy;
    i=mod289(i);
    vec4 p=permute(permute(permute(
        i.z+vec4(0.0,i1.z,i2.z,1.0))
      + i.y+vec4(0.0,i1.y,i2.y,1.0))
      + i.x+vec4(0.0,i1.x,i2.x,1.0));
    float n_=0.142857142857;
    vec3 ns=n_*D.wyz-D.xzx;
    vec4 j=p-49.0*floor(p*ns.z*ns.z);
    vec4 x_=floor(j*ns.z);
    vec4 y_=floor(j-7.0*x_);
    vec4 x=x_*ns.x+ns.yyyy;
    vec4 y=y_*ns.x+ns.yyyy;
    vec4 h=1.0-abs(x)-abs(y);
    vec4 b0=vec4(x.xy,y.xy);
    vec4 b1=vec4(x.zw,y.zw);
    vec4 s0=floor(b0)*2.0+1.0;
    vec4 s1=floor(b1)*2.0+1.0;
    vec4 sh=-step(h,vec4(0.0));
    vec4 a0=b0.xzyw+s0.xzyw*sh.xxyy;
    vec4 a1=b1.xzyw+s1.xzyw*sh.zzww;
    vec3 p0=vec3(a0.xy,h.x);
    vec3 p1=vec3(a0.zw,h.y);
    vec3 p2=vec3(a1.xy,h.z);
    vec3 p3=vec3(a1.zw,h.w);
    vec4 norm=taylorInvSqrt(vec4(dot(p0,p0),dot(p1,p1),dot(p2,p2),dot(p3,p3)));
    p0*=norm.x;p1*=norm.y;p2*=norm.z;p3*=norm.w;
    vec4 m=max(0.6-vec4(dot(x0,x0),dot(x1,x1),dot(x2,x2),dot(x3,x3)),0.0);
    m=m*m;
    return 42.0*dot(m*m,vec4(dot(p0,x0),dot(p1,x1),dot(p2,x2),dot(p3,x3)));
  }`;

  const VS = `
  precision highp float;

  attribute vec4 aSeed;        // xyz = 随机相位, w = 尺寸档位(0/1/2 + 小数)
  attribute vec3 aA;           // 槽 A：当前形态位置
  attribute vec3 aB;           // 槽 B：目标形态位置
  attribute float aRole;       // 0 = 主体, 1 = 远端/瀑布/飞散
  attribute float aGold;       // 1 = 暖金点睛粒子

  uniform float uTime, uMorph, uBody, uCore, uDrift, uRipple;
  uniform float uLevel, uBeat, uFlash, uOpacity, uFlow, uGoldMix, uGain;
  uniform vec3 uCool, uWarm, uGoldCol;

  varying vec2 vUv;
  varying vec3 vCol;
  varying float vA;

  ${SNOISE}

  void main(){
    vUv = uv;
    float t = uTime;

    /* --- 两槽插值：aA → aB，进度 uMorph --- */
    vec3 p = mix(aA, aB, uMorph);

    /* --- 过渡路径：sin(π·uMorph) 两端为 0、中间为 1。
           绕 y 轴旋转 + 噪声湍流 + 轻微上下错落，让粒子走弧线/漩涡，
           不是两点之间直线平移。 */
    float arc = sin(3.14159265 * uMorph);
    if (arc > 0.001) {
      float ang = arc * 0.50 * (0.35 + aSeed.x * 0.9);
      float ca = cos(ang), sa = sin(ang);
      p.xz = mat2(ca, -sa, sa, ca) * p.xz;
      vec3 q0 = p * 1.5 + vec3(0.0, t * 0.45, 0.0);
      vec3 nf = vec3(snoise(q0), snoise(q0 + vec3(13.7, 5.1, 2.3)),
                     snoise(q0 + vec3(27.3, 9.7, 17.1)));
      p += nf * arc * (0.09 + 0.34 * aRole);
      p.y += arc * 0.10 * (aSeed.y - 0.5);
    }

    /* --- 音量 → 体积收缩（横向多、纵向少，免得抵消起音上抬） --- */
    float shaped = clamp(uBody + uCore, 0.0, 1.0);
    float cs = 1.0 - uLevel * 0.10;
    p *= mix(vec3(1.0), vec3(cs * 1.05, 1.0 - uLevel * 0.03, cs * 1.05), shaped);

    /* --- 聆听：球面行波 + 呼吸 + 旋流 + 向心脉动 --- */
    float rp = length(p) + 1e-4;
    vec3 nd = p / rp;
    float w1 = sin(nd.y * 5.2 - t * 2.4 + aSeed.x * 2.2);
    float w2 = sin(nd.x * 4.0 + nd.z * 3.2 + t * 1.8 + aSeed.y * 2.2);
    float wave = (w1 * 0.62 + w2 * 0.38) * 0.034 * uRipple * (0.55 + uLevel * 1.8);
    float breath = sin(t * 1.05) * 0.012 * uRipple;
    p += nd * (wave + breath);
    /* 旋流：内快外慢，像被吸进核心的旋臂 */
    float spinA = t * (0.55 + uLevel * 0.8) * uRipple * (1.0 - smoothstep(0.25, 0.95, rp) * 0.72);
    float cs2 = cos(spinA), sn2 = sin(spinA);
    p.xz = mat2(cs2, -sn2, sn2, cs2) * p.xz;
    /* 向心脉动 */
    p *= 1.0 - uRipple * 0.035 * (0.5 + 0.5 * sin(t * 1.3));

    /* --- 起音：径向爆发 + 刚体上抬 --- */
    vec3 dir = normalize(p + vec3(0.0001, 0.0001, 0.0001));
    p += dir * uBeat * (0.04 + aSeed.x * 0.10);
    p.y += uBeat * 0.18;

    /* --- 噪声流场：上半身几乎不动，只有下半身/远端飘 --- */
    vec3 q = p * 1.25 + vec3(0.0, -t * 0.62, t * 0.10);
    vec3 flow = vec3(
      snoise(q),
      snoise(q + vec3(19.7, 3.1, 7.7)),
      snoise(q + vec3(41.3, 11.9, 23.4))
    );
    float turb = 0.010 + smoothstep(0.30, 0.85, aRole) * 0.15;
    p += flow * turb * (0.30 + uBody) * uFlow;

    /* --- 缓慢漂移（星尘 / 星云） --- */
    p += vec3(
      sin(t * 0.31 + aSeed.x * 6.283),
      sin(t * 0.24 + aSeed.y * 6.283),
      sin(t * 0.19 + aSeed.z * 6.283)
    ) * 0.05 * uDrift;

    vec4 mv = modelViewMatrix * vec4(p, 1.0);

    /* --- 尺寸分档：星芒 / 中间 / 光晕 --- */
    float cls = floor(aSeed.w);
    float fr  = fract(aSeed.w);
    float sz = cls < 0.5 ? mix(0.0046, 0.0112, fr)
             : cls < 1.5 ? mix(0.0120, 0.0240, fr)
             :             mix(0.0340, 0.0860, fr);
    sz *= 1.0 + uBeat * 0.30 + uLevel * 0.22;
    sz *= 1.0 + aRole * 0.45 * uBody;
    sz *= 1.0 + aGold * 0.36 * uGoldMix;
    mv.xy += position.xy * sz;
    gl_Position = projectionMatrix * mv;

    /* --- 颜色：冷青/电光蓝白主体 + 暖金点睛 --- */
    float heatIdle = clamp(1.0 - length(p) * 0.80, 0.0, 1.0);
    float heatBody = clamp(1.0 - length(p - vec3(0.0, 0.86, 0.0)) * 0.55, 0.0, 1.0);
    float heat = mix(heatIdle, heatBody, uBody);
    vec3 col = mix(uCool, uWarm, heat * heat);
    /* 金色粒子：暖金（起音时再亮一点） */
    col = mix(col, uGoldCol, aGold * uGoldMix);

    float headness = 1.0 - smoothstep(0.22, 1.05,
                                      length(p - vec3(0.0, 0.86, 0.0)));
    float hb = mix(1.0, mix(1.02, 1.12, headness), uBody);
    float lowFade = mix(1.0, 0.60, smoothstep(0.55, 1.0, aRole) * uBody);
    vCol = col * hb * lowFade * (1.0 + uFlash * 1.6) * uGain
         * (1.0 + aGold * 0.42 * uGoldMix + uBeat * aGold * 0.5);

    /* --- 透明度 --- */
    float base = cls < 0.5 ? 0.80 : cls < 1.5 ? 0.155 : 0.022;
    vA = base * uOpacity * (1.0 + uBeat * 0.45 + uLevel * 0.02)
       * (0.50 + 0.50 * smoothstep(-0.45, 0.45, p.z))
       * (1.0 + aGold * 0.62 * uGoldMix) * mix(1.0, uGain, 0.55);
  }`;

  const FS = `
  precision highp float;

  varying vec2 vUv;
  varying vec3 vCol;
  varying float vA;

  void main(){
    vec2 d = vUv - 0.5;
    float r = length(d) * 2.0;
    if (r > 1.0) discard;

    /* 核心紧、晕小 —— 星点是"锐点 + 一点光晕" */
    float core = exp(-r * r * 11.0);
    float halo = pow(max(0.0, 1.0 - r), 3.0);
    float a = (core * 0.86 + halo * 0.40) * vA;
    if (a < 0.002) discard;

    gl_FragColor = vec4(vCol, a);
  }`;

  /* ============================================================ 场景搭建 */
  const mqReduce = window.matchMedia
    ? window.matchMedia("(prefers-reduced-motion: reduce)") : null;
  let REDUCED = !!(mqReduce && mqReduce.matches);
  const COUNT = LOW ? 30000
              : REDUCED ? 12000
              : (window.devicePixelRatio > 2 ? 36000 : 46000);

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(45, 1, 0.1, 100);
  camera.position.set(0, 0, 2.75);
  camera.lookAt(0, 0, 0);

  const renderer = new THREE.WebGLRenderer({
    canvas,
    antialias: false,
    powerPreference: "high-performance",
  });
  renderer.setClearColor(0x04070e, 1);
  renderer.autoClear = true;

  const bgMat = new THREE.ShaderMaterial({
    uniforms: { uLevel: { value: 0 }, uDim: { value: 1 } },
    vertexShader: `
      varying vec2 vUv;
      void main(){
        vUv = uv;
        gl_Position = vec4(position.xy * 2.0, 0.999, 1.0);
      }`,
    fragmentShader: `
      precision highp float;
      uniform float uLevel;
      uniform float uDim;
      varying vec2 vUv;
      void main(){
        vec2 d = (vUv - vec2(0.5, 0.46)) * vec2(1.0, 0.92);
        float r = length(d);
        vec3 inner = vec3(0.017, 0.034, 0.058);
        vec3 outer = vec3(0.004, 0.008, 0.016);
        vec3 c = mix(inner, outer, smoothstep(0.04, 0.66, r));
        c += vec3(0.012, 0.030, 0.058) * uLevel * (1.0 - smoothstep(0.0, 0.5, r));
        float n = fract(sin(dot(vUv, vec2(12.9898, 78.233))) * 43758.5453);
        gl_FragColor = vec4((c + (n - 0.5) * 0.004) * uDim, 1.0);
      }`,
    depthTest: false,
    depthWrite: false,
  });
  const bgMesh = new THREE.Mesh(new THREE.PlaneGeometry(1, 1), bgMat);
  bgMesh.frustumCulled = false;
  bgMesh.renderOrder = -1;
  scene.add(bgMesh);

  /* --- 几何：quad + 每实例属性 --- */
  const base = new THREE.PlaneGeometry(1, 1);
  const geo = new THREE.InstancedBufferGeometry();
  geo.index = base.index;
  geo.setAttribute("position", base.getAttribute("position"));
  geo.setAttribute("uv", base.getAttribute("uv"));
  geo.instanceCount = COUNT;

  /* --- 形态库：6 个形态全部构建一次，切换只换 aB 指针 --- */
  const SEA_START = COUNT - Math.round(COUNT * SEA_FRAC);
  const goldIdx = [];
  for (let i = 0; i < SEA_START; i++) {
    if (hash3(i, 91, 17) < 0.075) goldIdx.push(i);      // ≈ 4.2% of COUNT
  }
  const formCache = {};
  formCache.idle = buildIdle(COUNT, goldIdx);
  formCache.core = buildCore(COUNT, goldIdx);
  formCache.humanoid = buildHumanoid(COUNT, goldIdx);
  formCache.nebula = buildNebula(COUNT, goldIdx);
  formCache.ring = buildRing(COUNT, goldIdx);
  formCache.ribbon = buildRibbon(COUNT, goldIdx);

  const FORM_META = {
    idle:     { body: 0, core: 0, drift: 1.00, flow: 0.55, gain: 1.00 },
    core:     { body: 0, core: 1, drift: 0.25, flow: 0.85, gain: 1.00 },
    humanoid: { body: 1, core: 0, drift: 0.10, flow: 1.10, gain: 1.00 },
    nebula:   { body: 0, core: 0, drift: 0.75, flow: 1.35, gain: 0.94 },
    ring:     { body: 0, core: 0, drift: 0.30, flow: 0.70, gain: 1.00 },
    /* ribbon 粒子最密，压低整体增益免得叠加过曝成白棒 */
    ribbon:   { body: 0, core: 0, drift: 0.45, flow: 1.05, gain: 0.56 },
  };

  /* 打乱顺序（自适应降级砍 instanceCount 时保证均匀）。
     注意：实例 k 对应的粒子是 i = perm[k]，所以每个形态还要按 perm 重排出一份
     实例序位置 inst —— 否则金色身份(aGold[k])与形态位置对不上号，
     金粒会散落在身体各处而不是聚到关节亮簇。 */
  const perm = new Uint32Array(COUNT);
  for (let i = 0; i < COUNT; i++) perm[i] = i;
  for (let i = COUNT - 1; i > 0; i--) {
    const j = (Math.random() * (i + 1)) | 0;
    const tmp = perm[i]; perm[i] = perm[j]; perm[j] = tmp;
  }
  for (const name in formCache) {
    const src = formCache[name].pos;
    const inst = new Float32Array(COUNT * 3);
    for (let k = 0; k < COUNT; k++) {
      const i = perm[k];
      inst[k * 3] = src[i * 3]; inst[k * 3 + 1] = src[i * 3 + 1]; inst[k * 3 + 2] = src[i * 3 + 2];
    }
    formCache[name].inst = inst;
  }

  const seed = new Float32Array(COUNT * 4);
  const aRole = new Float32Array(COUNT);
  const aGold = new Float32Array(COUNT);
  const aA = new Float32Array(COUNT * 3);
  const aB = new Float32Array(COUNT * 3);

  const goldSet = new Set(goldIdx);

  /* 初始化：槽 A = 槽 B = idle（实例序） */
  aA.set(formCache.idle.inst);
  aB.set(formCache.idle.inst);
  for (let k = 0; k < COUNT; k++) {
    const i = perm[k];
    aRole[k] = formCache.idle.role[i];
    aGold[k] = goldSet.has(i) ? 1 : 0;
    seed[k * 4] = Math.random();
    seed[k * 4 + 1] = Math.random();
    seed[k * 4 + 2] = Math.random();
    const s = Math.random();
    let cls;
    if (aRole[k] <= 0.06) {
      cls = s < 0.84 ? 0 : s < 0.965 ? 1 : 2;          // 星海
    } else if (aGold[k] > 0.5) {
      cls = s < 0.72 ? 0 : 1;                          // 金色：多数给星芒档（alpha 0.80）
    } else {
      cls = s < 0.66 ? 0 : s < 0.94 ? 1 : 2;
      if (aRole[k] > 0.55 && Math.random() < 0.22) cls = 2;
    }
    seed[k * 4 + 3] = cls + Math.random();
  }

  const mkAttr = (arr, size) => new THREE.InstancedBufferAttribute(arr, size);
  const attrA = mkAttr(aA, 3);
  const attrB = mkAttr(aB, 3);
  geo.setAttribute("aA", attrA);
  geo.setAttribute("aB", attrB);
  geo.setAttribute("aSeed", mkAttr(seed, 4));
  geo.setAttribute("aRole", mkAttr(aRole, 1));
  geo.setAttribute("aGold", mkAttr(aGold, 1));

  const uniforms = {
    uTime: { value: 0 },
    uMorph: { value: 1 },
    uBody: { value: 0 },
    uCore: { value: 0 },
    uDrift: { value: 1 },
    uRipple: { value: 0 },
    uLevel: { value: 0 },
    uBeat: { value: 0 },
    uFlash: { value: 0 },
    uOpacity: { value: 0.5 },
    uFlow: { value: 0.55 },
    uGoldMix: { value: 0.55 },
    uGain: { value: 1.0 },
    uCool: { value: new THREE.Vector3(0.06, 0.40, 0.88) },
    uWarm: { value: new THREE.Vector3(0.86, 0.98, 1.00) },
    uGoldCol: { value: new THREE.Vector3(1.00, 0.54, 0.11) },
  };

  const mat = new THREE.ShaderMaterial({
    uniforms,
    vertexShader: VS,
    fragmentShader: FS,
    transparent: true,
    blending: THREE.AdditiveBlending,
    depthTest: false,
    depthWrite: false,
  });

  const mesh = new THREE.Mesh(geo, mat);
  mesh.frustumCulled = false;
  scene.add(mesh);

  /* --- 后处理链 --- */
  const composer = new EffectComposer(
    renderer,
    new THREE.WebGLRenderTarget(1, 1, {
      type: THREE.HalfFloatType,
      minFilter: THREE.LinearFilter,
      magFilter: THREE.LinearFilter,
    })
  );
  composer.addPass(new RenderPass(scene, camera));

  const trail = new AfterimagePass(0.62);
  trail.enabled = !REDUCED;
  composer.addPass(trail);

  const bloom = new UnrealBloomPass(new THREE.Vector2(1, 1), 1.25, 0.55, 0.44);
  composer.addPass(bloom);

  /* ====================================================== 四维：状态/形态/主题/自主权
     State 只决定"正在做什么"（动效参数），Form 决定"以什么形态呈现"。
     状态策略表里的 form 只是 AUTO 模式下的默认选择；DIRECT 模式下用户
     指定的形态优先。状态不再等于形态。 */
  const STATES = {
    DORMANT:      { form: "idle",     op: 0.50, bloom: 0.55, flow: 0.55, gold: 0.72, ripple: 0 },
    AWAKENING:    { form: "core",     op: 1.00, bloom: 1.40, flow: 0.95, gold: 0.95, ripple: 1 },
    LISTENING:    { form: "core",     op: 1.00, bloom: 1.20, flow: 0.85, gold: 0.90, ripple: 1 },
    THINKING:     { form: "humanoid", op: 1.00, bloom: 1.30, flow: 1.00, gold: 0.80, ripple: 0 },
    SPEAKING:     { form: "humanoid", op: 1.00, bloom: 1.45, flow: 1.15, gold: 0.85, ripple: 0 },
    PRESENTATION: { form: "humanoid", op: 1.00, bloom: 1.35, flow: 0.85, gold: 1.00, ripple: 0 },
    MORPHING:     { form: null,       op: 1.00, bloom: 1.30, flow: 1.10, gold: 0.90, ripple: 0 },
    ALERT:        { form: "core",     op: 1.00, bloom: 1.65, flow: 1.45, gold: 1.00, ripple: 0 },
  };

  /* 旧接口/主界面用的别名（小写 → 新状态名） */
  const ALIAS = {
    idle: "DORMANT", dormant: "DORMANT",
    awakening: "AWAKENING",
    listen: "LISTENING", listening: "LISTENING",
    think: "THINKING", thinking: "THINKING",
    talk: "SPEAKING", speaking: "SPEAKING",
    confirm: "PRESENTATION", presentation: "PRESENTATION",
    morph: "MORPHING", morphing: "MORPHING",
    alert: "ALERT",
  };
  /* 主界面 app.css 依赖 body[data-echo="idle|thinking|confirm"] —— 用兼容名 */
  const DS_ALIAS = {
    DORMANT: "idle", AWAKENING: "listening", LISTENING: "listening",
    THINKING: "thinking", SPEAKING: "speaking", PRESENTATION: "confirm",
    MORPHING: "speaking", ALERT: "speaking",
  };

  /* 意图 → 状态：AI 只发 intent（和置信度），由引擎查表决定状态/形态 */
  const INTENT_STATE = {
    quiet_presence: "DORMANT",
    voice_wakeup: "AWAKENING",
    casual_interaction: "SPEAKING",
    deep_thinking: "THINKING",
    task_execution: "THINKING",
    task_completed: "SPEAKING",
    formal_report: "PRESENTATION",
    important_alert: "ALERT",
    creative_exploration: "MORPHING",
    user_directed: "MORPHING",
  };

  const THEMES = {
    deep_ocean: {
      cool: [0.06, 0.40, 0.88],
      warm: [0.86, 0.98, 1.00],
      gold: [1.00, 0.60, 0.18],
    },
  };

  const EVT_VER = 1;
  let stateName = "DORMANT";
  let curForm = "idle";
  let themeName = "deep_ocean";
  let autonomy = "AUTO";
  let intentName = "";
  let lastEvent = null;

  const cur = {
    op: 0.50, bloom: 0.55, flow: 0.55, gold: 0.55, ripple: 0,
    body: 0, core: 0, drift: 1.0, gain: 1.0, morph: 1,
  };
  let want = Object.assign({}, STATES.DORMANT);

  function emitStateChanged() {
    const detail = {
      v: EVT_VER,
      type: "lifeform.state_changed",
      ts: Date.now(),
      state: stateName,
      form: curForm,
      theme: themeName,
      autonomy: autonomy,
      intent: intentName,
    };
    lastEvent = detail;
    try {
      window.dispatchEvent(new CustomEvent("lifeform.state_changed", { detail }));
    } catch (e) { /* 老浏览器没有 CustomEvent 构造器 */ }
    return detail;
  }

  function applyTheme(name) {
    const th = THEMES[name] || THEMES.deep_ocean;
    themeName = THEMES[name] ? name : "deep_ocean";
    uniforms.uCool.value.set(th.cool[0], th.cool[1], th.cool[2]);
    uniforms.uWarm.value.set(th.warm[0], th.warm[1], th.warm[2]);
    uniforms.uGoldCol.value.set(th.gold[0], th.gold[1], th.gold[2]);
  }

  /* ====================================================== 两槽 Morph 引擎 */
  function setForm(name, instant) {
    const fc = formCache[name];
    if (!fc) return false;
    const target = fc.inst;               // 实例序位置（与 aGold/aRole 同一套下标）
    const instantNow = instant === true || REDUCED;

    if (instantNow) {
      aA.set(target);
      aB.set(target);
      cur.morph = 1;
      uniforms.uMorph.value = 1;
    } else {
      /* 固化：把当前插值位置写进槽 A（中途打断就是从这里重新出发） */
      const m = cur.morph;
      if (m < 0.999) {
        for (let i = 0; i < aA.length; i++) aA[i] += (aB[i] - aA[i]) * m;
      } else {
        aA.set(aB);
      }
      aB.set(target);
      cur.morph = 0;
      uniforms.uMorph.value = 0;
    }
    /* role 跟着目标形态走（用于流场/亮度/尺寸）；金色身份不变 */
    for (let k = 0; k < COUNT; k++) aRole[k] = fc.role[perm[k]];
    attrA.needsUpdate = true;
    attrB.needsUpdate = true;
    geo.getAttribute("aRole").needsUpdate = true;
    curForm = name;
    return true;
  }

  function setState(stateRaw, opts) {
    opts = opts || {};
    let s = ALIAS[stateRaw] || ALIAS[String(stateRaw).toLowerCase()] || stateRaw;
    if (!STATES[s]) s = "DORMANT";
    stateName = s;
    if (opts.intent != null) intentName = String(opts.intent);
    if (opts.autonomy) autonomy = opts.autonomy;
    if (opts.theme) applyTheme(opts.theme);

    want = Object.assign({}, STATES[s]);
    /* 形态：DIRECT 模式且指定了 form → 用指定的；否则 AUTO 走策略表默认 */
    let targetForm = null;
    if (opts.form && formCache[opts.form]) {
      targetForm = opts.form;
      if (autonomy !== "DIRECT" && autonomy !== "PRESENTATION") autonomy = "DIRECT";
    } else if (s === "MORPHING") {
      targetForm = null;                      // 保留当前形态
    } else {
      targetForm = STATES[s].form;
      if (!opts.autonomy && autonomy === "DIRECT") autonomy = "AUTO";
    }
    if (targetForm && (targetForm !== curForm || cur.morph > 0.001)) {
      setForm(targetForm, opts.instant === true || REDUCED);
    }
    if (opts.autonomy) autonomy = opts.autonomy;
    document.body.dataset.echo = DS_ALIAS[s] || "idle";
    if (opts.silent !== true) emitStateChanged();
    return s;
  }

  /* 兼容旧接口：ECHO.set("speaking") / set("think") / set("confirm") */
  function set(name, opts) {
    return setState(name, opts);
  }

  /* 事件入口：AI / 后端只发意图，不直接操纵粒子 */
  function applyEvent(evt) {
    if (!evt || evt.v !== EVT_VER) return false;
    if (evt.type !== "lifeform.state_changed" && evt.type !== "lifeform.intent") return false;
    let st = evt.state || INTENT_STATE[evt.intent] || null;
    if (!st) return false;
    if (ALIAS[st]) st = ALIAS[st];
    if (!STATES[st]) return false;
    setState(st, {
      form: evt.form || null,
      autonomy: evt.autonomy || "AUTO",
      theme: evt.theme || null,
      intent: evt.intent || "",
    });
    return true;
  }

  /* ====================================================== 音频包络 / 钉住 */
  const PIN = { beat: null, level: null };

  let level = 0, smLevel = 0;
  let fastEnv = 0, slowEnv = 0, beat = 0;
  let flash = 0, boost = 0;

  /* ============================================================ 尺寸 */
  let W = 1, H = 1, dpr = 1, small = 1;

  function resize() {
    const r = canvas.getBoundingClientRect();
    W = Math.max(2, Math.round(r.width));
    H = Math.max(2, Math.round(r.height));
    dpr = Math.min(window.devicePixelRatio || 1, LOW ? 1 : 1.5);

    renderer.setPixelRatio(dpr);
    renderer.setSize(W, H, false);
    composer.setPixelRatio(dpr);
    composer.setSize(W, H);
    bloom.setSize(W * dpr * 0.8, H * dpr * 0.8);

    camera.aspect = W / H;
    camera.updateProjectionMatrix();

    small = Math.min(1, W / 340);
    geo.instanceCount = Math.max(1200, Math.round(COUNT * Math.min(1, 0.18 + 0.82 * small)));
    syncCard();
  }

  const CARD = { cx: 0.52, cy: 0.02, cz: 0.32, w: 0.80, h: 0.50 };
  const _v = new THREE.Vector3();
  function syncCard() {
    const el = document.getElementById("echoCard");
    if (!el) return;
    const at = (x, y, z) => {
      _v.set(x, y, z).project(camera);
      return { x: (_v.x * 0.5 + 0.5) * 100, y: (-_v.y * 0.5 + 0.5) * 100 };
    };
    const a = at(CARD.cx - CARD.w / 2, CARD.cy + CARD.h / 2, CARD.cz);
    const b = at(CARD.cx + CARD.w / 2, CARD.cy - CARD.h / 2, CARD.cz);
    el.style.left = a.x.toFixed(2) + "%";
    el.style.top = a.y.toFixed(2) + "%";
    el.style.width = (b.x - a.x).toFixed(2) + "%";
    el.style.right = "auto";
  }

  /* ============================================================ 主循环 */
  let alive = true;
  let raf = 0;
  let last = 0;
  let t0 = performance.now();
  let frames = 0, fpsAcc = 0, fps = 0;
  let instances = COUNT;
  let degraded = 0;
  let renderMs = 0;

  function loop(now) {
    if (!alive) return;
    raf = requestAnimationFrame(loop);

    const dt = Math.min(0.064, (now - last) / 1000) || 0.016;
    last = now;
    const sec = (now - t0) / 1000;

    /* --- 权重插值：减动效时瞬时 --- */
    const k = REDUCED ? 1 : (1 - Math.pow(boost > 0 ? 0.0006 : 0.0035, dt));
    cur.op += (want.op - cur.op) * k;
    cur.bloom += (want.bloom - cur.bloom) * k;
    cur.flow += (want.flow - cur.flow) * k;
    cur.gold += (want.gold - cur.gold) * k;
    cur.ripple += (want.ripple - cur.ripple) * k;

    /* 形态感知量：body/core/drift 跟着当前形态走 */
    const fm = FORM_META[curForm] || FORM_META.idle;
    cur.body += (fm.body - cur.body) * k;
    cur.core += (fm.core - cur.core) * k;
    cur.drift += (fm.drift - cur.drift) * k;
    cur.gain += (fm.gain - cur.gain) * k;

    /* 两槽过渡进度：指数收敛到 1（τ≈0.42s），减动效瞬时 */
    if (cur.morph < 1) {
      if (REDUCED) cur.morph = 1;
      else cur.morph = 1 - (1 - cur.morph) * Math.exp(-dt / 0.42);
      if (cur.morph > 0.9995) cur.morph = 1;
    }
    if (boost > 0) {
      boost -= dt;
      if (boost <= 0) boost = 0;
    }
    /* AWAKENING 的闪光结束后自动进入 LISTENING（Idle→Awakening→Listening） */
    if (stateName === "AWAKENING" && boost <= 0 && !REDUCED) {
      setState("LISTENING", { silent: true });
    }

    /* --- 音频包络（快−慢 = 起音） --- */
    fastEnv += (level - fastEnv) * (1 - Math.exp(-dt / 0.030));
    slowEnv += (level - slowEnv) * (1 - Math.exp(-dt / 0.700));
    const onset = Math.max(0, fastEnv - slowEnv);
    beat = Math.max(beat * Math.exp(-dt / 0.22), Math.min(1, onset * 7.0));
    smLevel += (level - smLevel) * (1 - Math.exp(-dt / 0.12));
    if (flash > 0) flash = Math.max(0, flash - dt * 1.9);

    uniforms.uTime.value = REDUCED ? 0.9 : sec;
    uniforms.uMorph.value = cur.morph;
    uniforms.uBody.value = cur.body;
    uniforms.uCore.value = cur.core;
    uniforms.uDrift.value = REDUCED ? 0 : cur.drift;
    uniforms.uOpacity.value = cur.op * (0.22 + 0.78 * small * small);
    uniforms.uFlow.value = REDUCED ? 0 : cur.flow;
    const lvOut = PIN.level != null ? PIN.level : smLevel;
    const btOut = PIN.beat != null ? PIN.beat : beat;
    uniforms.uLevel.value = REDUCED ? 0 : lvOut;
    uniforms.uBeat.value = REDUCED ? 0 : btOut;
    uniforms.uRipple.value = cur.ripple;
    uniforms.uFlash.value = flash;
    uniforms.uGoldMix.value = cur.gold;
    uniforms.uGain.value = cur.gain;
    bgMat.uniforms.uLevel.value = smLevel * 0.9 + beat * 0.5;
    bgMat.uniforms.uDim.value = 0.10 + 0.90 * small * small;

    bloom.strength = cur.bloom +
      (REDUCED ? 0 : lvOut * 0.42 + btOut * 1.4 + flash * 2.2);
    bloom.radius = 0.80 + lvOut * 0.12;
    trail.uniforms["damp"].value = 0.62 + smLevel * 0.05;

    const _r0 = performance.now();
    composer.render();
    renderMs += (performance.now() - _r0 - renderMs) * 0.1;

    frames++;
    fpsAcc += dt;
    if (fpsAcc >= 0.5) {
      fps = frames / fpsAcc;
      frames = 0;
      fpsAcc = 0;
      /* 启动 2.5s 内不降级：首帧编译着色器会掉一帧 */
      if (!LOW && small > 0.6 && fps < 42 && (now - t0) > 2500 &&
          instances > COUNT * 0.4 && degraded < 6) {
        instances = Math.round(instances * 0.78);
        geo.instanceCount = instances;
        degraded++;
        bloom.setSize(W * dpr * 0.8, H * dpr * 0.8);
      }
    }
  }

  /* ============================================================ 对外接口 */
  window.ECHO = {
    set,
    setState,
    setForm(name, instant) {
      const ok = setForm(name, instant);
      if (ok) emitStateChanged();
      return ok;
    },
    applyEvent,
    emitStateChanged,
    getEvent() { return lastEvent; },

    level(v) { level = clamp(Number(v) || 0, 0, 1); },

    awaken() {
      flash = 1;
      boost = 0.55;
      setState("AWAKENING");
    },

    dbg() {
      return {
        state: stateName,
        form: curForm,
        theme: themeName,
        autonomy: autonomy,
        intent: intentName,
        fps: +fps.toFixed(1),
        count: geo.instanceCount,
        total: COUNT,
        renderMs: +renderMs.toFixed(2),
        level: +uniforms.uLevel.value.toFixed(2),
        beat: +uniforms.uBeat.value.toFixed(2),
        bloom: +bloom.strength.toFixed(2),
        morph: +cur.morph.toFixed(2),
        body: +cur.body.toFixed(2),
        core: +cur.core.toFixed(2),
        w: W, h: H, dpr,
      };
    },
    forms: Object.keys(FORM_META),
    states: Object.keys(STATES),
  };
  window.ORB = window.ECHO;
  window.ECHO._fx = { bloom, trail, uniforms, bgMat, pin: PIN };

  /* ============================================================ 启动 */
  applyTheme("deep_ocean");
  setState("DORMANT", { silent: true, instant: true });

  if (mqReduce && mqReduce.addEventListener) {
    mqReduce.addEventListener("change", (e) => {
      REDUCED = e.matches;
      trail.enabled = !REDUCED;
      if (REDUCED) geo.instanceCount = Math.min(geo.instanceCount, 12000);
      else resize();
      console.log("[Echo] 减少动效：" + (REDUCED ? "开（静态）" : "关（动画）"));
    });
  }

  let rt = 0;
  window.addEventListener("resize", () => {
    clearTimeout(rt);
    rt = setTimeout(resize, 120);
  });
  if (window.ResizeObserver) {
    new ResizeObserver(() => {
      clearTimeout(rt);
      rt = setTimeout(resize, 120);
    }).observe(canvas.parentElement || canvas);
  }

  raf = requestAnimationFrame((t) => { last = t; t0 = t; loop(t); });

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      alive = false;
      cancelAnimationFrame(raf);
    } else if (!alive) {
      alive = true;
      last = performance.now();
      t0 = last;
      raf = requestAnimationFrame(loop);
    }
  });
})();
