/* ============================================================
 * D. 状态系统 / 两槽 Morph 控制 / 事件协议
 * 摘自 jarvis/ui/echo.js 第 1011–1190 行（共 1424 行）
 * STATES / ALIAS / DS_ALIAS / cur / emitStateChanged / applyTheme / setForm / setState / set / applyEvent
 * ============================================================ */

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

