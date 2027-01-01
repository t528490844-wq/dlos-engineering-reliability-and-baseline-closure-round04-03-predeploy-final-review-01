"""WebSocket 通道测试（A1）。

分四段，越往下越接近真实：

    1. 握手      —— RFC 6455 的测试向量、各种拒绝理由、Origin 检查
    2. 帧编解码  —— 三档长度、掩码、分片、控制帧约束、协议错误码
    3. 连接层    —— socketpair 上的 ping/pong、文本回调、关闭握手、心跳超时
    4. 真实服务  —— 真的起 HTTP 服务、真的用裸 socket 升级、真的收事件

第四段是重点。前面三段证明"零件对"，第四段证明"装上能用"——
手写协议的 bug 十有八九出在两者之间（比如 rfile 缓冲里残留的字节）。
"""

from __future__ import annotations

import base64
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.contracts import EventBus, EventKind  # noqa: E402
from jarvis.server import ws  # noqa: E402
from jarvis.server.channel import Channel  # noqa: E402

ok_all = True


def check(name, cond, extra=""):
    global ok_all
    ok_all = ok_all and bool(cond)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('  ' + str(extra)) if extra else ''}")


def expect_error(fn, code, label):
    """跑 fn，期望它抛 WSError 且关闭码是 code。code 传 WSError 类表示"是协议错就行"。"""
    try:
        fn()
    except ws.WSError as e:
        ok = True if code is ws.WSError else (e.code == code)
        check(label, ok, f"{e.code} {e.reason}")
        return
    except Exception as e:                       # noqa: BLE001
        check(label, False, f"抛的是 {type(e).__name__}：{e}")
        return
    check(label, False, "没有抛错")


# ==================================================================== 1. 握手
print("=" * 66)
print("1. 握手")
print("=" * 66)

# RFC 6455 §1.3 的官方例子，改一个字就说明算法抄错了
check("Accept 与 RFC 测试向量一致",
      ws.accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
      ws.accept_key("dGhlIHNhbXBsZSBub25jZQ=="))

GOOD = {
    "Upgrade": "websocket",
    "Connection": "keep-alive, Upgrade",
    "Sec-WebSocket-Version": "13",
    "Sec-WebSocket-Key": base64.b64encode(os.urandom(16)).decode(),
}
check("合法请求可以升级", ws.check_upgrade(GOOD) is None, ws.check_upgrade(GOOD))

for label, patch, want in [
    ("没有 Upgrade 头", {"Upgrade": ""}, "Upgrade"),
    ("Connection 里没有 upgrade", {"Connection": "keep-alive"}, "Connection"),
    ("版本不是 13", {"Sec-WebSocket-Version": "8"}, "版本"),
    ("key 不是 base64", {"Sec-WebSocket-Key": "not-base64!!"}, "Key"),
    ("key 长度不对", {"Sec-WebSocket-Key": base64.b64encode(b"short").decode()}, "Key"),
    ("来源不是本机", {"Origin": "http://evil.example"}, "evil.example"),
]:
    h = dict(GOOD)
    h.update(patch)
    reason = ws.check_upgrade(h)
    check(f"拒绝：{label}", reason is not None and want in reason, reason)

h = dict(GOOD)
h["Origin"] = "http://127.0.0.1:8765"
check("放行：本机来源", ws.check_upgrade(h) is None, ws.check_upgrade(h))

h = dict(GOOD)
h["Origin"] = "http://localhost:8765"
check("放行：localhost 来源", ws.check_upgrade(h) is None, ws.check_upgrade(h))

# 没有 Origin 头的是非浏览器客户端（curl / 自己的测试）。浏览器一定会带，
# 所以"没带"不等于"绕过"。
check("放行：没有 Origin（非浏览器客户端）", ws.check_upgrade(GOOD) is None)


# ================================================================== 2. 帧编解码
print()
print("=" * 66)
print("2. 帧编解码")
print("=" * 66)


def roundtrip(payload: bytes, label: str) -> None:
    fr = ws.read_frame(io.BytesIO(ws.encode_frame(ws.OP_TEXT, payload)))
    check(label, fr.payload == payload and fr.opcode == ws.OP_TEXT and fr.fin, len(fr.payload))


roundtrip(b"", "空载荷")
roundtrip(b"a" * 125, "7 位长度（125）")
roundtrip(b"b" * 126, "16 位长度（126）")
roundtrip(b"c" * 65535, "16 位长度上限（65535）")
roundtrip(b"d" * 65536, "64 位长度（65536）")
roundtrip("中文 · 潮汐".encode("utf-8"), "UTF-8 中文")

# 掩码：客户端必须加，服务端必须不加
masked = ws.encode_frame(ws.OP_TEXT, b"mask me", mask=True)
fr = ws.read_frame(io.BytesIO(masked))
check("带掩码的帧能正确还原", fr.payload == b"mask me" and fr.masked, fr.payload)
check("服务端发出的帧不带掩码",
      ws.read_frame(io.BytesIO(ws.encode_frame(ws.OP_TEXT, b"x"))).masked is False)

# 同一个 payload 加掩码后，原始字节应该不一样（否则掩码根本没生效）
check("掩码确实改写了字节",
      masked[:2] != ws.encode_frame(ws.OP_TEXT, b"mask me")[:2])

# 分片
frag = (ws.encode_frame(ws.OP_TEXT, b"he", fin=False, mask=True)
        + ws.encode_frame(ws.OP_CONT, b"ll", fin=False, mask=True)
        + ws.encode_frame(ws.OP_CONT, b"o", fin=True, mask=True))
buf = io.BytesIO(frag)
parts = [ws.read_frame(buf) for _ in range(3)]
check("分片：三帧的 fin 依次是 False/False/True",
      [p.fin for p in parts] == [False, False, True])
check("分片：拼回来是完整消息",
      parts[0].payload + parts[1].payload + parts[2].payload == b"hello")

# 控制帧约束
expect_error(lambda: ws.read_frame(io.BytesIO(ws.encode_frame(ws.OP_PING, b"", fin=False))),
             ws.CLOSE_PROTOCOL, "控制帧分片 → 1002")
expect_error(lambda: ws.read_frame(io.BytesIO(ws.encode_frame(ws.OP_PING, b"x" * 126))),
             ws.CLOSE_PROTOCOL, "控制帧载荷超 125 → 1002")
expect_error(lambda: ws.read_frame(io.BytesIO(b"\xc1\x00")),
             ws.CLOSE_PROTOCOL, "RSV 位被置位 → 1002")
expect_error(lambda: ws.read_frame(io.BytesIO(b"\x83\x00")),
             ws.CLOSE_PROTOCOL, "未知 opcode 0x3 → 1002")
expect_error(lambda: ws.read_frame(io.BytesIO(b"\x81\x7f" + (ws.MAX_FRAME + 1).to_bytes(8, "big"))),
             ws.CLOSE_TOO_BIG, "超过帧上限 → 1009")
expect_error(lambda: ws.read_frame(io.BytesIO(b"\x81")),
             ws.WSError, "帧头只有 1 字节 → 报错而不是当成 EOF")

# 半帧：声称 10 字节只给 3 字节
half = ws.encode_frame(ws.OP_TEXT, b"0123456789")[:-7]
expect_error(lambda: ws.read_frame(io.BytesIO(half)), ws.WSError, "帧被截断 → 报错")

# close 帧的载荷
code, reason = ws.parse_close(ws.encode_close(4001, "再见")[2:])
check("close 帧能解析出关闭码", code == 4001 and reason == "再见", f"{code} {reason}")
check("空 close 载荷按 1000 处理", ws.parse_close(b"")[0] == ws.CLOSE_NORMAL)


# =================================================================== 3. 连接层
print()
print("=" * 66)
print("3. 连接层（socketpair）")
print("=" * 66)


def make_pair():
    a, b = socket.socketpair()
    a.settimeout(5)
    b.settimeout(5)
    return a, b


def run_conn(a, on_text=None, ping_interval=60.0, idle_timeout=120.0,
             poll_interval=ws.POLL_INTERVAL):
    """起一条真连接。close_code 只能等它自己退出之后再看 —— 那是唯一可信的观测点。"""
    done = threading.Event()
    conn = ws.WSConnection(a.makefile("rb"), a.makefile("wb"), sock=a,
                           on_text=on_text or (lambda s: None),
                           ping_interval=ping_interval, idle_timeout=idle_timeout,
                           poll_interval=poll_interval,
                           on_close=done.set)
    threading.Thread(target=conn.run, daemon=True).start()
    return conn, done


a, b = make_pair()
got: list[str] = []
conn, done = run_conn(a, on_text=got.append)
b.sendall(ws.encode_text("你好", mask=True))
time.sleep(0.2)
check("客户端 → 服务端：文本消息进回调", got == ["你好"], got)

b.sendall(ws.encode_frame(ws.OP_PING, b"p1", mask=True))
fr = ws.read_frame(b.makefile("rb"))
check("ping → pong 且原样带回载荷", fr.opcode == ws.OP_PONG and fr.payload == b"p1", fr.opcode)

# 分片从连接层看应该是"一条消息"
got.clear()
b.sendall(ws.encode_frame(ws.OP_TEXT, "前半".encode(), fin=False, mask=True)
          + ws.encode_frame(ws.OP_CONT, "后半".encode(), fin=True, mask=True))
time.sleep(0.2)
check("分片在连接层被拼成一条消息", got == ["前半后半"], got)

# 未加掩码的客户端帧必须被拒绝
a2, b2 = make_pair()
conn2, done2 = run_conn(a2)
b2.sendall(ws.encode_frame(ws.OP_TEXT, b"no mask"))
check("客户端帧没加掩码 → 连接以 1002 关闭",
      done2.wait(3) and conn2.close_code == ws.CLOSE_PROTOCOL, conn2.close_code)

# 非法 UTF-8
a3, b3 = make_pair()
conn3, done3 = run_conn(a3)
b3.sendall(ws.encode_frame(ws.OP_TEXT, b"\xff\xfe\xfd", mask=True))
check("文本帧不是合法 UTF-8 → 1007",
      done3.wait(3) and conn3.close_code == ws.CLOSE_BAD_DATA, conn3.close_code)

# 没有起始帧的续帧
a6, b6 = make_pair()
conn6, done6 = run_conn(a6)
b6.sendall(ws.encode_frame(ws.OP_CONT, b"orphan", mask=True))
check("孤立的续帧 → 1002",
      done6.wait(3) and conn6.close_code == ws.CLOSE_PROTOCOL, conn6.close_code)

# 对端发 close，服务端要回 close 并且退出
a4, b4 = make_pair()
conn4, done4 = run_conn(a4)
b4.sendall(ws.encode_close(ws.CLOSE_NORMAL, "拜拜", mask=True))
fr = ws.read_frame(b4.makefile("rb"))
check("收到 close → 回一个 close 帧", fr.opcode == ws.OP_CLOSE, fr.opcode)
check("收到 close → 标记为对端主动关闭", conn4.closed_by_peer is True)
check("收到 close → on_close 回调被调用", done4.wait(3))

# 心跳：idle_timeout 很短时应该主动断开
a5, b5 = make_pair()
conn5, done5 = run_conn(a5, ping_interval=0.1, idle_timeout=0.3, poll_interval=0.05)
peer5 = b5.makefile("rb")
ws.read_frame(peer5)          # 收到 ping，但故意不回 pong
check("长时间收不到任何字节 → 心跳超时以 1001 断开",
      done5.wait(3) and conn5.close_code == ws.CLOSE_GOING_AWAY, conn5.close_code)

for s in (a, b, a2, b2, a3, b3, a4, b4, a5, b5, a6, b6):
    try:
        s.close()
    except OSError:
        pass


# ================================================================= 4. 真实服务
print()
print("=" * 66)
print("4. 真实服务（裸 socket 升级）")
print("=" * 66)

from jarvis.server.app import build_state, serve  # noqa: E402


class RawClient:
    """最小 WS 客户端。故意不用任何库 —— 这一层要是依赖库，
    测的就不是我们自己的实现了。"""

    def __init__(self, port: int, *, since: int | None = None, origin: str | None = None,
                 upgrade: bool = True, extra: dict | None = None):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        self.sock.settimeout(10)
        key = base64.b64encode(os.urandom(16)).decode()
        path = "/ws" + (f"?since={since}" if since is not None else "")
        lines = [f"GET {path} HTTP/1.1", f"Host: 127.0.0.1:{port}"]
        if upgrade:
            lines += ["Upgrade: websocket", "Connection: Upgrade",
                      f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"]
        if origin:
            lines.append(f"Origin: {origin}")
        for k, v in (extra or {}).items():
            lines.append(f"{k}: {v}")
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        self.rf = self.sock.makefile("rb")
        status = self.rf.readline().decode("latin-1").strip()
        self.status = int(status.split()[1]) if status else 0
        self.headers: dict[str, str] = {}
        while True:
            line = self.rf.readline().decode("latin-1").strip()
            if not line:
                break
            k, _, v = line.partition(":")
            self.headers[k.lower()] = v.strip()
        self.key = key
        self.seq: list[int] = []

    def send(self, obj: dict) -> None:
        self.sock.sendall(ws.encode_json(obj, mask=True))

    def recv(self) -> dict:
        fr = ws.read_frame(self.rf)
        if fr.opcode == ws.OP_PING:
            self.sock.sendall(ws.encode_frame(ws.OP_PONG, fr.payload, mask=True))
            return self.recv()
        if fr.opcode == ws.OP_CLOSE:
            return {"type": "__close__", "code": ws.parse_close(fr.payload)[0]}
        msg = json.loads(fr.payload.decode("utf-8"))
        if "seq" in msg:
            self.seq.append(msg["seq"])
        return msg

    def recv_soft(self, timeout: float = 0.5) -> dict | None:
        """读一帧，超时返回 None。用来"把剩下的收完"而不是死等。"""
        old = self.sock.gettimeout()
        self.sock.settimeout(timeout)
        try:
            return self.recv()
        except (TimeoutError, socket.timeout, EOFError):
            return None
        finally:
            self.sock.settimeout(old)

    def wait(self, want: str, limit: int = 40) -> dict:
        """读到 type/kind 匹配的帧为止。事件帧用 kind 区分，控制帧用 type。"""
        for _ in range(limit):
            msg = self.recv()
            if msg.get("type") == want or msg.get("kind") == want:
                return msg
            if msg.get("type") == "__close__":
                raise AssertionError(f"连接被关闭：{msg}")
        raise AssertionError(f"等 {want} 超时")

    def close(self) -> None:
        try:
            self.sock.sendall(ws.encode_close(1000, "", mask=True))
        except OSError:
            pass
        # 必须先把 makefile 关掉：socket.close() 在有 makefile 引用时不会真的
        # 关掉 fd，服务端就永远等不到 EOF。这不是测试的小事 —— 它掩盖过
        # 一个真的服务端 bug（preload 里的 close 帧被丢掉，连接挂着不退）。
        try:
            self.rf.close()
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


from jarvis.config import load as load_config  # noqa: E402

cfg = load_config(ROOT)
tmp = tempfile.mkdtemp(prefix="jarvis-ws-")
cfg.paths.data = Path(tmp)
cfg.security.require_auth = False       # 门禁在 test_auth 里单独测，这里只测通道

state = build_state(ROOT, cfg)
httpd, port = serve(state, 0)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
time.sleep(0.2)

# ---- 升级本身
c = RawClient(port)
check("升级返回 101", c.status == 101, c.status)
check("Accept 头正确",
      c.headers.get("sec-websocket-accept") == ws.accept_key(c.key),
      c.headers.get("sec-websocket-accept"))
check("不声明扩展（不协商 permessage-deflate）",
      "sec-websocket-extensions" not in c.headers, c.headers.get("sec-websocket-extensions"))

hello = c.wait("hello")
check("连上先收到 hello", hello.get("version"), hello.get("version"))
check("hello 带上当前 seq", isinstance(hello.get("seq"), int), hello.get("seq"))

# ---- 客户端 → 服务端：指令
c.send({"type": "command", "text": "记住 测试键=测试值", "id": "t1"})
kinds: set[str] = set()
result: dict = {}
for _ in range(30):
    msg = c.recv()
    if "kind" in msg:
        kinds.add(msg["kind"])
    if msg.get("type") == "result":
        result = msg
        break
# 结果帧和事件帧走的是两条线程（指令工 / 事件泵），谁先到没有保证。
# 断言"事件比结果先到"就是在赌调度 —— 这里改成把剩下的收完再看。
while True:
    msg = c.recv_soft(0.5)
    if msg is None:
        break
    if "kind" in msg:
        kinds.add(msg["kind"])
check("指令有结果返回", result.get("id") == "t1" and result.get("turn"), result.get("id"))
check("结果里带 turn 正文", "测试键" in (result.get("turn") or {}).get("text", ""),
      (result.get("turn") or {}).get("text"))
check("执行期间收到了事件推送", {"turn.start", "turn.end"} <= kinds, sorted(kinds))
check("事件 seq 严格递增", c.seq == sorted(c.seq) and len(set(c.seq)) == len(c.seq),
      c.seq[:6])

# 到这里这条连接已经被 recv_soft 用过 —— 一旦读超时，socket 的 makefile
# 就变成"timed out object"，再也读不了了（CPython 的行为）。
# 所以直接换一条新连接继续，而不是硬撑着复用。
seen = c.seq[-1] if c.seq else 0
c.close()
time.sleep(0.2)
c1 = RawClient(port)

# ---- 服务端 → 客户端：事件真的来自 EventBus
before = state.bus.stats()["seq"]
state.bus.publish(EventKind.TOKEN, turn_id="push-test", delta="x")
msg = c1.wait("token")
check("服务端 publish 的事件能推到客户端",
      msg.get("turn_id") == "push-test" and msg.get("data", {}).get("delta") == "x",
      msg.get("data"))
check("EventBus 的 seq 前进了", state.bus.stats()["seq"] > before)

# ---- ping / 未知类型
c1.send({"type": "ping"})
check("ping 得到 pong", c1.wait("pong").get("type") == "pong")
c1.send({"type": "没有这个类型"})
err = c1.wait("error")
check("未知消息类型回 error", "未知消息类型" in err.get("message", ""), err.get("message"))

# ---- 确认弹窗走通道（界面上点"允许/拒绝"现在就是这条路径）
# 直接塞一条待确认。挑 fetch_page 是因为它即使被误放行也只会去连一个
# 必然连不上的端口 —— 拒绝路径要是坏了，这里也不会留下任何副作用。
tok = state.put_pending({"request": "测试确认", "action": "fetch_page",
                         "args": {"url": "http://127.0.0.1:9/__jarvis_ws_test__"}})
c1.send({"type": "confirm", "token": tok, "allow": False, "id": "cf1"})
res = c1.wait("result")
rep = (res.get("turn") or {}).get("report") or {}
check("WS 上能回应确认（拒绝）", res.get("id") == "cf1" and rep.get("status") == "denied",
      rep.get("status"))
check("拒绝的汇报标记为不可信", rep.get("trustworthy") is False, rep.get("trustworthy"))

c1.send({"type": "confirm", "token": "不存在的令牌", "allow": True, "id": "cf2"})
err2 = c1.wait("error")
check("无效的确认令牌回 error", "过期" in (err2.get("message") or ""), err2.get("message"))

# ---- 断线补发
c1.close()
time.sleep(0.2)
c2 = RawClient(port, since=0)
hello2 = c2.wait("hello")
replayed = []
for _ in range(40):
    m = c2.recv()
    # v0.26 起 hello 之后紧跟一条 `state` 快照帧（六域）。它不是历史事件，
    # 跳过而不是中断 —— 它是"现在是什么样"，补发的是"发生过什么"。
    if m.get("type") == "state":
        continue
    if "seq" in m and m["seq"] <= seen:
        replayed.append(m["seq"])
    else:
        break
check("since=0 能补发历史事件", len(replayed) >= 2, replayed[:8])
check("补发不重复（seq 不回头）", replayed == sorted(set(replayed)), replayed[:8])

# ---- 断线期间发生的事，重连后必须补上（这是 A1 的核心验收项）
base = state.bus.stats()["seq"]
c3 = RawClient(port)              # 先用一下再断，模拟"用过一阵之后掉线"
c3.wait("hello")
c3.close()
time.sleep(0.3)
for i in range(3):
    state.bus.publish(EventKind.TOKEN, turn_id=f"offline-{i}", delta=str(i))
c4 = RawClient(port, since=base)
c4.wait("hello")
got = []
for _ in range(8):
    m = c4.recv()
    if m.get("type") == "state":
        continue
    if "seq" in m:
        got.append(m["seq"])
    if len(got) == 3:
        break
check("断线期间产生的事件在重连后被补发", len(got) == 3, got)
check("补上的正是断线之后那三条", got == [base + 1, base + 2, base + 3], got)
c4.close()

# ---- 拒绝路径
bad = RawClient(port, origin="http://evil.example")
check("非本机 Origin 被拒（400）", bad.status == 400, bad.status)
bad.close()

# 浏览器真实会发的头：Origin 带端口、声明 permessage-deflate 扩展。
# 我们不回扩展头就等于"不协商"，浏览器会退回不压缩 —— 不能因此握手失败。
browser = RawClient(port, origin=f"http://127.0.0.1:{port}", extra={
    "Sec-WebSocket-Extensions": "permessage-deflate; client_max_window_bits",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",
    "Accept-Language": "zh-CN,zh;q=0.9",
})
check("浏览器形态的握手能通过", browser.status == 101, browser.status)
check("没有回显 permessage-deflate",
      "sec-websocket-extensions" not in browser.headers,
      browser.headers.get("sec-websocket-extensions"))
check("浏览器形态的连接能收到 hello", browser.wait("hello").get("version"), "hello")
browser.close()

noup = RawClient(port, upgrade=False)
check("不是 WS 升级请求 → 400", noup.status == 400, noup.status)
noup.close()

plain = RawClient(port, since="abc")
check("since 不是数字时按 0 处理，仍能连", plain.status == 101, plain.status)
plain.close()

# ---- 状态接口能看到连接
st = state.bus.stats()
check("/api/state 的 ws 统计有订阅者", st["subscribers"] >= 1, st)

c2.close()
# 退订是异步的：连接线程要等一次 select 醒来才会走到 on_close。
# 这里等它，而不是 sleep 一个拍脑袋的固定值 —— 固定值在不同机器上
# 早晚会有一次不够，然后测试就变成"偶尔红"的那种，最招人烦。
t_wait = time.time()
while time.time() - t_wait < 3 and state.bus.stats()["subscribers"] != 0:
    time.sleep(0.02)
check("客户端断开后订阅者被清掉", state.bus.stats()["subscribers"] == 0,
      f"{state.bus.stats()} 用了 {time.time() - t_wait:.2f}s "
      f"残留={[c.stats() for c in list(state.channels)]}")

# ---- 并发：两个客户端同时下指令，第三个只看
# Channel 的指令工是**串行**的（Brain 不是线程安全的）。串行本身没问题，
# 要验的是串行没有带出两个副作用：结果串号（A 拿到 B 的）、
# 事件只发给发起方（旁观者看不到）。后者会让多标签页的界面永远转圈。
cE = RawClient(port, since=999)      # 旁观者：不发指令，只收广播
cE.wait("hello")
cA = RawClient(port, since=999)
cB = RawClient(port, since=999)
cA.wait("hello")
cB.wait("hello")

cA.send({"type": "command", "text": "C 盘还剩多少空间", "id": "cA1"})
cB.send({"type": "command", "text": "C 盘还剩多少空间", "id": "cB1"})

resA = cA.wait("result")
resB = cB.wait("result")
check("并发指令各自拿到自己的结果（不串号）",
      resA.get("id") == "cA1" and resB.get("id") == "cB1",
      f"{resA.get('id')} / {resB.get('id')}")
check("两条都真的执行了",
      (resA.get("turn") or {}).get("kind") == "report"
      and (resB.get("turn") or {}).get("kind") == "report",
      f"{(resA.get('turn') or {}).get('kind')} / {(resB.get('turn') or {}).get('kind')}")

seen = [cE.wait("turn.start"), cE.wait("turn.start")]
check("旁观者收到了两条指令的事件（广播而不是只回给发起方）",
      all(m.get("kind") == "turn.start" for m in seen),
      [m.get("kind") for m in seen])
check("事件 seq 严格递增（没有重复投递）",
      all(b > a for a, b in zip(cE.seq, cE.seq[1:])), cE.seq)

for c in (cA, cB, cE):
    c.close()
t_wait = time.time()
while time.time() - t_wait < 3 and state.bus.stats()["subscribers"] != 0:
    time.sleep(0.02)
check("并发连接全部断开后订阅者归零", state.bus.stats()["subscribers"] == 0,
      state.bus.stats())

# ---- 信封字段：msg_id / reply_to / metadata（需求 item 8）
# 这三个字段要"每条消息都有"，而不是"某几种消息有"。只验 result 帧，
# 是因为它是最常被前端配对的那一条 —— reply_to 错了，界面就会把
# 结果挂到别的指令下面，而那种错不会报异常，只表现为"点了没反应"。
check("result 帧带 msg_id", str(resA.get("msg_id") or "").startswith("ws_"),
      resA.get("msg_id"))
check("result 帧的 reply_to 指向发起的那条指令", resA.get("reply_to") == "cA1",
      resA.get("reply_to"))
check("result 帧带 metadata 占位", isinstance(resA.get("metadata"), dict),
      resA.get("metadata"))
check("事件帧也带信封字段（不是只有控制帧有）",
      all(k in (seen[0] or {}) for k in ("msg_id", "reply_to", "metadata")),
      sorted((seen[0] or {}).keys()))

# ---- 任务表与幂等表：真实服务跑完之后真的有记录（需求 item 2 / item 3）
# 这两条是验收里"tasks 表有记录""幂等表能拦截重复"的直接检查 ——
# 前面的单测验的是组件，这里验的是"装配起来之后它真的在工作"。
task_rows = state.tasks.list() if state.tasks is not None else []
check("真实服务跑完，任务表里有记录", len(task_rows) >= 2, len(task_rows))
check("任务都落到 succeeded",
      all(r["state"] == "succeeded" for r in task_rows),
      [r["state"] for r in task_rows])
check("任务行带 task_id 与 call_id，能反查审计",
      all(r["task_id"] and r["call_id"] for r in task_rows)
      and bool(state.audit.by_task(task_rows[0]["task_id"])),
      task_rows[0] if task_rows else None)
check("/api/state 能看到任务数与幂等表",
      isinstance(state.tasks.stats(), dict)
      and isinstance(state.executor.idempotency.stats(), dict),
      (state.tasks.stats(), state.executor.idempotency.stats()))
check("功能开关五个键都是新名字",
      set(state.flags.as_dict()) == {"orchestrator_enabled", "planner_enabled",
                                     "dag_enabled", "checkpoint_enabled",
                                     "concurrent_enabled"},
      state.flags.as_dict())
# 编排器（C 阶段）。默认配置里开关是关的，所以**它根本不该被装上** ——
# "装了但关着"和"没装"在行为上一样，但在排查时不一样：前者说明代码路径
# 存在只是没启用，后者说明装配时就跳过了。这里钉的是后者。
check("默认配置下不装编排器（开关关 = 老路径）",
      state.brain.orchestrator is None,
      getattr(state.brain, "orchestrator", "缺字段"))

# ---- 有连接挂着的时候退出，不能卡住
# WS 的读线程阻塞在 select 上，退出时必须主动把它们一个个关掉，
# 否则 serve_forever 返回了、进程还挂在那儿等线程。
c5 = RawClient(port, since=999)      # 不从历史补发，只看退出时发的那一帧
c5.wait("hello")
req = urllib.request.Request(
    f"http://127.0.0.1:{port}/api/shutdown", data=b"{}",
    headers={"Content-Type": "application/json"}, method="POST")
urllib.request.urlopen(req, timeout=10).read()
bye = {}
for _ in range(20):
    m = c5.recv()
    if m.get("type") == "__close__":
        bye = m
        break
check("服务退出时给客户端发 close 帧",
      bye.get("code") == ws.CLOSE_GOING_AWAY, bye or "没收到 close 帧")
c5.close()

httpd.shutdown()


# ============================================================ 5. 缺口与重连逻辑
print()
print("=" * 66)
print("5. 缺口与重连逻辑（不打 socket）")
print("=" * 66)


class FakeConn:
    def __init__(self):
        self.frames: list[dict] = []

    def send_json(self, obj):
        self.frames.append(obj)
        return True


class FakeState:
    def __init__(self, bus):
        self.bus = bus


bus = EventBus(history=3)
for i in range(10):
    bus.publish(EventKind.TOKEN, turn_id=f"t{i}")

fc = FakeConn()
ch = Channel(fc, FakeState(bus), since=0)
ch._replay(0)
kinds = [f.get("type") for f in fc.frames]
check("历史补不齐时先发 resync", kinds and kinds[0] == "resync", kinds[:3])
check("resync 说明缺了哪一段",
      fc.frames[0].get("from") == 0 and fc.frames[0].get("to") == 8, fc.frames[0])
check("resync 之后补上还留着的事件", len(fc.frames) == 4, len(fc.frames))
check("补发把 last_sent 推到最新", ch.last_sent == 10, ch.last_sent)

fc2 = FakeConn()
ch2 = Channel(fc2, FakeState(bus), since=7)
ch2._replay(7)
check("缺口刚好接上时不发 resync", all(f.get("type") != "resync" for f in fc2.frames),
      [f.get("type") for f in fc2.frames])
check("从 7 补到 10 是三条", len(fc2.frames) == 3, len(fc2.frames))

fc3 = FakeConn()
ch3 = Channel(fc3, FakeState(bus), since=99)
ch3._replay(99)
check("since 比最新还大时 _replay 什么都不发", fc3.frames == [], fc3.frames)

# 但 start() 必须处理这件事：把进度夹回服务端最新，并明说一声。
# 不夹的话 last_sent=99 比之后每条事件的 seq 都大，事件泵会把它们
# 全部当成"已经发过"丢掉 —— 客户端连上了，界面却永远不动。
# 真实场景：服务重启后 seq 从 0 重新数，而客户端还记着上次的 99。
bus_big = EventBus(history=50)
for i in range(3):
    bus_big.publish(EventKind.TOKEN, turn_id=f"b{i}")
fc5 = FakeConn()
ch5 = Channel(fc5, FakeState(bus_big), since=999)
ch5.start()
types = [f.get("type") for f in fc5.frames]
check("since 超出服务端进度时明发 resync", "resync" in types, types)
check("并且把进度夹回服务端最新", ch5.last_sent == 3, ch5.last_sent)
bus_big.publish(EventKind.TOKEN, turn_id="b9")
got = False
for _ in range(40):
    if any(f.get("seq") == 4 for f in fc5.frames):
        got = True
        break
    time.sleep(0.05)
check("之后的事件能正常收到（不会永久失聪）", got,
      [f.get("seq") for f in fc5.frames])
ch5.stop()

# 老的 since 不能把进度往回拨
fc4 = FakeConn()
ch4 = Channel(fc4, FakeState(bus), since=10)
ch4._replay(10)
ch4._replay(0)
check("重复 subscribe 不会让 last_sent 倒退", ch4.last_sent == 10, ch4.last_sent)


# ================================================ 6. 确认令牌 / 本会话允许
print()
print("=" * 66)
print("6. 确认令牌与本会话允许（run_command → run_confirm 全链路）")
print("=" * 66)

from jarvis.core import AuditLog, Executor, Policy          # noqa: E402
from jarvis.core.executor import NeedsConfirmation          # noqa: E402
from jarvis.core.policy import Risk                         # noqa: E402
from jarvis.server.channel import run_command, run_confirm, PENDING_TTL  # noqa: E402


class _Turn:
    """假 Turn。`kind` 是必需的 —— `run_command` 靠它判断"这是不是一份
    待确认的多步计划"，没有这个属性会 AttributeError。"""

    kind = "report"

    def __init__(self, rep):
        self.rep = rep

    def as_dict(self):
        return {"kind": "report", "report": self.rep.as_dict(), "source": "confirm"}


class _State:
    """只装 run_command / run_confirm 真正用到的那几件东西。

    handle() 故意走**真的 Executor**、并且不传 confirm_fn ——
    这正是生产路径：确认需要人点头时，Executor 自己抛 NeedsConfirmation。
    用假 brain 直接抛的话，测的就只是"异常能不能传上去"，
    而不是"会话允许到底有没有让 Executor 跳过弹窗"。
    """

    def __init__(self, tmp):
        self.cmd_lock = threading.Lock()
        self.pending = {}
        self.policy = Policy(dir_whitelist=[str(tmp)])
        self.audit = AuditLog(Path(tmp) / "audit.jsonl")
        self.executor = Executor(self.policy, self.audit, tmp)
        self.args = {"dir": str(tmp), "pattern": "*.txt", "add_prefix": "s_"}
        self.brain = self          # run_command 走 state.brain.handle

    def handle(self, text, call_id=""):
        # call_id 是 v1.2 加的（需求 item 1）：前端重试时把它带回来，
        # 幂等表据此认出"同一次调用"。这个假 Brain 收下就够。
        return _Turn(self.executor.execute(text, "rename_batch", dict(self.args),
                                           call_id=call_id))

    def confirm(self, request, action, args, allow, call_id="", task_id=""):
        # task_id 是 v1.2 加的（需求 item 1）：确认之后的那次执行要能挂回
        # 最初那条指令所在的任务。这个假 Brain 收下就够，不用真的用。
        return _Turn(self.executor.execute(request, action, args,
                                           confirm_fn=lambda _: allow,
                                           call_id=call_id, task_id=task_id))

    def put_pending(self, info):
        tok = "tok-" + str(len(self.pending))
        self.pending[tok] = {"info": info, "ts": time.time()}
        return tok

    def pop_pending(self, tok):
        item = self.pending.pop(tok, None)
        return item["info"] if item else None


_tmp = Path(tempfile.mkdtemp(prefix="jarvis-cf-"))
(_tmp / "a.txt").write_text("x", encoding="utf-8")
_st = _State(_tmp)

r1 = run_command(_st, "把 a.txt 加个前缀")
check("第一次要确认", r1.get("kind") == "need_confirm", r1.get("kind"))
check("确认载荷带 L2 等级", r1["confirm"]["level"] == 2, r1["confirm"].get("level"))
check("L2 才给本会话允许", r1["confirm"]["session_allowable"] is True)
check("下发真实 TTL 供倒计时", r1.get("ttl") == PENDING_TTL, r1.get("ttl"))

# 拒绝：不该把动作记进免检名单
r2 = run_command(_st, "把 a.txt 加个前缀")
run_confirm(_st, r2["token"], False)
check("拒绝后不写入免检名单", not _st.policy.session_allow, _st.policy.session_allow)

r3 = run_command(_st, "把 a.txt 加个前缀")
run_confirm(_st, r3["token"], True, True)
check("本会话允许后记进名单", "rename_batch" in _st.policy.session_allow,
      _st.policy.session_allow)
check("确认后这次真的执行了", _st.audit.tail(1)[0]["status"] in
      ("verified", "unverified"), _st.audit.tail(1)[0]["status"])

r4 = run_command(_st, "把 a.txt 加个前缀")
check("同类 L2 第二次不再弹窗", r4.get("kind") != "need_confirm", r4.get("kind"))
check("免检那次的审计标 confirm=session",
      _st.audit.tail(1)[0]["extra"]["confirm"] == "session",
      _st.audit.tail(1)[0]["extra"])

check("过期/伪造令牌返回 None", run_confirm(_st, "no-such-token", True) is None)

_shutil = __import__("shutil")
_shutil.rmtree(_tmp, ignore_errors=True)


print()
print("=" * 66)
print("  全部通过" if ok_all else "  有失败项")
print("=" * 66)
sys.exit(0 if ok_all else 1)
