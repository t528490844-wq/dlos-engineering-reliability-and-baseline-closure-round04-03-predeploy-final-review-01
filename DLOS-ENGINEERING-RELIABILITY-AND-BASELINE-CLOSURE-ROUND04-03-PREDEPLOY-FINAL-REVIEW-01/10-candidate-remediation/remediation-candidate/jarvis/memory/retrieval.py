"""混合检索（C1）：关键词 + 向量 + 权重 + 时间衰减。

**要解决的具体问题。**
在这之前，`Brain._context()` 是 `all_facts()[:20]` —— 按 key 的字典序取前 20 条。
于是"我的显卡是 RX 9070 XT"能不能进上下文，取决于它的 key 首字母排第几。
这不是检索，这是抓阄。

**两条路必须都通，而且失败方式不同。**
    只做关键词（FTS5）  专有名词准，但"驱动"搜不到"driver"这种同义说法
    只做向量            同义能沾上，但"RX 9070 XT"这种型号会被拆散、飘
两条都做，再融合。这也是验收那句话的意思：
"搜'显卡'能命中'我的显卡是 RX 9070 XT'"，且语义近义也能中。

**中文分词这件事，FTS5 默认干不了。**
`unicode61` 分词器按空白和标点切，一整句中文会变成**一个** token ——
于是"显卡"永远匹配不上"我的显卡是 RX 9070 XT"。三条路：
    1. 引 jieba          —— 多一个依赖，而且词典要对齐用户的说法
    2. trigram 分词器    —— SQLite 3.34+ 自带，但**查询必须 ≥ 3 字符**，
                            "显卡"两个字直接搜不到，恰好是最常见的中文词长
    3. 索引时把中文切成重叠二元组 —— 零依赖，"显卡"就是一个 token
选 3。代价是索引里多一份单字（为了让单字查询也能走 FTS），
个人记忆这个量级（几百到几千条）完全不心疼。

**向量这一层，用的是字符 n-gram TF-IDF，不是神经嵌入。**
本地没有可用的嵌入模型（模型目录里是 chat/code 的 gguf，不是 bge 这类），
硬编一个假的"语义"比不做更糟。所以这里老实做**子词重合**：
"驱动显卡"和"显卡驱动"算高相似，"显卡"和"GPU"算零相似 ——
后者靠一张**可配置的别名表**兜底（见 `SYNONYMS`）。

接口是按"将来会换掉"设计的：`VectorSpace.similar()` 是唯一读向量的地方，
换成真嵌入模型时只改这一个函数，其余（融合、权重、衰减、解释）全部不动。
这张别名表到时候就可以退休。

**为什么余弦用稀疏字典算，不用 numpy。**
矩阵化余弦要在 N 文档 × V 词表 上开一个稠密矩阵：1000 条记忆 × 3000 词
就是 300 万个数（24MB），而每篇文档实际只有几十个非零。
稀疏倒排表在这 个量级上既快又省，numpy 的优势要到几万条才显出来。
真要换，`_cosine()` 是一个纯函数，换掉它不影响任何调用方。
"""

from __future__ import annotations

import math
import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime

# ------------------------------------------------------------------ 分词

# CJK 基本区 + 扩展 A + 兼容区。不含标点（标点会被当作分隔符）。
_CJK = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_SPAN = re.compile(rf"([{_CJK}]+)|([a-z0-9_]+)")
# 一个"词"内部再切：字母段和数字段分开。
# "rx9070" 和 "RX 9070" 是同一样东西，不切的话它们是两个不相干的 token ——
# 用户写型号带不带空格全凭手感，而搜索不能靠猜。
_WORD_PART = re.compile(r"[a-z]+|[0-9]+")

# 别名表：同一个东西的几种说法。**这不是语义，是人工维护的对照表** ——
# 所以它可以解释（"命中别名：gpu → 显卡"），也可以被配置覆盖。
# 只放"用户真的会说的"那些，不做同义词大全：表越长，误伤越多。
SYNONYMS: dict[str, tuple[str, ...]] = {
    "显卡": ("gpu", "显示卡", "图形卡", "独显"),
    "内存": ("ram", "记忆体"),
    "硬盘": ("磁盘", "ssd", "hdd"),
    "处理器": ("cpu",),
    "目录": ("文件夹", "路径", "folder", "path"),
    "驱动": ("driver",),
    "显示器": ("屏幕", "monitor"),
    "键盘": ("keyboard",),
    "鼠标": ("mouse",),
    "系统": ("os", "windows"),
    "笔记本": ("laptop", "本子"),
    "台式机": ("主机", "desktop"),
}

_TS_FMT = "%Y-%m-%dT%H:%M:%S"


def _norm(text: str) -> str:
    """NFKC 归一 + 小写。

    NFKC 顺手把全角转半角：用户打"ＲＸ９０７０"和"rx9070"应该是同一个东西。
    中文在 NFKC 下不变形（它只做兼容字符的等价折叠）。
    """
    return unicodedata.normalize("NFKC", text or "").lower()


def _spans(text: str):
    """切出 (类型, 片段)。类型只有 cjk / word 两种，其余一律当分隔符。"""
    for m in _SPAN.finditer(_norm(text)):
        if m.group(1):
            yield "cjk", m.group(1)
        else:
            yield "word", m.group(2)


def _word_tokens(w: str) -> list[str]:
    """整词 + 字母/数字分段。

    只切段（"rx9070" → rx, 9070）会丢掉"整词"这个强信号，
    只留整词又会让"RX 9070"搜不到"rx9070"。两个都留，召回和精度各拿一半。
    """
    parts = _WORD_PART.findall(w)
    if len(parts) <= 1:
        return [w]
    return [w] + parts


def index_tokens(text: str) -> list[str]:
    """索引用的 token：中文出**单字 + 重叠二元组**，英文数字出整词 + 分段。

    为什么要单字：查询只有一个字（"卡"）时，二元组表里一个都匹配不上，
    那条路就断了。单字进索引，单字查询才能走 FTS。
    """
    out: list[str] = []
    for kind, s in _spans(text):
        if kind == "cjk":
            out.extend(s)                                  # 单字
            out.extend(s[i:i + 2] for i in range(len(s) - 1))   # 二元组
        else:
            out.extend(_word_tokens(s))
    return list(dict.fromkeys(out))


def query_tokens(text: str) -> list[str]:
    """查询用的 token：中文只出**二元组**（单字串才退回单字）。

    查询侧不出单字，是因为"的""是""了"这类字几乎每篇文档都有，
    放进来等于给每篇文档都加一分，把真正命中的那篇淹掉。
    """
    out: list[str] = []
    for kind, s in _spans(text):
        if kind == "cjk":
            if len(s) == 1:
                out.append(s)
            else:
                out.extend(s[i:i + 2] for i in range(len(s) - 1))
        else:
            out.extend(_word_tokens(s))
    return list(dict.fromkeys(out))


def alias_map(extra: dict | None = None) -> dict[str, tuple[str, ...]]:
    """把 SYNONYMS 展成"任一说法的 → 其余说法"的双向表。

    双向是必须的：用户既可能用中文问（"显卡"），也可能用英文记（"gpu"）。
    单向表只能救一个方向，而方向恰好是猜不准的那一半。
    """
    groups: dict[str, set[str]] = {}
    merged: dict[str, tuple[str, ...]] = dict(SYNONYMS)
    for k, v in (extra or {}).items():
        key = str(k).strip()
        if not key:
            continue
        vals = v if isinstance(v, (list, tuple, set)) else str(v).split(",")
        merged[key] = tuple(str(x).strip() for x in vals if str(x).strip())
    for head, alts in merged.items():
        group = (head,) + tuple(alts)
        for t in group:
            groups.setdefault(_norm(t), set()).update(
                _norm(x) for x in group if _norm(x) != _norm(t)
            )
    return {k: tuple(sorted(v)) for k, v in groups.items()}


def expand(tokens: list[str], aliases: dict[str, tuple[str, ...]]) -> list[str]:
    """按别名表扩词。返回的 token 已经过二次分词（别名可能是中文短语）。"""
    out: list[str] = list(tokens)
    for t in tokens:
        for alt in aliases.get(t, ()):
            # 别名本身可能是个中文词，要按查询侧的规则切成二元组
            out.extend(query_tokens(alt) or [alt])
    return list(dict.fromkeys(out))


# ------------------------------------------------------------------ 打分

def decay_factor(age_days: float, half_life_days: float = 180.0,
                 floor: float = 0.5) -> float:
    """时间衰减：半衰期式，带地板。

    **为什么要有地板。** "我的常用目录是 D:\\Projects" 三年前说的也还是真的。
    纯指数衰减会让老记忆无限趋近 0，于是系统表现得像刚失忆 ——
    用户会说"我不是早就告诉过你吗"，而它确实记着，只是被算成了噪声。
    地板的作用是"旧的会退，但不会退到没有"。

    半衰期默认 180 天：一年前的记忆降到 0.25，被地板托到 0.5。
    换句话说，时间最多让一条记忆降一半分 —— 这个权重刚好能打破平手，
    又不至于盖过内容相关性。
    """
    if half_life_days <= 0:
        return 1.0
    v = 0.5 ** (max(0.0, float(age_days)) / float(half_life_days))
    return max(floor, min(1.0, v))


def weight_factor(pinned: bool, override: float | None,
                  mention_count: int = 1) -> float:
    """用户权重。和 SU-05 的排序口径一致，但**不照搬**。

    `ranked_facts()` 里是硬排序（置顶 > 手动权重 > 提及次数），
    因为那是"给我看看我记住了什么"，用户的手动意图必须绝对优先。

    检索不一样：这里是"回答这句话需要哪条事实"。一条被降权的记忆，
    如果恰好是这句话的答案，压掉它只会让回答变成胡说。
    所以这里把权重做成**有界的乘数**，让它调节排序而不决定排序。

    三档的量级刻意拉开、互不重叠（1.45 / ≤1.40 / ≤1.30），
    这样"置顶 > 手动权重 > 提及次数"在检索里也仍然成立 ——
    否则会出现"提了 100 次自动顶过置顶"这种和 SU-05 直接矛盾的结果。
    """
    if pinned:
        return 1.45
    if override is not None:
        # -1 → 0.55，+1 → 1.40。压得下去，但压不死，也压不过置顶。
        return max(0.55, min(1.40, 1.0 + 0.45 * float(override)))
    n = max(1, int(mention_count or 1))
    # log1p 压一下长尾：提 10 次 ≈ 1.22，提 100 次 ≈ 1.41 —— 封顶 1.30，
    # 保证自动权重永远追不上"用户亲手置顶"。
    return min(1.30, 1.0 + 0.09 * math.log1p(n - 1))


def _sat(bm25_raw: float) -> float:
    """bm25 → 0~1 的饱和值。

    **为什么不能直接归一化到最大值。** bm25 的绝对值随语料变化：
    一个词在 4 篇文档里出现 2 次，bm25 直接是 0（idf 接近 0）。
    如果按"本次结果里的最大值"归一，那唯一命中的一条弱匹配也会变成 1.0，
    于是"只沾了一个常见字"和"整句都对上"得到同样的分数。
    所以用饱和函数：分值再大也只逼近 1，不制造满分。
    """
    s = max(0.0, float(bm25_raw))
    return s / (s + 1.0)


def _cosine(a: dict[str, float], b: dict[str, float]) -> float:
    """稀疏余弦。**换真嵌入模型时只需要改这一个函数。**"""
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    dot = sum(w * b.get(t, 0.0) for t, w in a.items())
    if dot <= 0:
        return 0.0
    na = math.sqrt(sum(w * w for w in a.values()))
    nb = math.sqrt(sum(w * w for w in b.values()))
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / (na * nb)


class VectorSpace:
    """字符 n-gram 的 TF-IDF 向量空间。

    idf 用 `log((N+1)/(df+1)) + 1`：加 1 保证只在一条文档里出现的词
    权重为正（否则 idf=0，那个词等于不存在），而"到处都有的词"趋近 1。
    """

    def __init__(self) -> None:
        self.df: dict[str, int] = {}
        self.vecs: dict[str, dict[str, float]] = {}
        self.n = 0

    def add(self, doc_id: str, tokens: list[str]) -> None:
        if not tokens:
            return
        tf: dict[str, int] = {}
        for t in tokens:
            tf[t] = tf.get(t, 0) + 1
        self.vecs[doc_id] = {t: float(c) for t, c in tf.items()}
        for t in tf:
            self.df[t] = self.df.get(t, 0) + 1
        self.n += 1

    def finalize(self) -> "VectorSpace":
        """把 tf 换成 tf-idf。必须在所有 add() 之后调一次 ——
        df 是全局量，边加边算会让先加的文档用上错的 idf。"""
        for doc_id, tf in self.vecs.items():
            self.vecs[doc_id] = {
                t: c * (math.log((self.n + 1) / (self.df.get(t, 0) + 1)) + 1.0)
                for t, c in tf.items()
            }
        return self

    def query_vec(self, tokens: list[str]) -> dict[str, float]:
        tf: dict[str, int] = {}
        for t in tokens:
            tf[t] = tf.get(t, 0) + 1
        return {
            t: c * (math.log((self.n + 1) / (self.df.get(t, 0) + 1)) + 1.0)
            for t, c in tf.items()
            if t in self.df      # 语料里没有的词直接丢掉，否则余弦会被拉低
        }

    def similar(self, tokens: list[str]) -> dict[str, float]:
        q = self.query_vec(tokens)
        if not q:
            return {}
        return {d: _cosine(q, v) for d, v in self.vecs.items()}


# ------------------------------------------------------------------ 结果

@dataclass
class Hit:
    """一条命中。**带 why，因为"为什么它记得这个"本身是需求。**"""

    doc_id: str
    kind: str                 # fact / note
    key: str
    text: str
    score: float
    kw: float
    sem: float
    weight: float
    decay: float
    coverage: float
    matched: list[str] = field(default_factory=list)
    alias_hits: list[str] = field(default_factory=list)
    raw: dict = field(default_factory=dict)

    @property
    def why(self) -> str:
        bits = []
        if self.matched:
            bits.append("命中 " + "、".join(self.matched[:4]))
        if self.alias_hits:
            bits.append("别名 " + "、".join(self.alias_hits[:3]))
        if self.sem > 0.05:
            bits.append(f"相似 {self.sem:.2f}")
        if abs(self.weight - 1.0) > 0.02:
            bits.append(f"权重 ×{self.weight:.2f}")
        if self.decay < 0.98:
            bits.append(f"衰减 ×{self.decay:.2f}")
        return " · ".join(bits) or "综合排序"

    def as_dict(self) -> dict:
        return {
            "id": self.doc_id, "kind": self.kind, "key": self.key,
            "text": self.text, "score": round(self.score, 4),
            "kw": round(self.kw, 4), "sem": round(self.sem, 4),
            "weight": round(self.weight, 3), "decay": round(self.decay, 3),
            "coverage": round(self.coverage, 3),
            "matched": list(self.matched), "alias": list(self.alias_hits),
            "why": self.why, "raw": dict(self.raw),
        }


# ------------------------------------------------------------------ 检索器

class Retriever:
    """把若干条记忆建成索引，然后按一句话检索。

    刻意不碰数据库：`docs` 是一组普通 dict，所以这个类可以脱离 SQLite
    单测（`test_retrieval.py` 就是这么做的），也可以将来换存储而不改打分。
    """

    def __init__(self, docs: list[dict], *, synonyms: dict | None = None,
                 half_life_days: float = 180.0, decay_floor: float = 0.5,
                 w_kw: float = 0.55, w_sem: float = 0.45,
                 min_rel: float = 0.10, now: float | None = None):
        self.docs: dict[str, dict] = {}
        self.tokens: dict[str, list[str]] = {}
        self.aliases = alias_map(synonyms)
        self.half_life = float(half_life_days)
        self.floor = float(decay_floor)
        self.w_kw = float(w_kw)
        self.w_sem = float(w_sem)
        self.min_rel = float(min_rel)
        self.now = now if now is not None else time.time()

        vs = VectorSpace()
        for d in docs:
            doc_id = str(d.get("id") or "")
            if not doc_id:
                continue
            text = str(d.get("text") or "")
            toks = index_tokens(text)
            if not toks:
                continue
            self.docs[doc_id] = d
            self.tokens[doc_id] = toks
            vs.add(doc_id, toks)
        self.vs = vs.finalize()

    # -------------------------------------------------------------- 查询
    def search(self, query: str, limit: int = 10, *,
               bm25: dict[str, float] | None = None) -> list[Hit]:
        """bm25 是外部（SQLite FTS5）算好的原始分，可选。

        没有它也能跑 —— 覆盖率会退化成"内存里数一遍"，只是没有 bm25 的
        稀有词加权。这样 FTS 不可用的库（老 SQLite / 建表失败）不会变成
        "搜不出东西"，只会变成"搜得粗一点"。
        """
        q_tokens = query_tokens(query)
        if not q_tokens:
            return []
        # 每个查询词一组"可接受的写法"：自己 + 别名。
        # **覆盖率按组算，不按 token 算** —— 别名是"另一种说法"，不是"额外的要求"。
        # 按 token 算的话，给"显卡"挂上 5 个别名，命中时覆盖率会变成 1/6，
        # 明明对上了反而被摊薄成 0.17 分。
        #
        # 别名还要**整词**匹配（它的全部二元组都在文档里才算），不能命中一个
        # 二元组就算。否则"显卡"的别名"显示卡"会展开成 显示/示卡，
        # 而"显示器"里正好有"显示" —— 于是问显卡把显示器也捞出来。
        groups: list[tuple[str, list[tuple[str, ...]]]] = []
        for t in q_tokens:
            alts: list[tuple[str, ...]] = []
            for alt in self.aliases.get(t, ()):
                toks_of_alt = tuple(query_tokens(alt) or [alt])
                if toks_of_alt and toks_of_alt not in alts:
                    alts.append(toks_of_alt)
            groups.append((t, alts))
        # 向量这一层只吃"原词 + 单词型别名"。
        # 多词别名（"显示卡" → 显示/示卡）不进来：余弦是词袋，它分不清
        # "显示 示卡 都在" 和 "只有显示" —— 于是问"显卡"时"显示器"会因为
        # 共享一个"显示"被算成相似。多词别名交给覆盖率那条路（整词包含判定），
        # 那里能精确表达"这一整个说法出现过"。
        sem_tokens = list(dict.fromkeys(
            [t for t, _ in groups]
            + [a[0] for _, alts in groups for a in alts if len(a) == 1]
        ))

        sem = self.vs.similar(sem_tokens)
        # 候选集：FTS 给的全集 ∪ 向量相似度 > 0 的
        cand = set(bm25 or {}) | {d for d, s in sem.items() if s > 0.01}
        if not cand:
            return []

        hits: list[Hit] = []
        for doc_id in cand:
            doc = self.docs.get(doc_id)
            if doc is None:
                continue
            toks = set(self.tokens.get(doc_id, ()))
            satisfied = 0
            matched: list[str] = []
            alias_hits: list[str] = []
            for orig, alts in groups:
                if orig in toks:
                    satisfied += 1
                    matched.append(orig)
                    continue
                alt = next((a for a in alts if all(x in toks for x in a)), ())
                if alt:
                    satisfied += 1
                    # 记成 "gpu→显卡"：只说"命中了"没法解释为什么，
                    # 而"为什么它记得这个"本身就是这个功能的一半价值。
                    alias_hits.append(f"{orig}→{' '.join(alt)}")
            coverage = satisfied / len(groups)
            # **这里刻意不给 FTS 任何"信任补偿"。**
            # 曾经写过一句"FTS 说命中了但内存里数不到 → 覆盖率给 0.5"，
            # 本意是防索引与正文不同步。结果是：FTS 的 MATCH 里带了别名展开，
            # 问"显卡"时"显示器"会因别名"显示卡"的"显示"二字被选成候选，
            # 于是它白拿 0.5 覆盖率、稳稳排进结果里。
            # 索引是正文派生出来的，不同步就重建；为了一个假想的不同步，
            # 换一个真实存在的误召回，不划算。
            b = _sat((bm25 or {}).get(doc_id, 0.0))
            kw = 0.65 * coverage + 0.35 * b
            s = sem.get(doc_id, 0.0)
            # **相关性闸门：必须有"词面对上"或"语义够像"其中之一。**
            # 只有 bm25 是不能当证据的 —— FTS 的 MATCH 里带了别名展开，
            # 问"显卡"时"显示器"会因别名"显示卡"里的"显示"被选成候选，
            # 拿到一个真实的 bm25 分（1.2），然后光靠这 0.35 的权重
            # 就能挤进结果。它不是"弱相关"，它是"根本不相干"。
            if coverage <= 0 and s < 0.25:
                continue
            rel = self.w_kw * kw + self.w_sem * s
            if rel < self.min_rel:
                continue

            w = weight_factor(bool(doc.get("pinned")),
                              doc.get("weight_override"),
                              int(doc.get("mention_count") or 1))
            dec = decay_factor(self._age_days(doc), self.half_life, self.floor)
            hits.append(Hit(
                doc_id=doc_id, kind=str(doc.get("kind") or "fact"),
                key=str(doc.get("key") or ""), text=str(doc.get("text") or ""),
                score=rel * w * dec, kw=kw, sem=s, weight=w, decay=dec,
                coverage=coverage,
                matched=matched, alias_hits=alias_hits,
                raw=doc.get("raw") or {},
            ))

        hits.sort(key=lambda h: (-h.score, h.doc_id))
        return hits[:max(1, int(limit))]

    def _age_days(self, doc: dict) -> float:
        ts = str(doc.get("ts") or "")
        try:
            t = datetime.strptime(ts, _TS_FMT).timestamp()
        except (ValueError, TypeError):
            return 0.0
        return max(0.0, (self.now - t) / 86400.0)

    # -------------------------------------------------------------- 诊断
    def stats(self) -> dict:
        return {"docs": len(self.docs), "vocab": len(self.vs.df),
                "aliases": len(self.aliases)}


__all__ = [
    "Retriever", "Hit", "VectorSpace", "SYNONYMS",
    "index_tokens", "query_tokens", "alias_map", "expand",
    "decay_factor", "weight_factor",
]
