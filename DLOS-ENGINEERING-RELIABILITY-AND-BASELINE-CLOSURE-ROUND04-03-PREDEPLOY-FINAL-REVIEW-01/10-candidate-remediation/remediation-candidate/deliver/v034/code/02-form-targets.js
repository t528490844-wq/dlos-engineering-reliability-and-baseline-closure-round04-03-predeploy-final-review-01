/* ============================================================
 * B. 形态目标生成（6 个形态）
 * 摘自 jarvis/ui/echo.js 第 157–626 行（共 1424 行）
 * fillSea / tiltX / inBall / goldClusters / buildIdle / buildCore / buildHumanoid / buildNebula / buildRing / buildRibbon
 * ============================================================ */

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

