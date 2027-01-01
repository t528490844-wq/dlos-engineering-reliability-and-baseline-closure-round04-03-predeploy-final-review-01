/* ============================================================================
   stage.js — Digital Life OS 主舞台控制（v0.35 S1.5）
   ----------------------------------------------------------------------------
   职责（只做"舞台"的事，不碰协议 / 不碰安全）：
     1. 空间切换：生命空间（默认）/ 显形空间 / 管家空间
     2. 主舞台 HUD：状态读数、状态轨、时钟、连接点镜像、空间切换、底部 dock
     3. 情境面板：对话面板 / 任务 / 记忆 / 安全 / 设置 抽屉（复用 app.js 的页面）
     4. 汇报全息卡 #report：系统汇报（真实快照数据）+ 执行汇报（工具执行结果）
     5. 演示/形态 API：window.LIFE（六步演示、单形态、唤醒）—— 供探针与显形空间用
   与 app.js 的分工：
     app.js   = 协议 / 会话 / 语音采集 / 对话 / 确认流程（安全边界原样保留）
     stage.js = 视图与空间；只读 JARVIS.snap / JARVIS.page，只调 JARVIS.go / JARVIS.send
   不修改任何权限与确认逻辑：确认弹窗 #confirmLayer 的 z-index 在 stage.css 里
   被抬到 700，舞台一切元素 ≤ 40（R4）。
   ========================================================================= */
(function () {
  "use strict";

  var $ = function (s) { return document.querySelector(s); };
  var $$ = function (s) { return Array.prototype.slice.call(document.querySelectorAll(s)); };

  var SPACES = ["life", "presence", "steward"];
  var SPACE_CN = { life: "生命空间", presence: "显形空间", steward: "管家空间" };
  var FORM_KEYS = ["stardust", "energy_core", "abstract_humanoid", "nebula",
                   "ring_ribbon:ring", "ring_ribbon:ribbon", "hologram_array"];

  var META = {
    DORMANT:      { idx: "01", cn: "静默", en: "星尘散落" },
    AWAKENING:    { idx: "02", cn: "唤醒", en: "向心坍缩" },
    LISTENING:    { idx: "03", cn: "聆听", en: "能量核 · 水波" },
    THINKING:     { idx: "04", cn: "思考", en: "人形 · 全息卡" },
    SPEAKING:     { idx: "05", cn: "显形", en: "人形 · 粒子瀑布" },
    PRESENTATION: { idx: "06", cn: "汇报", en: "全息报告" },
    MORPHING:     { idx: "07", cn: "变形", en: "连续重组" },
    ALERT:        { idx: "08", cn: "警戒", en: "加速 · 高能" }
  };
  var ORDER = ["DORMANT", "AWAKENING", "LISTENING", "THINKING",
               "SPEAKING", "PRESENTATION", "MORPHING", "ALERT"];

  /* 六步主演示（7 节点 / 6 转换，v0.35 冻结序列；ribbon 不进主演示）
     v0.35.1 返工节奏：聆听核心稳定 → 显形人形连续形成 → 稳态保持约 6s（不再横跳）
     → 星云 → 星环 → 再显形（约 4s）→ 星尘。 */
  var DEMO = [
    { t: 0,     state: "DORMANT",   form: "stardust" },
    { t: 2000,  state: "LISTENING", form: "energy_core" },
    { t: 5400,  state: "SPEAKING",  form: "abstract_humanoid" },
    { t: 12600, state: "MORPHING",  form: "nebula" },
    { t: 15400, state: "MORPHING",  form: "ring_ribbon:ring" },
    { t: 18200, state: "SPEAKING",  form: "abstract_humanoid" },
    { t: 22400, state: "DORMANT",   form: "stardust" }
  ];

  var space = "life";
  var lastState = "";
  var lastFormKey = "";
  var lastSnap = null;
  var demoTimers = [];
  var demoTail = 0;
  var demoActive = false;
  var manualHold = false;     // 手动选形态后抑制 idle 回落，直到下一次真实交互
  var reportHold = false;     // 执行汇报展示中
  var reportTimer = 0;
  var echo = null;            // window.ECHO
  var rawSet = null;          // 原始 ECHO.set（被包一层，用于 hold）

  /* ============================================================ 空间 */
  function initialSpace() {
    try {
      var q = new URLSearchParams(location.search);
      var qs = q.get("space");
      if (qs && SPACES.indexOf(qs) >= 0) return qs;
    } catch (_) {}
    /* 显式路由优先：/life、/presence 永远落在显形空间 */
    var p = (location.pathname || "/").replace(/\/+$/, "") || "/";
    if (p === "/life" || p === "/presence") return "presence";
    try {
      var saved = sessionStorage.getItem("jarvis.space");
      if (saved && SPACES.indexOf(saved) >= 0) return saved;
    } catch (_) {}
    return "life";
  }

  function paintSpaceButtons() {
    $$("[data-space-btn]").forEach(function (b) {
      var on = b.getAttribute("data-space-btn") === space;
      b.classList.toggle("on", on);
      b.setAttribute("aria-pressed", String(on));
    });
  }

  function setSpace(sp, opts) {
    opts = opts || {};
    if (SPACES.indexOf(sp) < 0) sp = "life";
    if (sp === space && !opts.force) { paintSpaceButtons(); return space; }
    var prev = space;
    space = sp;
    document.body.dataset.space = sp;
    try { sessionStorage.setItem("jarvis.space", sp); } catch (_) {}

    if (sp === "steward") {
      if (demoActive) stopDemo();
      delete document.body.dataset.report;
      reportHold = false;
    } else if (prev === "steward") {
      /* 从管家空间回到舞台：把管家页面收起来，露出干净的对话面板 */
      if (window.JARVIS && JARVIS.page && JARVIS.page !== "chat") {
        try { JARVIS.go("chat"); } catch (_) {}
      }
    }
    if (sp === "presence") {
      /* 显形空间：系统汇报常驻 */
      if (!reportHold) { renderSystemReport(lastSnap); document.body.dataset.report = "system"; }
    } else if (sp === "life") {
      if (!reportHold && document.body.dataset.report === "system") {
        delete document.body.dataset.report;
      }
    }
    paintSpaceButtons();
    paintDock();
    tick(true);
    try { window.dispatchEvent(new CustomEvent("jarvis:space", { detail: sp })); } catch (_) {}
    return space;
  }

  /* ============================================================ HUD */
  function pad2(n) { return String(n).padStart(2, "0"); }
  function tickClock() {
    var d = new Date();
    var hm = $("#shClock"), dt = $("#shDate");
    if (hm) hm.textContent = pad2(d.getHours()) + ":" + pad2(d.getMinutes());
    if (dt) dt.textContent = ["SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"][d.getDay()] +
      " · " + (d.getMonth() + 1) + "/" + d.getDate();
  }

  function mirrorDot() {
    var src = $("#hudDot"), dst = $("#shDot");
    if (!src || !dst) return;
    var apply = function () { dst.dataset.s = src.dataset.s || "online"; };
    apply();
    if (window.MutationObserver) {
      new MutationObserver(apply).observe(src, { attributes: true, attributeFilter: ["data-s"] });
    }
  }

  function pulseState() {
    var n = $("#shState");
    if (!n) return;
    n.classList.remove("pulse");
    void n.offsetWidth;
    n.classList.add("pulse");
  }

  function tick(force) {
    if (!echo || !echo.dbg) return;
    var d = echo.dbg();
    if (!d) return;
    var m = META[d.state] || META.DORMANT;
    if (force || d.state !== lastState) {
      var a = $("#shIdx"), b = $("#shCn"), c = $("#shEn");
      if (a) a.textContent = m.idx;
      if (b) b.textContent = m.cn;
      if (c) c.textContent = m.en;
      if (lastState) pulseState();
      lastState = d.state;
      $$(".sh-rail-i").forEach(function (n) {
        n.classList.toggle("on", n.getAttribute("data-st") === d.state);
      });
      document.body.dataset.echoState = String(d.state || "").toLowerCase();
    }
    if (force || d.formKey !== lastFormKey) {
      lastFormKey = d.formKey;
      $$(".sh-forms button[data-form]").forEach(function (b) {
        b.classList.toggle("on", b.getAttribute("data-form") === d.formKey);
      });
    }
    /* 汇报卡：生命空间里 ECHO 进入 PRESENTATION 时浮出系统汇报；
       显形空间常驻；执行汇报由 onReport 接管（reportHold） */
    if (!reportHold) {
      if (space === "presence") {
        if (document.body.dataset.report !== "system") {
          renderSystemReport(lastSnap);
          document.body.dataset.report = "system";
        }
      } else if (space === "life") {
        /* 确认弹窗开着时 ECHO 也是 PRESENTATION（confirm 的别名），
           但那时该看的是确认单，不是"今日汇报" */
        var cfOpen = !!(window.JARVIS && JARVIS.confirmOpen && JARVIS.confirmOpen());
        if (d.state === "PRESENTATION" && !cfOpen) {
          if (document.body.dataset.report !== "system") {
            renderSystemReport(lastSnap);
            document.body.dataset.report = "system";
          }
        } else if (document.body.dataset.report === "system") {
          delete document.body.dataset.report;
        }
      }
    }
  }

  /* ============================================================ 底部 dock（情境入口） */
  function paintDock() {
    var cur = (window.JARVIS && JARVIS.page) || "chat";
    $$(".sh-dock button[data-drawer]").forEach(function (b) {
      b.classList.toggle("on", b.getAttribute("data-drawer") === cur);
    });
  }

  /* ============================================================ 汇报卡 */
  function fmtDate() {
    var d = new Date();
    return (d.getMonth() + 1) + " 月 " + d.getDate() + " 日";
  }
  function fmtTime() {
    var d = new Date();
    return pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds());
  }
  function setText(id, txt) { var n = document.getElementById(id); if (n) n.textContent = txt; }

  function meter(label, pct, val, warm) {
    return '<div class="rp-m' + (warm ? " warm" : "") + '"><span class="k">' + label +
      '</span><span class="bar"><i style="width:' + Math.max(2, Math.min(100, pct)) + '%"></i></span>' +
      '<span class="v">' + val + "</span></div>";
  }

  function renderSystemReport(snap) {
    var r = $("#report");
    if (!r) return;
    snap = snap || {};
    var mem = snap.memory || {};
    var sys = snap.system || {};
    var disk = sys.disk || {};
    var ram = sys.ram || {};
    var tasks = snap.tasks || {};
    var tstats = tasks.stats || {};
    var inf = snap.inference || {};
    var voice = snap.voice || {};
    var facts = mem.facts || 0;
    var notes = mem.notes || 0;
    var tn = tstats.tasks || 0;
    var inflight = tasks.in_flight || 0;
    var ready = !!inf.ready;
    var loading = !!inf.loading || (inf.online && !inf.ready);
    var modelTxt = !inf.online ? "离线" : ready ? "就绪" : loading ? "加载中" : "待命";

    var sum = "系统运行平稳 · 记忆 " + facts + " 条 · 任务 " + tn + " 项";
    if (inflight) sum += "（" + inflight + " 项在跑）";
    sum += " · 模型" + modelTxt;
    if ((disk.used_pct || 0) >= 88) sum = "磁盘空间偏紧（已用 " + disk.used_pct + "%）· " + sum;
    if (voice.state && voice.state !== "idle") {
      var vz = { listen: "在听", think: "在想", talk: "在说", confirm: "等确认" }[voice.state];
      if (vz) sum += " · 语音：" + vz;
    }

    setText("rpTitle", "今日汇报");
    setText("rpDate", fmtDate());
    setText("rpSum", sum);
    setText("rpK1", String(facts)); setText("rpL1", "记忆事实");
    setText("rpK2", String(tn)); setText("rpL2", "任务");
    setText("rpK3", disk.free_gb != null ? String(Math.round(disk.free_gb)) : "—"); setText("rpL3", "磁盘可用 GB");

    var bars = $("#rpMeters");
    if (bars) {
      bars.innerHTML =
        meter("磁盘", disk.used_pct || 0, (disk.used_pct != null ? disk.used_pct + "%" : "—"), false) +
        meter("内存", ram.used_pct || 0, (ram.used_pct != null ? ram.used_pct + "%" : "—"), false) +
        meter("记忆", Math.min(100, (facts + notes) * 2), String(facts + notes), true) +
        meter("模型", !inf.online ? 0 : ready ? 100 : loading ? 45 : 12, modelTxt, true);
    }
    var ex = $("#rpExec");
    if (ex) { ex.hidden = true; ex.innerHTML = ""; }
  }

  var REP = {
    verified:   { cls: "ok",   label: "已执行 · 已验证" },
    unverified: { cls: "warn", label: "已执行 · 未验证" },
    failed:     { cls: "bad",  label: "失败" },
    timeout:    { cls: "bad",  label: "超时" },
    denied:     { cls: "warn", label: "被拒绝" },
    rejected:   { cls: "warn", label: "被拒绝" }
  };

  function onReport(rep) {
    if (!rep) return;
    var st = REP[rep.status] || { cls: "warn", label: rep.status || "已结束" };
    var r = $("#report");
    if (!r) return;
    if (demoActive) stopDemo();
    manualHold = false;
    setText("rpTitle", "执行汇报");
    setText("rpDate", fmtTime());
    setText("rpSum", "动作「" + (rep.action || "动作") + "」" + st.label +
      (rep.duration_ms != null ? " · 耗时 " + rep.duration_ms + " ms" : ""));
    setText("rpK1", String(rep.action || "—")); setText("rpL1", "动作");
    setText("rpK2", st.label.split(" · ")[0]); setText("rpL2", "状态");
    setText("rpK3", rep.duration_ms != null ? String(rep.duration_ms) : "—"); setText("rpL3", "耗时 ms");

    var lvl = rep.level != null ? rep.level : null;
    var bars = $("#rpMeters");
    if (bars) {
      bars.innerHTML =
        meter("风险档", lvl != null ? (lvl / 3) * 100 : 0, lvl != null ? "L" + lvl : "—", true) +
        meter("可撤销", rep.undo_available ? 100 : 0, rep.undo_available ? "是" : "否", false) +
        meter("验证", rep.status === "verified" ? 100 : rep.status === "unverified" ? 55 : 10, st.label.split(" · ")[0], false);
    }
    var ex = $("#rpExec");
    if (ex) {
      var detail = rep.detail || rep.error || rep.verify_detail || "";
      ex.hidden = !detail;
      ex.innerHTML = '<span class="st ' + st.cls + '">' + st.label + "</span>" +
        (detail ? String(detail).replace(/[&<>]/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]; }) : "");
    }
    document.body.dataset.report = "exec";
    reportHold = true;
    clearTimeout(reportTimer);
    reportTimer = setTimeout(finishReport, 7500);

    /* 形态：全息阵列 + PRESENTATION（只决定"在汇报"，不是必须人形） */
    try {
      echo.setState("PRESENTATION", { form: "hologram_array", autonomy: "DIRECT", silent: true });
    } catch (_) {}
    tick(true);
  }

  function finishReport() {
    clearTimeout(reportTimer);
    reportTimer = 0;
    if (!reportHold) return;
    reportHold = false;
    if (document.body.dataset.report === "exec") {
      if (space === "presence") {
        renderSystemReport(lastSnap);
        document.body.dataset.report = "system";
      } else {
        delete document.body.dataset.report;
      }
    }
    syncEcho();
  }

  /* ============================================================ ECHO 状态同步 */
  function voiceState() {
    var snap = (window.JARVIS && JARVIS.snap) || lastSnap || {};
    var v = snap.voice || {};
    var s = v.state || "idle";
    if (s === "listen" || s === "think" || s === "talk" || s === "confirm") return s;
    return "idle";
  }
  function syncEcho() {
    if (!echo || !rawSet) return;
    try { rawSet(voiceState()); } catch (_) {}
  }

  function wrapEcho() {
    if (!echo || rawSet) return;
    rawSet = echo.set.bind(echo);
    echo.set = function (name, opts) {
      var s = String(name == null ? "" : name).toLowerCase();
      var idle = (s === "idle" || s === "dormant" || s === "");
      if (demoActive) return name;                       // 演示期间不接受自动回落
      /* 汇报展示中：语音状态同步（talk/think/idle…）不覆盖汇报形态 ——
         执行完一条指令后 TTS 会进入 talk，如果让它把 ECHO 从
         PRESENTATION/hologram_array 拉回 SPEAKING，全息汇报卡刚浮出来
         就被换掉了。汇报结束由 finishReport() 统一恢复。 */
      if (reportHold) return name;
      if (idle && manualHold) return name;
      if (!idle && manualHold) manualHold = false;
      return rawSet(name, opts);
    };
  }

  /* ============================================================ 演示 / 形态（LIFE API） */
  function stopDemo() {
    demoTimers.forEach(clearTimeout);
    demoTimers = [];
    clearTimeout(demoTail);
    var was = demoActive;
    demoActive = false;
    var b = $("#btnDemo");
    if (b) b.classList.remove("on");
    if (was) syncEcho();
  }

  function startDemo() {
    if (!echo) return;
    stopDemo();
    manualHold = false;
    if (reportHold) finishReport();
    demoActive = true;
    var btn = $("#btnDemo");
    if (btn) btn.classList.add("on");
    DEMO.forEach(function (step) {
      demoTimers.push(setTimeout(function () {
        if (!echo) return;
        echo.setState(step.state, {
          form: step.form,
          autonomy: step.state === "MORPHING" ? "AUTO" : "DIRECT",
          silent: true
        });
        tick(true);
      }, step.t));
    });
    demoTail = setTimeout(function () {
      demoActive = false;
      if (btn) btn.classList.remove("on");
      syncEcho();
      tick(true);
    }, DEMO[DEMO.length - 1].t + 1400);
  }

  function setForm(name) {
    if (!echo) return false;
    manualHold = true;
    if (demoActive) stopDemo();
    if (reportHold) finishReport();
    var ok = echo.setForm(name);
    tick(true);
    return ok;
  }

  function lifeSet(state, opts) {
    if (!echo) return;
    if (reportHold) finishReport();
    echo.setState(state, opts || {});
    tick(true);
  }

  /* ============================================================ 绑定 */
  function bind() {
    document.addEventListener("click", function (ev) {
      var sp = ev.target.closest && ev.target.closest("[data-space-btn]");
      if (sp) { setSpace(sp.getAttribute("data-space-btn")); return; }
    });

    var dock = $(".sh-dock");
    if (dock) {
      dock.addEventListener("click", function (ev) {
        var b = ev.target.closest("button[data-drawer]");
        if (!b || !window.JARVIS) return;
        var name = b.getAttribute("data-drawer");
        var cur = JARVIS.page || "chat";
        if (name === "chat") JARVIS.go("chat");
        else JARVIS.go(cur === name ? "chat" : name);
      });
    }

    var forms = $("#shForms");
    if (forms) {
      forms.addEventListener("click", function (ev) {
        var b = ev.target.closest("button[data-form]");
        if (b) { setForm(b.getAttribute("data-form")); return; }
        if (ev.target.closest("#btnDemo")) { startDemo(); }
      });
    }

    window.addEventListener("jarvis:page", function () { paintDock(); });
    window.addEventListener("lifeform.state_changed", function () { tick(true); });
    window.addEventListener("jarvis:state", function (ev) {
      lastSnap = ev.detail || null;
      if (!reportHold) renderSystemReport(lastSnap);
      tick();
    });
    window.addEventListener("jarvis:report", function (ev) {
      onReport(ev.detail);
    });
    window.addEventListener("jarvis:confirm", function (ev) {
      var on = !!(ev.detail && ev.detail.show);
      if (on) {
        document.body.dataset.confirm = "1";
        if (reportHold) finishReport();
        /* 汇报的 hold 会挡掉 showConfirm 里那次 ORB.set("confirm")，
           这里补一次：确认单在屏幕上时生命体停在 confirm（PRESENTATION） */
        if (echo && rawSet) rawSet("confirm");
        tick(true);
      } else {
        delete document.body.dataset.confirm;
      }
    });

    /* 窗口拖动：生命/显形空间没有顶栏，按住空白处（非交互元素）拖 */
    document.addEventListener("mousedown", function (ev) {
      if (space === "steward" || ev.button !== 0) return;
      if (ev.target.closest && ev.target.closest(
        "button, a, input, textarea, select, label, .chat-scroll, .page, #report, .sh-forms, .sh-dock, .sh-switch")) return;
      fetch("/api/window/drag", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: "{}"
      }).catch(function () {});
    });

    /* 快捷键：1 生命 / 2 显形 / 3 管家（输入时不触发） */
    document.addEventListener("keydown", function (ev) {
      if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
      var t = ev.target;
      if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable)) return;
      if (ev.key === "1") setSpace("life");
      else if (ev.key === "2") setSpace("presence");
      else if (ev.key === "3") setSpace("steward");
    });

    mirrorDot();
    tickClock();
    setInterval(tickClock, 1000);
    setInterval(function () { tick(); }, 320);
  }

  /* ============================================================ 初始化 */
  function init() {
    try {
      var q = new URLSearchParams(location.search);
      if (q.get("bare") === "1") document.body.classList.add("bare");
    } catch (_) {}
    space = initialSpace();
    document.body.dataset.space = space;
    bind();
    paintSpaceButtons();
    paintDock();
    renderSystemReport(null);

    /* 等 echo.js（module）就绪后接管 */
    var tries = 0;
    (function waitEcho() {
      if (window.ECHO && window.ECHO.dbg) {
        echo = window.ECHO;
        wrapEcho();
        tick(true);
        if (space === "presence") document.body.dataset.report = "system";
        return;
      }
      if (tries++ < 120) setTimeout(waitEcho, 50);
    })();
  }

  /* 对外：探针 / 显形空间 / 验收用 */
  window.LIFE = {
    set: lifeSet,
    form: setForm,
    wake: function () { if (echo) { echo.awaken(); tick(true); } },
    demo: startDemo,
    stop: stopDemo,
    dbg: function () { return echo && echo.dbg ? echo.dbg() : null; }
  };
  window.STAGE = {
    get space() { return space; },
    spaces: SPACES.slice(),
    setSpace: setSpace,
    onReport: onReport,
    finishReport: finishReport,
    renderSystemReport: function () { renderSystemReport(lastSnap); },
    formKeys: FORM_KEYS.slice(),
    demo: DEMO.map(function (x) { return { t: x.t, state: x.state, form: x.form }; })
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
