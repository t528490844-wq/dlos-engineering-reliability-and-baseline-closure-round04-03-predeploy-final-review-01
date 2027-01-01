/* 用 Node 自带的 WebSocket 实现（undici）验证服务端。
 *
 * 为什么单独写这个：test_ws.py 里的客户端是我自己写的 —— 它和服务器
 * 出自同一双手，同样的误解会在两边同时出现（比如都把掩码方向记反），
 * 测试照样全绿。Node 22 内置的 WebSocket 是独立的第三方实现，
 * 语义和浏览器一致。它连得上、能收发，才说明协议真的对。
 *
 *   node tools/ws_probe.js ws://127.0.0.1:8791/ws
 */

const url = process.argv[2] || "ws://127.0.0.1:8791/ws";
let pass = 0, fail = 0;

function check(name, cond, extra) {
  if (cond) { pass++; console.log(`  PASS  ${name}${extra ? "  " + extra : ""}`); }
  else { fail++; console.log(`  FAIL  ${name}${extra ? "  " + extra : ""}`); }
}

const seen = [];
let step = 0;
let finished = false;

function done() {
  if (finished) return;
  finished = true;
  console.log(`\n通过 ${pass} / ${pass + fail}`);
  process.exit(fail ? 1 : 0);
}

const ws = new WebSocket(url);
const timer = setTimeout(() => {
  check("整体超时前跑完", false, `卡在第 ${step} 步`);
  done();
}, 10000);

ws.onopen = () => {
  check("握手成功（Node 原生 WebSocket）", ws.readyState === 1, "readyState=1");
};

ws.onerror = (e) => {
  check("没有触发 error 事件", false, String(e.message || e.type || e));
};

ws.onmessage = (ev) => {
  let m;
  try { m = JSON.parse(ev.data); } catch (err) {
    check("收到的都是 JSON", false, String(ev.data).slice(0, 60));
    return;
  }
  seen.push(m);

  if (m.type === "hello") {
    check("连上先收到 hello", typeof m.version === "string", m.version);
    check("hello 带 seq", typeof m.seq === "number", String(m.seq));
    step = 1;
    ws.send(JSON.stringify({ type: "ping" }));
    return;
  }

  if (m.type === "pong" && step === 1) {
    check("ping 得到 pong", true);
    step = 2;
    /* 一条 70KB 的消息：走 64 位长度字段那条分支。
       浏览器发大消息是常态（贴一段日志、传一段音频），
       这条分支错了只会在真实使用里才暴露。 */
    ws.send(JSON.stringify({ type: "ping", pad: "x".repeat(70000) }));
    return;
  }

  if (m.type === "pong" && step === 2) {
    check("70KB 的消息被完整收下（回了一个 pong）", true);
    step = 3;
    ws.send(JSON.stringify({ type: "command", text: "记住 Node验证=通过", id: "n1" }));
    return;
  }

  if (m.type === "result" && m.id === "n1") {
    check("指令有结果返回", !!m.turn, m.turn && m.turn.kind);
    check("结果正文正确", (m.turn.text || "").includes("Node验证"), m.turn.text);
    const evs = seen.filter(x => x.kind);
    check("期间收到了事件帧", evs.some(x => x.kind === "turn.start"),
          evs.map(x => x.kind).join(","));
    check("事件 seq 递增", isSorted(evs.map(x => x.seq)));
    ws.close(1000, "done");
    clearTimeout(timer);
    setTimeout(done, 300);
    return;
  }

  if (m.type === "error") {
    check("没有收到 error 帧", false, m.message);
  }
};

ws.onclose = (e) => {
  if (finished) return;
  if (seen.some(m => m.type === "result")) return;
  check("连接被服务端意外关闭", false, `code=${e.code} reason=${e.reason} 第 ${step} 步`);
  clearTimeout(timer);
  done();
};

function isSorted(a) {
  for (let i = 1; i < a.length; i++) if (a[i] < a[i - 1]) return false;
  return true;
}
