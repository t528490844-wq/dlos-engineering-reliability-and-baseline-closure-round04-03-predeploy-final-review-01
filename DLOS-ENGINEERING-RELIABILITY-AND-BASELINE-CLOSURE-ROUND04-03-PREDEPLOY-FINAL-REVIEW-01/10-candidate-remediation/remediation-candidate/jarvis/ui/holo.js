/* ============================================================================
   holo.js — L4 全息信息卡（hologram_array 形态的业务文字层）
   ----------------------------------------------------------------------------
   只做三件事：
     1. 按 ECHO.layers() 里 holo_card 的 cards 数据（3D 位置/朝向/尺寸），用
        ECHO.project() 投影成屏幕位置 → DOM 卡片与粒子边框严格重合；
     2. 用真实快照（JARVIS.snap 或 /api/state 的 snap）填业务文字（标题/数字/
        说明）—— 文字清晰可读，不用粒子画字；
     3. 画 SVG 细光线把每张卡片锚点连回核心。
   与粒子引擎的分工：echo.js 不认识任何卡片内容；holo.js 只读数据与投影。
   ========================================================================= */
(function () {
  "use strict";

  var root = document.getElementById("holoCards");
  var svg = document.getElementById("holoLinks");
  if (!root || !svg) return;

  var META = {
    report:   { title: "今日汇报", tag: "REPORT" },
    memory:   { title: "记忆",     tag: "MEMORY" },
    tasks:    { title: "任务",     tag: "TASKS" },
    system:   { title: "系统",     tag: "SYSTEM" },
    model:    { title: "模型",     tag: "MODEL" },
    voice:    { title: "语音",     tag: "VOICE" },
    security: { title: "安全",     tag: "SECURITY" }
  };

  var cards = [];        // DOM 卡片 { id, el, refs }
  var layout = [];       // 最近一次 cards 数据
  var lastLayersKey = "";
  var snapCache = null;
  var lastFetch = 0;
  var visible = false;

  function mk(tag, cls, txt) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (txt != null) e.textContent = txt;
    return e;
  }

  function buildCard(id) {
    var m = META[id] || { title: id, tag: id.toUpperCase() };
    var el = document.createElement("div");
    el.className = "hc-card";
    el.dataset.id = id;
    ["tl", "tr", "bl", "br"].forEach(function (c) {
      var i = document.createElement("i");
      i.className = "c " + c;
      el.appendChild(i);
    });
    var head = mk("div", "hc-head");
    head.appendChild(mk("span", "hc-dot"));
    head.appendChild(mk("span", "hc-title", m.title));
    var tag = mk("span", "hc-tag", m.tag);
    head.appendChild(tag);
    el.appendChild(head);
    var big = mk("div", "hc-big");
    var b = mk("b", "", "—");
    var unit = mk("span", "", "");
    big.appendChild(b);
    big.appendChild(unit);
    el.appendChild(big);
    var l1 = mk("div", "hc-line", "—");
    var l2 = mk("div", "hc-line dim", "");
    el.appendChild(l1);
    el.appendChild(l2);
    root.appendChild(el);
    return { id: id, el: el, b: b, unit: unit, l1: l1, l2: l2 };
  }

  function readSnap() {
    if (window.JARVIS && window.JARVIS.snap) return window.JARVIS.snap;
    return snapCache;
  }

  function fetchSnap() {
    var now = Date.now();
    if (now - lastFetch < 2200) return;
    lastFetch = now;
    try {
      fetch("/api/state", { credentials: "same-origin" })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (d) {
          if (d && d.snap) { snapCache = d.snap; fillText(); }
        })
        .catch(function () {});
    } catch (_) {}
  }

  function modelName(snap) {
    try {
      var inf = snap.inference || {};
      var bk = inf.backend || {};
      if (bk.model_name) return bk.model_name;
      var ms = bk.models || [];
      for (var i = 0; i < ms.length; i++) {
        if (ms[i] && ms[i].name) return String(ms[i].name).replace(/\.gguf$/i, "");
      }
    } catch (_) {}
    return "本地模型";
  }

  function fillText() {
    var snap = readSnap() || {};
    var mem = snap.memory || {};
    var sys = snap.system || {};
    var disk = sys.disk || {};
    var ram = sys.ram || {};
    var tasks = snap.tasks || {};
    var tstats = tasks.stats || {};
    var inf = snap.inference || {};
    var voice = snap.voice || {};
    var facts = mem.facts != null ? mem.facts : "—";
    var notes = mem.notes != null ? mem.notes : "—";
    var tn = tstats.tasks != null ? tstats.tasks : "—";
    var byState = tstats.by_state || {};
    var running = byState.running != null ? byState.running : 0;
    var infTxt = !inf.online ? "离线" : inf.ready ? "就绪" : (inf.loading ? "加载中" : "待命");
    var vmap = { listen: "在听", think: "在想", talk: "在说", confirm: "等确认", idle: "待命" };
    var vTxt = vmap[voice.state] || "待命";
    var d = new Date();
    var dateTxt = (d.getMonth() + 1) + " 月 " + d.getDate() + " 日";

    var V = {
      report:   [String(d.getDate()), "日", "系统运行平稳", "记忆 " + facts + " 条 · 任务 " + tn + " 项"],
      memory:   [String(facts), "条事实", "笔记 " + notes + " 条 · 本地加密", "按需检索 · 可置顶降权"],
      tasks:    [String(tn), "项任务", "在跑 " + running + " 项", "事件 " + (tstats.events != null ? tstats.events : "—") + " 条"],
      system:   [disk.free_gb != null ? String(Math.round(disk.free_gb)) : "—", "GB 可用",
                 "磁盘已用 " + (disk.used_pct != null ? disk.used_pct + "%" : "—"),
                 "内存已用 " + (ram.used_pct != null ? ram.used_pct + "%" : "—")],
      model:    [infTxt, "", modelName(snap) + " · 本地推理", "上下文 32K · 零云端"],
      voice:    [vTxt, "", "唤醒词「回声」· VAD 常开", "本地 ASR + TTS"],
      security: ["已解锁", "", "L2 / L3 确认 · 审计留痕", "门禁策略 · 密码"]
    };
    for (var i = 0; i < cards.length; i++) {
      var c = cards[i];
      var v = V[c.id] || ["—", "", "", ""];
      c.b.textContent = v[0];
      c.unit.textContent = v[1];
      c.l1.textContent = v[2];
      c.l2.textContent = v[3];
    }
  }

  function layerCards() {
    if (!window.ECHO || !window.ECHO.layers) return null;
    var ls = window.ECHO.layers() || [];
    for (var i = 0; i < ls.length; i++) {
      var L = ls[i];
      if (L && L.layer === "L4" && L.kind === "holo_card" && L.params && L.params.cards) {
        return L.params.cards;
      }
    }
    return null;
  }

  function layerCore() {
    if (!window.ECHO || !window.ECHO.layers) return [0, 0.02, 0.06];
    var ls = window.ECHO.layers() || [];
    for (var i = 0; i < ls.length; i++) {
      var L = ls[i];
      if (L && L.layer === "L4" && L.kind === "holo_card" && L.params && L.params.core) return L.params.core;
    }
    return [0, 0.02, 0.06];
  }

  function layoutCards() {
    if (!window.ECHO || !window.ECHO.project) return false;
    var data = layerCards();
    if (!data || !data.length) return false;
    var yawNow = (window.ECHO && window.ECHO.camDbg) ? window.ECHO.camDbg().yawDeg : 0;
    var key = yawNow + "|" + data.map(function (c) { return c.id + ":" + c.x + "," + c.y + "," + c.z; }).join("|");
    if (key === lastLayersKey && cards.length === data.length) { layout = data; return true; }
    lastLayersKey = key;
    layout = data;

    /* 重建 DOM 卡片（按数据顺序） */
    root.querySelectorAll(".hc-card").forEach(function (n) { n.remove(); });
    cards = data.map(function (c) { return buildCard(c.id); });

    /* 投影定位 */
    var vw = window.innerWidth || 1440;
    var vh = window.innerHeight || 900;
    for (var i = 0; i < data.length; i++) {
      var c = data[i], dom = cards[i].el;
      var p0 = window.ECHO.project(c.x, c.y, c.z);
      var pr = window.ECHO.project(c.x + c.right[0] * c.w * 0.5, c.y, c.z + c.right[2] * c.w * 0.5);
      var pu = window.ECHO.project(c.x, c.y + c.h * 0.5, c.z);
      var wPct = Math.abs(pr.x - p0.x) * 2;
      var hPct = Math.abs(pu.y - p0.y) * 2;
      dom.style.left = p0.x.toFixed(3) + "%";
      dom.style.top = p0.y.toFixed(3) + "%";
      dom.style.width = wPct.toFixed(3) + "%";
      dom.style.height = hPct.toFixed(3) + "%";
      dom.style.zIndex = String(Math.round(1000 + c.z * 100));
      var wpx = wPct / 100 * vw;
      /* v0.36：L4 文字 ≥ 13px（最小 .hc-tag 0.82em × 16px = 13.1px）；字号区间 16–17.5px */
      dom.style.fontSize = Math.max(16, Math.min(17.5, wpx / 9.5)).toFixed(2) + "px";
      dom.className = "hc-card layer-" + (c.layer || "front") + " " + (c.tone === "warm" ? "warm" : "cool");
      dom.style.transitionDelay = (i * 55) + "ms";
    }

    /* SVG 细光线：核心 → 每张卡片锚点 */
    while (svg.firstChild) svg.removeChild(svg.firstChild);
    var c0 = layerCore();
    var core = window.ECHO.project(c0[0], c0[1], c0[2]);
    for (var j = 0; j < data.length; j++) {
      var cd = data[j];
      var a = window.ECHO.project(cd.anchor[0], cd.anchor[1], cd.anchor[2]);
      var ln = document.createElementNS("http://www.w3.org/2000/svg", "line");
      ln.setAttribute("x1", core.x.toFixed(3));
      ln.setAttribute("y1", core.y.toFixed(3));
      ln.setAttribute("x2", a.x.toFixed(3));
      ln.setAttribute("y2", a.y.toFixed(3));
      if (cd.tone === "warm") ln.setAttribute("class", "warm");
      svg.appendChild(ln);
    }
    fillText();
    return true;
  }

  var tickTimer = 0;
  function tick() {
    var d = window.ECHO && window.ECHO.dbg ? window.ECHO.dbg() : null;
    var cam = window.ECHO && window.ECHO.camDbg ? window.ECHO.camDbg() : null;
    var space = document.body.dataset.space || "life";
    var on = !!(d && d.form === "hologram_array" && space !== "steward" && !(cam && cam.hide2d));
    if (on !== visible) {
      visible = on;
      root.classList.toggle("on", on);
      if (on) { lastLayersKey = ""; layoutCards(); }
    }
    if (visible) {
      layoutCards();
      fetchSnap();
      fillText();
    }
  }

  window.addEventListener("jarvis:state", function (ev) {
    if (ev && ev.detail) snapCache = ev.detail;
    if (visible) fillText();
  });
  window.addEventListener("resize", function () {
    if (visible) { lastLayersKey = ""; layoutCards(); }
  });

  function start() {
    setInterval(tick, 220);
    tick();
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();

  window.HOLO = {
    refresh: function () { lastLayersKey = ""; layoutCards(); },
    cards: function () { return cards.map(function (c) { return c.id; }); },
    visible: function () { return visible; },
    metrics: function () {
      var out = [];
      for (var i = 0; i < cards.length; i++) {
        var el = cards[i].el;
        var cs = window.getComputedStyle(el);
        var minPx = 1e9, minSel = "";
        var sels = [".hc-title", ".hc-tag", ".hc-big b", ".hc-big span", ".hc-line"];
        for (var j = 0; j < sels.length; j++) {
          var n = el.querySelector(sels[j]);
          if (!n) continue;
          var px = parseFloat(window.getComputedStyle(n).fontSize) || 0;
          if (px > 0 && px < minPx) { minPx = px; minSel = sels[j]; }
        }
        out.push({ id: cards[i].id, base_font_px: parseFloat(cs.fontSize), min_font_px: +minPx.toFixed(2), min_sel: minSel,
                   color: cs.color, bg: cs.backgroundColor });
      }
      return out;
    }
  };
})();
