/* ============================================================================
   app.js — 外壳逻辑：路由、WS、五个页面
   ----------------------------------------------------------------------------
   分层很浅，一眼能看到底：

     协议层   api() / WS          —— 只负责收发，不碰 DOM
     状态层   SNAP / applyState() —— 服务端推什么，这里就存什么
     视图层   render*()           —— 只读 SNAP，不改 SNAP
     交互层   send / MIC / 各种按钮

   **视图层不许发请求。** 一个 render 函数里夹一个 fetch，刷新时机就会变成
   "看谁先回来"，而这种 bug 只在慢机器上出现。所有请求都从交互层发起，
   回来之后更新 SNAP 再 render。

   ## 和旧界面的关系

   旧的 4500 行是"边做边加"的产物：左栏、面板、弹窗各自持有自己的状态。
   这一版把状态收成一份（SNAP），页面只是它的投影 —— 换页不重新拉数据，
   因为数据一直在。
   ========================================================================= */
(function () {
  "use strict";

  /* ============================================================ 基础 */
  const $ = s => document.querySelector(s);
  const $$ = s => Array.from(document.querySelectorAll(s));

  const esc = s => String(s == null ? "" : s).replace(/[&<>"']/g, c => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));

  function el(html) {
    const t = document.createElement("template");
    t.innerHTML = html.trim();
    return t.content.firstElementChild;
  }

  function toast(msg, kind, ms) {
    const box = $("#toasts");
    if (!box) return;
    const n = el(`<div class="toast ${kind || ""}">${esc(msg)}</div>`);
    box.appendChild(n);
    setTimeout(() => {
      n.style.transition = "opacity .3s, transform .3s";
      n.style.opacity = "0";
      n.style.transform = "translateY(-6px)";
      setTimeout(() => n.remove(), 320);
    }, ms || 2400);
  }

  /* ============================================================ 会话与请求 */
  let SESSION = sessionStorage.getItem("jarvis.session") || "";

  async function api(path, opt) {
    opt = opt || {};
    const headers = { "Content-Type": "application/json" };
    if (SESSION) headers["X-Jarvis-Session"] = SESSION;

    const r = await fetch(path, {
      method: opt.method || "GET",
      headers,
      body: opt.body ? JSON.stringify(opt.body) : undefined,
    });

    let d = {};
    try { d = await r.json(); } catch (_) { d = {}; }

    /* 401 = 会话过期或被锁。**不要抛一个"未解锁"让调用方去猜**，
       直接把门禁拉起来，用户看到的是"要重新解锁"，而不是一个红字。 */
    if (r.status === 401) {
      showGate();
      throw new Error(d.error || "需要解锁");
    }
    if (!r.ok) throw new Error(d.error || ("请求失败 " + r.status));
    return d;
  }

  /* ============================================================ 唤醒反馈
     用户喊一声"贾维斯"，如果界面什么都不做，他会怀疑麦克风没开。
     反馈要有两层：**看得见**（边缘水波）和**听得见**（一声极轻的晶体音）。
     少任何一层都会让人再喊一遍。 */

  const CHIME = (() => {
    let ctx = null;

    function ensure() {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return null;
      if (!ctx) {
        try { ctx = new AC(); } catch (_) { return null; }
      }
      // 浏览器的自动播放策略：没有用户手势时 context 是 suspended 的。
      // 唤醒一定发生在"用户刚说过话"之后，resume 通常一次就成功。
      if (ctx.state === "suspended") { ctx.resume().catch(() => {}); }
      return ctx;
    }

    return {
      /* 两声水晶音：E6 → B6，指数衰减。
         **音量必须极低（0.055）** —— 它是"我听见了"的确认，
         不是"叮咚，有新的消息"。音量一大就从管家变成门铃。 */
      ping() {
        const c = ensure();
        if (!c) return;
        const t0 = c.currentTime;
        [[1318.5, 0], [1975.5, 0.085]].forEach(([f, dt]) => {
          const o = c.createOscillator();
          const g = c.createGain();
          o.type = "sine";
          o.frequency.setValueAtTime(f, t0 + dt);
          g.gain.setValueAtTime(0.0001, t0 + dt);
          g.gain.exponentialRampToValueAtTime(0.055, t0 + dt + 0.014);
          g.gain.exponentialRampToValueAtTime(0.0001, t0 + dt + 0.40);
          o.connect(g);
          g.connect(c.destination);
          o.start(t0 + dt);
          o.stop(t0 + dt + 0.44);
        });
      },
      /* 在**用户手势里**先把 context 建出来。
         唤醒音是在 WebSocket 回调里响的，那会儿没有手势 ——
         第一次叫它很可能被自动播放策略吃掉，用户就"叫了没反应"。
         开麦那一下一定是手势，借那一拍把 audio 备好。 */
      prime() { ensure(); },
    };
  })();

  /* 边缘水波。圆环从**麦克风按钮的位置**荡开 —— 从屏幕中心荡开的话，
     用户不知道该看哪儿；从麦克风荡开，视线自然落在"声音是从这儿进去的"。 */
  function wakeFlash() {
    const ring = $("#wakeRing");
    if (!ring) return;
    const mic = $("#btnMic");
    if (mic) {
      const b = mic.getBoundingClientRect();
      if (b.width) {
        ring.style.setProperty("--wx", Math.round(b.left + b.width / 2) + "px");
        ring.style.setProperty("--wy", Math.round(b.top + b.height / 2) + "px");
      }
    }
    ring.classList.remove("on");
    void ring.offsetWidth;      // 强制重排：否则连续两次唤醒不会重放动画
    ring.classList.add("on");
    clearTimeout(wakeFlash._t);
    wakeFlash._t = setTimeout(() => ring.classList.remove("on"), 1300);
  }

  /* ============================================================ 时钟 */
  const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  const MONS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

  function tickClock() {
    const d = new Date();
    const hm = $("#clock"), dt = $("#clockDate");
    if (hm) hm.textContent =
      String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
    if (dt) dt.textContent = `${DAYS[d.getDay()]}, ${MONS[d.getMonth()]} ${d.getDate()}`;
  }

  /* ============================================================ 主题 */
  const THEME_KEY = "jarvis.theme";

  function setTheme(name, save) {
    const t = name === "white" ? "white" : "deep";
    document.documentElement.dataset.theme = t;
    if (save !== false) {
      try { localStorage.setItem(THEME_KEY, t); } catch (_) {}
    }
    $$("#themeCards .theme-card[data-theme-set]").forEach(b => {
      b.setAttribute("aria-pressed", String(b.dataset.themeSet === t));
    });
    // 光球和星海都读 CSS 变量，所以要通知它们重读
    window.dispatchEvent(new CustomEvent("jarvis:theme"));
  }

  /* ============================================================ 路由 */
  const PAGES = ["chat", "logs", "memory", "security", "settings"];
  let page = "chat";

  function go(name) {
    if (PAGES.indexOf(name) < 0) name = "chat";
    page = name;
    document.body.dataset.page = name;

    $$(".nav-i").forEach(b => {
      b.setAttribute("aria-selected", String(b.dataset.page === name));
    });
    $$(".page").forEach(s => {
      s.classList.toggle("on", s.dataset.page === name);
    });

    window.dispatchEvent(new CustomEvent("jarvis:page", { detail: name }));

    if (name === "memory") loadFacts();
    if (name === "logs") { refreshAudit(); }
    if (name === "security") loadSecurity();
    if (name === "settings") loadSettings();

    if (location.hash !== "#" + name) {
      try { history.replaceState(null, "", "#" + name); } catch (_) {}
    }
  }

  /* ============================================================ WebSocket */
  const WS = {
    sock: null, ready: false, since: 0,
    tries: 0, retryAt: 0, waiting: {}, dead: false,

    url() {
      const proto = location.protocol === "https:" ? "wss" : "ws";
      /* 会话只能走 query —— 浏览器的 WebSocket 构造函数不支持自定义头。
         服务端的 `_session()` 也只在 /ws 上认这个参数。 */
      const s = SESSION ? "&s=" + encodeURIComponent(SESSION) : "";
      return `${proto}://${location.host}/ws?since=${this.since}${s}`;
    },

    connect() {
      if (this.sock) { try { this.sock.close(); } catch (_) {} }
      let s;
      try { s = new WebSocket(this.url()); } catch (e) { return this.retry(); }
      this.sock = s;

      s.onopen = () => {
        this.ready = true;
        this.tries = 0;
        setDot("online");
        // 重连之后必须重新拉一次全量：断线期间可能漏了很多事件
        this.send({ type: "ping" });
        refreshState();
      };

      s.onmessage = ev => {
        if (typeof ev.data !== "string") return;   // 服务端不推二进制
        let m;
        try { m = JSON.parse(ev.data); } catch (_) { return; }
        this.dispatch(m);
      };

      s.onclose = () => {
        this.ready = false;
        this.sock = null;
        setDot("offline");
        this.failAll("通道断开，这条指令的结果没收到（可能已执行，请查看执行记录）");
        /* **不管之前连没连上都要重试。** 只在"曾经连上过"时重试的话，
           第一次就连不上（服务还在启动、URL 写错）会永久停在离线，
           而界面上只会显示一个小灰点。 */
        this.retry();
      };

      s.onerror = () => { /* onclose 会紧跟着来，不重复处理 */ };
    },

    retry() {
      this.tries++;
      // 1s → 2s → 4s → 8s，封顶 10s。连不上多半是服务在重启。
      const wait = Math.min(10000, 500 * Math.pow(2, Math.min(this.tries, 5)));
      clearTimeout(this.retryAt);
      this.retryAt = setTimeout(() => this.connect(), wait);
    },

    send(obj) {
      if (!this.ready || !this.sock || this.sock.readyState !== 1) return false;
      try { this.sock.send(JSON.stringify(obj)); return true; } catch (_) { return false; }
    },

    /* 二进制帧**只给音频用**。服务端收到二进制就当 PCM 喂给 ASR，
       塞别的东西进去会被当成噪音，症状是"识别出一串乱码"。 */
    sendBytes(buf) {
      if (!this.ready || !this.sock || this.sock.readyState !== 1) return false;
      try { this.sock.send(buf); return true; } catch (_) { return false; }
    },

    request(obj) {
      const id = "c" + Math.random().toString(36).slice(2, 9);
      return new Promise((resolve, reject) => {
        if (!this.send(Object.assign({}, obj, { id }))) {
          reject(new Error("通道未连接"));
          return;
        }
        const timer = setTimeout(() => {
          delete this.waiting[id];
          reject(new Error("通道上没收到结果，指令可能已执行 —— 请查看执行记录"));
        }, 120000);
        this.waiting[id] = { resolve, reject, timer };
      });
    },

    settle(id, turn) {
      const w = this.waiting[id];
      if (!w) return;
      clearTimeout(w.timer);
      delete this.waiting[id];
      w.resolve(turn);
    },

    settleErr(id, msg) {
      const w = this.waiting[id];
      if (!w) return;
      clearTimeout(w.timer);
      delete this.waiting[id];
      w.reject(new Error(msg || "执行失败"));
    },

    failAll(msg) {
      Object.keys(this.waiting).forEach(id => {
        const w = this.waiting[id];
        clearTimeout(w.timer);
        delete this.waiting[id];
        w.reject(new Error(msg));
      });
    },

    dispatch(m) {
      if (m.kind) return this.onEvent(m);

      if (m.type === "hello") {
        this.since = Math.max(this.since, m.seq || 0);
      } else if (m.type === "state") {
        applyState(m.data || {});
      } else if (m.type === "result") {
        this.settle(m.id, m.turn);
      } else if (m.type === "error") {
        this.settleErr(m.id, m.message);
      } else if (m.type === "voice_ack") {
        if (m.action === "ptt_down" && m.ok === false) {
          setStream("bad", "麦克风打不开：" + (m.error || "原因未知"), "");
        }
      } else if (m.type === "resync") {
        console.warn("事件缺口，服务端补发了可见部分", m);
      }
    },

    onEvent(ev) {
      if (typeof ev.seq === "number") this.since = Math.max(this.since, ev.seq);
      const d = ev.data || {};

      /* 事件流只负责"过程感"：让用户知道它在动。
         真正的状态由 state 帧说了算 —— 两者职责不能混。 */
      if (ev.kind === "turn.start") setStream("busy", "收到指令…", "");
      else if (ev.kind === "stage" && d.stage === "plan") setStream("busy", "正在规划…", "");
      else if (ev.kind === "action.start") {
        const name = d.action || "";
        setStream("busy", "执行 " + name + "…", "");
        if (runningCaps) {
          const act = runningCaps.querySelector(".act");
          if (act && name) act.textContent = name;
        }
      }
      else if (ev.kind === "action.end") setStream("", (d.action || "") + " 已执行", d.ms ? d.ms + " ms" : "");
      else if (ev.kind === "error") setStream("bad", d.message || "出错了", "");
      else if (ev.kind === "voice") this.onVoice(d);
      /* 语音回合里冒出来的确认单（服务端广播，没有对应的 result 帧）。
         data 就是 need_confirm 那一帧，原样交给 showConfirm。 */
      else if (ev.kind === "confirm") this.onConfirmPrompt(d);
    },
  };

  WS.onConfirmPrompt = function (d) {
    if (!d || d.kind !== "need_confirm" || !d.token) return;
    if (pending && pending.token === d.token) return;   // 已经弹着同一张
    showConfirm(d);
  };

  /* 语音转写只从事件流里来：服务端走的是 `_voice_turn`，它不经过
     `result` 帧，所以界面上要自己把这句话补成一条用户消息。
     **只补 think/talk 两种状态** —— 背景音（没叫醒它）也会带 text，
     但状态停在 idle，那种话不该出现在对话里。 */
  let lastVoiceText = "";

  WS.onVoice = function (d) {
    /* 唤醒命中：**先给反馈，再处理内容。** 用户要的是"立刻"，而
       后续的 ASR/模型可能要几百毫秒 —— 等结果再反馈就晚了。 */
    if (d.wake) {
      wakeFlash();
      CHIME.ping();
      /* 0.45 秒坍缩。**这一句是"星尘 → 能量核"的全部开关** ——
         少了它，喊醒之后球只会顺着轮询慢慢变亮，看起来像卡了。 */
      if (window.ORB && window.ORB.awaken) window.ORB.awaken();
    }

    const text = String(d.text || "").trim();
    if (!text || text === lastVoiceText) return;
    if (d.state !== "think" && d.state !== "talk") return;
    lastVoiceText = text;
    if (page !== "chat") go("chat");
    addUser(text);
    busy++;
    if (window.ORB) window.ORB.set("think");
    setStream("busy", "正在处理…", "");
    setTimeout(() => { busy = Math.max(0, busy - 1); waitVoiceReply(); }, 400);
  };

  /* 语音回合的回答在服务端被念出来，但它不走 `result` 帧，
     界面上只能去历史里捞。捞最近几条，把最后一条 assistant 补上。
     **模型要几秒才写完**：只在 400ms 捞一次的话，用户说完一句普通问话，
     界面上永远只有他的问题、没有回答（TTS 在响，但文字没有）。所以按
     "每 600ms 捞一次，捞到 / 语音不再处于 think|talk 且再试两次为止" 轮询。 */
  /* **按条数认新回复，不按文本比**：语音问"你好"和上次回答一字不差时，
     比文本会把它当成"没有新回复"直接吞掉。spokenCount 是界面上已经渲染过的
     assistant 条数（取最近 20 条窗口，和 loadHistory 同一口径）。 */
  let spokenCount = 0;
  let voicePoll = 0;

  async function syncVoiceReply() {
    try {
      const { turns } = await api("/api/history?n=20");
      const bots = (turns || []).filter(t => t.role === "assistant");
      if (bots.length <= spokenCount) {
        if (window.ORB && SNAP) window.ORB.set(orbState(SNAP.voice));
        return false;
      }
      const fresh = bots.slice(spokenCount);
      spokenCount = bots.length;
      fresh.forEach(t => { typeInto(addBot(null), t.content); });
      setStream("", "已回复", "");
      if (window.ORB && SNAP) window.ORB.set(orbState(SNAP.voice));
      return true;
    } catch (_) {
      return false;
    }
  }

  /* 模型可能要几秒才写完，语音状态快照又会被节流合并 —— 所以按固定节奏
     轮询（600ms 一次，最多 20 次 ≈ 12 秒），捞到新回复就停。 */
  function waitVoiceReply() {
    clearTimeout(voicePoll);
    let tries = 0;
    const tick = async () => {
      const got = await syncVoiceReply();
      if (!got && tries++ < 20) {
        voicePoll = setTimeout(tick, 600);
      } else if (!got) {
        setStream("", "已回复", "");
        if (window.ORB && SNAP) window.ORB.set(orbState(SNAP.voice));
      }
    };
    tick();
  }

  /* ============================================================ 状态 */
  let SNAP = null;
  let busy = 0;

  function setDot(s) {
    const d = $("#hudDot");
    if (d) d.dataset.s = s;
  }

  function setStream(cls, left, right) {
    const l = $("#streamLeft"), r = $("#streamRight");
    if (l) { l.className = "l " + (cls || ""); l.textContent = left || ""; }
    if (r && right !== undefined) r.textContent = right || "";
  }

  const VOICE_ZH = {
    idle: "待命", listen: "在听", think: "在想", talk: "在说", confirm: "等确认",
  };

  /* 后端状态 → 光球状态。后端只发 voice.state，但"它在想"这件事
     在打字的时候也会发生（没有语音），所以 busy>0 也要算进去。 */
  function orbState(voice) {
    /* 确认弹窗开着的时候，光球/生命体停在 confirm（PRESENTATION）——
       否则一条 voice:idle 的快照进来就会把它打回 DORMANT，用户看到的是
       "弹窗还在、生命体已经散了"。 */
    const layer = $("#confirmLayer");
    if (layer && layer.classList.contains("show")) return "confirm";
    const s = (voice && voice.state) || "idle";
    if (s === "listen" || s === "think" || s === "talk" || s === "confirm") return s;
    return busy > 0 ? "think" : "idle";
  }

  /* 全息数据卡。**只填数字，不管显隐** —— 显隐由 CSS 按 body[data-echo]
     决定（渲染器切状态时写的那个属性）。两边各管一件事，就不会出现
     "JS 里忘了隐藏"这种半透明浮在空中的卡。 */
  function renderEchoCard(snap) {
    const set = (id, txt) => {
      const n = $("#" + id);
      if (n) n.textContent = txt;
    };
    const sys = (snap && snap.system) || {};
    const d = sys.disk;
    if (d) {
      set("ecDisk", `${d.free_gb} / ${d.total_gb} GB`);
      const bar = $("#ecDiskBar");
      if (bar) bar.style.width = Math.max(2, Math.min(100, d.used_pct || 0)) + "%";
    } else {
      set("ecDisk", "—");
    }
    const ram = sys.ram;
    set("ecRam", ram ? `${ram.used_pct}% · ${ram.used_gb} GB` : "—");

    const mem = (snap && snap.memory) || {};
    set("ecMem", mem.available ? `${mem.facts || 0} 条` : "—");

    const inf = (snap && snap.inference) || {};
    set("ecModel", !inf.online ? "OFFLINE"
      : inf.ready ? "READY" : inf.loading ? "LOADING" : "IDLE");
  }

  function applyState(snap) {
    if (!snap || !snap.version) return;
    SNAP = snap;

    const inf = snap.inference || {};
    /* 三个状态分开：离线 / 加载中 / 就绪。合成一个布尔的话，
       "正在加载"会被画成"离线"，用户就会去重启。 */
    const offline = !inf.online;
    const loading = inf.loading || (!inf.ready && inf.online);
    setDot(offline ? "offline" : loading ? "loading" : "online");

    const v = snap.voice || {};
    if (window.ORB) {
      window.ORB.set(orbState(v));
      window.ORB.level(v.level || 0);
    }
    paintMic(v);
    renderEchoCard(snap);

    renderTasks(snap.tasks || {});

    const cp = snap.checkpoint || {};
    const cps = $("#cpStat");
    if (cps) cps.textContent = cp.available === false
      ? "检查点未启用"
      : `可撤回 ${cp.count != null ? cp.count : 0}`;
    renderFlags(snap.features || {});

    /* 系统信息。**在这里写，不在设置页写** —— 设置页只在切过去时才渲染，
       而版本号和记忆条数应该在任何一个页面上都是最新的。 */
    const ver = $("#sysVer");
    if (ver && snap.version) ver.textContent = "v" + snap.version;
    const mem = $("#sysMem");
    if (mem) {
      const m = snap.memory || {};
      mem.textContent = `${m.facts || 0} 条事实 · ${m.notes || 0} 条笔记` +
        (m.distill && m.distill.last_run ? " · 提纯已运行" : "");
    }

    if (page === "security") renderCaps(snap);
    if (page === "settings") renderVoiceInfo(v);

    /* 主舞台（stage.js）订阅：汇报卡 / 状态读数 / 连接点都用同一份快照，
       不另开轮询。 */
    try { window.dispatchEvent(new CustomEvent("jarvis:state", { detail: snap })); } catch (_) {}
  }

  async function refreshState() {
    try {
      const s = await api("/api/state");
      if (s.snap) applyState(s.snap);
      return s;
    } catch (e) {
      return null;
    }
  }

  /* ============================================================ 对话 */
  function dropGreet() {
    const g = $("#greet");
    if (g && !g.classList.contains("gone")) g.classList.add("gone");
  }

  function scrollDown() {
    const m = $("#chatScroll");
    if (!m) return;
    requestAnimationFrame(() => { m.scrollTop = m.scrollHeight; });
  }

  function addUser(text) {
    dropGreet();
    const box = $("#messages");
    box.appendChild(el(`<div class="msg user"><div class="bubble">${esc(text)}</div></div>`));
    scrollDown();
  }

  /* plain=true 时不套气泡：执行胶囊本身已经是玻璃质感，
     再包一层玻璃就变成"盒子里的盒子"，正是要摆脱的那种后台感。 */
  function addBot(node, plain) {
    dropGreet();
    const w = el(`<div class="msg bot"><div class="who">回声</div></div>`);
    const box = el(plain ? `<div class="bot-plain"></div>` : `<div class="bubble"></div>`);
    if (node) box.appendChild(node);
    w.appendChild(box);
    $("#messages").appendChild(w);
    scrollDown();
    return box;
  }

  const REP_STATUS = {
    verified: { s: "ok", label: "已核实" },
    failed: { s: "bad", label: "失败" },
    rejected: { s: "warn", label: "被拒绝" },
    skipped: { s: "warn", label: "已跳过" },
  };

  /* 执行结果 = 一颗胶囊，不是一张卡片。
     卡片有标题栏、有分隔线、有内边距 —— 那是"日志"的语汇；
     胶囊只有"一个光点 + 一句话"，那是"它刚才做了一件事"的语汇。 */
  function capsule(state, action, text, run) {
    const c = el(`<div class="caps" data-s="${esc(state)}"></div>`);
    if (run) c.dataset.run = "1";
    c.appendChild(el(`<span class="dot"></span>`));
    if (action) c.appendChild(el(`<span class="act">${esc(action)}</span>`));
    if (text) {
      c.appendChild(el(`<span class="sep">·</span>`));
      c.appendChild(el(`<span class="txt">${esc(text)}</span>`));
    }
    return c;
  }

  /* 正在执行的那颗。返回节点本身，调用方要留着它 —— 后续
     `action.start` 事件会改它的文案，结果回来时替换它的状态。 */
  let runningCaps = null;

  function runCapsule(label) {
    const c = capsule("run", label || "正在处理", "", true);
    runningCaps = c;
    return c;
  }

  function finishCapsule(c, state, action, text) {
    if (runningCaps === c) runningCaps = null;
    const dot = c.querySelector(".dot");
    c.dataset.s = state;
    delete c.dataset.run;
    c.innerHTML = "";
    c.appendChild(dot || el(`<span class="dot"></span>`));
    c.appendChild(el(`<span class="act">${esc(action)}</span>`));
    if (text) {
      c.appendChild(el(`<span class="sep">·</span>`));
      c.appendChild(el(`<span class="txt">${esc(text)}</span>`));
    }
  }

  /* 打字机。**不只是装饰** —— 光球在"说话"状态下的起伏要靠它驱动：
     每吐一段就推一次 level，球才会跟着句子一起呼吸。 */
  function typeInto(box, text, done) {
    if (!box) return;
    const full = String(text || "");
    if (!full) return;
    box.classList.add("typing");
    if (window.ORB) window.ORB.set("talk");

    let i = 0;
    // 长文本一次吐多一点：900 字按每帧 1 字要吐 15 秒，那不是"打字"是"卡"
    const chunk = Math.max(1, Math.round(full.length / 110));

    const step = () => {
      i = Math.min(full.length, i + chunk);
      box.textContent = full.slice(0, i);
      if (window.ORB) window.ORB.level(0.30 + Math.random() * 0.45);
      scrollDown();
      if (i < full.length) {
        setTimeout(step, 22);
      } else {
        box.classList.remove("typing");
        if (window.ORB) {
          window.ORB.level(0);
          window.ORB.set(orbState((SNAP && SNAP.voice) || {}));
        }
        if (done) done();
      }
    };
    step();
  }

  /* 刷新之后要把刚才说过的话放回去。**不重新渲染整个历史** ——
     只补最近 20 条，而且跳过系统注入的那些（meta 里带 internal 的）。
     历史里有几千条，全画出来会白等两秒。 */
  let historyLoaded = false;

  async function loadHistory() {
    if (historyLoaded) return;
    historyLoaded = true;
    try {
      const { turns } = await api("/api/history?n=20");
      const list = (turns || []).filter(t => t && t.content && t.role !== "system");
      if (!list.length) return;
      dropGreet();
      const box = $("#messages");
      list.forEach(t => {
        if (t.role === "user") {
          box.appendChild(el(`<div class="msg user"><div class="bubble">${esc(t.content)}</div></div>`));
        } else {
          const w = el(`<div class="msg bot"><div class="who">回声</div></div>`);
          const b = el(`<div class="bubble"></div>`);
          b.textContent = t.content;
          w.appendChild(b);
          box.appendChild(w);
        }
      });
      spokenCount = list.filter(t => t.role === "assistant").length;
      scrollDown();
    } catch (_) {}
  }

  function handleTurn(turn) {
    if (!turn) return;
    if (turn.kind === "need_confirm") { showConfirm(turn); return; }
    /* 打字回合的回复直接渲染；同步已渲染条数，免得之后语音回合的
       "去历史里捞回答"把同一条又补一遍。 */
    if (turn.text) spokenCount++;

    if (turn.report) {
      const r = turn.report;
      /* 主舞台的"执行汇报"全息卡：由 stage.js 接管展示与形态（PRESENTATION） */
      try { window.dispatchEvent(new CustomEvent("jarvis:report", { detail: r })); } catch (_) {}
      const st = REP_STATUS[r.status] || REP_STATUS.rejected;
      const wrap = document.createElement("div");
      wrap.appendChild(capsule(st.s, r.action || "动作", st.label));

      /* 明细只在不等于动作名的时候才显示 —— 不然会出现
         "打开浏览器 · 打开浏览器" 这种同一句话说两遍。 */
      const detail = r.error || r.detail || "";
      if (detail && detail !== r.action) {
        const note = el(`<div class="caps-note"></div>`);
        note.textContent = detail;
        if (r.error) note.style.color = "var(--theme-danger)";
        wrap.appendChild(note);
      }
      addBot(wrap, true);
      speak(detail || r.action || "");
    } else if (turn.text) {
      const b = addBot(null);
      typeInto(b, turn.text);
      speak(turn.text);
    } else {
      addBot(el(`<div style="color:var(--theme-text-faint)">没有可执行的动作。</div>`));
    }
  }

  async function send(text) {
    text = (text || "").trim();
    const btn = $("#send");
    if (!text || (btn && btn.disabled)) return;

    stopSpeak();
    addUser(text);
    const input = $("#input");
    if (input) { input.value = ""; autoGrow(); }
    if (btn) btn.disabled = true;

    busy++;
    if (window.ORB) window.ORB.set("think");
    setStream("busy", "正在处理…", "");

    /* 先放一颗"正在执行"的胶囊。**带扫描线** —— 慢模型要 8 秒，
       没有这个的 8 秒里界面像死了一样，而三个跳动的点只会说
       "我在想"，说不出"我在做"。 */
    const holder = addBot(null, true);
    holder.appendChild(runCapsule("正在处理"));
    const t0 = performance.now();

    try {
      const turn = WS.ready
        ? await WS.request({ type: "command", text })
        : await api("/api/command", { method: "POST", body: { text } });

      const ms = Math.round(performance.now() - t0);
      const wrapMsg = holder.closest(".msg");
      if (wrapMsg) wrapMsg.remove();
      if (runningCaps) runningCaps = null;

      handleTurn(turn);

      if (turn.report) {
        const s = REP_STATUS[turn.report.status] || REP_STATUS.rejected;
        setStream(s.cls === "ok" ? "ok" : s.cls, `${turn.report.action || "动作"} · ${s.label}`, ms + " ms");
      } else if (turn.kind === "need_confirm") {
        setStream("", "等待你确认", ms + " ms");
      } else {
        setStream("", "已回复", ms + " ms");
      }
    } catch (e) {
      const wrapMsg = holder.closest(".msg");
      if (wrapMsg) wrapMsg.remove();
      if (runningCaps) runningCaps = null;
      setStream("bad", "出错 · " + e.message, "");
      addBot(el(`<div style="color:var(--theme-danger)">${esc(e.message)}</div>`));
    } finally {
      busy = Math.max(0, busy - 1);
      if (btn) btn.disabled = false;
      if (window.ORB && SNAP) window.ORB.set(orbState(SNAP.voice));
      refreshState();
      if (page === "logs") refreshAudit();
    }
  }

  function autoGrow() {
    const t = $("#input");
    if (!t) return;
    t.style.height = "auto";
    t.style.height = Math.min(t.scrollHeight, 132) + "px";
  }

  /* ============================================================ 确认弹窗 */
  let pending = null;

  function showConfirm(turn) {
    pending = turn;
    const c = turn.confirm || {};
    $("#cfTitle").textContent = c.action ? "确认执行 · " + c.action : "需要确认";
    $("#cfWhy").textContent = c.summary || turn.text || "这个动作需要你点头。";

    const body = $("#cfBody");
    body.innerHTML = "";
    const steps = c.steps || [];
    if (steps.length) {
      steps.forEach((s, i) => {
        body.appendChild(el(`<div class="kv"><span class="k">第 ${i + 1} 步</span>
          <span class="v">${esc(s.action || s.text || JSON.stringify(s))}</span></div>`));
      });
    } else if (c.args && Object.keys(c.args).length) {
      Object.keys(c.args).forEach(k => {
        body.appendChild(el(`<div class="kv"><span class="k">${esc(k)}</span>
          <span class="v">${esc(String(c.args[k]))}</span></div>`));
      });
    }
    if (c.level != null) {
      body.appendChild(el(`<div class="kv"><span class="k">风险等级</span><span class="v">L${c.level}</span></div>`));
    }
    $("#confirmLayer").classList.add("show");
    if (window.ORB) window.ORB.set("confirm");
    try { window.dispatchEvent(new CustomEvent("jarvis:confirm", { detail: { show: true, turn: turn } })); } catch (_) {}
  }

  function hideConfirm() {
    $("#confirmLayer").classList.remove("show");
    if (window.ORB && SNAP) window.ORB.set(orbState(SNAP.voice));
    try { window.dispatchEvent(new CustomEvent("jarvis:confirm", { detail: { show: false } })); } catch (_) {}
  }

  async function answerConfirm(allow) {
    if (!pending) return;
    const tok = pending.token;
    const turn = pending;
    pending = null;
    hideConfirm();
    setStream("busy", allow ? "正在执行…" : "已取消", "");

    busy++;
    try {
      const r = await api("/api/confirm", {
        method: "POST",
        body: { token: tok, allow, session: SESSION, call_id: turn.call_id || "" },
      });
      handleTurn(r);
      setStream("", allow ? "已执行" : "已取消", "");
    } catch (e) {
      setStream("bad", "确认失败 · " + e.message, "");
      addBot(el(`<div style="color:var(--theme-danger)">${esc(e.message)}</div>`));
    } finally {
      busy = Math.max(0, busy - 1);
      refreshState();
    }
  }

  /* ============================================================ 语音采集
     浏览器只做三件事：采 PCM、压到 16k、按 30ms 一块推给服务端。
     **不在前端做 ASR** —— 模型在服务端，前端只负责把声音送到位。 */
  const MIC = {
    ctx: null, node: null, src: null, stream: null,
    on: false, err: "", pending: [], buffered: 0, level: 0,

    supported() {
      return !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.AudioContext);
    },

    async open() {
      if (this.on) return true;
      if (!this.supported()) { this.err = "这个浏览器不支持麦克风采集"; return false; }
      try {
        const stream = await navigator.mediaDevices.getUserMedia({
          audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
        });
        this.stream = stream;
        // 直接要 16k：服务端的 ASR 只认 16k，采样率不对就得重采样，
        // 而重采样在前端做是纯浪费（浏览器自己做得更好）
        const ctx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 16000 });
        await ctx.resume();
        this.ctx = ctx;
        this.src = ctx.createMediaStreamSource(stream);

        const node = ctx.createScriptProcessor(2048, 1, 1);
        node.onaudioprocess = e => this.push(e.inputBuffer.getChannelData(0));
        // 必须连到 destination 才会跑，但直接连会**把麦克风回放出来**（啸叫）。
        // 中间垫一个 gain=0 的节点。
        const mute = ctx.createGain();
        mute.gain.value = 0;
        this.src.connect(node);
        node.connect(mute);
        mute.connect(ctx.destination);

        this.node = node;
        this.on = true;
        this.err = "";
        return true;
      } catch (e) {
        this.err = e && e.name === "NotAllowedError"
          ? "麦克风权限被拒绝"
          : "麦克风打不开：" + ((e && e.message) || e);
        this.close();
        return false;
      }
    },

    close() {
      this.on = false;
      try { if (this.node) this.node.disconnect(); } catch (_) {}
      try { if (this.src) this.src.disconnect(); } catch (_) {}
      try { if (this.ctx) this.ctx.close(); } catch (_) {}
      try {
        if (this.stream) this.stream.getTracks().forEach(t => t.stop());
      } catch (_) {}
      this.ctx = this.node = this.src = this.stream = null;
      this.pending = [];
      this.buffered = 0;
      this.level = 0;
    },

    /* float32 → int16 → 攒够 30ms 发一帧。
       30ms = 480 样本 = 960 字节，和服务端 RemoteRecorder 的块大小一致；
       不一致也不会错（服务端会重新切），只是多一次拷贝。 */
    push(f32) {
      if (!this.on) return;

      let sum = 0;
      const out = new Int16Array(f32.length);
      for (let i = 0; i < f32.length; i++) {
        const s = Math.max(-1, Math.min(1, f32[i]));
        out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
        sum += s * s;
      }

      // 电平：RMS 开方，再做一个 3 倍放大 —— 正常说话大约 0.05，
      // 不放大光球几乎不动
      const rms = Math.sqrt(sum / Math.max(1, f32.length));
      this.level = Math.min(1, rms * 3.2);

      this.pending.push(out);
      this.buffered += out.length;

      const CHUNK = 480;
      while (this.buffered >= CHUNK) {
        const buf = new Int16Array(CHUNK);
        let off = 0;
        while (off < CHUNK && this.pending.length) {
          const head = this.pending[0];
          const take = Math.min(CHUNK - off, head.length);
          buf.set(head.subarray(0, take), off);
          off += take;
          if (take === head.length) this.pending.shift();
          else this.pending[0] = head.subarray(take);
        }
        this.buffered -= CHUNK;
        WS.sendBytes(buf.buffer);
      }
    },
  };

  let micDown = false;
  let micStarting = false;

  const alwaysOn = () => !!(SNAP && SNAP.voice && SNAP.voice.mode === "vad");

  function paintMic(v) {
    const btn = $("#btnMic");
    if (!btn) return;
    v = v || {};
    const ok = v.available !== false;
    btn.disabled = !ok;
    btn.dataset.state = v.state || "idle";
    btn.style.setProperty("--lvl", String(Math.min(1, (v.level || 0) * 2.2)));

    const hint = $("#micHint");
    if (hint) {
      const why = !ok ? (v.note || v.last_error || "语音未启用")
        : (v.last_error && !MIC.on ? v.last_error : "");
      hint.hidden = !why;
      hint.textContent = why;
    }

    const sw = $("#swAlways");
    if (sw) sw.setAttribute("aria-checked", String(v.mode === "vad"));
    const st = $("#swTts");
    if (st) st.setAttribute("aria-checked", String(v.tts ? (v.tts.ready !== false) : true));

    // 本地电平优先（自己采的比服务端回传的快一拍）
    if (MIC.on && window.ORB) window.ORB.level(MIC.level);
  }

  async function micBegin() {
    if (micStarting) return false;
    micStarting = true;
    CHIME.prime();          // 见 CHIME.prime()：借这个手势把音频上下文备好
    const btn = $("#btnMic");
    if (btn) btn.dataset.state = "listen";

    if (!MIC.supported()) {
      toast("这个浏览器不支持麦克风", "bad");
      micStarting = false;
      return false;
    }

    const ok = await MIC.open();
    if (!ok) {
      if (btn) btn.dataset.state = "idle";
      toast(MIC.err || "麦克风打不开", "bad", 3600);
      micStarting = false;
      return false;
    }

    /* 两条路：常开模式用 start()，按住说话用 ptt_down()。
       服务端是同一套方法，这里也只是换个动作名。 */
    if (alwaysOn()) WS.send({ type: "voice", action: "start" });
    else WS.send({ type: "voice", action: "ptt_down" });

    micStarting = false;
    return true;
  }

  function micEnd() {
    if (alwaysOn()) WS.send({ type: "voice", action: "stop" });
    else WS.send({ type: "voice", action: "ptt_up" });
    MIC.close();
    const btn = $("#btnMic");
    if (btn) btn.dataset.state = "idle";
  }

  /* 朗读。**只念服务端给的文本**，不在前端造句子。 */
  function speak(text) {
    if (!text) return;
    const v = SNAP && SNAP.voice;
    if (!v || v.tts === false) return;
    WS.send({ type: "voice", action: "say", text: String(text).slice(0, 600) });
  }

  function stopSpeak() {
    WS.send({ type: "voice", action: "barge_in" });
  }

  /* ============================================================ 记录页 */
  const TASK_ZH = {
    planning: "规划中", running: "执行中", awaiting: "等确认",
    done: "完成", failed: "失败", cancelled: "已取消", archived: "已归档",
  };

  function renderTasks(t) {
    const box = $("#taskList");
    if (!box) return;
    const list = t.list || [];
    const stats = t.stats || {};

    const st = $("#taskStat");
    if (st) st.textContent = `任务 ${stats.tasks || 0}`;
    const os = $("#orchStat");
    if (os) {
      os.textContent = t.enabled
        ? `编排 · ${t.in_flight || 0} 在跑${t.concurrent ? " · 并发" : ""}`
        : "编排未启用";
    }

    const empty = $("#taskEmpty");
    if (empty) empty.hidden = list.length > 0;
    if (!list.length) { box.innerHTML = ""; return; }

    // 只画还没结束的 + 最近完成的。全画出来会把"现在在做什么"淹掉。
    const keep = list.filter(x => x.state !== "archived" && x.state !== "cancelled");
    box.innerHTML = "";
    keep.slice(0, 12).forEach(x => {
      const s = x.state || "planning";
      const when = (x.updated_at || x.created_at || "").replace("T", " ").slice(5, 16);
      const card = el(`<div class="task glass" data-s="${esc(s)}">
        <div class="t-top">
          <span class="t-kind">${esc(x.kind || x.skill || "task")}</span>
          <span class="badge" data-s="${esc(s)}">${esc(TASK_ZH[s] || s)}</span>
        </div>
        <div class="t-title">${esc(x.title || "(无标题)")}</div>
        <div class="t-foot"><span>${esc(when)}</span><span>${esc((x.task_id || "").slice(0, 8))}</span></div>
        ${x.error ? `<div class="t-err">${esc(x.error)}</div>` : ""}
      </div>`);
      box.appendChild(card);
    });
  }

  const AUD_CLS = { verified: "ok", failed: "bad", rejected: "mid", skipped: "mid" };

  async function refreshAudit() {
    const box = $("#auditList");
    if (!box) return;
    try {
      const { records } = await api("/api/audit?n=40");
      if (!records || !records.length) {
        box.innerHTML = `<div style="padding:14px;color:var(--theme-text-faint);font-size:12px">还没有执行记录</div>`;
        return;
      }
      box.innerHTML = records.slice().reverse().slice(0, 40).map(r => {
        const cls = AUD_CLS[r.status] || "mid";
        const t = (r.ts || "").slice(11, 19);
        return `<div class="log-row" title="${esc(r.call_id || "")}">
          <span class="t">${esc(t)}</span>
          <span class="a">${esc(r.action || "")}</span>
          <span class="s ${cls}">${esc(r.status || "")}</span>
        </div>`;
      }).join("");
    } catch (e) {
      box.innerHTML = `<div style="padding:14px;color:var(--theme-danger);font-size:12px">${esc(e.message)}</div>`;
    }
  }

  /* ============================================================ 记忆页 */
  let FACTS = { facts: {}, ranked: [] };

  async function loadFacts() {
    try {
      const d = await api("/api/facts");
      /* `/api/facts` 的 `facts` 是**数组**（每行一条，带 confidence/pinned 等），
         不是 {key: value} 的字典。直接 Object.keys 会得到 "0","1","2" ——
         界面上就是一堆数字当标签，而且详情里全是 [object Object]。 */
      const rows = Array.isArray(d.facts) ? d.facts : [];
      const map = {};
      rows.forEach(r => { if (r && r.key != null) map[r.key] = r.value; });
      FACTS = { facts: map, ranked: d.ranked || rows };
      if (window.STAR) {
        /* 连线由后端算（它要读 events 表）。**前端不要自己按坐标猜** ——
           两颗星挨得近不代表它俩有关系，那样连出来的是一张随机网。 */
        window.STAR.setData(FACTS.facts, FACTS.ranked, d.links || []);
        window.STAR.start();
      }
    } catch (e) {
      toast("记忆读取失败：" + e.message, "bad");
    }
  }

  function showFactDetail(n) {
    const box = $("#memDetail");
    if (!box) return;
    if (!n) { box.classList.remove("on"); return; }

    const meta = [];
    if (n.pinned) meta.push("置顶");
    if (n.mentions) meta.push("提及 " + n.mentions);
    if (n.confidence != null) meta.push("置信 " + Math.round(n.confidence * 100) + "%");
    if (n.source) meta.push(n.source);
    /* ts 有两种形态：facts 表里是 ISO 字符串（"2026-12-05T15:42:22"），
       快照里是 unix 秒。两种都认 —— 直接乘 1000 会让字符串变成 Invalid Date。 */
    if (n.ts) {
      const d = typeof n.ts === "number" ? new Date(n.ts * 1000) : new Date(n.ts);
      if (!isNaN(d.getTime())) meta.push(d.toLocaleDateString());
    }

    box.innerHTML = `
      <button class="x" id="memClose" aria-label="关闭">×</button>
      <div class="k">${esc(n.key)}</div>
      <div class="val">${esc(n.value)}</div>
      <div class="meta">${meta.map(m => `<span>${esc(m)}</span>`).join("")}</div>
      <div class="acts">
        <button class="btn" id="memPin">${n.pinned ? "取消置顶" : "置顶"}</button>
        <button class="btn danger" id="memDel">忘掉</button>
      </div>`;
    box.classList.add("on");

    $("#memClose").onclick = () => {
      box.classList.remove("on");
      if (window.STAR) window.STAR.setFilter(currentFilter);
    };
    $("#memPin").onclick = async () => {
      try {
        await api("/api/facts/pin", { method: "POST", body: { key: n.key, on: !n.pinned } });
        await loadFacts();
        toast(n.pinned ? "已取消置顶" : "已置顶", "ok");
        box.classList.remove("on");
      } catch (e) { toast(e.message, "bad"); }
    };
    $("#memDel").onclick = async () => {
      const btn = $("#memDel");
      if (btn.disabled) return;
      btn.disabled = true;

      /* **先炸星，再删库。** 等接口回来再动画面，中间那几十毫秒里
         用户会以为按钮没点上；而且"先碎裂再消失"才是遗忘该有的样子。
         接口万一失败，下面 loadFacts() 会把节点按服务端数据重建回来。 */
      if (window.STAR) window.STAR.shatter(n.key);
      box.classList.remove("on");

      try {
        await api("/api/facts/delete", { method: "POST", body: { key: n.key } });
        await loadFacts();
        toast("已忘掉这条");
      } catch (e) {
        toast(e.message, "bad");
        // 没删掉：把星海按服务端真相重铺一遍，别让界面说谎
        loadFacts();
      }
    };
  }

  let currentFilter = "all";

  /* ============================================================ 安全页 */
  let AUTH = null;

  async function loadSecurity() {
    try {
      AUTH = await api("/api/auth/status");
    } catch (e) { return; }
    renderSecurity(AUTH);
  }

  function renderSecurity(st) {
    if (!st) return;
    $("#secPolicy").textContent = st.policy_text || st.policy || "password";

    const info = st.session_info || {};
    $("#secSession").textContent = st.unlocked
      ? `已解锁${info.factors ? " · " + info.factors.join(" + ") : ""}`
      : "已锁定";

    // 警报条的文案跟着"锁没锁"变。锁着的时候它是警告，
    // 解锁之后它应该变成"当前防护状态"，否则永远一条红字很吓人。
    const alertBox = $("#secAlert");
    if (st.unlocked) {
      alertBox.style.borderColor = "color-mix(in srgb, var(--theme-ok) 32%, transparent)";
      alertBox.style.background = "color-mix(in srgb, var(--theme-ok) 8%, var(--theme-glass))";
      $("#secAlertH").textContent = "已授权";
      $("#secAlertH").style.color = "var(--theme-ok)";
      $("#secAlertP").textContent = "本会话已通过验证。高风险动作仍会逐次确认。";
    } else {
      alertBox.style.borderColor = "";
      alertBox.style.background = "";
      $("#secAlertH").textContent = "High-Level Authorization Required";
      $("#secAlertH").style.color = "";
      $("#secAlertP").textContent = "确认身份后才能查看记忆与执行动作。";
    }

    const row = $("#factorRow");
    row.innerHTML = "";
    const factors = [
      { id: "password", n: "密码", ok: !!st.initialized, note: st.initialized ? "已设置" : "未设置" },
      { id: "face", n: "人脸", ok: !!(st.factors && st.factors.face && st.factors.face.enabled),
        note: (st.hardware && st.hardware.face && st.hardware.face.camera) ? (st.factors && st.factors.face && st.factors.face.enabled ? "已录入" : "可录入") : "无摄像头" },
      { id: "voice", n: "声纹", ok: !!(st.factors && st.factors.voice && st.factors.voice.enabled),
        note: (st.hardware && st.hardware.voice && st.hardware.voice.ready) ? (st.factors && st.factors.voice && st.factors.voice.enabled ? "已录入" : "可录入") : "无麦克风" },
    ];
    factors.forEach(f => {
      const b = el(`<button class="factor" ${f.id === "password" ? "disabled" : ""}>
        <svg viewBox="0 0 24 24">${f.id === "face"
          ? '<path d="M4 8V6a2 2 0 0 1 2-2h2M16 4h2a2 2 0 0 1 2 2v2M20 16v2a2 2 0 0 1-2 2h-2M8 20H6a2 2 0 0 1-2-2v-2"/><path d="M9 10.5v.1M15 10.5v.1M9.5 15a3.5 3.5 0 0 0 5 0"/>'
          : f.id === "voice"
            ? '<rect x="9" y="3" width="6" height="10.5" rx="3"/><path d="M5.8 11.5a6.2 6.2 0 0 0 12.4 0M12 17.7V21"/>'
            : '<rect x="5" y="10" width="14" height="10" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/>'}
        </svg>
        <span class="n">${f.n}</span><span class="st">${esc(f.note)}</span></button>`);
      if (f.id !== "password") {
        b.onclick = () => enroll(f.id);
      }
      row.appendChild(b);
    });

    renderCaps(SNAP);
  }

  function renderCaps(snap) {
    const box = $("#secCaps");
    if (!box || !snap) return;
    const cp = snap.checkpoint || {};
    const feats = snap.features || {};
    const n = Object.keys(feats.flags || {}).filter(k => feats.flags[k]).length;
    box.innerHTML = `
      <div class="kv"><span class="k">开关</span><span class="v">${n} 个启用</span></div>
      <div class="kv"><span class="k">可撤回</span><span class="v">${cp.count != null ? cp.count : "—"} 个检查点</span></div>
      <div class="kv"><span class="k">审计</span><span class="v">每次动作都留痕</span></div>`;

    const cb = $("#secCp");
    if (cb) {
      const recent = cp.recent || [];
      cb.innerHTML = recent.length
        ? recent.slice(0, 4).map(r => `<div class="kv"><span class="k">${esc((r.created_at || "").slice(5, 16))}</span>
            <span class="v">${esc(r.request || r.task_id || "")}</span></div>`).join("")
        : `<div style="font-size:12px;color:var(--theme-text-faint)">没有可撤回的动作</div>`;
    }
    const st = $("#cpStat");
    if (st) st.textContent = `检查点 ${cp.count != null ? cp.count : 0}`;
  }

  async function enroll(kind) {
    if (kind === "voice") {
      const ok = await MIC.open();
      if (!ok) { toast(MIC.err || "麦克风打不开", "bad"); return; }
      toast("请说一句话，2.5 秒…", "", 2600);
      const chunks = [];
      const t0 = performance.now();
      // 直接抓 MIC 的原始块，绕开 WS 推送 —— 这段音频是要"入库"的，
      // 不是要识别的，推到语音管道里会被当成一次对话。
      const timer = setInterval(() => {
        if (performance.now() - t0 > 2500) {
          clearInterval(timer);
          MIC.close();
          const total = chunks.reduce((a, c) => a + c.length, 0);
          const all = new Int16Array(total);
          let off = 0;
          chunks.forEach(c => { all.set(c, off); off += c.length; });
          const b64 = btoa(String.fromCharCode.apply(null, new Uint8Array(all.buffer)));
          api("/api/auth/enroll", { method: "POST", body: { factor: "voice", pcm_b64: b64 } })
            .then(r => { toast(r.ok ? "声纹已录入" : (r.error || "录入失败"), r.ok ? "ok" : "bad"); loadSecurity(); })
            .catch(e => toast(e.message, "bad"));
        }
      }, 100);
      const orig = MIC.push.bind(MIC);
      MIC.push = f32 => {
        const out = new Int16Array(f32.length);
        for (let i = 0; i < f32.length; i++) out[i] = Math.max(-32768, Math.min(32767, f32[i] * 32767));
        chunks.push(out);
        orig(f32);
      };
      return;
    }
    try {
      const r = await api("/api/auth/enroll", { method: "POST", body: { factor: kind } });
      toast(r.ok ? "已录入" : (r.error || "录入失败"), r.ok ? "ok" : "bad", 3200);
      loadSecurity();
    } catch (e) {
      toast(e.message, "bad", 4200);
    }
  }

  /* ============================================================ 设置页 */

  /* 高级模式默认收起。收起状态下**连 /api/models 都不请求** ——
     模型目录可能有几十个 gguf，扫一遍要读文件头；普通用户只是想换皮肤，
     没必要为了一个他永远看不见的列表让设置页卡半秒。 */
  function advOpen() {
    const box = $("#advBox");
    return !!(box && !box.hidden);
  }

  async function loadSettings() {
    if (!SNAP) await refreshState();
    renderVoiceInfo(SNAP && SNAP.voice);
    if (advOpen()) await loadAdvanced();
  }

  async function loadAdvanced() {
    // 模型清单
    try {
      const { models, status } = await api("/api/models");
      const box = $("#modelList");
      const loaded = (status && status.model) || "";
      box.innerHTML = "";
      (models || []).slice(0, 8).forEach(m => {
        const name = m.name || m.path || "";
        const on = loaded && String(loaded).indexOf(name) >= 0;
        const row = el(`<div class="model-row">
          <div class="info">
            <div class="nm">${esc(name)}</div>
            <div class="sz">${esc(m.size_gb ? m.size_gb.toFixed(1) + " GB" : "")}${on ? " · 已加载" : ""}</div>
          </div>
          <button class="btn ${on ? "" : "ghost"}">${on ? "已加载" : "加载"}</button>
        </div>`);
        const b = row.querySelector("button");
        if (on) b.disabled = true;
        b.onclick = async () => {
          b.disabled = true;
          b.textContent = "加载中…";
          try {
            const r = await api("/api/model/load", { method: "POST", body: { path: m.path } });
            toast(r.ok ? "已加载" : (r.error || "加载失败"), r.ok ? "ok" : "bad", 4000);
            loadAdvanced();
          } catch (e) {
            toast(e.message, "bad", 5000);
          } finally {
            b.disabled = false;
            b.textContent = "加载";
          }
        };
        box.appendChild(row);
      });
      if (!(models || []).length) {
        box.innerHTML = `<div style="font-size:12px;color:var(--theme-text-faint)">模型目录里没有 .gguf</div>`;
      }
    } catch (e) {
      $("#modelList").innerHTML = `<div style="font-size:12px;color:var(--theme-danger)">${esc(e.message)}</div>`;
    }

    renderFlags(SNAP && SNAP.features);
  }

  function renderFlags(f) {
    const box = $("#flagList");
    if (!box) return;
    const list = (f && f.list) || [];
    if (!list.length) {
      box.innerHTML = `<div style="font-size:12px;color:var(--theme-text-faint)">没有可切换的开关</div>`;
      return;
    }
    box.innerHTML = "";
    list.slice(0, 8).forEach(x => {
      const on = !!(x.value != null ? x.value : x.on);
      const row = el(`<div class="flag-row">
        <div class="info"><div class="nm">${esc(x.name || x.key)}</div>
          <div class="ds">${esc(x.desc || "")}</div></div>
        <button class="sw" aria-checked="${on}" aria-label="${esc(x.name || x.key)}"></button>
      </div>`);
      const sw = row.querySelector(".sw");
      // 开关只能改配置文件，运行中改了也不会立刻生效 —— 明确告诉用户，
      // 比让它点了没反应好
      sw.disabled = true;
      sw.title = "改 config.toml 后重启生效";
      box.appendChild(row);
    });
  }

  function renderVoiceInfo(v) {
    if (!v) return;
    const asr = v.asr || {};
    const tts = v.tts || {};
    $("#vAsr").textContent = v.available === false
      ? (v.note || "未启用")
      : (asr.ready ? `${asr.model || asr.kind || "已就绪"}${asr.avg_ms ? " · " + Math.round(asr.avg_ms) + "ms" : ""}` : "未就绪");
    $("#vTts").textContent = tts.ready ? (tts.voice || tts.backend || "可用") : "无可用引擎";
    const w = v.wake || {};
    $("#vWake").textContent = w.enabled ? ((w.words || []).slice(0, 3).join(" / ") || "已启用") : "未启用";
    /* 离线唤醒单独一行：它决定"喊一声就亮"还是"说完才亮"，
       而且出问题时（没模型 / 没依赖）原因必须能看见 —— 否则用户
       只会觉得"这东西时灵时不灵"。 */
    const k = v.kws || {};
    const el2 = $("#vKws");
    if (el2) {
      if (!k.enabled) {
        el2.textContent = "未启用（用文本匹配）";
      } else if (k.ready) {
        el2.textContent = `已就绪 · ${k.keywords || 0} 个词` +
          (k.active ? "" : "（切常开聆听后生效）");
      } else {
        el2.textContent = k.why || k.state || "未就绪";
      }
    }
  }

  /* ============================================================ 门禁 */
  function showGate() {
    $("#gate").classList.add("show");
    if (window.ORB) window.ORB.set("confirm");
  }

  function hideGate() {
    $("#gate").classList.remove("show");
  }

  /* 门禁关闭时的常驻风险提示（P0-3）：开发测试配置 ≠ 正式交付配置。
     只要 require_auth=false，界面就一直挂着这条橙色提示，不能静默进入正式使用。 */
  function ensureGateOffBadge(on) {
    let b = document.getElementById("gateOffBadge");
    if (!on) {
      if (b) b.remove();
      document.documentElement.removeAttribute("data-gate");
      return;
    }
    document.documentElement.setAttribute("data-gate", "off");
    if (!b) {
      b = document.createElement("div");
      b.id = "gateOffBadge";
      b.setAttribute("role", "status");
      b.textContent = "⚠ 门禁已关闭（开发测试配置）· 正式使用请设 security.require_auth = true";
      b.style.cssText = [
        "position:fixed", "top:10px", "left:50%", "transform:translateX(-50%)",
        "z-index:2147483000", "padding:4px 12px", "border-radius:999px",
        "font:600 11px/1.5 system-ui,sans-serif", "letter-spacing:.02em",
        "color:#1a1206", "background:#f5a524",
        "box-shadow:0 2px 10px rgba(0,0,0,.35)", "pointer-events:none",
        "user-select:none", "white-space:nowrap",
      ].join(";");
      document.body.appendChild(b);
    }
  }

  async function refreshGate() {
    let st;
    try {
      st = await api("/api/auth/status");
    } catch (e) {
      // 后端还没起来：门禁留在原地，别让用户看到一个空界面
      showGate();
      $("#gateSub").textContent = "后端未就绪，正在重试…";
      setTimeout(refreshGate, 2000);
      return;
    }
    AUTH = st;
    ensureGateOffBadge(st.require_auth === false);

    if (st.require_auth === false || st.unlocked) {
      hideGate();
      enterApp();
      return;
    }

    showGate();

    if (!st.initialized) {
      $("#gateSetup").hidden = false;
      $("#gateUnlock").hidden = true;
      setTimeout(() => $("#pw1").focus(), 120);
      return;
    }

    $("#gateSetup").hidden = true;
    $("#gateUnlock").hidden = false;

    const pol = st.policy || "password";
    $("#gateSub").textContent = pol === "biometric"
      ? "用生物特征解锁，或输入密码。"
      : pol === "strict"
        ? "当前策略要求密码 + 生物特征。"
        : "输入主密码解锁。";
    if (st.locked_for > 0) {
      $("#gateSub").textContent = `尝试次数过多，请等 ${st.locked_for} 秒。`;
    }

    const face = (st.hardware && st.hardware.face) || {};
    const voice = (st.hardware && st.hardware.voice) || {};
    const fb = $("#btnFace"), vb = $("#btnVoice");
    const faceOk = !!(st.factors && st.factors.face && st.factors.face.enabled) && !!face.camera && !!face.opencv;
    const voiceOk = !!(st.factors && st.factors.voice && st.factors.voice.enabled) && !!voice.ready;
    fb.disabled = !faceOk;
    vb.disabled = !voiceOk;
    fb.classList.toggle("off", !faceOk);
    vb.classList.toggle("off", !voiceOk);
    fb.title = faceOk ? "人脸解锁" : "未录入或没有摄像头";
    vb.title = voiceOk ? "声纹解锁" : "未录入或没有麦克风";

    setTimeout(() => { if (pol !== "biometric") $("#pw").focus(); }, 120);
  }

  function adopt(r) {
    SESSION = r.session || "";
    if (SESSION) sessionStorage.setItem("jarvis.session", SESSION);
  }

  async function doSetup() {
    const a = $("#pw1").value, b = $("#pw2").value, err = $("#setupErr");
    err.textContent = "";
    if (a.length < 8) { err.textContent = "密码至少 8 位"; return; }
    if (a !== b) { err.textContent = "两次输入不一致"; return; }

    const btn = $("#btnSetup");
    btn.disabled = true;
    try {
      const r = await api("/api/auth/setup", { method: "POST", body: { password: a } });
      if (!r.ok) { err.textContent = r.reason || "创建失败"; return; }
      if (r.session) adopt(r);
      $("#pw1").value = $("#pw2").value = "";
      toast("身份已创建", "ok");
      enterApp();
    } catch (e) {
      err.textContent = e.message;
    } finally {
      btn.disabled = false;
    }
  }

  async function doUnlock(mode) {
    const err = $("#unlockErr");
    err.textContent = "";
    const pw = $("#pw").value;
    const body = {};

    if (mode === "password") {
      if (!pw) { err.textContent = "请输入密码"; return; }
      body.password = pw;
    } else {
      if (pw) body.password = pw;
      if (mode === "face") body.face_from_camera = true;
      if (mode === "voice") body.voice_from_mic = true;
    }

    const btn = $("#btnUnlock");
    btn.disabled = true;
    btn.textContent = mode === "face" ? "识别中…" : mode === "voice" ? "聆听中…" : "校验中…";
    try {
      const r = await api("/api/auth/unlock", { method: "POST", body });
      if (r.ok) {
        adopt(r);
        $("#pw").value = "";
        toast("已解锁", "ok");
        enterApp();
        return;
      }
      err.textContent = r.reason || "认证未通过";
    } catch (e) {
      err.textContent = e.message;
    } finally {
      btn.disabled = false;
      btn.textContent = "解锁";
    }
  }

  /* ============================================================ 启动 */
  let entered = false;

  function enterApp() {
    hideGate();
    if (entered) return;
    entered = true;

    WS.connect();
    refreshState();
    loadFacts();
    loadHistory();
    bootDone();
    try { window.dispatchEvent(new CustomEvent("jarvis:enter")); } catch (_) {}
  }

  function bootDone() {
    const b = $("#boot");
    if (!b || b.classList.contains("done")) return;
    b.classList.add("done");
    // 启动层盖住整个界面，淡出后要让它彻底不可点
    setTimeout(() => { b.style.display = "none"; }, 800);
  }

  /* ============================================================ 绑定 */
  function bind() {
    /* 导航 */
    $("#nav").addEventListener("click", e => {
      const b = e.target.closest(".nav-i");
      if (b) go(b.dataset.page);
    });

    window.addEventListener("hashchange", () => {
      const h = location.hash.replace("#", "");
      if (h && h !== page) go(h);
    });

    /* 对话 */
    $("#composer").addEventListener("submit", e => {
      e.preventDefault();
      send($("#input").value);
    });

    $("#input").addEventListener("input", autoGrow);
    $("#input").addEventListener("keydown", e => {
      // Enter 发送，Shift+Enter 换行。中文输入法选词时的 Enter
      // 会被 isComposing 标出来 —— 不判它的话，打完拼音按回车选字
      // 就会把半截句子发出去。
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        send($("#input").value);
      }
    });

    /* 麦克风：按住说话 / 常开切换 */
    const mic = $("#btnMic");

    mic.addEventListener("pointerdown", async e => {
      if (mic.disabled) return;
      e.preventDefault();
      try { mic.setPointerCapture(e.pointerId); } catch (_) {}

      if (alwaysOn()) {
        micDown = !micDown;
        if (micDown) {
          const ok = await micBegin();
          if (!ok) micDown = false;
          else toast("在听。说“回声”叫醒我", "", 2600);
        } else {
          micEnd();
        }
        return;
      }
      micDown = true;
      await micBegin();
    });

    const release = () => {
      if (!micDown || alwaysOn()) return;
      micDown = false;
      micEnd();
    };
    mic.addEventListener("pointerup", release);
    mic.addEventListener("pointercancel", release);
    // 窗口失焦也要收：按住时切窗口，up 事件会丢在那边，麦克风就一直开着
    window.addEventListener("blur", release);

    document.addEventListener("keydown", e => {
      if (!(e.ctrlKey && (e.key === "m" || e.key === "M"))) return;
      e.preventDefault();
      if (mic.disabled) return;
      if (alwaysOn()) {
        micDown = !micDown;
        if (micDown) micBegin(); else micEnd();
      } else {
        micDown = true;
        micBegin();
      }
    });
    document.addEventListener("keyup", e => {
      if (e.key === "Control" && micDown && !alwaysOn()) {
        micDown = false;
        micEnd();
      }
    });

    /* 确认弹窗 */
    $("#cfYes").onclick = () => answerConfirm(true);
    $("#cfNo").onclick = () => answerConfirm(false);
    document.addEventListener("keydown", e => {
      if (e.key === "Escape" && $("#confirmLayer").classList.contains("show")) answerConfirm(false);
    });

    /* 记忆筛选 */
    $$(".mem-chips .chip").forEach(c => {
      c.onclick = () => {
        $$(".mem-chips .chip").forEach(x => x.classList.toggle("on", x === c));
        currentFilter = c.dataset.filter;
        if (window.STAR) window.STAR.setFilter(currentFilter);
        showFactDetail(null);
      };
    });
    if (window.STAR) window.STAR.onSelect(showFactDetail);

    /* 主题 */
    $$("#themeCards .theme-card[data-theme-set]").forEach(b => {
      b.onclick = () => setTheme(b.dataset.themeSet);
    });

    /* 语音开关 */
    $("#swAlways").onclick = async () => {
      const next = !alwaysOn();
      WS.send({ type: "voice", action: "mode", mode: next ? "vad" : "ptt" });
      const sw = $("#swAlways");
      sw.setAttribute("aria-checked", String(next));
      if (!next && micDown) { micDown = false; micEnd(); }
      toast(next ? "常开聆听已开启" : "已切回按住说话");
      setTimeout(refreshState, 400);
    };

    $("#swTts").onclick = () => {
      const on = $("#swTts").getAttribute("aria-checked") !== "true";
      WS.send({ type: "voice", action: "tts", on });
      $("#swTts").setAttribute("aria-checked", String(on));
    };

    /* 安全页 */
    $("#btnLock").onclick = async () => {
      try {
        await api("/api/auth/lock", { method: "POST", body: {} });
        SESSION = "";
        sessionStorage.removeItem("jarvis.session");
        showGate();
        refreshGate();
      } catch (e) { toast(e.message, "bad"); }
    };
    $("#btnEnrollFace").onclick = () => enroll("face");
    $("#btnEnrollVoice").onclick = () => enroll("voice");

    /* 设置页 */
    $("#btnAdv").onclick = () => {
      const head = $("#btnAdv");
      const box = $("#advBox");
      const next = box.hidden;
      box.hidden = !next;
      head.setAttribute("aria-expanded", String(next));
      // 展开时第一次拉模型清单；收起时不动，留着数据下次瞬间展开
      if (next) loadAdvanced();
    };

    $("#btnShutdown").onclick = async () => {
      try {
        await api("/api/shutdown", { method: "POST", body: {} });
        document.body.innerHTML =
          `<div style="display:grid;place-items:center;height:100vh;color:#8aa;font-size:13px;letter-spacing:.2em">JARVIS 已退出</div>`;
      } catch (e) { toast(e.message, "bad"); }
    };

    /* 无边框窗口：顶栏空白处按下 = 交给系统拖。**只认左键，且避开所有
       可点的东西** —— 否则点导航会变成拖窗口。 */
    $(".topbar").addEventListener("mousedown", e => {
      if (e.button !== 0) return;
      if (e.target.closest("button, a, input, textarea, select, label")) return;
      fetch("/api/window/drag", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      }).catch(() => {});
    });

    $("#btnMin").onclick = () => {
      fetch("/api/window/minimize", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      }).catch(() => {});
    };

    /* 门禁 */
    $("#btnSetup").onclick = doSetup;
    $("#btnUnlock").onclick = () => doUnlock("password");
    $("#btnFace").onclick = () => doUnlock("face");
    $("#btnVoice").onclick = () => doUnlock("voice");
    $("#pw").addEventListener("keydown", e => { if (e.key === "Enter") doUnlock("password"); });
    $("#pw2").addEventListener("keydown", e => { if (e.key === "Enter") doSetup(); });

    /* 窗口失焦时把麦克风关掉 —— 但**不结束会话**：
       用户只是切了个窗口，不是要离开。 */
    document.addEventListener("visibilitychange", () => {
      if (document.hidden && MIC.on) { micDown = false; micEnd(); }
    });
  }

  /* ============================================================ 初始化 */
  function init() {
    try {
      const t = localStorage.getItem(THEME_KEY);
      if (t) setTheme(t, false);
    } catch (_) {}

    tickClock();
    setInterval(tickClock, 1000);

    bind();

    const h = location.hash.replace("#", "");
    go(PAGES.indexOf(h) >= 0 ? h : "chat");

    // 启动层最多留 1.6 秒：后端慢的时候不能让人盯着一个转圈等
    setTimeout(bootDone, 1600);

    refreshGate();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }

  /* 调试用：控制台里能看当前快照 */
  window.JARVIS = {
    get snap() { return SNAP; },
    get page() { return page; },
    send, go, setTheme,
    orbState,
    mic: MIC,
    ws: WS,
    confirmOpen: () => $("#confirmLayer").classList.contains("show"),
  };
})();
