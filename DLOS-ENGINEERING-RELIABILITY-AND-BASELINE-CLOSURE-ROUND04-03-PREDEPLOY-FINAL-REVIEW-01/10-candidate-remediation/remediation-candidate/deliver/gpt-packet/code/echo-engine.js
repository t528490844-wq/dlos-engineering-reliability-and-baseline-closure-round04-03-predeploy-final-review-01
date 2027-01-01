/* ============================================================================
 * Echo —— 数字生命粒子场（Three.js r160 + EffectComposer 后处理）
 *
 *   RenderPass → AfterimagePass（拖影） → UnrealBloomPass（辉光） → 屏幕
 *
 * 这一版把上一版的原生 WebGL2 整个换掉了。原因不是"原生不好"，是上一版
 * 没有辉光：加色混合的点精灵在深空底上只是一堆亮像素，没有"能量体"的
 * 通透感。辉光必须靠后处理链（多级降采样模糊再叠加），手写一套等于重造
 * UnrealBloomPass，没有意义。
 *
 * 三个关键决定：
 *
 * 1. **InstancedBufferGeometry 画四边形，不用 Points。**
 *    gl_PointSize 在部分驱动上有上限（集显常见 64），而且做不到在一次
 *    draw call 里让粒子尺寸相差 40 倍。星海需要"极小的星芒"和"巨大的
 *    光晕"共存 —— 实例化四边形可以，Points 不行。
 *
 * 2. **形态由噪声场约束，没有解剖学配额。**
 *    旧版是 `头 14% / 肩 17% / 腿 26%` 硬分配，结果像个模特。现在只有一个
 *    隐式场（几个球/胶囊的 smin 并集）决定"大致在哪"，剩下的全靠 3D 噪声：
 *      · 采样接受率被噪声调制  → 边界是烂的，不是剪影
 *      · 位置被 fbm 位移        → 像烟、像水，不像几何体
 *      · 越往下侵蚀越强          → 下半身自己化成瀑布
 *    代码里搜不到"头占多少"，只有一个 sdfBody() 和几个噪声系数。
 *
 * 3. **音频不再横向抖。**
 *    uLevel 压体积 + 抬辉光；uBeat（快包络−慢包络）给一次径向爆发。
 *    这是心跳，不是抽搐。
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

  /* 没有 WebGL2 就直接退出，并让 CSS 的 .no-gl 兜底（一圈呼吸的辉光）。
     **不要让它抛异常** —— 抛了就是整页白屏加一条控制台红字，
     而用户看到的应该是"降级但还在"，不是"崩了"。 */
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

  /* 低配开关：headless 软件渲染（SwiftShader）跑 4 万粒子 × bloom 会慢到
     没法截图，加一个 ?eq=low 只降数量不降观感。真机不用它。 */
  const LOW = /[?&]eq=low/.test(location.search);

  /* ============================================================ 小工具 */
  const clamp = (v, a, b) => (v < a ? a : v > b ? b : v);
  const rnd = (a, b) => a + Math.random() * (b - a);
  const smoothstep = (e0, e1, x) => {
    const t = clamp((x - e0) / (e1 - e0), 0, 1);
    return t * t * (3 - 2 * t);
  };

  /* --- CPU 端噪声：只在建场景时跑一次。用值噪声而不是 simplex，
         这里要跑几十万次采样，JS 里差一个数量级。 */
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
     smin 并集。每个部件只是一个"密度源"，粒子在整体场里采样 ——
     没有"这一段分配多少颗"。尺寸刻意做成半身：头到胯约 1.0，
     胯以下没有实体，靠噪声往下漏。 */
  const smin = (a, b, k) => {
    const h = clamp(0.5 + 0.5 * (b - a) / k, 0, 1);
    return b * (1 - h) + a * h - k * h * (1 - h);
  };

  function sdSphere(x, y, z, cy, r) {
    return Math.sqrt(x * x + (y - cy) * (y - cy) + z * z) - r;
  }

  function sdCapsule(x, y, z, ax, ay, az, bx, by, bz, r) {
    const px = x - ax, py = y - ay, pz = z - az;
    const dx0 = bx - ax, dy0 = by - ay, dz0 = bz - az;
    const h = clamp((px * dx0 + py * dy0 + pz * dz0) /
                    (dx0 * dx0 + dy0 * dy0 + dz0 * dz0), 0, 1);
    const dx = px - dx0 * h, dy = py - dy0 * h, dz = pz - dz0 * h;
    return Math.sqrt(dx * dx + dy * dy + dz * dz) - r;
  }

  /* 躯干：沿 y 变半径的柱，z 压扁 0.62（人体前后薄） */
  function sdTorso(x, y, z) {
    const cy = 0.16, hh = 0.31;
    const t = clamp((y - (cy - hh)) / (2 * hh), 0, 1);
    const r = 0.305 + (0.150 - 0.305) * t;         // 肩宽 → 腰细
    const rho = Math.sqrt(x * x + (z / 0.62) * (z / 0.62));
    return Math.max(rho - r, Math.abs(y - cy) - hh);
  }

  function sdfBody(x, y, z) {
    let d = sdSphere(x, y, z, 0.86, 0.190);
    d = smin(d, sdCapsule(x, y, z, 0, 0.48, 0, 0, 0.70, 0, 0.055), 0.05);
    d = smin(d, sdCapsule(x, y, z, -0.30, 0.44, 0, 0.30, 0.44, 0, 0.100), 0.08);
    d = smin(d, sdTorso(x, y, z), 0.08);
    d = smin(d, sdCapsule(x, y, z, -0.335, 0.40, 0.01, -0.445, -0.20, 0.03, 0.052), 0.05);
    d = smin(d, sdCapsule(x, y, z, 0.335, 0.40, 0.01, 0.445, -0.20, 0.03, 0.052), 0.05);
    return d;
  }

  /* ====================================================== 形态生成（CPU）
     四个目标位置数组，**同下标 = 同一颗粒子**。所以变形是位置插值，
     不是"换一套粒子" —— 这是无缝的全部秘密。 */

  function buildBody(n) {
    /* 28% 的预算留给胯下的粒子瀑布。
       **之前这里是个假瀑布**：只对 t>0.40 的粒子补一点向下的位移，而 t 由 y
       算出来、y 又被隐式场卡在胯下 -0.20 以上，t 最大只有 0.477 —— 换算下来
       实际下落量 ≈0.01 个世界单位（3px）。所以"下半身化为粒子瀑布"这句话在
       代码里从来没成立过，截图里胯下只是一团慢慢变淡的雾。
       现在改成真的发一束：从腰线一圈往下落，落得越远越稀、越摊开。 */
    const WATER = Math.round(n * 0.18);
    const solid = n - WATER;
    const pos = new Float32Array(n * 3);
    const role = new Float32Array(n);
    let i = 0;

    while (i < solid) {
      let tries = 0, ok = false;
      while (tries++ < 90) {
        const x = rnd(-0.66, 0.66), y = rnd(-1.85, 1.02), z = rnd(-0.42, 0.42);
        if (sdfBody(x, y, z) > 0.07) continue;

        const d = sdfBody(x, y, z);
        /* 表面偏好：能量体读起来像"壳"而不是"实心肉"。
           内部只留 10% —— 实心球在加色混合下会直接烧成一团白。 */
        const surf = Math.exp(-Math.pow((d + 0.045) / 0.062, 2));
        if (Math.random() > 0.06 + 0.94 * surf) continue;

        /* t：0 = 胸口以上，1 = 胯下很远。**唯一的"高低"变量**，
           没有"腿占 26%"这种东西。 */
        const t = clamp((0.42 - y) / 1.30, 0, 1);

        /* 噪声侵蚀：越低越容易被吃掉 → 下半身自己散成雾。
           侵蚀量也由噪声给，所以边界是烂的，不是一条线。 */
        const er = fbm(x * 3.1, y * 3.1, z * 3.1, 3);
        let keep = 1 - smoothstep(0.04, 0.78, t) * (0.22 + 1.35 * er);
        /* 上半身加权：头肩多给粒子、下半身少给。
           采样最终会被补齐到 COUNT，所以这里调的不是"总数"而是"分布"。 */
        keep = Math.min(1, keep * (1.0 + 1.5 * (1.0 - smoothstep(0.0, 0.5, t))));
        if (Math.random() > keep) continue;

        /* fbm 位移：像烟、像水流。
           **关键：位移从腰线以下才开始长**（smoothstep(0.45,1)），
           否则腰会比肩还宽，整个人变成圣诞树。 */
        const amp = 0.014 + 0.50 * Math.pow(smoothstep(0.45, 1.0, t), 1.7);
        const fx = fbm(x * 2.0 + 13.1, y * 2.0, z * 2.0, 3) - 0.5;
        const fy = fbm(x * 2.0, y * 2.0 + 41.7, z * 2.0, 3) - 0.5;
        const fz = fbm(x * 2.0, y * 2.0, z * 2.0 + 77.3, 3) - 0.5;

        let px = x + fx * amp * 2.6;
        let py = y + fy * amp * 1.5 - t * t * 0.30;
        const pz = z + fz * amp * 2.1;

        /* 宽度包络：**软**夹住横向。瀑布可以往下漏、可以变淡，
           但不能比肩膀还宽 —— 一宽人形就散了。超出的部分留 25%，
           免得在包络处出现一条硬边。 */
        const maxX = 0.475 + 0.05 * t * t;
        const ax = Math.abs(px);
        if (ax > maxX) px = Math.sign(px) * (maxX + (ax - maxX) * 0.25);

        /* 这里原来有一行"瀑布"位移，是**死代码**：t 由 y 算出来，而 y 被
           隐式场卡在 -0.20 以上，t 最大 0.477，算出来的下落量只有 3px。
           真正的瀑布在下面的独立循环里生成。 */

        pos[i * 3] = px;
        pos[i * 3 + 1] = py;
        pos[i * 3 + 2] = pz;
        role[i] = t;
        i++;
        ok = true;
        break;
      }
      if (!ok) {
        /* 采不到就扔到外围光晕 —— 数组一定要填满，否则剩下的粒子
           留在 (0,0,0) 会堆成一个假的高亮球。 */
        const a = rnd(0, Math.PI * 2), r = rnd(0.55, 1.15);
        pos[i * 3] = Math.cos(a) * r;
        pos[i * 3 + 1] = rnd(-0.7, 0.9);
        pos[i * 3 + 2] = Math.sin(a) * r * 0.7;
        role[i] = 0.85;
        i++;
      }
    }

    /* ---- 胯下的粒子瀑布（真的往下落，不是"淡出"） ----
       f = 下落进度，用指数 >1 偏向上端 → 上密下疏，才像"流下来"；
       f 均匀的话会变成一根密度均匀的柱子，读起来像尾巴不像瀑布。 */
    for (; i < n; i++) {
      const a = rnd(0, Math.PI * 2);
      const rr = Math.sqrt(Math.random()) * 0.26;      // 从腰线一圈起步
      const x0 = Math.cos(a) * rr;
      const z0 = Math.sin(a) * rr * 0.62;
      const f = Math.pow(Math.random(), 1.45);
      const y = -0.04 - f * rnd(1.05, 1.62);
      const spread = 0.06 + f * 0.30;                  // 越落越摊
      const nx = fbm(x0 * 2.4 + 5.1, y * 2.4, z0 * 2.4, 3) - 0.5;
      const nz = fbm(x0 * 2.4, y * 2.4 + 9.3, z0 * 2.4, 3) - 0.5;
      let px = x0 + nx * spread * 3.0;
      const pz = z0 + nz * spread * 1.9;
      /* 软包络：瀑布可以变宽，但不能比肩膀宽 —— 一宽人形就散了 */
      const maxX = 0.34 + f * 0.14;
      const ax = Math.abs(px);
      if (ax > maxX) px = Math.sign(px) * (maxX + (ax - maxX) * 0.2);
      pos[i * 3] = px;
      pos[i * 3 + 1] = y;
      pos[i * 3 + 2] = pz;
      role[i] = 0.45 + f * 0.55;
    }
    return { pos, role };
  }

  function buildCore(n) {
    const pos = new Float32Array(n * 3);
    for (let i = 0; i < n; i++) {
      /* 斐波那契球面：均匀，不结块 */
      const k = i + 0.5;
      const phi = Math.acos(1 - 2 * k / n);
      const theta = Math.PI * (1 + Math.sqrt(5)) * k;
      const sx = Math.sin(phi) * Math.cos(theta);
      const sy = Math.cos(phi);
      const sz = Math.sin(phi) * Math.sin(theta);

      /* 半径带噪声 → 不是完美球，是"能量团" */
      let r = 0.60 + (fbm(sx * 1.9, sy * 1.9, sz * 1.9, 3) - 0.5) * 0.17;
      if (i % 8 === 0) r *= rnd(0.15, 0.55);      // 12% 收进内核做高亮核

      pos[i * 3] = sx * r;
      pos[i * 3 + 1] = sy * r * 0.94;
      pos[i * 3 + 2] = sz * r * 0.94;
    }
    return pos;
  }

  function buildIdle(n) {
    const pos = new Float32Array(n * 3);
    let i = 0;
    while (i < n) {
      const a = rnd(0, Math.PI * 2);
      const u = rnd(-1, 1);
      const s = Math.sqrt(1 - u * u);
      /* pow 把粒子推向壳层：中间稀、外围密，像星尘不像球 */
      const r = Math.pow(Math.random(), 0.55);
      const wob = 0.68 + 0.48 * fbm(a * 2.0, u * 2.0, i * 0.013, 2);
      const x = s * Math.cos(a) * r * 1.45 * wob;
      const y = u * r * 1.15 * wob;
      const z = s * Math.sin(a) * r * 1.05 * wob;

      /* **挖空洞**：均匀铺满读出来是一片"雾"，不是"星尘"。
         星尘要有疏有密 —— 用低频噪声当密度场，低于阈值的区域只留 12%，
         剩下的区域自然连成丝缕，中间露出黑底，颗粒感才出得来。 */
      const dens = fbm(x * 1.1 + 3.7, y * 1.1, z * 1.1 + 8.3, 2);
      if (dens < 0.52 && Math.random() > 0.06) continue;

      pos[i * 3] = x;
      pos[i * 3 + 1] = y;
      pos[i * 3 + 2] = z;
      i++;
    }
    return pos;
  }

  /* 全息卡的粒子部分：只做"边框 + 扫描线"，数字交给 DOM。
     粒子画不出可读的 12px 文字，硬画就是一坨噪点。 */
  const CARD = { cx: 0.52, cy: 0.02, cz: 0.32, w: 0.80, h: 0.50 };

  function buildCard(n) {
    const pos = new Float32Array(n * 3);
    const hw = CARD.w / 2, hh = CARD.h / 2;
    for (let i = 0; i < n; i++) {
      let x, y;
      if (Math.random() < 0.62) {
        /* 边框：沿周长走 */
        const per = (hw + hh) * 4;
        let s = Math.random() * per;
        if (s < hw * 2) { x = -hw + s; y = hh; }
        else if ((s -= hw * 2) < hh * 2) { x = hw; y = hh - s; }
        else if ((s -= hh * 2) < hw * 2) { x = hw - s; y = -hh; }
        else { s -= hw * 2; x = -hw; y = -hh + s; }
        x += rnd(-0.006, 0.006); y += rnd(-0.006, 0.006);
      } else {
        /* 内部：稀疏底噪 + 横向扫描线 */
        x = rnd(-hw, hw);
        y = Math.round(rnd(-hh, hh) * 9) / 9 + rnd(-0.004, 0.004);
      }
      pos[i * 3] = CARD.cx + x;
      pos[i * 3 + 1] = CARD.cy + y;
      pos[i * 3 + 2] = CARD.cz + rnd(-0.02, 0.02);
    }
    return pos;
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
  attribute vec3 aIdle;
  attribute vec3 aCore;
  attribute vec3 aBody;
  attribute vec3 aCard;
  attribute float aRole;       // 0 = 头肩, 1 = 瀑布末端
  attribute float aCardW;      // 1 = 这颗粒子参与全息卡

  uniform float uTime, uMixIdle, uMixCore, uMixBody, uMixCard;
  uniform float uLevel, uBeat, uFlash, uOpacity, uFlow, uRipple;

  varying vec2 vUv;
  varying vec3 vCol;
  varying float vA;
  varying float vHalo;

  ${SNOISE}

  void main(){
    vUv = uv;

    /* --- 形态：四套目标位置的加权和。任意两态之间都是插值，
           所以不存在"切换那一帧" —— 这就是无缝。 */
    vec3 p = aIdle * uMixIdle + aCore * uMixCore + aBody * uMixBody;
    p = mix(p, aCard, uMixCard * aCardW);

    float t = uTime;

    /* --- 音量 → 体积收缩。**只有 uLevel，不掺 uBeat。**
       把 beat 也塞进坍缩里，上抬就会被径向收缩抵消掉，实测质心反而下移
       51px —— 表现为"鼓点来了它往下沉"，正好是想要的相反。
       另外收缩做成各向异性：横向收得多、纵向收得少。等比缩放在视觉上
       是"整体变小"，不是"体积被压紧"。 */
    float shaped = clamp(uMixCore + uMixBody + uMixCard, 0.0, 1.0);
    /* 收缩只给 10%。0.30 那版是错的：4.6 万颗粒子往中间挤 30%，密度直接
       涨 1.45 倍，加色混合下躯干当场烧成一块纯白（实测该区域 100% 的像素
       顶在 255），人形整个糊掉。"体积收缩"要读得出来，但不能把画面烧穿。 */
    float cs = 1.0 - uLevel * 0.10;
    /* 纵向几乎不收（0.03）：纵向一收，头就往下沉，正好把起音的上抬抵消掉。
       "体积收缩"在视觉上是"变细"，不是"变矮"。 */
    p *= mix(vec3(1.0), vec3(cs * 1.05, 1.0 - uLevel * 0.03, cs * 1.05), shaped);

    /* --- 聆听：**球面行波 + 呼吸**。
       注意不是"整体缩放"——缩放只是变大变小，读不出"表面在起伏"。
       这里沿法线推，两个不同频率叠加，才是水面的样子。 */
    float rp = length(p) + 1e-4;
    vec3 nd = p / rp;
    float w1 = sin(nd.y * 7.0 - t * 2.6 + aSeed.x * 0.9);
    float w2 = sin(nd.x * 5.0 + nd.z * 4.0 + t * 1.9);
    float wave = (w1 * 0.62 + w2 * 0.38) * 0.034 * uRipple * (0.55 + uLevel * 1.8);
    float breath = sin(t * 1.05) * 0.012 * uRipple;
    p += nd * (wave + breath);

    /* --- 起音：径向爆发 + **整体上抬**。
       只要径向的话像"炸开"，像气球；加上 y 方向的整体位移才是心跳那一下。 */
    vec3 dir = normalize(p + vec3(0.0001, 0.0001, 0.0001));
    p += dir * uBeat * (0.04 + aSeed.x * 0.10);
    /* **刚体上移，不带每颗粒子的随机量。**
       带随机的话各颗粒子抬升幅度差 0.2 个世界单位（≈60px），
       整个人被抖散成一团云 —— 头、脖子、肩全糊掉，
       读出来是"炸了"而不是"跳了一下"。 */
    p.y += uBeat * 0.18;

    /* --- 噪声流场：越靠下越飘，烟/水的边缘靠这个 */
    vec3 q = p * 1.25 + vec3(0.0, -t * 0.62, t * 0.10);
    vec3 flow = vec3(
      snoise(q),
      snoise(q + vec3(19.7, 3.1, 7.7)),
      snoise(q + vec3(41.3, 11.9, 23.4))
    );
    p += flow * (0.020 + aRole * 0.13) * (0.30 + uMixBody) * uFlow;

    /* --- 待机漂移：三轴不同频率，否则整团同步晃（像果冻） */
    p += vec3(
      sin(t * 0.31 + aSeed.x * 6.283),
      sin(t * 0.24 + aSeed.y * 6.283),
      sin(t * 0.19 + aSeed.z * 6.283)
    ) * 0.055 * uMixIdle;

    vec4 mv = modelViewMatrix * vec4(p, 1.0);

    /* --- 尺寸分档：星芒 / 中间 / 光晕。
           一个 draw call 里差 40 倍，只有实例化四边形做得到。 */
    float cls = floor(aSeed.w);
    float fr  = fract(aSeed.w);
    float sz = cls < 0.5 ? mix(0.0042, 0.0110, fr)
             : cls < 1.5 ? mix(0.0120, 0.0250, fr)
             :             mix(0.0400, 0.1000, fr);
    sz *= 1.0 + uBeat * 0.30 + uLevel * 0.22;
    sz *= 1.0 + aRole * 0.45 * uMixBody;        // 瀑布末端更大更虚
    mv.xy += position.xy * sz;
    gl_Position = projectionMatrix * mv;

    /* --- 颜色：**亮度梯度按"离头部中心"给，不是离原点距离**。
       这是之前最要命的一处反了：按离原点算，躯干中心 heat=1（暖白）、
       头顶 heat=0.31（冷蓝），结果最亮的在白肚子上、头反而暗成一团，
       截图读出来就是"白团 + 一顶绿帽子"。 */
    float heatIdle = clamp(1.0 - length(p) * 0.80, 0.0, 1.0);
    float heatBody = clamp(1.0 - length(p - vec3(0.0, 0.86, 0.0)) * 0.75, 0.0, 1.0);
    float heat = mix(heatIdle, heatBody, uMixBody);
    vec3 cool = vec3(0.06, 0.42, 1.00);
    vec3 warm = vec3(0.70, 0.93, 1.00);
    vec3 col = mix(cool, warm, heat * heat);
    col = mix(col, vec3(0.30, 0.95, 1.00), uMixCard * aCardW);

    /* 头肩再抬一档：人是"从上往下看"的，头必须是视觉锚点。
       梯度已经在 heat 里给过，这里只补一点，避免和 heat 重复计算。 */
    float headness = 1.0 - smoothstep(0.22, 1.05,
                                      length(p - vec3(0.0, 0.86, 0.0)));
    float hb = mix(1.0, mix(0.62, 1.25, headness), uMixBody);
    float lowFade = mix(1.0, 0.60, smoothstep(0.55, 1.0, aRole) * uMixBody);
    vCol = col * hb * lowFade * (1.0 + uFlash * 1.6);

    /* --- 透明度：**加色混合下这个数字要非常克制**。
           一个 720px 的方框里塞 4 万颗粒子，头部那个球只占 1 万像素，
           单颗 alpha 上到 0.5 就必然烧成白团 —— 辉光再一叠就彻底没形。 */
    float base = cls < 0.5 ? 0.46 : cls < 1.5 ? 0.115 : 0.020;
    vHalo = cls < 1.5 ? 0.0 : 1.0;
    /* 深度衰减：靠前的粒子亮、靠后的暗。加色混合没有遮挡关系，
       没有这一条就是一张平的贴纸，看不出体积。 */
    /* 音量对**单颗透明度**几乎不加权（只 0.02）：加色混合里 4.6 万颗
       一叠加，0.22 的加权就够把躯干推到 255。音量的存在感交给
       "收缩 10% + 辉光 +0.42" 去给，那两样不会烧穿。 */
    vA = base * uOpacity * (1.0 + uBeat * 0.45 + uLevel * 0.02)
       * (0.50 + 0.50 * smoothstep(-0.45, 0.45, p.z));

    /* 核心态的**硬边**：球壳在侧视方向的投影密度是发散的，最外圈会挤成
       一道亮环，整颗读起来像高尔夫球而不是能量核。按投影半径把最外圈压暗，
       边缘就变成"能量往外渗"。只在 core 态生效。 */
    float rim = length(p.xy) * 1.47;        // 除以核心球半径 0.68
    vA *= mix(1.0, mix(1.0, 0.30, smoothstep(0.80, 1.0, rim)), uMixCore);
  }`;

  const FS = `
  precision highp float;

  varying vec2 vUv;
  varying vec3 vCol;
  varying float vA;
  varying float vHalo;

  void main(){
    vec2 d = vUv - 0.5;
    float r = length(d) * 2.0;
    if (r > 1.0) discard;

    /* 两个瓣：紧的核心 + 宽的晕。只有核心是"点"，晕是"能量"。 */
    float core = exp(-r * r * 7.0);
    float halo = pow(max(0.0, 1.0 - r), 3.0);
    float a = (core * 0.80 + halo * 0.55) * vA;
    if (a < 0.002) discard;

    gl_FragColor = vec4(vCol, a);
  }`;

  /* ============================================================ 场景搭建 */
  /* 尊重系统的"减少动态效果"。
     **不是"关掉动画"，是"换成静态但状态仍然可见"** —— 需求原话是
     "切静态渐变，不消失状态"。所以：时间冻结、音频驱动归零、拖影关闭、
     形态切换瞬时完成；但五套目标位置、辉光、颜色全部保留，
     切状态照样一眼能认出来。直接不画等于"坏了"，那是错的。 */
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

  /* **画布必须不透明。** 这一条踩过坑：UnrealBloomPass 的合成材质是
     AdditiveBlending（SRC_ALPHA, ONE），会把辉光色乘一遍 alpha；
     AfterimagePass 的 when_gt(texelOld, 0.1) 连 alpha 通道一起截断。
     这两个 pass 都是按"不透明场景"写的，透明画布会让辉光被二次衰减、
     拖影在 alpha<0.1 处硬切。画布不透明后 alpha 恒为 1，全部恢复正常。
     画布边缘用 CSS mask 羽化，所以不会出现一个黑方块。 */
  const renderer = new THREE.WebGLRenderer({
    canvas,
    antialias: false,
    powerPreference: "high-performance",
  });
  renderer.setClearColor(0x04070e, 1);
  renderer.autoClear = true;

  /* --- 背景星云：一层全屏径向渐变，让"深空"不是纯黑 ------------
     不放在 CSS 里，因为画布不透明会盖住页面背景。这一层顺便压掉
     8bit 渐变的色带（末尾加了 dither 噪声）。 */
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
        vec3 inner = vec3(0.050, 0.115, 0.200);
        vec3 outer = vec3(0.008, 0.016, 0.032);
        vec3 c = mix(inner, outer, smoothstep(0.04, 0.66, r));
        c += vec3(0.02, 0.05, 0.09) * uLevel * (1.0 - smoothstep(0.0, 0.5, r));
        /* dither：±1/255 的噪声，消掉深色渐变的色带 */
        float n = fract(sin(dot(vUv, vec2(12.9898, 78.233))) * 43758.5453);
        /* 缩成小圆点时整块星云要一起变暗，否则画布边缘会露出一块
           比页面底色亮的圆斑 —— 看起来像贴了个灰色的圆。 */
        gl_FragColor = vec4((c + (n - 0.5) * 0.004) * uDim, 1.0);
      }`,
    depthTest: false,
    depthWrite: false,
  });
  const bgMesh = new THREE.Mesh(new THREE.PlaneGeometry(1, 1), bgMat);
  bgMesh.frustumCulled = false;
  bgMesh.renderOrder = -1;
  scene.add(bgMesh);

  /* --- 几何：一个 quad + 每实例属性 --- */
  const base = new THREE.PlaneGeometry(1, 1);
  const geo = new THREE.InstancedBufferGeometry();
  geo.index = base.index;
  geo.setAttribute("position", base.getAttribute("position"));
  geo.setAttribute("uv", base.getAttribute("uv"));
  geo.instanceCount = COUNT;

  const body = buildBody(COUNT);
  const core = buildCore(COUNT);
  const idle = buildIdle(COUNT);
  const card = buildCard(COUNT);

  const seed = new Float32Array(COUNT * 4);
  const cardW = new Float32Array(COUNT);

  /* 粒子顺序打乱。**必须打乱** —— 自适应降帧是砍 instanceCount，
     而数组是按语义顺序生成的（先头后腿），不打乱的话降级就等于
     "人形没有下半身"。这个 bug 在满帧机器上永远看不见。 */
  const perm = new Uint32Array(COUNT);
  for (let i = 0; i < COUNT; i++) perm[i] = i;
  for (let i = COUNT - 1; i > 0; i--) {
    const j = (Math.random() * (i + 1)) | 0;
    const tmp = perm[i]; perm[i] = perm[j]; perm[j] = tmp;
  }

  const aIdle = new Float32Array(COUNT * 3);
  const aCore = new Float32Array(COUNT * 3);
  const aBody = new Float32Array(COUNT * 3);
  const aCard = new Float32Array(COUNT * 3);
  const aRole = new Float32Array(COUNT);

  for (let k = 0; k < COUNT; k++) {
    const i = perm[k];
    aIdle[k * 3] = idle[i * 3]; aIdle[k * 3 + 1] = idle[i * 3 + 1]; aIdle[k * 3 + 2] = idle[i * 3 + 2];
    aCore[k * 3] = core[i * 3]; aCore[k * 3 + 1] = core[i * 3 + 1]; aCore[k * 3 + 2] = core[i * 3 + 2];
    aBody[k * 3] = body.pos[i * 3]; aBody[k * 3 + 1] = body.pos[i * 3 + 1]; aBody[k * 3 + 2] = body.pos[i * 3 + 2];
    aCard[k * 3] = card[i * 3]; aCard[k * 3 + 1] = card[i * 3 + 1]; aCard[k * 3 + 2] = card[i * 3 + 2];
    aRole[k] = body.role[i];

    seed[k * 4] = Math.random();
    seed[k * 4 + 1] = Math.random();
    seed[k * 4 + 2] = Math.random();

    /* 尺寸档位：62% 星芒 / 28% 中间 / 10% 光晕。
       下半身多给光晕 —— 雾是"糊"的，不是"点"的。 */
    const s = Math.random();
    let cls = s < 0.62 ? 0 : s < 0.90 ? 1 : 2;
    if (aRole[k] > 0.55 && Math.random() < 0.35) cls = 2;
    seed[k * 4 + 3] = cls + Math.random();

    /* 前 22% 的粒子负责全息卡。**固定的一撮** ——
       每帧随机挑会让卡片闪成噪点。 */
    cardW[k] = k < COUNT * 0.22 ? 1 : 0;
  }

  const mkAttr = (arr, size) => new THREE.InstancedBufferAttribute(arr, size);

  geo.setAttribute("aIdle", mkAttr(aIdle, 3));
  geo.setAttribute("aCore", mkAttr(aCore, 3));
  geo.setAttribute("aBody", mkAttr(aBody, 3));
  geo.setAttribute("aCard", mkAttr(aCard, 3));
  geo.setAttribute("aSeed", mkAttr(seed, 4));
  geo.setAttribute("aRole", mkAttr(aRole, 1));
  geo.setAttribute("aCardW", mkAttr(cardW, 1));

  const uniforms = {
    uTime: { value: 0 },
    uMixIdle: { value: 1 },
    uMixCore: { value: 0 },
    uMixBody: { value: 0 },
    uMixCard: { value: 0 },
    uLevel: { value: 0 },
    uBeat: { value: 0 },
    uRipple: { value: 0 },
    uFlash: { value: 0 },
    uOpacity: { value: 0.9 },
    uFlow: { value: 0.7 },
  };

  const mat = new THREE.ShaderMaterial({
    uniforms,
    vertexShader: VS,
    fragmentShader: FS,
    transparent: true,
    blending: THREE.AdditiveBlending,   // 深空 + 加色 = 重叠处更亮，星海的必要条件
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

  const trail = new AfterimagePass(0.74);
  trail.enabled = !REDUCED;
  composer.addPass(trail);

  /* threshold 0.26 → 0.42：原来整具身体都在阈值之上，Bloom 的最低几级 mip
     （720 画布 → 半分辨率 → 再五级 → 11px）里全是一块 DC 亮斑，上采样回来
     就是腰上那条**边界笔直**的横条。这不是"粒子太亮"，是辉光把大面积中亮度
     当成了光源。抬阈值 = 只让能量最密的地方发光。
     radius 0.72 → 0.62：散得太开，人形边缘会被糊掉。
     分辨率 0.5 → 0.8：mip 起点越大，最低一级越不容易糊成方块。 */
  const bloom = new UnrealBloomPass(new THREE.Vector2(1, 1), 1.30, 0.62, 0.42);
  composer.addPass(bloom);

  /* ============================================================ 状态机 */
  const STATES = {
    idle:      { idle: 1, core: 0,    body: 0,    card: 0,    op: 0.46, flow: 0.55, bloom: 0.55, ripple: 0 },
    listening: { idle: 0, core: 1,    body: 0,    card: 0,    op: 1.00, flow: 0.75, bloom: 1.20, ripple: 1 },
    thinking:  { idle: 0, core: 0.04, body: 0.96, card: 0.15, op: 1.00, flow: 1.00, bloom: 1.30, ripple: 0 },
    speaking:  { idle: 0, core: 0,    body: 1,    card: 0,    op: 1.00, flow: 1.15, bloom: 1.45, ripple: 0 },
    confirm:   { idle: 0, core: 0,    body: 0.94, card: 0.18, op: 1.00, flow: 0.90, bloom: 1.30, ripple: 0 },
  };

  /* 后端发来的是 idle/listen/think/talk/confirm（见 pipeline.STATES），
     这里用更长的名字。**两边都要认**，否则 set("listen") 会落到 idle，
     表现为"喊醒了但球没反应"，而且一行报错都没有。 */
  const ALIAS = {
    listen: "listening", think: "thinking", talk: "speaking",
    idle: "idle", listening: "listening", thinking: "thinking",
    speaking: "speaking", confirm: "confirm",
  };

  let stateName = "idle";
  const cur = { idle: 1, core: 0, body: 0, card: 0, op: 0.58, flow: 0.55,
                bloom: 0.55, ripple: 0 };
  let want = STATES.idle;

  /* 验收/调参用：把某个量钉住。正常运行时全是 null，不生效。
     没有它就没法量"起音把人抬了多少像素" —— 截图有 200~400ms 延迟，
     而 beat 的衰减常数只有 0.22s，等快门按下去它已经掉回一半，
     量出来永远偏小。这不是给用户的功能，是给验证脚本的。 */
  const PIN = { beat: null, level: null };

  let level = 0, smLevel = 0;
  let fastEnv = 0, slowEnv = 0, beat = 0;
  let flash = 0, boost = 0;

  function set(name) {
    const s = ALIAS[name] || "idle";
    stateName = s;
    want = STATES[s];
    document.body.dataset.echo = s;      // CSS 靠这个属性压暗界面 / 露全息卡
  }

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

    /* 非对话页时容器缩到 132px，同样的粒子数挤在 1/30 的面积里，
       加色叠加会直接糊成一块灰白。**画布小就少画、画淡** ——
       它在那里只是"它还活着"，不该抢戏。 */
    small = Math.min(1, W / 340);
    geo.instanceCount = Math.max(1200, Math.round(COUNT * Math.min(1, 0.18 + 0.82 * small)));
    syncCard();
  }

  /* 全息卡的 DOM 位置由世界坐标反算 —— 这样改相机/改卡片尺寸时
     不用同时改 CSS 百分比，两边永远不会错位。 */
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

  function loop(now) {
    if (!alive) return;
    raf = requestAnimationFrame(loop);

    const dt = Math.min(0.064, (now - last) / 1000) || 0.016;
    last = now;
    const sec = (now - t0) / 1000;

    /* --- 权重插值。boost>0（唤醒）时用更陡的曲线，0.4 秒内坍缩完。 */
    /* 减动效时形态瞬时切换：过渡本身也是一种运动 */
    const k = REDUCED ? 1 : (1 - Math.pow(boost > 0 ? 0.0006 : 0.0035, dt));
    cur.idle += (want.idle - cur.idle) * k;
    cur.core += (want.core - cur.core) * k;
    cur.body += (want.body - cur.body) * k;
    cur.card += (want.card - cur.card) * k;
    cur.op += (want.op - cur.op) * k;
    cur.flow += (want.flow - cur.flow) * k;
    cur.bloom += (want.bloom - cur.bloom) * k;
    cur.ripple += (want.ripple - cur.ripple) * k;
    if (boost > 0) {
      boost -= dt;
      if (boost <= 0) boost = 0;
    }

    /* --- 音频包络：快包络减慢包络 = 起音。
       **必须用显式时间常数（exp(-dt/tau)），不能用 pow(x, dt) 拍脑袋。**
       快包络要和脉冲周期拉开一个数量级：说话的音节是 150~250ms，
       快包络就得 45ms、慢包络 340ms，差值才有意义。
       两个包络都取 300ms 的话差值恒等于 0，beat 永远是 0 —— 表现为
       "音乐在放，粒子一动不动"，而且不报任何错。 */
    fastEnv += (level - fastEnv) * (1 - Math.exp(-dt / 0.030));
    slowEnv += (level - slowEnv) * (1 - Math.exp(-dt / 0.700));
    const onset = Math.max(0, fastEnv - slowEnv);
    /* 增益 4.5 而不是 2.6：慢包络如果只比快包络慢 7 倍，一段连续鼓点会把
       它顶到均值附近，差值被吃掉 —— 表现为"前奏有反应，副歌反而没反应"。
       拉开到 23 倍之后，脉冲串的差值稳定在 0.18 左右，×4.5 才能到 0.8。
       衰减 0.22s 是为了让每一下鼓点之间有回落，而不是糊成一团。 */
    beat = Math.max(beat * Math.exp(-dt / 0.22), Math.min(1, onset * 7.0));
    smLevel += (level - smLevel) * (1 - Math.exp(-dt / 0.12));
    if (flash > 0) flash = Math.max(0, flash - dt * 1.9);

    /* 时间冻结在 0.9s：涟漪、漂移、噪声流场全部定住，
       但**每一态的"形状"还在**，所以状态依然读得出来。 */
    uniforms.uTime.value = REDUCED ? 0.9 : sec;
    uniforms.uMixIdle.value = cur.idle;
    uniforms.uMixCore.value = cur.core;
    uniforms.uMixBody.value = cur.body;
    uniforms.uMixCard.value = cur.card;
    uniforms.uOpacity.value = cur.op * (0.22 + 0.78 * small * small);
    uniforms.uFlow.value = REDUCED ? 0 : cur.flow;
    const lvOut = PIN.level != null ? PIN.level : smLevel;
    const btOut = PIN.beat != null ? PIN.beat : beat;
    uniforms.uLevel.value = REDUCED ? 0 : lvOut;
    uniforms.uBeat.value = REDUCED ? 0 : btOut;
    uniforms.uRipple.value = cur.ripple;
    uniforms.uFlash.value = flash;
    bgMat.uniforms.uLevel.value = smLevel * 0.9 + beat * 0.5;
    bgMat.uniforms.uDim.value = 0.10 + 0.90 * small * small;

    /* --- 辉光跟着音量和起音走：这才是"能量爆发" */
    /* 音量的视觉存在感主要靠这一行（+0.42）和收缩 10%。原来给 0.85，
       配上 alpha 加权和 30% 收缩，三个增益相乘直接把画面推到全白。 */
    bloom.strength = cur.bloom +
      (REDUCED ? 0 : lvOut * 0.42 + btOut * 1.4 + flash * 2.2);
    bloom.radius = 0.80 + lvOut * 0.12;
    trail.uniforms["damp"].value = 0.74 + smLevel * 0.05;

    composer.render();

    /* --- 自适应降级。降的是 instanceCount（顺序已打乱，砍得均匀）
           和 bloom 分辨率，不是降帧率 —— 卡顿比稀疏更难受。 */
    frames++;
    fpsAcc += dt;
    if (fpsAcc >= 0.5) {
      fps = frames / fpsAcc;
      frames = 0;
      fpsAcc = 0;
      if (!LOW && small > 0.6 && fps < 42 &&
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
    level(v) { level = clamp(Number(v) || 0, 0, 1); },

    /* 唤醒：一次闪光 + 陡曲线坍缩。音频那边的"叮"由 app.js 的 CHIME 给，
       这里只负责视觉上的"星核诞生"。 */
    awaken() {
      flash = 1;
      boost = 0.55;
      set("listening");
    },

    dbg() {
      return {
        state: stateName,
        fps: +fps.toFixed(1),
        count: geo.instanceCount,
        total: COUNT,
        level: +uniforms.uLevel.value.toFixed(2),
        beat: +uniforms.uBeat.value.toFixed(2),
        bloom: +bloom.strength.toFixed(2),
        mix: {
          idle: +cur.idle.toFixed(2), core: +cur.core.toFixed(2),
          body: +cur.body.toFixed(2), card: +cur.card.toFixed(2),
        },
        w: W, h: H, dpr,
      };
    },
  };
  window.ORB = window.ECHO;
  /* 调参用：把后处理对象挂出来，方便在控制台/探针里单独关掉某一环，
     定位"到底是基础渲染过曝还是辉光过曝"。不影响正常逻辑。 */
  window.ECHO._fx = { bloom, trail, uniforms, bgMat, pin: PIN };

  /* ============================================================ 启动 */
  set("idle");
  resize();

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
  /* 容器尺寸变化（换页时 #orbWrap 会缩成小圆点）不一定触发 window.resize */
  if (window.ResizeObserver) {
    new ResizeObserver(() => {
      clearTimeout(rt);
      rt = setTimeout(resize, 120);
    }).observe(canvas.parentElement || canvas);
  }

  raf = requestAnimationFrame((t) => { last = t; t0 = t; loop(t); });

  /* 页面隐藏时停 RAF —— 后台标签页继续跑 bloom 是纯烧电。 */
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
