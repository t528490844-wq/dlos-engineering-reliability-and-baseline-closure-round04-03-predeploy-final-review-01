/* ============================================================================
   rings.js — 同心数据环（2D canvas 装饰层，20fps）
   ----------------------------------------------------------------------------
   从 life.html 内联脚本抽出，供统一主舞台在 生命空间 / 显形空间 使用。
   刻度断弧 + 字符环带 + 扫描亮弧 + 径向星尘流；读 ECHO.dbg() 的状态响应。
   prefers-reduced-motion 时冻结。仅在 #rings 存在时运行。
   ========================================================================= */
/* ------------------------------------------------------------ 同心数据环
   2D canvas 装饰层（20fps）：刻度断弧 + 字符环带 + 扫描亮弧 + 径向星尘流。
   读 ECHO.dbg() 的 state 做状态响应；beat 给整体脉冲。
   prefers-reduced-motion 时冻结。 */
(function () {
  "use strict";
  var cv = document.getElementById("rings");
  if (!cv) return;
  var ctx = cv.getContext("2d");
  var W = 0, H = 0, dpr = 1;
  var mq = window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)") : null;
  var reduced = !!(mq && mq.matches);

  function resize() {
    dpr = Math.min(window.devicePixelRatio || 1, 1.5);
    W = cv.clientWidth; H = cv.clientHeight;
    cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  /* 状态（小写）→ 环参数：转速倍率 / 亮度倍率 / 向心收缩 */
  var SM = {
    dormant:      { spd: 0.55, lum: 0.72, pull: 0.000 },
    awakening:    { spd: 2.20, lum: 1.38, pull: 0.050 },
    listening:    { spd: 1.85, lum: 1.22, pull: 0.045 },
    thinking:     { spd: 2.40, lum: 1.05, pull: 0.018 },
    speaking:     { spd: 1.00, lum: 1.00, pull: 0.000 },
    presentation: { spd: 0.80, lum: 1.10, pull: 0.000 },
    morphing:     { spd: 1.60, lum: 1.16, pull: 0.010 },
    alert:        { spd: 2.80, lum: 1.32, pull: 0.030 }
  };
  var sm = { spd: 0.55, lum: 0.72, pull: 0 };

  var RINGS = [
    { r: 0.560, spd:  0.022, ticks: 120, a: 0.20, len: 4 },
    { r: 0.660, spd: -0.020, chars: 142, size: 9, a: 0.74 },
    { r: 0.790, spd:  0.014, ticks: 168, a: 0.19, len: 5 },
    { r: 0.900, spd: -0.011, chars: 180, size: 8, a: 0.60 },
    { r: 0.975, spd:  0.007, ticks: 84,  a: 0.12, len: 8 }
  ];
  var GLYPHS = "0123456789ABCDEF<>/\\[]{}·+=#%";
  var CHARPOOL = 1400;

  /* ------------------------------------------------------------ 字形图集（v0.35.6 内存整改）
     原先字符环带每帧对 322 个字符逐个 ctx.fillText（20fps ≈ 6,440 次/秒）。
     S1.5.1 8h 长稳归因（见 deliver/v035/s151/P1-1-工作集增长排查.md）证实：
     GPU 加速 2D canvas 上的持续 fillText 会让 Chromium 以 ~17 个/分钟 的速率累积
     64KB 匿名共享内存区段（MEM_MAPPED RW，renderer 与 gpu-process 各映射一份、零填充），
     即 renderer / gpu-process 各 ~+63 MB/h 的无界增长；把 fillText 置空或停 rAF 后增长归零。
     改为启动时把 29 个字形 × 3 种颜色 × 2 种字号预渲染成图集，每帧只做 drawImage
     （与 starfield.js 预渲染辉光贴图同一思路），视觉不变、不再触发共享内存累积。 */
  var FONT_FAMILY = "Consolas, 'Cascadia Mono', monospace";
  var GLYPH_ROWS = [
    "rgb(150,225,255)",   /* 0 普通 */
    "rgb(220,248,255)",   /* 1 扫描弧点亮 */
    "rgb(255,201,138)"    /* 2 金色点睛 */
  ];
  var ATLAS = null;

  function atlasDpr() { return Math.min(window.devicePixelRatio || 1, 1.5); }

  function buildAtlas() {
    var d = atlasDpr();
    var sizes = [];
    for (var i = 0; i < RINGS.length; i++) {
      if (RINGS[i].chars && sizes.indexOf(RINGS[i].size) < 0) sizes.push(RINGS[i].size);
    }
    var bySize = {};
    for (var s = 0; s < sizes.length; s++) {
      var size = sizes[s];
      var cellCss = Math.ceil(size * 1.7);
      var cellDev = Math.ceil(cellCss * d);
      var cols = GLYPHS.length, rows = GLYPH_ROWS.length;
      var el = document.createElement("canvas");
      el.width = cols * cellDev; el.height = rows * cellDev;
      var g2 = el.getContext("2d");
      g2.setTransform(d, 0, 0, d, 0, 0);
      g2.font = size + "px " + FONT_FAMILY;
      g2.textAlign = "center";
      g2.textBaseline = "middle";
      for (var r = 0; r < rows; r++) {
        g2.fillStyle = GLYPH_ROWS[r];
        for (var ci = 0; ci < cols; ci++) {
          g2.fillText(GLYPHS[ci], ci * cellCss + cellCss / 2, r * cellCss + cellCss / 2);
        }
      }
      bySize[size] = { canvas: el, cellCss: cellCss, cellDev: cellDev };
    }
    ATLAS = { dpr: d, bySize: bySize };
  }

  function rnd(a, b) { return a + Math.random() * (b - a); }

  var slots = [];
  for (var ri = 0; ri < RINGS.length; ri++) {
    var g = RINGS[ri];
    if (!g.chars) continue;
    var arr = [];
    for (var i = 0; i < g.chars; i++) {
      arr.push({
        ang: (i / g.chars) * Math.PI * 2 + rnd(-0.012, 0.012),
        ph: Math.random() * 100,
        ch: (Math.random() * CHARPOOL) | 0,
        br: rnd(0.45, 1.0)
      });
    }
    slots.push({ ring: g, arr: arr });
  }

  var STREAKS = [];
  for (var k = 0; k < 230; k++) {
    STREAKS.push({
      ang: Math.random() * Math.PI * 2,
      ph: Math.random(),
      spd: rnd(0.055, 0.16),
      len: rnd(0.03, 0.11),
      a: rnd(0.14, 0.50)
    });
  }

  function hash(n) {
    n = Math.imul(n ^ (n >>> 15), 2246822507);
    n = Math.imul(n ^ (n >>> 13), 3266489909);
    return ((n ^ (n >>> 16)) >>> 0) / 4294967296;
  }

  var last = 0, st = "dormant", beat = 0, lvl = 0, pulse = 0;
  var scanAng = 0;
  var ringsHidden = false;

  function draw(now) {
    requestAnimationFrame(draw);
    if (now - last < 50) return;
    var dt = Math.min(0.1, (now - last) / 1000);
    last = now;
    var t = reduced ? 2.4 : now / 1000;

    /* v0.36：2D 字符环是屏幕空间 HUD，不参与真实 3D 相机侧视；
       相机 yaw ≠ 0 或诊断要求隐藏时清空并隐藏（不冒充 3D 星环）。 */
    var cam = (window.ECHO && window.ECHO.camDbg) ? window.ECHO.camDbg() : null;
    var hide2d = !!(cam && cam.hidden2d) || !!(document.body && document.body.dataset.hide2d === "1");
    if (hide2d) {
      if (!ringsHidden) { ctx.clearRect(0, 0, W, H); cv.style.display = "none"; ringsHidden = true; }
      return;
    }
    if (ringsHidden) { cv.style.display = ""; ringsHidden = false; }

    var d = (window.ECHO && window.ECHO.dbg) ? window.ECHO.dbg() : null;
    if (d) {
      st = (d.state || "DORMANT").toLowerCase();
      beat = d.beat || 0;
      lvl = d.level || 0;
    }
    var target = SM[st] || SM.dormant;
    var kk = 1 - Math.exp(-dt / 0.35);
    sm.spd += (target.spd - sm.spd) * kk;
    sm.lum += (target.lum - sm.lum) * kk;
    sm.pull += (target.pull - sm.pull) * kk;
    pulse = Math.max(pulse * Math.exp(-dt / 0.22), beat);
    if (reduced) { sm.spd = 0; pulse = 0; }

    ctx.clearRect(0, 0, W, H);
    var cx = W / 2, cy = H * 0.5;
    var R = Math.min(W, H) * 0.5 * (1 - sm.pull) * (1 + pulse * 0.018);
    var lum = sm.lum * (1 + pulse * 0.55 + lvl * 0.12);

    /* 1. 径向星尘流 */
    ctx.lineCap = "round";
    for (var si = 0; si < STREAKS.length; si++) {
      var sk = STREAKS[si];
      var ph = (sk.ph + t * sk.spd * (0.6 + sm.spd * 0.4)) % 1;
      var r0 = R * (0.30 + ph * 0.95);
      var r1 = r0 + R * sk.len * (0.6 + ph * 0.8);
      var fade = Math.sin(ph * Math.PI);
      var ca = Math.cos(sk.ang), sa = Math.sin(sk.ang);
      ctx.strokeStyle = "rgba(170,235,255," + (sk.a * fade * lum * 1.05).toFixed(3) + ")";
      ctx.lineWidth = 0.8;
      ctx.beginPath();
      ctx.moveTo(cx + ca * r0, cy + sa * r0);
      ctx.lineTo(cx + ca * r1, cy + sa * r1);
      ctx.stroke();
    }

    /* 2. 刻度环 */
    scanAng = t * 0.42;
    for (var ri = 0; ri < RINGS.length; ri++) {
      var g = RINGS[ri];
      var rad = R * g.r;
      var rot = t * g.spd * (0.5 + sm.spd * 0.5);
      if (!g.ticks) continue;
      ctx.lineWidth = 1;
      ctx.strokeStyle = "rgba(111,214,255," + (g.a * lum).toFixed(3) + ")";
      ctx.beginPath();
      ctx.arc(cx, cy, rad, rot, rot + Math.PI * 1.62);
      ctx.stroke();
      ctx.strokeStyle = "rgba(111,214,255," + (g.a * 0.55 * lum).toFixed(3) + ")";
      ctx.beginPath();
      ctx.arc(cx, cy, rad, rot + Math.PI * 1.72, rot + Math.PI * 1.94);
      ctx.stroke();
      ctx.strokeStyle = "rgba(169,233,255," + (g.a * 1.15 * lum).toFixed(3) + ")";
      ctx.beginPath();
      for (var kk2 = 0; kk2 < g.ticks; kk2++) {
        var a = rot + (kk2 / g.ticks) * Math.PI * 2;
        var l = (kk2 % 8 === 0) ? g.len * 1.9 : g.len;
        var c = Math.cos(a), s = Math.sin(a);
        ctx.moveTo(cx + c * rad, cy + s * rad);
        ctx.lineTo(cx + c * (rad + l), cy + s * (rad + l));
      }
      ctx.stroke();
    }

    /* 3. 字符环带（扫描弧点亮 + 少量金色字符点睛；预渲染字形图集 + drawImage） */
    if (!ATLAS || ATLAS.dpr !== atlasDpr()) buildAtlas();
    for (var q = 0; q < slots.length; q++) {
      var sl = slots[q];
      var gg = sl.ring;
      var at = ATLAS.bySize[gg.size];
      var rr = R * gg.r;
      var brot = t * gg.spd * (0.5 + sm.spd * 0.5);
      for (var j = 0; j < sl.arr.length; j++) {
        var it = sl.arr[j];
        var ang = it.ang + brot;
        var da = Math.atan2(Math.sin(ang - scanAng), Math.cos(ang - scanAng));
        var scan = Math.exp(-(da * da) / 0.05);
        var tickIdx = Math.floor(t * 2.8 + it.ph);
        var ci = (it.ch + tickIdx * 131) % CHARPOOL;
        var gi = (hash(ci) * GLYPHS.length) | 0;
        var al = gg.a * it.br * lum * (0.50 + 0.50 * hash(ci + 7) + scan * 2.6);
        if (al > 0.95) al = 0.95;
        var gold = hash(ci + 31) < 0.07;
        var row = scan > 0.25 ? 1 : (gold ? 2 : 0);
        var ga = (scan > 0.25 || !gold) ? al : al * 0.95;
        ctx.save();
        ctx.translate(cx + Math.cos(ang) * rr, cy + Math.sin(ang) * rr);
        ctx.rotate(ang + Math.PI / 2);
        ctx.globalAlpha = ga;
        ctx.drawImage(at.canvas, gi * at.cellDev, row * at.cellDev, at.cellDev, at.cellDev,
                      -at.cellCss / 2, -at.cellCss / 2, at.cellCss, at.cellCss);
        ctx.restore();
      }
    }
    ctx.globalAlpha = 1;
  }

  window.RINGS = {
    info: function () {
      return {
        layer: "rings_canvas_2d",
        projection: "screen_space_hud",
        participates_in_real_3d: false,
        hidden: ringsHidden,
        reduced: reduced,
      };
    },
  };
  resize();
  window.addEventListener("resize", resize);
  if (mq && mq.addEventListener) mq.addEventListener("change", function (e) { reduced = e.matches; });
  requestAnimationFrame(draw);
})();
