"""v0.24 · 预埋线：现在只加形状，不实现功能。

这一组钉的**不是"功能能用了"**，而是六件"现在加零成本、以后加要翻三处"的事：

    1. `Caps.roles` 补 `extract`（记忆提纯要的结构化提取角色）
    2. `events` 表（结构化事件：人物 / 时间 / 意图 / 决定 / 待办）
    3. WS 二进制帧的业务落点（协议层早就通，缺一个钩子）
    4. 审计的两个首字延迟字段（**加字段不能弄坏已有哈希链**）
    5. `agent_lessons`（CA-07 编排经验，独立库）
    6. 感知管道归属写进文档

其中第 4 条是这一轮唯一有"改坏"风险的地方：审计是 HMAC 链，
如果加字段的方式不对，历史记录会从这一天起全部验签失败。
所以测试里专门造了"旧格式行 + 新格式行混排"的场景。

不需要 pytest，直接 python tests/test_prewire.py
"""

from __future__ import annotations

import json
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.contracts import KNOWN_ROLES, Caps  # noqa: E402
from jarvis.core.audit import AuditLog, AuditRecord, now_iso  # noqa: E402
from jarvis.core.lessons import LessonStore  # noqa: E402
from jarvis.inference.pool import ModelPool  # noqa: E402
from jarvis.inference.registry import ModelRegistry  # noqa: E402
from jarvis.memory import store as memstore  # noqa: E402
from jarvis.memory.store import Memory  # noqa: E402
from jarvis.server import ws  # noqa: E402

PASS, FAIL = [], []
_OPEN: list = []


@contextmanager
def _tmp():
    d = tempfile.mkdtemp()
    try:
        yield d
    finally:
        while _OPEN:
            try:
                _OPEN.pop().close()
            except Exception:
                pass
        shutil.rmtree(d, ignore_errors=True)


def check(name, fn):
    try:
        fn()
        PASS.append(name)
        print(f"  [ok]   {name}")
    except AssertionError as e:
        FAIL.append((name, str(e) or "断言失败（无消息）"))
        print(f"  [FAIL] {name} -> {e or '断言失败（无消息）'}")
    except Exception as e:
        FAIL.append((name, f"{type(e).__name__}: {e}"))
        print(f"  [FAIL] {name} -> {type(e).__name__}: {e}")
    finally:
        while _OPEN:
            try:
                _OPEN.pop().close()
            except Exception:
                pass


def _mem(tmp: str) -> Memory:
    m = Memory(Path(tmp) / "memory.db")
    _OPEN.append(m.conn)
    return m


def _rec(i: int = 1, **kw) -> AuditRecord:
    return AuditRecord(ts=now_iso(), request=f"r{i}", action="list_dir", args={},
                       risk="safe", status="verified", exec_ok=True,
                       verify_ok=True, detail="", duration_ms=1, **kw)


# ============================================================ 1. 角色枚举

def t_known_roles_has_eight():
    """八个角色，`extract` 在里面。数量本身是契约 —— 少一个就是契约变了。"""
    assert len(KNOWN_ROLES) == 8, KNOWN_ROLES
    assert "extract" in KNOWN_ROLES, KNOWN_ROLES


def t_known_roles_order_is_frozen():
    """顺序钉死。它会被界面按顺序渲染，重排会让"第 4 个角色"变成另一个东西。"""
    assert KNOWN_ROLES == ("chat", "code", "vision", "asr", "tts", "embed",
                           "route", "extract"), KNOWN_ROLES


def t_caps_default_has_no_extract():
    """默认 Caps 只有 chat。**不能默认带上 extract** ——
    默认值等于"假装我有这个能力"，而 `NullEngine` 就是这么骗人的（见下一条）。"""
    c = Caps()
    assert c.roles == frozenset({"chat"}), c.roles
    assert not c.has_role("extract")


def t_null_engine_does_not_lie_about_roles():
    """没模型时不谎报角色。这一条是 `extract` 降级的根基：
    上层问"能不能提取"，得到的必须是"不能"，而不是一个空引擎。"""
    from jarvis.contracts import NullEngine
    caps = NullEngine().caps
    assert caps.roles == frozenset(), caps.roles
    assert not caps.has_role("extract")


def t_registry_reports_unknown_role():
    """写错的角色名要能报出来 —— 不报的话就是"配了但没生效"，无从查起。"""
    with _tmp() as tmp:
        reg = ModelRegistry(Path(tmp), [
            {"name": "m", "match": "m", "roles": ["chat", "extarct"]},
        ])
        bad = reg.unknown_roles()
        assert bad == [("m", "extarct")], bad


def t_unknown_role_does_not_block_startup():
    """写错角色不能让整个注册表不可用。管家不能因为一张清单写错就罢工。"""
    with _tmp() as tmp:
        reg = ModelRegistry(Path(tmp), [
            {"name": "chatty", "match": "chatty", "roles": ["chat"]},
            {"name": "m", "match": "m", "roles": ["chat", "extarct"]},
        ])
        assert len(reg.specs) == 2, reg.specs
        assert reg.for_role("chat") is not None
        assert reg.unknown_roles() == [("m", "extarct")]


def t_pool_status_exposes_unknown_roles():
    """状态里要看得见，而不是只打一行日志 —— 日志会被滚掉。"""
    with _tmp() as tmp:
        reg = ModelRegistry(Path(tmp), [
            {"name": "m", "match": "m", "roles": ["chat", "extarct"]},
        ])
        pool = ModelPool(Path(tmp), Path(tmp) / "rt", None, registry=reg,
                         max_loaded=1)
        st = pool.status()
        assert st["unknown_roles"] == [{"model": "m", "role": "extarct"}], st


def t_engine_for_extract_degrades_to_null():
    """没配 extract 时 `engine_for("extract")` 必须**正常返回**一个空引擎，
    而不是抛异常。抛的话，提纯管道每次都要 try/except 才能跑。"""
    with _tmp() as tmp:
        reg = ModelRegistry(Path(tmp), [
            {"name": "m", "match": "m", "roles": ["chat"]},
        ])
        pool = ModelPool(Path(tmp), Path(tmp) / "rt", None, registry=reg,
                         max_loaded=1)
        eng = pool.engine_for("extract")
        assert eng.name == "none", eng.name
        assert not eng.caps.has_role("extract")


# ============================================================ 2. events 表

def t_events_table_shape():
    with _tmp() as tmp:
        m = _mem(tmp)
        cols = [r[1] for r in m.conn.execute("PRAGMA table_info(events)")]
        assert cols == ["id", "ts", "type", "entities", "summary", "source",
                        "confidence", "mention_count", "pinned",
                        "weight_override", "retention", "created_at",
                        "deleted_at"], cols


def t_events_indexes():
    """按时间查和按类型查是提纯之后最主要的两种问法，索引现在就建。"""
    with _tmp() as tmp:
        m = _mem(tmp)
        idx = {r[0] for r in m.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='events'")}
        assert "idx_events_ts" in idx, idx
        assert "idx_events_type" in idx, idx


def t_events_is_empty():
    """建表不写数据。空表是这一轮的验收标准，不是"还没做"。"""
    with _tmp() as tmp:
        m = _mem(tmp)
        assert m.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def t_events_retention_has_default():
    """retention 给了默认值。原始 DDL 是可空的，这里收紧了 ——
    清理逻辑要拿它比档位，NULL 会让每个读它的地方都得判空。"""
    with _tmp() as tmp:
        m = _mem(tmp)
        row = m.conn.execute(
            "SELECT dflt_value, \"notnull\" FROM pragma_table_info('events')"
            " WHERE name='retention'").fetchone()
        assert row is not None
        assert "1m" in str(row[0]), row[0]
        assert row[1] == 1, "retention 应该是 NOT NULL"


def t_events_not_in_memory_tables():
    """**故意还没加进清理范围**。写进测试是为了让"将来接提纯时必须加进来"
    这件事有据可查，而不是某天发现这张表长了 200MB 才想起来。"""
    assert "events" not in memstore.MEMORY_TABLES, memstore.MEMORY_TABLES
    assert memstore.MEMORY_TABLES == ("facts", "notes")


# ============================================================ 3. 二进制帧

def _pair():
    a, b = socket.socketpair()
    a.settimeout(5)
    b.settimeout(5)
    return a, b


def _run(a, **kw):
    done = threading.Event()
    conn = ws.WSConnection(a.makefile("rb"), a.makefile("wb"), sock=a,
                           ping_interval=60.0, idle_timeout=120.0,
                           poll_interval=ws.POLL_INTERVAL,
                           on_close=done.set, **kw)
    threading.Thread(target=conn.run, daemon=True).start()
    return conn, done


def t_binary_frame_reaches_hook():
    a, b = _pair()
    got: list[bytes] = []
    _run(a, on_text=lambda s: None, on_binary=got.append)
    b.sendall(ws.encode_frame(ws.OP_BINARY, b"\x00\x01\x02", mask=True))
    time.sleep(0.2)
    b.close()
    assert got == [b"\x00\x01\x02"], got


def t_binary_does_not_pollute_text_channel():
    """二进制帧绝不能进 `on_text`。进了的话，channel.py 会拿它当 JSON 解析，
    报一个和真实原因（这是音频）完全无关的"JSON 解析失败"。"""
    a, b = _pair()
    texts: list[str] = []
    _run(a, on_text=texts.append, on_binary=lambda p: None)
    b.sendall(ws.encode_frame(ws.OP_BINARY, b"\xff\xfe", mask=True))
    time.sleep(0.2)
    b.close()
    assert texts == [], texts


def t_binary_without_hook_is_ignored():
    """没挂钩子时静默忽略，不断连接。老客户端发二进制帧说明它自己想多了，
    断开只会让它以为是网络问题。"""
    a, b = _pair()
    conn, done = _run(a, on_text=lambda s: None)
    b.sendall(ws.encode_frame(ws.OP_BINARY, b"\x00", mask=True))
    b.sendall(ws.encode_text("还活着", mask=True))
    time.sleep(0.2)
    alive = not done.is_set()
    b.close()
    assert alive, "二进制帧把连接搞断了"
    assert conn.received >= 2, conn.received


def t_binary_invalid_utf8_is_fine():
    """二进制帧不 decode，所以非法 UTF-8 字节不该报 1007。"""
    a, b = _pair()
    got: list[bytes] = []
    conn, done = _run(a, on_text=lambda s: None, on_binary=got.append)
    b.sendall(ws.encode_frame(ws.OP_BINARY, b"\x80\x81\x82", mask=True))
    time.sleep(0.2)
    b.close()
    assert got == [b"\x80\x81\x82"], got
    assert not done.is_set() or conn.error == "", conn.error


def t_binary_fragments_reassemble():
    """分片的二进制帧要拼回一条。音频块天然会跨帧，这条不测的话，
    真接上音频时第一段就是断的。"""
    a, b = _pair()
    got: list[bytes] = []
    _run(a, on_text=lambda s: None, on_binary=got.append)
    b.sendall(ws.encode_frame(ws.OP_BINARY, b"AAA", mask=True, fin=False))
    b.sendall(ws.encode_frame(ws.OP_CONT, b"BBB", mask=True, fin=True))
    time.sleep(0.25)
    b.close()
    assert got == [b"AAABBB"], got


# ============================================================ 4. 审计延迟字段

def t_latency_fields_default_none():
    r = _rec()
    assert r.perceived_first_token_ms is None
    assert r.response_first_token_ms is None


def t_latency_fields_written():
    with _tmp() as tmp:
        log = AuditLog(Path(tmp) / "audit.jsonl")
        log.write(_rec(1, perceived_first_token_ms=820,
                       response_first_token_ms=140))
        obj = json.loads((Path(tmp) / "audit.jsonl").read_text(
            encoding="utf-8").splitlines()[0])
        assert obj["perceived_first_token_ms"] == 820, obj
        assert obj["response_first_token_ms"] == 140, obj


def t_latency_absent_is_null_not_missing():
    """没埋点时写 null 而不是不写这个键。
    写 null 才能保证"这一行生成于有这两个字段的版本" —— 不写的话，
    旧行和新行在 jsonl 里长得一模一样，事后分不出哪些行本来可以有数据。"""
    with _tmp() as tmp:
        log = AuditLog(Path(tmp) / "audit.jsonl")
        log.write(_rec(1))
        obj = json.loads((Path(tmp) / "audit.jsonl").read_text(
            encoding="utf-8").splitlines()[0])
        assert "perceived_first_token_ms" in obj, obj
        assert obj["perceived_first_token_ms"] is None, obj


def t_old_format_line_still_verifies():
    """**这一条是整轮最要紧的。** 旧记录没有这两个键，
    加字段之后重算 mac 时如果把它们当成必填（补成 null），
    历史记录会全部验签失败 —— 而"审计不可篡改"就变成了"审计全红"。
    """
    with _tmp() as tmp:
        log = AuditLog(Path(tmp) / "audit.jsonl")
        log.write(_rec(1))
        path = Path(tmp) / "audit.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()

        # 手工造一条"加字段之前"的合法记录：没有两个延迟键
        old = json.loads(lines[0])
        old.pop("perceived_first_token_ms", None)
        old.pop("response_first_token_ms", None)
        old["prev"] = json.loads(lines[-1])["mac"]
        old["mac"] = ""
        from jarvis.core.audit import _canon
        import hashlib
        import hmac as _hmac
        old["mac"] = _hmac.new(log._key, _canon(old).encode(),
                               hashlib.sha256).hexdigest()
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(old, ensure_ascii=False) + "\n")
        # 手工追加之后必须把链头挪过去。**这不是测试的取巧** ——
        # AuditLog 只知道自己写过什么，别人往文件里插一行它不会知道。
        # 不挪的话下一条的 prev 会指回第 1 条，链在那一行断掉
        # （而断得对：prev 确实不衔接）。
        log._head = old["mac"]
        log.write(_rec(3))

        out = log.verify()
        assert out["ok"] is True, out
        assert out["checked"] == 3, out


def t_legacy_lines_without_mac_at_head():
    """更老的格式：连 mac 都没有。它们只能在**开头**（verify 会把 prev 重置）。
    这条钉住的是"升级之后老日志还能打开，且新记录能接上链"。"""
    with _tmp() as tmp:
        path = Path(tmp) / "audit.jsonl"
        rows = [{"ts": now_iso(), "request": f"old{i}", "action": "x",
                 "args": {}, "risk": "safe", "status": "verified",
                 "exec_ok": True, "verify_ok": True, "detail": "",
                 "duration_ms": 1} for i in range(3)]
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                        encoding="utf-8")
        log = AuditLog(path)
        log.write(_rec(9))
        out = log.verify()
        assert out["ok"] is True, out
        assert out["legacy"] == 3, out
        assert out["checked"] == 1, out


# ============================================================ 5. 编排经验库

def t_lessons_table_shape():
    with _tmp() as tmp:
        s = LessonStore(Path(tmp) / "lessons.db")
        _OPEN.append(s.conn)
        cols = [r[1] for r in s.conn.execute("PRAGMA table_info(agent_lessons)")]
        assert cols == ["id", "agent", "pattern", "context", "hit_count",
                        "last_hit_at", "importance", "created_at"], cols


def t_lessons_empty_and_countable():
    with _tmp() as tmp:
        s = LessonStore(Path(tmp) / "lessons.db")
        _OPEN.append(s.conn)
        assert s.stats() == {"lessons": 0, "by_agent": {}}, s.stats()


def t_lessons_has_no_write_api():
    """**没有写入方法**是刻意的。接口一旦存在就会有人先接上再说，
    而"什么时候算命中""降权降到多少"是编排器的语义，
    存储层不该替它决定。这条测试挡的是"顺手加个 add() 吧"。"""
    for name in ("add", "record", "bump", "insert", "learn"):
        assert not hasattr(LessonStore, name), f"LessonStore 不该有 {name}()"


def t_lessons_is_a_separate_file():
    """独立库文件。和 memory.db 分开之后，隔离靠的是结构，
    不是"清理代码记得别碰它"（那只是约定）。"""
    with _tmp() as tmp:
        s = LessonStore(Path(tmp) / "lessons.db")
        _OPEN.append(s.conn)
        assert Path(s.path).name == "lessons.db", s.path
        assert not (Path(tmp) / "memory.db").exists(), "不该顺手建记忆库"


# ============================================================ 6. 感知管道文档

def t_perception_doc_exists():
    """决策要落纸。只写在对话里的话，D 阶段开工时没人记得当时为什么这么定。"""
    doc = ROOT / "docs" / "感知管道.md"
    assert doc.exists(), doc
    text = doc.read_text(encoding="utf-8")
    for kw in ("KWS", "VAD", "客户端", "二进制"):
        assert kw in text, f"文档里缺少 {kw}"


if __name__ == "__main__":
    print("v0.24 · 预埋线（形状先加，功能后做）\n")
    for name, fn in sorted(list(globals().items())):
        if name.startswith("t_") and callable(fn):
            check(name[2:].replace("_", " "), fn)

    print(f"\n通过 {len(PASS)} / {len(PASS) + len(FAIL)}")
    if FAIL:
        print("\n失败项：")
        for n, msg in FAIL:
            print(f"  - {n}: {msg}")
        raise SystemExit(1)
    print("全部通过。")
