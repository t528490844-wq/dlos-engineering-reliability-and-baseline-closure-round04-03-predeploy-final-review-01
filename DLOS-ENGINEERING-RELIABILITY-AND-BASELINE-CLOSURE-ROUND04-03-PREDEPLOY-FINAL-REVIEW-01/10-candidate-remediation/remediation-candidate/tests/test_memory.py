"""记忆层测试：权重、档位、清理、审计隔离。

这一轮（SU-05 / SU-06 / SU-11）最容易出的问题是"看起来实现了、其实没约束"：

- 权重：写了 pinned 字段但排序没用到 → 置顶无效
- 档位：写了 retention 字段但清理不算它 → 档位无效
- 审计隔离：清理代码"顺手"把整个 data 目录扫了 → 审计被删

所以每条都配一个反例。
"""

from __future__ import annotations

import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jarvis.core import AuditLog  # noqa: E402
from jarvis.core.audit import AuditRecord, now_iso  # noqa: E402
from jarvis.memory import Memory  # noqa: E402
from jarvis.memory.store import MEMORY_TABLES, RETENTION  # noqa: E402


def _mem():
    tmp = Path(tempfile.mkdtemp(prefix="jarvis-mem-"))
    return tmp, Memory(tmp / "m.db")


# ============================================================ 权重（SU-05）

def t_mention_count_increments():
    tmp, m = _mem()
    for _ in range(3):
        m.remember("city", "杭州")
    row = [f for f in m.all_facts() if f["key"] == "city"][0]
    assert row["mention_count"] == 3, row
    assert row["value"] == "杭州"
    m.close()


def t_rank_pinned_first():
    tmp, m = _mem()
    m.remember("a", "1")
    m.remember("b", "2")
    m.remember("b", "2")
    m.remember("b", "2")          # b 提及 3 次，本应排第一
    m.pin("a")                    # 置顶之后 a 必须回到第一
    order = [f["key"] for f in m.ranked_facts()]
    assert order[0] == "a", order
    m.close()


def t_manual_demote_beats_mentions():
    """手动降权必须压过提及次数 —— 这是 SU-05 的硬要求。

    如果按"加权平均"实现，一条被提 100 次的记忆降权后还是会浮上来，
    用户说"别再提这个"就等于没说。
    """
    tmp, m = _mem()
    for _ in range(100):
        m.remember("noisy", "这个我提了一百次")
    m.remember("quiet", "这个只提过一次")
    m.set_weight("noisy", -1.0)
    order = [f["key"] for f in m.ranked_facts()]
    assert order.index("quiet") < order.index("noisy"), order
    m.close()


def t_manual_weight_takes_over_not_blended():
    tmp, m = _mem()
    for _ in range(50):
        m.remember("x", "v")
    m.remember("y", "v2")
    m.set_weight("x", 0.5)
    m.set_weight("y", 0.9)
    order = [f["key"] for f in m.ranked_facts()]
    assert order[0] == "y", order   # 手动值大的在前，不受提及次数干扰
    m.set_weight("x", None)          # 恢复自动
    row = [f for f in m.all_facts() if f["key"] == "x"][0]
    assert row["weight_override"] is None, row
    m.close()


def t_pin_off_restores_order():
    tmp, m = _mem()
    m.remember("a", "1")
    m.remember("b", "2")
    m.remember("b", "2")
    m.pin("a")
    m.pin("a", False)
    order = [f["key"] for f in m.ranked_facts()]
    assert order[0] == "b", order
    m.close()


# ============================================================ 档位与清理（SU-11）

def t_retention_tiers_exist():
    assert set(RETENTION) == {"1y", "6m", "1q", "1m", "1w", "3d", "3h"}, sorted(RETENTION)


def t_retention_defaults_by_source():
    tmp, m = _mem()
    m.remember("manual", "用户说的", source="user")
    m.remember("auto", "系统提的", source="auto")
    rows = {f["key"]: f for f in m.all_facts()}
    assert rows["manual"]["retention"] == "1y", rows["manual"]
    assert rows["auto"]["retention"] == "1m", rows["auto"]
    m.close()


def t_expiry_by_tier():
    tmp, m = _mem()
    m.remember("short", "3小时就该没了")
    m.set_retention("short", "3h")
    m.remember("long", "留一年")

    # 4 小时后：short 过期，long 还在
    rep = m.cleanup(now=datetime.now() + timedelta(hours=4))
    assert [e["key"] for e in rep["expired"]] == ["short"], rep["expired"]
    keys = [f["key"] for f in m.all_facts()]
    assert "long" in keys and "short" not in keys, keys
    m.close()


def t_dry_run_deletes_nothing():
    tmp, m = _mem()
    m.remember("x", "v")
    m.set_retention("x", "3h")
    rep = m.cleanup(now=datetime.now() + timedelta(days=2), dry_run=True)
    assert len(rep["expired"]) == 1, rep
    assert rep["deleted"] == 0
    assert [f["key"] for f in m.all_facts()] == ["x"]
    m.close()


def t_duplicate_notes_keep_earliest():
    tmp, m = _mem()
    a = m.add_note("今天开会讨论了排期")
    b = m.add_note("今天开会讨论了排期")     # 完全重复
    c = m.add_note("另一件事")
    rep = m.cleanup()
    dup_ids = [d["id"] for d in rep["duplicate"]]
    assert b in dup_ids, rep["duplicate"]
    assert a not in dup_ids, rep["duplicate"]
    left = [n["id"] for n in m.recent_notes(10)]
    assert a in left and c in left and b not in left, left
    m.close()


def t_user_facts_never_deduped():
    """用户亲手写的事实不参与去重 —— 那是明确要求记住的。"""
    tmp, m = _mem()
    m.remember("k1", "同一个值", source="user")
    m.remember("k2", "同一个值", source="user")
    rep = m.cleanup()
    assert not rep["duplicate"], rep["duplicate"]
    assert len(m.all_facts()) == 2
    m.close()


def t_auto_facts_deduped_and_merged():
    tmp, m = _mem()
    m.remember("a1", "同一个值", source="auto")
    m.remember("a1", "同一个值", source="auto")
    m.remember("a2", "同一个值", source="auto")
    rep = m.cleanup()
    assert len(rep["duplicate"]) == 1, rep["duplicate"]
    left = m.all_facts()
    assert len(left) == 1, left
    assert left[0]["mention_count"] == 3, left   # 3 次提及合并过来
    m.close()


def t_cleanup_exports_before_delete():
    tmp, m = _mem()
    m.remember("x", "要被删掉的")
    m.set_retention("x", "3h")
    rep = m.cleanup(now=datetime.now() + timedelta(days=1),
                    forgotten_dir=tmp / "forgotten")
    assert rep["exported"], rep
    p = Path(rep["exported"])
    assert p.exists(), p
    body = p.read_text(encoding="utf-8")
    assert "要被删掉的" in body, body
    m.close()


# ============================================================ 审计隔离（SU-06）

def t_cleanup_never_touches_audit():
    """跑一次清理，审计条数必须只增不减。"""
    tmp, m = _mem()
    audit = AuditLog(tmp / "audit.jsonl")
    for i in range(3):
        audit.write(AuditRecord(ts=now_iso(), request=f"r{i}", action="x", args={},
                                risk="safe", status="verified", exec_ok=True,
                                verify_ok=True, detail="ok", duration_ms=0))
    before = audit.count()

    m.remember("x", "v")
    m.set_retention("x", "3h")
    m.cleanup(now=datetime.now() + timedelta(days=2),
              forgotten_dir=tmp / "forgotten")

    after = audit.count()
    assert after == before, (before, after)
    assert audit.verify()["ok"], "清理后审计链断了"
    m.close()


def t_cleanup_only_declares_memory_tables():
    """清理只允许碰 facts / notes。这条常量是给后来者看的护栏。"""
    assert MEMORY_TABLES == ("facts", "notes"), MEMORY_TABLES


def t_turns_are_not_cleaned():
    """会话记录不参与本轮清理（留存规则由 SU-09 定义）。"""
    tmp, m = _mem()
    m.log_turn("ui", "user", "很久以前说的话")
    m.cleanup(now=datetime.now() + timedelta(days=3650))
    assert m.recent_turns("ui", 10), "会话记录被误删了"
    m.close()


# ============================================================ 老库迁移

def t_migrates_old_schema():
    """老库（没有 mention_count / retention 列）要能直接打开。"""
    import sqlite3

    tmp = Path(tempfile.mkdtemp(prefix="jarvis-mem-old-"))
    db = tmp / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE facts (
            key TEXT PRIMARY KEY, value TEXT NOT NULL, confidence REAL NOT NULL DEFAULT 1.0,
            source TEXT NOT NULL DEFAULT 'user', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE notes (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
            text TEXT NOT NULL, tags TEXT NOT NULL DEFAULT '');
        CREATE TABLE turns (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
            session TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL);
    """)
    conn.execute("INSERT INTO facts VALUES('old','旧数据',1.0,'user','2026-01-01T00:00:00','2026-01-01T00:00:00')")
    conn.commit()
    conn.close()

    m = Memory(db)
    rows = m.all_facts()
    assert rows and rows[0]["key"] == "old", rows
    assert rows[0]["mention_count"] == 1, rows
    assert rows[0]["retention"] == "1y", rows
    m.close()


# ============================================================ 运行器

# ====================================================== 结构化事件（C3）

def t_event_written_and_counted():
    """events 是"结论"，notes 是"原文"。两者必须都能查。"""
    tmp, m = _mem()
    eid = m.add_event("todo", "带合同", entities={"note_id": 7})
    assert eid.startswith("ev_"), eid
    assert m.count_events() == 1, m.count_events()
    row = m.recent_events(limit=1)[0]
    assert row["type"] == "todo" and row["summary"] == "带合同", row
    assert row["entities"]["note_id"] == 7, row["entities"]


def t_event_mention_count_instead_of_duplicate():
    """同一件事说三次，应该是一条记录 mention_count=3，不是三条。

    反例很重要：如果去重做错了（比如每次新建），检索结果里会全是
    同一条的复读 —— 用户看到"它记了三遍我说要带合同"。
    """
    tmp, m = _mem()
    a = m.add_event("todo", "带合同")
    b = m.add_event("todo", "带合同")
    c = m.add_event("todo", "带合同")
    assert a == b == c, (a, b, c)
    assert m.count_events() == 1, m.count_events()
    assert m.recent_events(limit=1)[0]["mention_count"] == 3


def t_event_types_are_independent():
    """同一个摘要、不同类型，是两条 —— "开会"是 todo 还是 time 是两回事。"""
    tmp, m = _mem()
    m.add_event("todo", "开会")
    m.add_event("time", "开会")
    assert m.count_events() == 2, m.count_events()


def t_event_empty_summary_rejected():
    tmp, m = _mem()
    try:
        m.add_event("todo", "   ")
    except ValueError:
        pass
    else:
        raise AssertionError("空摘要应该被拒绝")
    assert m.count_events() == 0


def t_event_soft_delete_allows_relearn():
    """软删之后同一件事还能再记回来。

    如果改用唯一索引做去重，删掉的行仍占着键 —— 用户"忘掉"一条之后
    就再也记不回来了。这是选择 mention_count 而不是唯一索引的理由。
    """
    tmp, m = _mem()
    eid = m.add_event("person", "张总")
    m.conn.execute("UPDATE events SET deleted_at=? WHERE id=?", (now_iso(), eid))
    m.conn.commit()
    assert m.count_events() == 0, m.count_events()
    eid2 = m.add_event("person", "张总")
    assert eid2 != eid, (eid, eid2)
    assert m.count_events() == 1


# ============================================================ 星海关联（v0.28）

def t_fact_links_by_text():
    """字面重合能连起来：'显卡' 与 '我的显卡'。"""
    tmp, m = _mem()
    m.remember("显卡", "AMD 7900XTX")
    m.remember("我的显卡", "AMD 7900XTX 24G")
    m.remember("显示器", "4K 144Hz")
    links = m.fact_links()
    pairs = {frozenset((x["a"], x["b"])) for x in links}
    assert frozenset(("显卡", "我的显卡")) in pairs, pairs
    # 毫不相干的两条不许连 —— 乱连就是蜘蛛网
    assert frozenset(("显示器", "显卡")) not in pairs, pairs


def t_fact_links_by_event():
    """字面完全不沾，但同一条事件里出现过 → 也要连，而且 why 标成 both/event。"""
    tmp, m = _mem()
    m.remember("出差", "下周三去上海")
    m.remember("张总", "产品负责人")
    # 事件的 summary 里必须**两条记忆的 key 都出现**才可能共现 ——
    # 提纯写出来的句子本来就该是这样（"出差：下周三去上海见张总"）
    m.add_event("intent", "出差：下周三去上海见张总", entities={"person": ["张总"]})
    links = m.fact_links()
    hit = [x for x in links
           if frozenset((x["a"], x["b"])) == frozenset(("出差", "张总"))]
    assert hit, links
    assert hit[0]["why"] in ("event", "both"), hit[0]


def t_fact_links_single_fact():
    """只有一条记忆时不该有连线（也不该抛）。"""
    tmp, m = _mem()
    m.remember("唯一", "一条")
    assert m.fact_links() == []


def main() -> int:
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("t_")]
    ok = 0
    for name, fn in tests:
        try:
            fn()
        except AssertionError as e:
            print(f"  FAIL {name}: {e}")
        except Exception as e:
            print(f"  ERROR {name}: {type(e).__name__}: {e}")
        else:
            ok += 1
            print(f"  ok   {name}")
    print(f"\n通过 {ok} / {len(tests)}")
    return 0 if ok == len(tests) else 1


if __name__ == "__main__":
    raise SystemExit(main())
