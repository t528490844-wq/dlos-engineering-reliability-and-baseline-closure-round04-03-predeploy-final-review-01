/* ============================================================================
   starfield.js — 记忆星海
   ----------------------------------------------------------------------------
   把 facts 画成一片可以拖动旋转的星云。

   ## 为什么不用 ECharts

   需求里给的是"ECharts 3D 散点或力导向图过渡"，但那两条路都要多带
   1MB 的 echarts-gl，而且**长得不像概念图**：概念图是"发光节点 + 轨道环 +
   深空"，ECharts 的散点图是一张白底图表。这里的视觉本来就是自定义的，
   与其把 ECharts 的默认样式一条条覆盖掉，不如直接画 —— 代码量差不多，
   但每个像素都由主题变量说了算。

   ## 三个决定

   1. **坐标由 key 的哈希决定，不随机。** 刷新之后同一件事还在同一个位置，
      否则用户会觉得"记忆被打乱了"，那比列表更难用。
   2. **节点用预渲染的辉光贴图。** 每个节点现画 `createRadialGradient` 是
      每帧 100 多次渐变创建，帧率会掉到 30。贴图只生成一次（换主题时重生成），
      之后是 `drawImage`，几乎免费。
   3. **拖拽阈值 4px。** 小于 4px 算点击，大于算拖拽 —— 不设阈值的话，
      手抖一下就会把"点击查看"变成"转了一下"，用户点不开任何节点。
   ========================================================================= */
(function () {
  "use strict";

  const cv = document.getElementById("starfield");
  if (!cv) return;
  const ctx = cv.getContext("2d", { alpha: true });

  const TAU = Math.PI * 2;

  let W = 0, H = 0, dpr = 1;

  /* ------------------------------------------------------------ 状态 */
  let nodes = [];            // {key, value, tier, ts, pinned, mentions, x,y,z, sx,sy,scale,depth}
  let linkIdx = [];          // [[i, j, w], ...] 后端算好的关联，指向 nodes 下标
  let filter = "all";
  let hover = null;
  let picked = null;
  let spin = 0;              // 绕 Y 轴
  let tilt = -0.52;          // 绕 X 轴
  let zoom = 1;
  let dragging = false;
  let dragMoved = 0;
  let lastX = 0, lastY = 0;
  let idleSince = 0;         // 松手多久了，用来恢复自转
  let raf = 0;
  let running = false;

  const onSelect = { fn: null };

  /* 碎裂残留。删一颗记忆时不是让它"啪"地消失 —— 见下面的 shatter() */
  let dust = [];             // {x,y,vx,vy,life,max,r,hot}
  let shocks = [];           // {x,y,r,max,life}
  let flashes = [];          // {x,y,r,life}  星炸开那一瞬的过曝
  let lastT = 0;             // 上一帧时刻，用来算 dt

  /* ------------------------------------------------------------ 颜色 */
  function css(name, fb) {
    const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v || fb;
  }

  /* 把颜色字符串变成 [r,g,b]。只处理 #rgb/#rrggbb/rgb()/rgba()，
     够用 —— 主题变量就这几种写法。 */
  function rgb(str, fb) {
    str = (str || "").trim();
    if (!str) return fb;
    if (str[0] === "#") {
      let h = str.slice(1);
      if (h.length === 3) h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2];
      const n = parseInt(h, 16);
      if (isNaN(n)) return fb;
      return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
    }
    const m = str.match(/(\d+(?:\.\d+)?)/g);
    if (m && m.length >= 3) return [+m[0], +m[1], +m[2]];
    return fb;
  }

  let PAL = { hot: [255, 200, 97], lit: [111, 214, 255], dim: [120, 170, 210], line: [111, 214, 255] };

  function readPalette() {
    PAL = {
      hot: rgb(css("--theme-warn", "#ffc861"), [255, 200, 97]),
      lit: rgb(css("--theme-accent", "#6fd6ff"), [111, 214, 255]),
      dim: rgb(css("--theme-text-dim", "rgba(230,242,255,.64)"), [150, 190, 220]),
      line: rgb(css("--theme-accent", "#6fd6ff"), [111, 214, 255]),
    };
    sprites = {
      hot: makeSprite(PAL.hot),
      lit: makeSprite(PAL.lit),
      dim: makeSprite(PAL.dim),
    };
  }

  let sprites = {};

  /* 辉光贴图：64×64，中心亮到边缘透明。
     用"平方衰减"而不是线性 —— 线性渐变的边缘有一条看得见的硬圈。 */
  function makeSprite(c) {
    const S = 64;
    const el = document.createElement("canvas");
    el.width = el.height = S;
    const g2 = el.getContext("2d");
    const g = g2.createRadialGradient(S / 2, S / 2, 0, S / 2, S / 2, S / 2);
    g.addColorStop(0, `rgba(255,255,255,1)`);
    g.addColorStop(0.14, `rgba(${c[0]},${c[1]},${c[2]},.95)`);
    g.addColorStop(0.42, `rgba(${c[0]},${c[1]},${c[2]},.28)`);
    g.addColorStop(1, `rgba(${c[0]},${c[1]},${c[2]},0)`);
    g2.fillStyle = g;
    g2.beginPath();
    g2.arc(S / 2, S / 2, S / 2, 0, TAU);
    g2.fill();
    return el;
  }

  /* ------------------------------------------------------------ 布局 */
  /* 字符串哈希。用它决定节点位置：同一个 key 永远落在同一点。
     乘数 2654435761 是 Knuth 的黄金比例哈希，低位分布比 31 好。 */
  function hash(s) {
    let h = 2166136261;
    for (let i = 0; i < s.length; i++) {
      h ^= s.charCodeAt(i);
      h = Math.imul(h, 2654435761);
    }
    return (h >>> 0) / 4294967296;
  }

  function build(facts, ranked, links) {
    const meta = new Map();
    (ranked || []).forEach(r => meta.set(r.key, r));

    const list = Object.keys(facts || {});
    nodes = list.map(key => {
      const m = meta.get(key) || {};
      const pinned = !!m.pinned;
      const mentions = m.mention_count || 0;
      const tier = pinned ? 3 : (mentions >= 3 || m.weight_override ? 2 : 1);

      /* 三个独立哈希 → 三个互不相关的角/半径，比"随机一次然后缓存"简单，
         而且刷新后完全一致。 */
      const a = hash(key + "#a") * TAU;
      const b = hash(key + "#b");
      // 半径：重要的靠内（一眼就看到），不重要的散到外围
      const rr = tier === 3 ? 0.30 + b * 0.16
        : tier === 2 ? 0.44 + b * 0.22
          : 0.58 + b * 0.40;
      // 上下压扁到 0.22 —— 完全立体的球看起来像"粒子球"，不是"星海"
      const y = (hash(key + "#c") - 0.5) * 0.42;

      return {
        key,
        value: facts[key],
        tier, pinned, mentions,
        ts: m.updated_at || m.created_at || 0,
        retention: m.retention || "",
        confidence: m.confidence,
        source: m.source || "",
        x: Math.cos(a) * rr,
        y,
        z: Math.sin(a) * rr,
        sx: 0, sy: 0, sc: 1, depth: 0.5,
      };
    });

    // 节点太多时只保留前 160 个（按重要度、时间）。再多屏幕上也看不清，
    // 而点击命中率会掉到"点谁都是别人"。
    if (nodes.length > 160) {
      nodes.sort((p, q) => (q.tier - p.tier) || (q.ts - p.ts));
      nodes = nodes.slice(0, 160);
    }

    /* --- 关联连线：后端给的 {a,b,w}，换成节点下标。
       只有两端都还在（没被 160 截掉、没被筛掉）才留。 */
    const idx = new Map();
    nodes.forEach((n, i) => idx.set(n.key, i));
    linkIdx = [];
    (links || []).forEach(l => {
      const i = idx.get(l.a), j = idx.get(l.b);
      if (i == null || j == null || i === j) return;
      linkIdx.push([i, j, Math.max(0.05, Math.min(1, l.w || 0))]);
    });

    document.getElementById("memCount").textContent =
      nodes.length ? `${nodes.length} memories` : "";
    const empty = document.getElementById("memEmpty");
    if (empty) empty.hidden = nodes.length > 0;
  }

  /* ------------------------------------------------------------ 尺寸 */
  function resize() {
    const r = cv.getBoundingClientRect();
    if (!r.width || !r.height) return;
    const w = Math.round(r.width), h = Math.round(r.height);
    /* **尺寸没变就别动 canvas。** 给 canvas 赋 width 会清空整张画布，
       而 ResizeObserver 在属性变化后又可能再回调一次 —— 于是
       "改尺寸 → 回调 → 清空 → 改尺寸"变成每帧一次的死循环：
       画布永远是空的，帧率掉到 3。这个 bug 表现为"什么都没画"，
       但代码里一行报错都没有。 */
    if (w === W && h === H && cv.width) return;
    dpr = Math.min(2, window.devicePixelRatio || 1);
    W = w; H = h;
    cv.width = Math.round(W * dpr);
    cv.height = Math.round(H * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  if (window.ResizeObserver) new ResizeObserver(resize).observe(cv);

  /* ------------------------------------------------------------ 绘制 */
  const now = () => performance.now();

  function visible(n) {
    if (filter === "important") return n.tier >= 2;
    if (filter === "recent") {
      // 30 天内算"最近"。用相对时间而不是绝对时间戳，否则过一阵全灭。
      return !n.ts || (Date.now() / 1000 - n.ts) < 30 * 86400;
    }
    return true;
  }

  /* 帧循环外面必须有一层 try。Canvas 里任何一个 NaN 半径都会抛异常，
     而 rAF 的异常不会冒泡到 window.onerror 之外的地方 —— 症状是
     "画布一片空白，控制台什么都没有"，最难查的一类。 */
  function frame() {
    raf = requestAnimationFrame(frame);
    if (!running) return;
    if (document.body.dataset.page !== "memory") return;
    try {
      drawFrame();
    } catch (e) {
      if (!frame.err) {
        frame.err = e;
        cv.dataset.err = (e && e.message) || String(e);
        console.error("[starfield]", e);
      }
    }
  }

  function drawFrame() {

    const t = now() / 1000;
    const dt = Math.min(0.05, lastT ? t - lastT : 0.016);
    lastT = t;

    // 自转：拖拽中停，松手 2.5 秒后恢复
    if (!dragging && t - idleSince > 2.5) spin += 0.0016;

    const cy = Math.cos(spin), sy = Math.sin(spin);
    const cx = Math.cos(tilt), sx = Math.sin(tilt);
    const S = Math.min(W, H) * 0.46 * zoom;
    const CX = W / 2, CY = H / 2;

    ctx.clearRect(0, 0, W, H);
    ctx.globalCompositeOperation = "lighter";

    /* --- 轨道环：在盘面上画三条椭圆，让"这片星海有结构"这件事被看见 */
    ctx.lineWidth = 1;
    for (let i = 0; i < 3; i++) {
      const rr = S * (0.42 + i * 0.30);
      ctx.beginPath();
      ctx.strokeStyle = `rgba(${PAL.line[0]},${PAL.line[1]},${PAL.line[2]},${0.075 - i * 0.015})`;
      // 椭圆在盘面坐标系里是圆，压扁由 tilt 造成 —— 所以这里画圆，
      // 用 ellipse 的 ry 做透视压缩
      ctx.ellipse(CX, CY, rr, rr * Math.abs(cx) * 0.55 + 2, 0, 0, TAU);
      ctx.stroke();
    }

    /* --- 投影 */
    for (let i = 0; i < nodes.length; i++) {
      const n = nodes[i];
      const x1 = n.x * cy + n.z * sy;
      const z1 = -n.x * sy + n.z * cy;
      const y2 = n.y * cx - z1 * sx;
      const z2 = n.y * sx + z1 * cx;

      const persp = 1.9 / (1.9 + z2 * 0.55);
      n.sx = CX + x1 * S * persp;
      n.sy = CY + y2 * S * persp;
      n.depth = (z2 + 1) / 2;
      n.sc = persp;
    }

    /* --- 连线。
       优先画**后端算出来的关联**（事件共现 + 字面重合），画成流动的虚线；
       后端没给（老数据、接口失败）时退回"同层且靠近"的几何连线 ——
       那种线只说明"它俩挨得近"，不说明它俩有关系，所以更淡。 */
    ctx.lineWidth = 0.6;
    if (linkIdx.length) {
      /* 虚线在流：偏移随时间走，看着像"关系是活的"。
         **画两层** —— 一层宽而淡当光晕，一层细而亮当线本身。
         只画一层细线的话，0.6px、alpha 0.13 在 1:1 屏上基本看不见，
         用户会以为"这功能没做"。 */
      ctx.setLineDash([3, 5]);
      ctx.lineDashOffset = -(t * 16) % 8;
      for (let pass = 0; pass < 2; pass++) {
        ctx.lineWidth = pass === 0 ? 3.2 : 1;
        for (let k2 = 0; k2 < linkIdx.length; k2++) {
          const [ia, ib, w] = linkIdx[k2];
          const a = nodes[ia], b = nodes[ib];
          if (!visible(a) || !visible(b)) continue;
          const al = (0.24 + w * 0.60) * Math.min(a.depth, b.depth);
          if (al < 0.02) continue;
          ctx.strokeStyle = `rgba(${PAL.line[0]},${PAL.line[1]},${PAL.line[2]},`
            + `${(pass === 0 ? al * 0.34 : al).toFixed(3)})`;
          ctx.beginPath();
          ctx.moveTo(a.sx, a.sy);
          ctx.lineTo(b.sx, b.sy);
          ctx.stroke();
        }
      }
      ctx.setLineDash([]);
      ctx.lineWidth = 0.6;

      /* --- 突触脉冲（v0.34 记忆脑网络）：每条关联上有一颗信号沿线
         单向滑行，速度/相位按两端节点确定（同一对节点不会同步）。
         线是"关系存在"，脉冲是"关系正在被激活"—— 只在有关联的
         节点之间出现，不另造连线。 */
      for (let k2 = 0; k2 < linkIdx.length; k2++) {
        const [ia, ib, w] = linkIdx[k2];
        const a = nodes[ia], b = nodes[ib];
        if (!visible(a) || !visible(b)) continue;
        const dep = Math.min(a.depth, b.depth);
        const al = (0.24 + w * 0.60) * dep;
        if (al < 0.05) continue;
        const ph = ((ia * 7 + ib * 13) % 29) / 29;
        const u = (t * (0.16 + w * 0.22) + ph) % 1;
        const px = a.sx + (b.sx - a.sx) * u;
        const py = a.sy + (b.sy - a.sy) * u;
        const sz = (7 + w * 7) * (0.55 + dep * 0.75);
        /* 两头淡入淡出，别让脉冲在端点"凭空出现/消失" */
        const fade = Math.sin(Math.PI * u);
        ctx.globalAlpha = Math.min(1, al * 2.4) * fade;
        ctx.drawImage(sprites.hot, px - sz / 2, py - sz / 2, sz, sz);
      }
      ctx.globalAlpha = 1;
    } else {
      for (let i = 0; i < nodes.length; i++) {
        const a = nodes[i];
        if (!visible(a)) continue;
        for (let j = i + 1; j < nodes.length; j++) {
          const b = nodes[j];
          if (a.tier !== b.tier || !visible(b)) continue;
          // 角度差在 0.55rad 以内才连，避免横穿整个盘面
          const d = Math.hypot(a.x - b.x, a.y - b.y, a.z - b.z);
          if (d > 0.42) continue;
          const al = (1 - d / 0.42) * 0.13 * Math.min(a.depth, b.depth);
          if (al < 0.015) continue;
          ctx.strokeStyle = `rgba(${PAL.line[0]},${PAL.line[1]},${PAL.line[2]},${al})`;
          ctx.beginPath();
          ctx.moveTo(a.sx, a.sy);
          ctx.lineTo(b.sx, b.sy);
          ctx.stroke();
        }
      }
    }

    /* --- 节点。远的先画 */
    const ord = nodes.slice().sort((p, q) => p.depth - q.depth);
    for (let i = 0; i < ord.length; i++) {
      const n = ord[i];
      const on = visible(n);
      const isHot = n.tier === 3;
      const isPicked = picked && picked.key === n.key;
      const isHover = hover === n;

      // 基础尺寸：重要度 + 深度 + 状态
      /* 尺寸要给得比"想看到的点"大三四倍：辉光贴图的亮核只占整张
         贴图的 ~30%，给 12px 最后只看得见 4px 的一个点，和背景星点
         分不出来。 */
      let base = (isHot ? 46 : n.tier === 2 ? 34 : 24) * n.sc;
      base *= 0.62 + n.depth * 0.75;
      if (isPicked) base *= 1.5;
      else if (isHover) base *= 1.22;

      // 不可见（被筛掉）的节点留一颗极暗的小星，让"这里还有东西"成立
      let alpha = on ? (0.45 + n.depth * 0.55) : 0.12;
      if (!on) base *= 0.55;

      const sp = isHot ? sprites.hot : n.tier === 2 ? sprites.lit : sprites.dim;
      ctx.globalAlpha = alpha;
      ctx.drawImage(sp, n.sx - base / 2, n.sy - base / 2, base, base);

      // 核心点：贴图中心是白的，再补一个实心小点让"星"更实
      if (on) {
        ctx.globalAlpha = alpha;
        ctx.fillStyle = isHot ? "#fff6e0" : "#ffffff";
        ctx.beginPath();
        ctx.arc(n.sx, n.sy, Math.max(1, base * 0.085), 0, TAU);
        ctx.fill();
      }
    }

    /* --- 尘埃。删掉的那颗星在这里散掉。
       粒子用预渲染的辉光贴图而不是 arc+fill —— 60 颗软边圆每帧 fill
       在白主题下会糊成一片灰。 */
    if (dust.length) {
      for (let i = dust.length - 1; i >= 0; i--) {
        const p = dust[i];
        p.life += dt;
        if (p.life >= p.max) { dust.splice(i, 1); continue; }
        // 边飘边减速。上浮只给一点点：给多了整团会像烟一样往上飘，
        // 看不出"炸开"，只看出"冒烟"。
        p.vx *= 1 - 1.6 * dt;
        p.vy = p.vy * (1 - 1.6 * dt) - 2.2 * dt;
        p.x += p.vx * dt * 60;
        p.y += p.vy * dt * 60;

        const k = p.life / p.max;
        // 先亮后暗：0→0.15 快速亮起，之后指数衰减
        const al = (k < 0.15 ? k / 0.15 : 1) * Math.pow(1 - k, 1.7) * 0.9;
        const sz = p.r * (1 + k * 1.6) * 6;
        ctx.globalAlpha = al;
        ctx.drawImage(p.hot ? sprites.hot : sprites.dim,
                      p.x - sz / 2, p.y - sz / 2, sz, sz);
      }
    }

    /* --- 冲击波：一圈极薄的环，说明"这里刚刚炸了一颗" */
    if (shocks.length) {
      ctx.lineWidth = 1;
      for (let i = shocks.length - 1; i >= 0; i--) {
        const s = shocks[i];
        s.life += dt;
        const k = s.life / 0.62;
        if (k >= 1) { shocks.splice(i, 1); continue; }
        ctx.strokeStyle = `rgba(${PAL.line[0]},${PAL.line[1]},${PAL.line[2]},${(1 - k) * 0.5})`;
        ctx.beginPath();
        ctx.arc(s.x, s.y, s.r + (s.max - s.r) * (1 - Math.pow(1 - k, 2)), 0, TAU);
        ctx.stroke();
      }
    }

    /* --- 过曝：星死的那一瞬先亮一下再散。没有这一下，尘埃像是
       "凭空出现"的，看不出源头在这儿。只活 0.26 秒。 */
    if (flashes.length) {
      for (let i = flashes.length - 1; i >= 0; i--) {
        const f = flashes[i];
        f.life += dt;
        const k = f.life / 0.26;
        if (k >= 1) { flashes.splice(i, 1); continue; }
        const r = f.r * (1 + k * 1.4);
        ctx.globalAlpha = Math.pow(1 - k, 2) * 0.85;
        ctx.drawImage(sprites.hot, f.x - r, f.y - r, r * 2, r * 2);
      }
      ctx.globalAlpha = 1;
    }

    ctx.globalAlpha = 1;
    ctx.globalCompositeOperation = "source-over";

    /* --- 标签。只给重要节点和悬停/选中的画字，否则满屏都是字。
       文字不能用 lighter 混合，否则在亮节点上会糊掉 —— 所以放在
       composite 恢复之后。 */
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    for (let i = 0; i < ord.length; i++) {
      const n = ord[i];
      /* 节点少的时候全标 —— 七个点不写字，用户不知道这片星海是什么。
         多了以后只标重要的，否则满屏都是字。 */
      const show = nodes.length <= 14 || n.tier === 3 || n === hover
        || (picked && picked.key === n.key);
      if (!show || !visible(n)) continue;
      const label = n.key.length > 14 ? n.key.slice(0, 13) + "…" : n.key;
      const y = n.sy + (n.tier === 3 ? 18 : 13) * n.sc;
      ctx.font = `${n.tier === 3 ? 11 : 10}px "Segoe UI", "Microsoft YaHei UI", sans-serif`;
      ctx.fillStyle = `rgba(10,18,28,${0.35 * n.depth})`;
      ctx.fillText(label, n.sx + 0.5, y + 0.5);
      ctx.fillStyle = `rgba(255,255,255,${(0.55 + n.depth * 0.4) * (filter === "all" ? 1 : 0.9)})`;
      ctx.fillText(label, n.sx, y);
    }
  }

  /* ------------------------------------------------------------ 碎裂
     "忘掉"这个动作不该表现为"那一项从列表里没了" —— 那是数据库的行为。
     星海里的一颗星是一段记忆，它应该炸成一把尘埃，向外飘、边飘边暗，
     一两秒后什么都没有。这样用户能感觉到"确实失去了点什么"，
     而不是"页面刷新了一下"。 */
  function shatter(key) {
    const i = nodes.findIndex(n => n.key === key);
    if (i < 0) return false;
    const n = nodes[i];
    // 记忆页没打开时 sc 还没算过，兜个 1，否则整把尘埃都是 NaN 坐标
    const sc = n.sc || 1;
    const base = (n.tier === 3 ? 46 : n.tier === 2 ? 34 : 24) * sc;
    const cx = n.sx, cy = n.sy;
    const hot = n.tier === 3;

    // 粒子数跟着星的大小走：大星炸得碎，小星别糊一脸
    const N = Math.round(38 + base * 0.55);
    for (let k = 0; k < N; k++) {
      const a = (k / N) * TAU + (Math.random() - 0.5) * 0.5;
      const v = (0.5 + Math.random() * 1.8) * Math.max(1.1, base * 0.075);
      // 起始半径也抖一下。全从一个同心圆上出发的话，前几帧是一圈
      // 规规矩矩的环 —— 看着像波纹，不像碎屑。
      const r0 = base * (0.04 + Math.random() * 0.22);
      dust.push({
        x: cx + Math.cos(a) * r0,
        y: cy + Math.sin(a) * r0,
        vx: Math.cos(a) * v,
        vy: Math.sin(a) * v * 0.88,
        life: 0,
        max: 0.85 + Math.random() * 0.95,
        r: 0.9 + Math.random() * 1.7,
        hot: hot && Math.random() < 0.5,
      });
    }
    shocks.push({ x: cx, y: cy, r: base * 0.22, max: base * 1.55, life: 0 });
    flashes.push({ x: cx, y: cy, r: base * 0.55, life: 0 });

    // 立刻从节点表里摘掉：否则下一帧它还在这儿，尘埃就白炸了
    nodes.splice(i, 1);
    if (picked && picked.key === key) picked = null;
    if (hover && hover.key === key) hover = null;
    const cnt = document.getElementById("memCount");
    if (cnt) cnt.textContent = nodes.length ? `${nodes.length} memories` : "";
    const empty = document.getElementById("memEmpty");
    if (empty) empty.hidden = nodes.length > 0;
    return true;
  }

  /* ------------------------------------------------------------ 交互 */
  function pick(mx, my) {
    let best = null, bd = 26 * 26;
    for (let i = 0; i < nodes.length; i++) {
      const n = nodes[i];
      if (!visible(n)) continue;
      const dx = n.sx - mx, dy = n.sy - my;
      const d = dx * dx + dy * dy;
      // 近的优先：同样距离时选靠前的，符合"点到了前面那颗"的直觉
      if (d < bd || (Math.abs(d - bd) < 4 && best && n.depth > best.depth)) {
        bd = d;
        best = n;
      }
    }
    return best;
  }

  function local(e) {
    const r = cv.getBoundingClientRect();
    return [e.clientX - r.left, e.clientY - r.top];
  }

  cv.addEventListener("pointerdown", e => {
    dragging = true;
    dragMoved = 0;
    lastX = e.clientX;
    lastY = e.clientY;
    cv.classList.add("dragging");
    try { cv.setPointerCapture(e.pointerId); } catch (_) {}
  });

  cv.addEventListener("pointermove", e => {
    const [mx, my] = local(e);
    if (dragging) {
      const dx = e.clientX - lastX;
      const dy = e.clientY - lastY;
      lastX = e.clientX;
      lastY = e.clientY;
      dragMoved += Math.abs(dx) + Math.abs(dy);
      spin += dx * 0.005;
      // 俯仰夹在 ±1.1rad：超过这个角度盘面会翻过来，背面朝前看着很怪
      tilt = Math.max(-1.1, Math.min(1.1, tilt + dy * 0.004));
      return;
    }
    const h = pick(mx, my);
    if (h !== hover) {
      hover = h;
      cv.style.cursor = h ? "pointer" : "grab";
    }
  });

  function endDrag(e) {
    if (!dragging) return;
    dragging = false;
    idleSince = now() / 1000;
    cv.classList.remove("dragging");
    // 位移小于 4px 视为点击 —— 见文件头的第 3 条决定
    if (dragMoved < 4) {
      const [mx, my] = local(e);
      const n = pick(mx, my);
      if (n) {
        picked = n;
        if (onSelect.fn) onSelect.fn(n);
      } else {
        picked = null;
        if (onSelect.fn) onSelect.fn(null);
      }
    }
  }
  cv.addEventListener("pointerup", endDrag);
  cv.addEventListener("pointercancel", endDrag);

  cv.addEventListener("wheel", e => {
    e.preventDefault();
    zoom = Math.max(0.62, Math.min(2.3, zoom * (e.deltaY > 0 ? 0.92 : 1.08)));
  }, { passive: false });

  /* ------------------------------------------------------------ 启停 */
  function start() {
    if (running) return;
    running = true;
    resize();
    raf = requestAnimationFrame(frame);
  }
  function stop() {
    running = false;
    if (raf) cancelAnimationFrame(raf);
    raf = 0;
  }

  window.addEventListener("jarvis:theme", () => {
    readPalette();
    resize();
  });

  window.addEventListener("jarvis:page", e => {
    if (e.detail === "memory") start();
    else stop();
  });

  readPalette();
  resize();

  /* ------------------------------------------------------------ 对外 */
  window.STAR = {
    setData(facts, ranked, links) {
      build(facts, ranked, links);
      // 数据变了以后选中态可能失效（那条 fact 被删了）
      if (picked && !nodes.some(n => n.key === picked.key)) picked = null;
    },
    setFilter(f) {
      filter = f;
      picked = null;
      if (onSelect.fn) onSelect.fn(null);
    },
    onSelect(fn) { onSelect.fn = fn; },
    /* 删一颗星。返回 false 表示这颗本来就不在（比如已经被筛掉了），
       调用方据此决定还要不要播别的反馈。 */
    shatter(key) { return shatter(key); },
    get picked() { return picked; },
    dbg() { return { running, raf, nodes: nodes.length, links: linkIdx.length, W, H, zoom, spin, filter,
                     spr: Object.keys(sprites).map(k => [k, sprites[k].width]),
                     first: nodes[0] && { k: nodes[0].key, x: nodes[0].x, sx: nodes[0].sx, sy: nodes[0].sy, sc: nodes[0].sc, d: nodes[0].depth } }; },
    start, stop,
  };
})();
