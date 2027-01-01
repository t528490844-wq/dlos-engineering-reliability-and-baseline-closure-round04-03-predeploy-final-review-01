"""WebSocket 服务端（RFC 6455），零第三方依赖。

这一层**只懂字节**：握手、分帧、掩码、分片、心跳、关闭。
它不认识 Jarvis，不认识 Brain，也不认识 Event —— 业务接线在 channel.py。

为什么手写而不是 `pip install websockets`：
1. 零依赖是这个项目"绝对归属"的一部分。多一个依赖，就多一份要信任的第三方代码，
   而这个程序的权限是"能操作整台电脑"。为了省 300 行而引入这种信任关系，不划算。
2. 我们只用 RFC 6455 的一小块：文本帧、ping/pong、close、分片。
   浏览器自己处理扩展协商，我们不声明扩展，就永远用不到压缩和多路复用。

实现上几个刻意的选择（都是踩过的坑）：

- **读走 `rfile`（BufferedReader）+ `select` 探活，不给 socket 设超时**。
  两个坑叠在一起：
  1. `BaseHTTPRequestHandler` 读完请求头后，缓冲区里可能还留着客户端抢跑发来的
     帧字节；直接 `socket.recv()` 会漏掉它们，表现为"偶发丢第一条消息"。
     所以读必须走 `rfile`，并先把缓冲区里剩的字节捞出来（`drain_buffered`）。
  2. **绝不能给这个 socket 设 timeout**。Python 的 `socket.SocketIO` 一旦读超时，
     就把自己标记成 "timed out object"，之后每次读都直接抛 OSError ——
     连接会在一秒后莫名断掉。而 Windows 上阻塞的 `recv` 既不会被 `shutdown()`
     也不会被 `close()` 唤醒（两个都实测过），没有超时又退不出线程。
     解法是绕开超时：用 `select` 等可读，可读才读，所以永远不阻塞、永远不超时。
- **增量解析**。select 醒来后一次只读 4KB，一条大消息要分几次读完，
  所以用 `FrameParser` 把半帧留在缓冲区里等下次拼。
- **发送走独立队列 + 写线程**。事件是服务端主动推的，如果推的时候正好客户端在读，
  同步 `sendall` 会卡住发布方（也就是 Brain）。队列一满就直接断开并让客户端重连补发，
  这比悄悄丢事件诚实。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import queue
import select
import socket
import struct
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlparse

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
PROTOCOL_VERSION = 13

# opcode。0x3-0x7 与 0xB-0xF 是保留位，收到就该报协议错误。
OP_CONT = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA
_CONTROL = frozenset({OP_CLOSE, OP_PING, OP_PONG})
_KNOWN = frozenset({OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG})

MAX_FRAME = 4 * 1024 * 1024          # 单帧上限
MAX_MESSAGE = 8 * 1024 * 1024        # 分片重组后的整条消息上限
POLL_INTERVAL = 1.0                  # select 的等待周期，决定心跳检查的粒度

# 关闭码。用 RFC 里定义的那几个，不自造。
CLOSE_NORMAL = 1000
CLOSE_GOING_AWAY = 1001
CLOSE_PROTOCOL = 1002
CLOSE_BAD_DATA = 1007
CLOSE_TOO_BIG = 1009
CLOSE_INTERNAL = 1011


class WSError(Exception):
    """协议层错误。带关闭码，由连接层负责回一个 close 帧再断。"""

    def __init__(self, code: int, reason: str) -> None:
        self.code = code
        self.reason = reason
        super().__init__(f"{code} {reason}")


@dataclass
class Frame:
    opcode: int
    payload: bytes = b""
    fin: bool = True
    masked: bool = False


# ------------------------------------------------------------------ 握手

def accept_key(key: str) -> str:
    """`Sec-WebSocket-Accept` = base64(sha1(key + GUID))。"""
    digest = hashlib.sha1((key.strip() + GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _key_ok(key: str) -> bool:
    """key 必须是 16 字节的 base64。不校验的话，任何字符串都能换出一个 Accept。"""
    try:
        raw = base64.b64decode(key.strip(), validate=True)
    except (binascii.Error, ValueError):
        return False
    return len(raw) == 16


def _origin_ok(origin: str) -> bool:
    """只放行本机来源。

    浏览器发起 WS 时**不受同源策略约束**：任何网页都能 `new WebSocket("ws://127.0.0.1:端口/ws")`，
    而且没有预检请求。HTTP 接口有 CORS 挡着（我们从不回 Access-Control-Allow-Origin，
    带 JSON 的 POST 会先被预检拦下），WS 没有这层保护 —— 所以 Origin 必须自己查。
    不查的话，用户随便打开一个网页，那个网页就能让 Jarvis 执行命令。
    """
    try:
        host = (urlparse(origin).hostname or "").lower()
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def check_upgrade(headers) -> str | None:
    """校验升级请求。可以升级返回 None，否则返回给人看的拒绝理由。

    `headers` 只需要支持 `.get(name)`（`email.message.Message` 本身大小写不敏感）。
    """
    if (headers.get("Upgrade") or "").strip().lower() != "websocket":
        return "缺少 Upgrade: websocket"
    conn = (headers.get("Connection") or "").lower()
    if "upgrade" not in conn:
        return "缺少 Connection: Upgrade"
    ver = (headers.get("Sec-WebSocket-Version") or "").strip()
    if ver != str(PROTOCOL_VERSION):
        return f"只支持 WebSocket 版本 {PROTOCOL_VERSION}（收到 {ver or '空'}）"
    key = headers.get("Sec-WebSocket-Key") or ""
    if not _key_ok(key):
        return "Sec-WebSocket-Key 不是合法的 16 字节 base64"
    origin = headers.get("Origin")
    if origin and not _origin_ok(origin):
        return f"不接受来自 {origin} 的连接"
    return None


# ------------------------------------------------------------------ 编解码

def _apply_mask(payload: bytes, key: bytes) -> bytes:
    """异或掩码。key 长度为 4，用大整数异或比逐字节循环快一个数量级。"""
    if not payload:
        return b""
    n = len(payload)
    k = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(k, "big")).to_bytes(n, "big")


def encode_frame(opcode: int, payload: bytes = b"", *, fin: bool = True,
                 mask: bool = False) -> bytes:
    """组一个帧。服务端发出的帧**不加掩码**，`mask=True` 只给测试里的客户端用。"""
    n = len(payload)
    head = bytearray([(0x80 if fin else 0) | (opcode & 0x0F)])
    bit = 0x80 if mask else 0
    if n < 126:
        head.append(bit | n)
    elif n < 65536:
        head.append(bit | 126)
        head += struct.pack("!H", n)
    else:
        head.append(bit | 127)
        head += struct.pack("!Q", n)
    if not mask:
        return bytes(head) + payload
    key = os.urandom(4)
    return bytes(head) + key + _apply_mask(payload, key)


def encode_text(text: str, *, mask: bool = False) -> bytes:
    return encode_frame(OP_TEXT, text.encode("utf-8"), mask=mask)


def encode_json(obj: Any, *, mask: bool = False) -> bytes:
    return encode_text(json.dumps(obj, ensure_ascii=False, default=str), mask=mask)


def encode_close(code: int = CLOSE_NORMAL, reason: str = "", *,
                 mask: bool = False) -> bytes:
    body = struct.pack("!H", code) + reason.encode("utf-8")[:120]
    return encode_frame(OP_CLOSE, body, mask=mask)


def parse_close(payload: bytes) -> tuple[int, str]:
    if len(payload) < 2:
        return CLOSE_NORMAL, ""
    code = struct.unpack("!H", payload[:2])[0]
    return code, payload[2:].decode("utf-8", "replace")


def _check_header(b1: int, b2: int) -> tuple[int, bool, bool, int]:
    """校验头两个字节，返回 (opcode, fin, masked, 长度字段)。

    长度字段 126/127 表示"后面还有 2/8 字节"，真正的长度由调用方补。
    控制帧的约束也在这里查 —— 这类错误跟载荷多大无关，越早拒绝越好。
    """
    if b1 & 0x70:
        raise WSError(CLOSE_PROTOCOL, "RSV 位被置位（本服务不协商任何扩展）")
    opcode = b1 & 0x0F
    if opcode not in _KNOWN:
        raise WSError(CLOSE_PROTOCOL, f"未知 opcode 0x{opcode:x}")
    fin = bool(b1 & 0x80)
    if opcode in _CONTROL and not fin:
        raise WSError(CLOSE_PROTOCOL, "控制帧不能分片")
    return opcode, fin, bool(b2 & 0x80), b2 & 0x7F


class FrameParser:
    """增量解析：喂字节，出完整帧。

    半帧留在缓冲区里等下一批字节 —— 这是"读超时"能和安全并存的前提。
    """

    def __init__(self) -> None:
        self._buf = bytearray()

    @property
    def pending(self) -> int:
        return len(self._buf)

    def feed(self, data: bytes) -> list[Frame]:
        self._buf += data
        out: list[Frame] = []
        while True:
            fr = self._take()
            if fr is None:
                return out
            out.append(fr)

    def _take(self) -> Frame | None:
        b = self._buf
        if len(b) < 2:
            return None
        opcode, fin, masked, n = _check_header(b[0], b[1])

        pos = 2
        if n == 126:
            if len(b) < 4:
                return None
            n = struct.unpack_from("!H", b, 2)[0]
            pos = 4
        elif n == 127:
            if len(b) < 10:
                return None
            n = struct.unpack_from("!Q", b, 2)[0]
            pos = 10

        if opcode in _CONTROL and n > 125:
            raise WSError(CLOSE_PROTOCOL, "控制帧载荷超过 125 字节")
        if n > MAX_FRAME:
            raise WSError(CLOSE_TOO_BIG, f"单帧 {n} 字节，超过上限 {MAX_FRAME}")

        need = pos + (4 if masked else 0) + n
        if len(b) < need:
            return None

        if masked:
            key = bytes(b[pos:pos + 4])
            payload = _apply_mask(bytes(b[pos + 4:need]), key)
        else:
            payload = bytes(b[pos:need])
        del b[:need]
        return Frame(opcode=opcode, payload=payload, fin=fin, masked=masked)


def _read_exact(reader, n: int) -> bytes:
    """读满 n 字节。EOF 抛 EOFError（正常断开），不足就抛 —— 半帧没法继续。"""
    if n == 0:
        return b""
    buf = b""
    while len(buf) < n:
        chunk = reader.read(n - len(buf))
        if not chunk:
            if not buf:
                raise EOFError
            raise WSError(CLOSE_PROTOCOL, "帧被截断")
        buf += chunk
    return buf


def read_frame(reader) -> Frame:
    """从一个阻塞读对象里读一个完整帧。

    给"知道对面一定会发"的场景用（测试客户端、单次请求）。
    长连接服务端不用它 —— 它没法中断，见文件头注释。
    """
    b1, b2 = _read_exact(reader, 2)
    opcode, fin, masked, n = _check_header(b1, b2)
    if n == 126:
        n = struct.unpack("!H", _read_exact(reader, 2))[0]
    elif n == 127:
        n = struct.unpack("!Q", _read_exact(reader, 8))[0]
    if opcode in _CONTROL and n > 125:
        raise WSError(CLOSE_PROTOCOL, "控制帧载荷超过 125 字节")
    if n > MAX_FRAME:
        raise WSError(CLOSE_TOO_BIG, f"单帧 {n} 字节，超过上限 {MAX_FRAME}")
    key = _read_exact(reader, 4) if masked else b""
    payload = _read_exact(reader, n)
    if masked:
        payload = _apply_mask(payload, key)
    return Frame(opcode=opcode, payload=payload, fin=fin, masked=masked)


# ------------------------------------------------------------------ 连接

def drain_buffered(sock: socket.socket, reader) -> bytes:
    """把 HTTP 层缓冲区里残留的字节捞出来。

    升级发生在一次普通的 GET 里，`rfile` 是 BufferedReader —— 客户端如果在
    收到 101 之前就把帧发过来了（有的客户端会），那些字节已经躺在它的缓冲区里。
    之后我们继续用同一个 `rfile` 读，本来也能读到；但这个函数存在的理由是
    **升级瞬间的竞态**：调用方需要知道"现在还有没有已经到达的数据"，
    好决定是先处理还是直接进 select 循环。

    实现上把 socket 临时设成非阻塞：缓冲区里有东西就立刻返回，
    没有就抛 BlockingIOError，正好用来收尾。全程不设超时 —— 见文件头注释。
    """
    out = b""
    try:
        sock.setblocking(False)
    except OSError:
        return b""
    try:
        while True:
            try:
                chunk = reader.read1(65536) if hasattr(reader, "read1") else reader.read(65536)
            except (BlockingIOError, InterruptedError):
                break
            if not chunk:
                break
            out += chunk
    except (OSError, ValueError):
        pass
    finally:
        try:
            sock.setblocking(True)
        except OSError:
            pass
    return out


class WSConnection:
    """一条已升级的连接。

    线程模型（每连接 2 条）：
        调用方线程  → run() 里的读循环，解析帧、派发消息、顺带做心跳
        写线程      → 从队列取字节发出去，避免推事件时卡住发布方

    回调都在读线程里调用，所以 `on_text` 必须快速返回 —— 耗时活儿
    （比如真的去执行一条指令）要自己丢到别的线程，channel.py 就是这么做的。
    """

    def __init__(self, reader, writer, sock: socket.socket | None = None, *,
                 on_text: Callable[[str], None] | None = None,
                 on_binary: Callable[[bytes], None] | None = None,
                 on_close: Callable[[], None] | None = None,
                 ping_interval: float = 20.0,
                 idle_timeout: float = 60.0,
                 poll_interval: float = POLL_INTERVAL,
                 max_queue: int = 256,
                 preload: bytes = b"",
                 label: str = "") -> None:
        self._r = reader
        self._w = writer
        self._sock = sock
        # 公开属性：Channel 需要先拿到 conn 再注册回调（构造时还不知道 conn），
        # 所以这两个必须在连接建好之后还能改。
        self.on_text = on_text
        # 二进制帧的落点。**默认 None = 静默丢弃**，和 v0.23 之前的行为一致。
        #
        # 现在加它的理由：协议层早就收得下二进制帧（含分片），但业务层
        # `_deliver` 里是 `return`。等语音接进来，要么改 `_deliver` 的签名，
        # 要么在 channel.py 里再分一层 —— 前者动的是协议层，后者动的是分发层，
        # 两处都比"这里留个空钩子"贵。留了钩子之后，音频只要在 channel.py
        # 里挂一个回调，ws.py 一行都不用再改。
        #
        # 为什么不是现在就实现音频处理：帧的边界不等于音频的边界。
        # 一个 20ms 的音频块可能被拆进两个 WS 帧，也可能三个块挤进一个帧，
        # 这是**采集侧**的约定（见 docs/感知管道.md），不是传输层该猜的。
        self.on_binary = on_binary
        self.on_close = on_close
        self._ping_interval = ping_interval
        self._idle_timeout = idle_timeout
        self._poll_interval = poll_interval
        self._preload = preload
        self._out: queue.Queue = queue.Queue(maxsize=max_queue)
        self.label = label

        self._closed = threading.Event()
        self._closing = False
        self._close_lock = threading.Lock()
        self._last_rx = time.monotonic()
        self._last_ping = time.monotonic()
        self._writer: threading.Thread | None = None
        self.closed_by_peer = False
        self.close_code = 0
        self.received = 0
        self.error = ""

    # -------------------------------------------------------------- 发送
    def send_text(self, text: str) -> bool:
        return self._put(encode_text(text))

    def send_json(self, obj: Any) -> bool:
        return self._put(encode_json(obj))

    def _put(self, data: bytes) -> bool:
        if self._closed.is_set():
            return False
        try:
            self._out.put_nowait(data)
            return True
        except queue.Full:
            # 客户端读得太慢。宁可断开让它重连补发，也不能悄悄丢事件 ——
            # 丢了的话界面上会出现"进度条卡在一半"这种查不出来的假死。
            self.close(CLOSE_INTERNAL, "发送队列积压")
            return False

    # -------------------------------------------------------------- 关闭
    def close(self, code: int = CLOSE_NORMAL, reason: str = "") -> None:
        with self._close_lock:
            if self._closing:
                return
            self._closing = True
            self.close_code = code
        try:
            self._out.put_nowait(encode_close(code, reason))
            self._out.put_nowait(None)          # 写线程见到 None 就退出
        except queue.Full:
            pass
        threading.Thread(target=self._reap, name=f"ws-reap-{self.label}",
                         daemon=True).start()

    def _reap(self) -> None:
        """给写线程一点时间把 close 帧送出去，然后收摊。

        注意 shutdown 只是让**对端**知道我们走了；它唤不醒本进程里阻塞的读
        （Windows 上不会），所以读循环必须自带超时，不能指望这个。
        """
        t = self._writer
        if t is not None:
            t.join(1.0)
        self._closed.set()
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    # -------------------------------------------------------------- 主循环
    def run(self) -> None:
        self._writer = threading.Thread(target=self._write_loop,
                                        name=f"ws-w-{self.label}", daemon=True)
        self._writer.start()
        try:
            self._read_loop()
        except WSError as e:
            self.error = e.reason
            self.close(e.code, e.reason)
        except (EOFError, OSError) as e:
            self.error = f"{type(e).__name__}: {e}"
        except Exception as e:                  # 兜底：任何异常都不该让连接悬着
            self.error = f"{type(e).__name__}: {e}"
            self.close(CLOSE_INTERNAL, type(e).__name__)
        finally:
            if not self.closed_by_peer and not self.close_code:
                self.close(CLOSE_GOING_AWAY)
            self._closed.set()
            # 断开原因必须留痕。之前这里什么都不打，一条连接莫名其妙没了
            # 就完全无从查起 —— 实测过一次，只能靠猜。
            if self.error:
                print(f"  [WS] {self.label} 断开：{self.error}")
            if self.on_close is not None:
                try:
                    self.on_close()
                except Exception:
                    pass

    def _read_loop(self) -> None:
        parser = FrameParser()
        self._frag_op: int | None = None
        self._frag = bytearray()

        # 升级瞬间抢跑到的那几个字节走**同一条**处理路径。
        # 之前这里是单独一段只认文本帧的简化逻辑，结果 close 帧被静默丢掉，
        # 客户端又是"先关 socket 再 GC"的写法，服务端永远等不到 EOF ——
        # 一条连接就这么挂在那儿，线程和订阅都收不回来。
        if self._preload:
            for fr in parser.feed(self._preload):
                if self._handle_frame(fr):
                    return

        while not self._closed.is_set():
            if not self._readable():
                if self._idle_expired():
                    return
                self._maybe_ping()
                continue
            try:
                chunk = (self._r.read1(65536) if hasattr(self._r, "read1")
                         else self._r.read(65536))
            except (OSError, ValueError) as e:
                # 走到这儿多半是对端硬断（RST）。记下来，别静默吞掉。
                self.error = self.error or f"{type(e).__name__}: {e}"
                return
            if not chunk:
                self.error = self.error or "对端关闭（读到 EOF）"
                return                          # 对端关闭
            self._last_rx = time.monotonic()

            for fr in parser.feed(chunk):
                if self._handle_frame(fr):
                    return

            if self._idle_expired():
                return
            self._maybe_ping()

    def _handle_frame(self, fr: Frame) -> bool:
        """处理一帧。返回 True 表示这条连接该结束了。"""
        self.received += 1
        # 客户端 → 服务端的帧**必须**带掩码（RFC 6455 §5.1）。
        # 不查的话，缓存投毒类攻击可以借这个通道注入别人能猜到的字节。
        if not fr.masked:
            raise WSError(CLOSE_PROTOCOL, "客户端帧必须加掩码")

        if fr.opcode == OP_CLOSE:
            code, _ = parse_close(fr.payload)
            self.closed_by_peer = True
            self.close(code or CLOSE_NORMAL)
            return True
        if fr.opcode == OP_PING:
            self._put(encode_frame(OP_PONG, fr.payload))
            return False
        if fr.opcode == OP_PONG:
            return False

        if fr.opcode == OP_CONT:
            if self._frag_op is None:
                raise WSError(CLOSE_PROTOCOL, "收到没有起始帧的续帧")
            self._frag += fr.payload
            if len(self._frag) > MAX_MESSAGE:
                raise WSError(CLOSE_TOO_BIG, "消息超过上限")
            if fr.fin:
                op, payload = self._frag_op, bytes(self._frag)
                self._frag_op, self._frag = None, bytearray()
                self._deliver(op, payload)
            return False

        if self._frag_op is not None:
            raise WSError(CLOSE_PROTOCOL, "上一条分片消息还没结束")
        if fr.fin:
            self._deliver(fr.opcode, fr.payload)
        else:
            self._frag_op, self._frag = fr.opcode, bytearray(fr.payload)
        return False

    def _readable(self) -> bool:
        """等 socket 可读。没有 socket 时（少见）退回阻塞读。"""
        if self._sock is None:
            return True
        try:
            r, _, _ = select.select([self._sock], [], [], self._poll_interval)
        except (OSError, ValueError):
            return False
        return bool(r)

    def _deliver(self, opcode: int, payload: bytes) -> None:
        if opcode == OP_BINARY:
            # 协议层收得下（分片也已经重组好了），业务层按有没有挂钩子决定。
            # **不 decode**：二进制帧里可能是 PCM、可能是 protobuf，
            # 拿 utf-8 去解只会得到一个"文本帧不合法"的误报。
            #
            # 默认静默忽略而不是回一个 1003：老客户端（如果有）发二进制帧
            # 说明它自己想多了，断开连接只会让它以为是网络问题。
            if self.on_binary is not None:
                self.on_binary(payload)
            return
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError:
            raise WSError(CLOSE_BAD_DATA, "文本帧不是合法 UTF-8")
        if self.on_text is not None:
            self.on_text(text)

    # -------------------------------------------------------------- 心跳
    def _idle_expired(self) -> bool:
        if time.monotonic() - self._last_rx <= self._idle_timeout:
            return False
        # 超过 idle_timeout 一个字节都没收到（连 pong 都没有）。
        # 可能是网线拔了，也可能是浏览器崩了 —— 两种都不该留着线程。
        self.close(CLOSE_GOING_AWAY, "心跳超时")
        return True

    def _maybe_ping(self) -> None:
        now = time.monotonic()
        if now - self._last_ping >= self._ping_interval:
            self._last_ping = now
            self._put(encode_frame(OP_PING, b""))

    # -------------------------------------------------------------- 写线程
    def _write_loop(self) -> None:
        while True:
            data = self._out.get()
            if data is None:
                return
            try:
                self._w.write(data)
                flush = getattr(self._w, "flush", None)
                if flush is not None:
                    flush()
            except (OSError, ValueError):
                self._closed.set()
                return
