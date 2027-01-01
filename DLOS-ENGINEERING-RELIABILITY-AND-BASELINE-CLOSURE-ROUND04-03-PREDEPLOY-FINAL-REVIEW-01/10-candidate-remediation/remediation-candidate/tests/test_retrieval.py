"""C1 · 混合检索。

验收原话是两句，这个文件就是围绕它们写的：

    搜"显卡"能命中"我的显卡是 RX 9070 XT"     —— 词这一条路
    语义近义也能中                              —— 另一条路

**为什么"两条路"必须分开测。**
只测"显卡能搜到"，一个纯 LIKE 实现也能全过；只测"换个说法能搜到"，
一个纯向量实现也能全过。两条路各自会漏掉对方能捞回来的东西，
所以要分别有断言钉住，再有一条钉住"融合后的排序"。

不需要 pytest，直接 python tests/test_retrieval.py
"""

from __future__ import annotations

import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.memory import Memory  # noqa: E402
from jarvis.memory.retrieval import (  # noqa: E402
    Retriever,
    VectorSpace,
    alias_map,
    decay_factor,
    expand,
    index_tokens,
    query_tokens,
    weight_factor,
)

PASS, FAIL = [], []


def check(name, fn):
    try:
        fn()
        PASS.append(name)
        print(f"  [ok]   {name}")
    except AssertionError as e:
        FAIL.append((name, str(e)))
        print(f"  [FAIL] {name} -> {e}")
    except Exception as e:
        FAIL.append((name, f"{type(e).__name__}: {e}"))
        print(f"  [FAIL] {name} -> {type(e).__name__}: {e}")


def _mem(tmp: str) -> Memory:
    return Memory(Path(tmp) / "m.db")


def _docs() -> list[dict]:
    return [
        {"id": "fact:显卡", "kind": "fact", "key": "显卡",
         "text": "显卡=我的显卡是 RX 9070 XT", "ts": "", "pinned": 0,
         "weight_override": None, "mention_count": 1},
        {"id": "fact:内存", "kind": "fact", "key": "内存",
         "text": "内存=32 GB DDR5 6000", "ts": "", "pinned": 0,
         "weight_override": None, "mention_count": 1},
        {"id": "fact:目录", "kind": "fact", "key": "目录",
         "text": "目录=D:/Projects 是常用的代码目录", "ts": "", "pinned": 0,
         "weight_override": None, "mention_count": 1},
        {"id": "note:1", "kind": "note", "key": "1",
         "text": "今天把显卡驱动升级到了最新版", "ts": "", "pinned": 0,
         "weight_override": None, "mention_count": 1},
    ]


# ---------------------------------------------------------------- 1. 分词

def t_cjk_bigrams():
    """中文切成重叠二元组 —— 这是"显卡"能在 FTS5 里命中的唯一原因。

    FTS5 的 unicode61 分词器不认识中文词边界，一整句中文会变成**一个** token，
    于是"显卡"永远匹配不上"我的显卡是…"。切二元组是最省事的破法（零依赖）。
    """
    toks = query_tokens("我的显卡")
    assert "显卡" in toks, toks
    assert "我的" in toks, toks
    # 查询侧不出单字：那些是"的/是/了"这类噪声，会让每篇文档都得分
    assert "的" not in toks, toks


def t_single_char_falls_back():
    """单字查询要能出 token，否则"卡"这种查询直接空转。"""
    assert query_tokens("卡") == ["卡"], query_tokens("卡")


def t_index_has_unigrams():
    """索引侧要比查询侧多单字 —— 不然单字查询在 FTS 里一个都匹配不到。"""
    idx = set(index_tokens("显卡"))
    assert "显" in idx and "卡" in idx and "显卡" in idx, idx


def t_ascii_words_and_numbers():
    toks = query_tokens("RX 9070 XT")
    assert toks == ["rx", "9070", "xt"], toks


def t_fullwidth_normalized():
    """全角数字要归一，且型号带不带空格要能对上。

    用户打"ＲＸ９０７０"和"rx9070"、"RX 9070"是同一个东西 ——
    分隔符是手感，不是信息。所以"紧写"会额外切出 rx / 9070 两段，
    保证带空格的查询也能命中紧写的记录（反之亦然）。
    """
    tight = query_tokens("ＲＸ９０７０")
    spaced = query_tokens("RX 9070")
    assert "rx" in tight and "9070" in tight, tight
    assert "rx" in spaced and "9070" in spaced, spaced
    # 功能性断言：紧写的记录能被带空格的查询搜到
    docs = [{"id": "fact:gpu", "kind": "fact", "key": "gpu",
             "text": "gpu=rx9070xt", "ts": "", "pinned": 0,
             "weight_override": None, "mention_count": 1}]
    hits = Retriever(docs).search("RX 9070 XT")
    assert hits, "紧写的型号搜不到"


def t_empty_and_punct():
    for q in ("", "   ", "，。！", "?!."):
        assert query_tokens(q) == [], (q, query_tokens(q))


# ---------------------------------------------------------------- 2. 别名

def t_alias_bidirectional():
    """别名必须双向：用户既可能说"显卡"也可能说"GPU"。"""
    m = alias_map()
    assert "gpu" in m.get("显卡", ()), m.get("显卡")
    assert "显卡" in m.get("gpu", ()), m.get("gpu")


def t_alias_expand():
    got = expand(["显卡"], alias_map())
    assert "gpu" in got, got


def t_alias_config_extra():
    m = alias_map({"咖啡": ["coffee"]})
    assert "coffee" in m.get("咖啡", ()), m.get("咖啡")
    assert "咖啡" in m.get("coffee", ()), m.get("coffee")


# ---------------------------------------------------------------- 3. 衰减与权重

def t_decay_halves_at_half_life():
    assert abs(decay_factor(180, 180, 0.0) - 0.5) < 1e-6, decay_factor(180, 180, 0.0)
    assert abs(decay_factor(0, 180, 0.0) - 1.0) < 1e-6


def t_decay_floor():
    """地板不能去掉：没有它，三年前的记忆会趋近 0，系统看起来像刚失忆。"""
    assert decay_factor(3650, 180, 0.5) == 0.5, decay_factor(3650, 180, 0.5)
    assert decay_factor(3650, 180, 0.0) < 0.01


def t_weight_pinned_wins():
    assert weight_factor(True, None, 1) > weight_factor(False, 0.9, 100)


def t_weight_override_range():
    assert weight_factor(False, -1.0, 1) < 1.0 < weight_factor(False, 1.0, 1)
    # 压得下去，但压不死 —— 见 retrieval.weight_factor 的注释
    assert weight_factor(False, -1.0, 1) >= 0.5


def t_weight_mention_grows_slowly():
    a, b = weight_factor(False, None, 1), weight_factor(False, None, 100)
    assert a == 1.0 and b <= 1.45, (a, b)


# ---------------------------------------------------------------- 4. 验收：两条路

def t_accept_keyword_hits():
    """验收原句 1：搜"显卡"能命中"我的显卡是 RX 9070 XT"。"""
    r = Retriever(_docs())
    hits = r.search("显卡")
    assert hits, "一条都没命中"
    assert hits[0].doc_id == "fact:显卡", [(h.doc_id, h.score) for h in hits]
    assert "显卡" in hits[0].matched, hits[0].matched


def t_accept_synonym_hits():
    """验收原句 2：换个说法（GPU）也能中。"""
    r = Retriever(_docs())
    hits = r.search("GPU")
    assert hits, "同义说法一条都没命中"
    assert hits[0].doc_id == "fact:显卡", [(h.doc_id, h.score) for h in hits]
    # 别名要记成 "gpu→显卡"：光说"命中了"解释不了为什么是这条
    assert any("显卡" in a for a in hits[0].alias_hits), hits[0].alias_hits


def t_accept_model_number():
    """型号这种"必须一字不差"的东西，词这条路要压过向量。"""
    r = Retriever(_docs())
    hits = r.search("RX 9070")
    assert hits and hits[0].doc_id == "fact:显卡", [h.doc_id for h in hits]


def t_word_order_does_not_matter():
    """词序变了照样中 —— 这是二元组 + 余弦一起给的好处。"""
    r = Retriever(_docs())
    a = [h.doc_id for h in r.search("显卡驱动")]
    assert a and a[0] == "note:1", a


def t_unrelated_returns_nothing():
    """**宁可不答，也不要答错。** 检索出无关记忆比检索出空更糟：
    空的时候模型会说"我不知道"，错了的时候它会一本正经地胡说。"""
    r = Retriever(_docs())
    assert r.search("完全不相关的东西") == []
    assert r.search("量子计算机的退相干时间") == []


def t_coverage_not_diluted_by_aliases():
    """覆盖率按"查询词是否被满足"算，不按变体个数算。

    给"显卡"挂 4 个别名，命中时如果按 token 数摊，覆盖率会变成 1/5 ——
    明明对上了反而被判成弱匹配。
    """
    r = Retriever(_docs())
    hit = r.search("显卡")[0]
    assert hit.coverage == 1.0, hit.coverage


# ---------------------------------------------------------------- 5. 排序与解释

def t_why_is_readable():
    r = Retriever(_docs())
    hit = r.search("显卡")[0]
    why = hit.why
    assert "显卡" in why, why
    d = hit.as_dict()
    for k in ("score", "kw", "sem", "weight", "decay", "why"):
        assert k in d, f"结果里缺 {k}"


def t_pinned_boosts_but_does_not_hijack():
    """置顶能加分，但不能把无关条目顶上来 —— 检索不是列表。"""
    docs = _docs()
    docs[1]["pinned"] = 1                     # 置顶"内存"
    r = Retriever(docs)
    hits = r.search("显卡")
    assert hits[0].doc_id == "fact:显卡", [(h.doc_id, h.score) for h in hits]


def t_old_memory_ranks_lower():
    """内容一样时，新的排前面。"""
    old = (datetime.now() - timedelta(days=400)).strftime("%Y-%m-%dT%H:%M:%S")
    new = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    docs = [
        {"id": "fact:a", "kind": "fact", "key": "a", "text": "显示器=4K 显示器",
         "ts": old, "pinned": 0, "weight_override": None, "mention_count": 1},
        {"id": "fact:b", "kind": "fact", "key": "b", "text": "显示器=4K 显示器",
         "ts": new, "pinned": 0, "weight_override": None, "mention_count": 1},
    ]
    hits = Retriever(docs).search("显示器")
    assert [h.doc_id for h in hits] == ["fact:b", "fact:a"], [h.doc_id for h in hits]


def t_limit_respected():
    r = Retriever(_docs())
    assert len(r.search("显卡", limit=1)) == 1


# ---------------------------------------------------------------- 6. 存储接线

def t_remember_then_search():
    """写完立刻能搜到 —— 索引和正文同一次 commit 落地。"""
    with tempfile.TemporaryDirectory() as tmp:
        m = _mem(tmp)
        m.remember("显卡", "我的显卡是 RX 9070 XT")
        hits = m.search_hybrid("显卡")
        assert hits and hits[0]["id"] == "fact:显卡", hits
        m.close()


def t_edit_is_visible():
    """改一条事实（条数不变）后必须看到新值。

    这条钉的是缓存键：只按"文档条数"缓存的话，改内容会拿到旧索引，
    表现为"我改了它还记得老的"，而且刷新页面也不会好。
    """
    with tempfile.TemporaryDirectory() as tmp:
        m = _mem(tmp)
        m.remember("显示器", "1080p 显示器")
        m.remember("显示器", "4K 显示器")
        hits = m.search_hybrid("4K")
        assert hits and hits[0]["id"] == "fact:显示器", hits
        assert "4K" in hits[0]["text"], hits[0]["text"]
        m.close()


def t_forget_removes_from_index():
    with tempfile.TemporaryDirectory() as tmp:
        m = _mem(tmp)
        m.remember("显卡", "RX 9070 XT")
        assert m.search_hybrid("显卡"), "没搜到"
        m.forget("显卡")
        assert m.search_hybrid("显卡") == [], "删了还搜得到"
        m.close()


def t_notes_are_searchable():
    with tempfile.TemporaryDirectory() as tmp:
        m = _mem(tmp)
        m.add_note("今天把显卡驱动升级到了最新版", tags="维护")
        hits = m.search_hybrid("驱动")
        assert hits and hits[0]["kind"] == "note", hits
        m.close()


def t_kinds_filter():
    with tempfile.TemporaryDirectory() as tmp:
        m = _mem(tmp)
        m.remember("显卡", "RX 9070 XT")
        m.add_note("显卡驱动升级了")
        only_fact = m.search_hybrid("显卡", kinds=("fact",))
        assert only_fact and all(h["kind"] == "fact" for h in only_fact), only_fact
        # 反过来的顺序必须也对：缓存键里漏了 kinds 的话，
        # 这一句会拿到"只有 fact"的那份索引，笔记就凭空消失了。
        both = m.search_hybrid("显卡", kinds=("fact", "note"))
        assert any(h["kind"] == "note" for h in both), both
        m.close()


def t_reindex_is_idempotent():
    with tempfile.TemporaryDirectory() as tmp:
        m = _mem(tmp)
        m.remember("a", "显卡一")
        m.remember("b", "显卡二")
        first = m.reindex()
        second = m.reindex()
        assert first["ok"] and second["ok"], (first, second)
        assert first["docs"] == second["docs"] == 2, (first, second)
        assert len(m.search_hybrid("显卡", limit=10)) == 2
        m.close()


def t_old_db_gets_indexed():
    """老库升级上来：facts 里有东西、mem_fts 是空的 → 打开时自动补索引。

    不补的话，用户会发现"升级完就搜不到以前记的东西了"，
    而原因只是索引没建。
    """
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "m.db"
        m = Memory(db)
        m.remember("显卡", "RX 9070 XT")
        m.conn.execute("DELETE FROM mem_fts")     # 模拟老库：正文有、索引空
        m.conn.commit()
        m.close()

        m2 = Memory(db)
        hits = m2.search_hybrid("显卡")
        assert hits, "老库打开后没补索引"
        m2.close()


def t_cleanup_removes_from_index():
    """清理掉的记忆不能还留在索引里 —— 否则"忘了"只是界面上的忘。"""
    with tempfile.TemporaryDirectory() as tmp:
        m = _mem(tmp)
        m.remember("显卡", "RX 9070 XT", retention="3h")
        # 把时间往前拨，让它过期
        old = (datetime.now() - timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%S")
        m.conn.execute("UPDATE facts SET updated_at=?, created_at=?", (old, old))
        m.conn.commit()
        rep = m.cleanup(forgotten_dir=Path(tmp) / "forgotten")
        assert rep["deleted"] == 1, rep
        assert m.search_hybrid("显卡") == [], "清理后还能搜到"
        m.close()


def t_no_fts_still_works():
    """FTS5 不可用时检索要退化成"向量 + 覆盖率"，而不是"搜不到"。

    直接把 fts_ok 关掉来模拟 —— 这比找一个没编 FTS5 的 SQLite 现实得多。
    """
    with tempfile.TemporaryDirectory() as tmp:
        m = _mem(tmp)
        m.remember("显卡", "RX 9070 XT")
        m.fts_ok = False
        m._rev += 1
        m._cache = None
        hits = m.search_hybrid("显卡")
        assert hits and hits[0]["id"] == "fact:显卡", hits
        m.close()


def t_fts_special_words_safe():
    """记忆内容里含 and/or/not 这类 FTS5 关键字时不能炸。

    不加引号的 MATCH 会把这些当运算符，然后整条语句语法错误 ——
    表现是"某些记忆一存进去，搜索就全挂"，而且很难想到是内容引起的。
    """
    with tempfile.TemporaryDirectory() as tmp:
        m = _mem(tmp)
        m.remember("note", "not and or 都是布尔运算符")
        hits = m.search_hybrid("布尔运算符")
        assert hits, "含关键字的记忆让检索挂了"
        m.close()


def t_empty_query_returns_empty():
    with tempfile.TemporaryDirectory() as tmp:
        m = _mem(tmp)
        m.remember("显卡", "RX 9070 XT")
        assert m.search_hybrid("") == []
        assert m.search_hybrid("   ") == []
        m.close()


def t_no_facts_no_crash():
    with tempfile.TemporaryDirectory() as tmp:
        m = _mem(tmp)
        assert m.search_hybrid("随便什么") == []
        m.close()


def t_vector_space_idf():
    """只在一条文档里出现的词，idf 必须为正 —— 否则那个词等于不存在。"""
    vs = VectorSpace()
    vs.add("a", ["显卡", "显"])
    vs.add("b", ["内存", "内"])
    vs.finalize()
    v = vs.query_vec(["显卡"])
    assert v and v["显卡"] > 0, v


def t_alias_does_not_over_expand():
    """别名不能把"显示器"当成"显卡"。

    "显卡"有个别名"显示卡"，按二元组展开是 显示/示卡，而"显示器"里正好有"显示"。
    如果别名只要求**一个**二元组命中，问显卡就会把显示器捞出来 ——
    这类误召回最难被发现，因为结果"看起来还挺相关"。
    """
    docs = [
        {"id": "fact:显卡", "kind": "fact", "key": "显卡",
         "text": "显卡=我的显卡是 RX 9070 XT", "ts": "", "pinned": 0,
         "weight_override": None, "mention_count": 1},
        {"id": "fact:显示器", "kind": "fact", "key": "显示器",
         "text": "显示器=27 寸 4K", "ts": "", "pinned": 0,
         "weight_override": None, "mention_count": 1},
    ]
    ids = [h.doc_id for h in Retriever(docs).search("显卡")]
    assert "fact:显示器" not in ids, ids
    # 但真的问显示器时，它必须出来
    assert Retriever(docs).search("显示器")[0].doc_id == "fact:显示器"


def t_bm25_alone_is_not_evidence():
    """FTS 说"命中"但一个词都对不上、语义也不像 → 必须出局。

    FTS 的 MATCH 里带了别名展开，所以候选集里会有"只沾了别名碎片"的文档，
    而且它们能拿到真实的 bm25 分。光靠这 0.35 的权重就能把不相干的东西
    挤进结果 —— 那不是"弱相关"，是"根本不相干"。
    """
    docs = _docs()
    r = Retriever(docs)
    # 伪造一个"只有 bm25、没有覆盖率、没有语义"的候选
    hits = r.search("内存", bm25={"note:1": 5.0})
    assert all(h.doc_id != "note:1" for h in hits), [h.doc_id for h in hits]


def t_long_query_keeps_partial_match():
    """长句里只对上一部分，也要能进结果。

    闸门不能矫枉过正：问"我的显卡是什么"时，一条只提到"显卡"的笔记
    覆盖率只有 1/6，但它是相关的。用"覆盖率做乘数"就会把它清零。

    这里带上 bm25 —— 真实链路里 FTS 总会给一个分。**没有 FTS 时这条路会粗一些**
    （覆盖率 1/6 的长句可能掉到阈值以下），那是降级路径的已知代价，
    比"为了降级路径好看而放宽闸门、把不相干的东西放进来"划算。
    """
    r = Retriever(_docs())
    ids = [h.doc_id for h in r.search("我的显卡是什么", bm25={"note:1": 1.2})]
    assert "note:1" in ids, ids
    assert ids[0] == "fact:显卡", ids


def t_stats_shape():
    r = Retriever(_docs())
    s = r.stats()
    assert s["docs"] == 4 and s["vocab"] > 0, s


if __name__ == "__main__":
    print("C1 · 混合检索\n")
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
