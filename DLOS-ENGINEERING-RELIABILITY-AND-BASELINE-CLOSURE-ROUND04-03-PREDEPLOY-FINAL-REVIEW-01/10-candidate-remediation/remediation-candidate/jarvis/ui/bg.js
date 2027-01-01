/* ============================================================================
   bg.js — 深空星点（v0.36：天球方向投影）
   ----------------------------------------------------------------------------
   只做一件事：一层会呼吸的星点。

   v0.36 升级：星点不再存屏幕归一化坐标，而是存**固定天球单位向量**；
   每帧用真实相机基向量（ECHO.cameraView()）逐星投影：
     cam = (dot(v,right), dot(v,up), dot(v,fwd))；zc>0 才可见；
     ndc = (xc/(zc·tanHalf·aspect), yc/(zc·tanHalf))
   相机 yaw 连续变化时星点连续平移/出入画，无跳变、不是把 2D 纹理旋转 90°。
   没有 ECHO 时退回 yaw=0 固定基向量（同一投影公式）。

   其余决定不变：24fps；不用 shadowBlur；resize 不重排（星表固定）。
   ========================================================================= */
(function () {
  "use strict";

  const cv = document.getElementById("bg");
  if (!cv) return;
  const ctx = cv.getContext("2d", { alpha: true });

  const FPS = 24;
  const FRAME = 1000 / FPS;

  let W = 0, H = 0, dpr = 1;
  let stars = [];
  let raf = 0, last = 0;
  let camYawDeg = 0, camMode = "fallback_yaw0";

  function count() {
    return Math.max(600, Math.min(1800, Math.round((W * H) / 1400)));
  }

  function seed() {
    const n = count();
    stars = new Array(n);
    for (let i = 0; i < n; i++) {
      /* 均匀球面方向（固定天球向量） */
      const u = Math.random() * 2 - 1;
      const a = Math.random() * Math.PI * 2;
      const s = Math.sqrt(Math.max(0, 1 - u * u));
      stars[i] = {
        vx: s * Math.cos(a), vy: u, vz: s * Math.sin(a),
        r: 0.35 + Math.pow(Math.random(), 3) * 1.5,
        a: 0.18 + Math.random() * 0.62,
        ph: Math.random() * Math.PI * 2,
        fr: 0.15 + Math.random() * 0.4,
        p: 0.25 + Math.random() * 0.75,
      };
    }
  }

  function resize() {
    dpr = Math.min(2, window.devicePixelRatio || 1);
    W = window.innerWidth;
    H = window.innerHeight;
    cv.width = Math.round(W * dpr);
    cv.height = Math.round(H * dpr);
    cv.style.width = W + "px";
    cv.style.height = H + "px";
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    if (!stars.length) seed();
  }

  function tone() {
    const white = document.documentElement.dataset.theme === "white";
    return white
      ? { r: 20, g: 60, b: 96, k: 0.55 }
      : { r: 200, g: 232, b: 255, k: 1 };
  }

  function camView() {
    if (window.ECHO && typeof window.ECHO.cameraView === "function") {
      camMode = "celestial_projection";
      return window.ECHO.cameraView();
    }
    camMode = "fallback_yaw0";
    const th = Math.tan(Math.PI / 8);
    return {
      right: [1, 0, 0], up: [0, 1, 0], fwd: [0, 0, -1],
      tanHalf: th, aspect: W / Math.max(1, H), yawDeg: 0,
    };
  }

  function draw(t) {
    const c = tone();
    const view = camView();
    camYawDeg = view.yawDeg || 0;
    ctx.clearRect(0, 0, W, H);

    const rx = view.right[0], ry = view.right[1], rz = view.right[2];
    const ux = view.up[0], uy = view.up[1], uz = view.up[2];
    const fx = view.fwd[0], fy = view.fwd[1], fz = view.fwd[2];
    const th = view.tanHalf, asp = view.aspect;

    for (let i = 0; i < stars.length; i++) {
      const s = stars[i];
      /* 极慢绕世界 y 轴漂移（0.000004 rad/ms，几乎不可察；随相机投影连续） */
      const dr = t * 0.000004 * s.p;
      const ca = Math.cos(dr), sa = Math.sin(dr);
      const vx = s.vx * ca + s.vz * sa;
      const vz = -s.vx * sa + s.vz * ca;
      const vy = s.vy;

      const xc = vx * rx + vy * ry + vz * rz;
      const yc = vx * ux + vy * uy + vz * uz;
      const zc = vx * fx + vy * fy + vz * fz;
      if (zc <= 0.08) continue;
      const nx = xc / (zc * th * asp);
      const ny = yc / (zc * th);
      if (nx < -1.04 || nx > 1.04 || ny < -1.04 || ny > 1.04) continue;
      const x = (nx * 0.5 + 0.5) * W;
      const y = (1 - (ny * 0.5 + 0.5)) * H;

      const tw = 0.62 + 0.38 * Math.sin(s.ph + t * 0.001 * s.fr * Math.PI * 2);
      const a = s.a * tw * c.k;
      if (a <= 0.012) continue;

      ctx.beginPath();
      ctx.fillStyle = `rgba(${c.r},${c.g},${c.b},${a * 0.16})`;
      ctx.arc(x, y, s.r * 3.4, 0, 6.2832);
      ctx.fill();

      ctx.beginPath();
      ctx.fillStyle = `rgba(${c.r},${c.g},${c.b},${a})`;
      ctx.arc(x, y, s.r, 0, 6.2832);
      ctx.fill();
    }
  }

  function loop(t) {
    raf = requestAnimationFrame(loop);
    if (t - last < FRAME) return;
    last = t;
    draw(t);
  }

  function start() {
    if (raf) return;
    raf = requestAnimationFrame(loop);
  }
  function stop() {
    if (raf) cancelAnimationFrame(raf);
    raf = 0;
  }

  window.addEventListener("resize", resize, { passive: true });

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) stop();
    else start();
  });

  resize();
  start();

  window.addEventListener("jarvis:theme", () => draw(performance.now()));

  window.BG = {
    resize,
    redraw: () => draw(performance.now()),
    info: () => ({
      layer: "starfield_canvas_2d",
      projection: camMode,
      star_count: stars.length,
      stored: "fixed_celestial_unit_vectors",
      cam_yaw_deg: camYawDeg,
      participates_in_real_3d: camMode === "celestial_projection",
    }),
  };
})();
