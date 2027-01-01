"""本地记忆层：SQLite 单文件，随时可备份、可导出、可带走。

刻意不用向量库。理由：
1. 起步阶段事实型记忆（"我的常用目录是 X"）比语义检索重要得多；
2. 关键词检索是确定性的，能解释为什么它记得这件事 —— 向量检索给不出这个；
3. 零依赖，数据就是一个 .db 文件，天然满足"绝对归属"。

v0.9 加了保留档位与权重（SU-05 / SU-11），三条设计原则：

**一、手动压过自动。** 排序是 `置顶 > 手动权重 > 提及次数 > 更新时间`。
手动降权的条目，就算被提了一百次也排在自动条目后面 —— 用户说"别再提这个了"，
系统不能因为"它经常出现"就把话盖过去。

**二、删之前先留底。** 清理前把被删条目导出到 `data/forgotten/`，留 7 天。
"忘记"如果是不可逆的，用户就不敢让系统记东西。

**三、用户亲手写的不自动删。** 自动提取的记忆可以被清理规则处理，
`source='user'` 的不参与去重 —— 那是人明确要求记住的。
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from .retrieval import Retriever, alias_map, expand, index_tokens, query_tokens

# 保留档位 → 秒。SU-11 规定的七档。
RETENTION = {
    "1y": 365 * 86400,
    "6m": 182 * 86400,
    "1q": 91 * 86400,
    "1m": 30 * 86400,
    "1w": 7 * 86400,
    "3d": 3 * 86400,
    "3h": 3 * 3600,
}
RETENTION_ORDER = ("3h", "3d", "1w", "1m", "1q", "6m", "1y")

# 清理只允许碰这两张表。审计在另一个文件里，这条常量是给测试和后来者看的：
# SU-06 要求审计不参与记忆清理，最可靠的保证是"清理代码根本不知道审计的存在"。
#
# **events 故意还没加进来**（v0.24）：表已建但没有任何写入方，加进来只是让
# 清理程序去扫一张空表。等 C3 提纯管道开始写入时，**必须把它加进来** ——
# 否则这张表既不参与保留档位、也不参与去重，会无声地一直长。
MEMORY_TABLES = ("facts", "notes")

SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
    key             TEXT PRIMARY KEY,
    value           TEXT NOT NULL,
    confidence      REAL NOT NULL DEFAULT 1.0,
    source          TEXT NOT NULL DEFAULT 'user',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    mention_count   INTEGER NOT NULL DEFAULT 1,
    pinned          INTEGER NOT NULL DEFAULT 0,
    weight_override REAL,
    retention       TEXT NOT NULL DEFAULT '1y'
);

CREATE TABLE IF NOT EXISTS notes (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    text    TEXT NOT NULL,
    tags    TEXT NOT NULL DEFAULT '',
    retention TEXT NOT NULL DEFAULT '1m'
);

CREATE TABLE IF NOT EXISTS turns (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    session TEXT NOT NULL,
    role    TEXT NOT NULL,
    content TEXT NOT NULL,
    meta    TEXT NOT NULL DEFAULT '',
    -- 这一轮对话属于哪一次调用（需求 item 1）。空 = 不是一次执行
    -- （寒暄、记忆指令、模型兜底回答都没有 call_id）。
    -- 有它才能回答"用户说的这句话，对应的是哪一次执行" —— 只靠时间戳
    -- 猜的话，同一秒里的两条记录永远分不清。
    call_id TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_notes_ts ON notes(ts);
CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session);

-- 结构化事件（v0.24 建表，**不写入**）。
--
-- 为什么现在建：记忆分四层，其中"事件 / 生活日志"这一层现在只有 notes
-- （自由文本，一个 INTEGER 主键 + 一段 text）。提纯管道（C3）一旦开始写，
-- 输出必然是"带时间、人物、意图、决定、待办"的结构化东西。那时候才发现
-- 没有表，只有两条路：塞进 facts（key 存摘要、value 存详情，于是按时间
-- 和按人物都查不了，只能 LIKE 全文），或者新建表 + 迁移 + 改检索。
-- 现在建是零成本 —— 空表不占空间，不参与任何查询。
--
-- 为什么和 notes 并存而不是替换：notes 是"用户随手记的一句话"，
-- events 是"从对话里提取出来的一件事"。前者是原文，后者是结论。
-- 提纯做错时用户还能回看原文，这比"提纯结果就是唯一记录"安全得多。
--
-- retention 给了 NOT NULL DEFAULT '1m'（原始 DDL 是可空的）。改这一处
-- 的理由：清理逻辑要拿它和档位比，NULL 会让每个读它的地方都得判空，
-- 而漏判一次就是"这条记忆永不清理"。
CREATE TABLE IF NOT EXISTS events (
    id              TEXT PRIMARY KEY,
    ts              TEXT NOT NULL,              -- 事件发生时间（不是记录时间）
    type            TEXT NOT NULL,              -- person/time/intent/decision/todo/other
    entities        TEXT,                       -- JSON: {person:[], place:[], item:[]}
    summary         TEXT NOT NULL,
    source          TEXT NOT NULL,              -- active/background
    confidence      REAL,
    mention_count   INTEGER NOT NULL DEFAULT 1,
    pinned          INTEGER NOT NULL DEFAULT 0,
    weight_override REAL,
    retention       TEXT NOT NULL DEFAULT '1m',
    created_at      TEXT NOT NULL,
    deleted_at      TEXT                        -- 软删：提纯可能提错，硬删就没证据了
);

CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(type);
"""

# 检索索引（C1）。**单独一张表，不挂在 facts 上** ——
# 它存的是"分好词"的文本，和原文不是一回事：中文被切成了重叠二元组
# （见 retrieval.index_tokens），原文要给人看，分词结果只给 FTS5 用。
# doc_id 形如 "fact:city" / "note:12"，两类记忆共用一张索引表。
#
# **单独建、失败也不影响主流程**：FTS5 是 SQLite 的编译选项，绝大多数发行版
# 带，但"绝大多数"不是"一定"。没有它的时候检索退化成"向量 + 覆盖率"，
# 只是少一点稀有词加权 —— 不该让整个记忆库打不开。
FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS mem_fts USING fts5(
    doc_id UNINDEXED,
    tokens,
    tokenize='unicode61'
);
"""

_TS_FMT = "%Y-%m-%dT%H:%M:%S"


def _now() -> str:
    return time.strftime(_TS_FMT, time.localtime())


def _parse(ts: str) -> datetime | None:
    try:
        return datetime.strptime(ts, _TS_FMT)
    except (ValueError, TypeError):
        return None


class Memory:
    def __init__(self, db_path: str | Path, *, default_retention: str = "1m",
                 manual_retention: str = "1y", retrieval: dict | None = None):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        # 每个线程一条自己的 SQLite 连接。HTTP 服务是多线程的（/api/history、
        # /api/state、WS 事件线程同时读写），所有线程共用一条 check_same_thread=False
        # 的连接会撞出 `sqlite3.InterfaceError: bad parameter or other API misuse`——
        # 表现为页面偶尔拿不到历史、WS 被掐断。连接按线程懒建，互不干扰；
        # 写冲突由 SQLite 的 busy_timeout 兜住。
        self._tl = threading.local()
        self._conns: list[sqlite3.Connection] = []
        self._conn_lock = threading.Lock()
        self._shared = str(self.path) == ":memory:"
        self._shared_conn = sqlite3.connect(self.path, check_same_thread=False) \
            if self._shared else None
        if self._shared_conn is not None:
            self._shared_conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        # FTS5 可用性在这里定下来，之后所有写入都先问 self.fts_ok。
        self.fts_ok = False
        try:
            self.conn.executescript(FTS_SCHEMA)
            self.fts_ok = True
        except sqlite3.Error as e:
            # 只留一行日志。这不是"错误"，是"这台机器的 SQLite 没编 FTS5"，
            # 检索仍然可用，只是粗一点。
            print(f"  [提示] 没有 FTS5（{e}），检索退化为向量 + 覆盖率")
        self._migrate()
        self.conn.commit()
        self.default_retention = default_retention if default_retention in RETENTION else "1m"
        self.manual_retention = manual_retention if manual_retention in RETENTION else "1y"

        # 检索参数。放在 config 的 [memory.retrieval] 里，改权重不用改代码。
        rc = dict(retrieval or {})
        self.retrieval_cfg = {
            "half_life_days": float(rc.get("half_life_days", 180)),
            "decay_floor": float(rc.get("decay_floor", 0.5)),
            "w_kw": float(rc.get("w_kw", 0.55)),
            "w_sem": float(rc.get("w_sem", 0.45)),
            "min_rel": float(rc.get("min_rel", 0.10)),
            "synonyms": rc.get("synonyms") or {},
        }
        # 索引缓存：_rev 一变就重建。每次查询都重新分词几百条记忆是浪费，
        # 但缓存错了更糟 —— 所以版本号只增不减，任何写操作都 +1。
        self._rev = 0
        self._cache: tuple[int, tuple[str, ...], object] | None = None

        if self.fts_ok:
            self._ensure_index()

    @property
    def conn(self) -> sqlite3.Connection:
        """当前线程的连接（懒建）。`:memory:` 库只能共用一条。"""
        if self._shared_conn is not None:
            return self._shared_conn
        c = getattr(self._tl, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, check_same_thread=False, timeout=10.0)
            c.row_factory = sqlite3.Row
            try:
                c.execute("PRAGMA busy_timeout=8000")
            except sqlite3.Error:
                pass
            self._tl.conn = c
            with self._conn_lock:
                self._conns.append(c)
        return c

    def _migrate(self) -> None:
        """老库补列。不加 NOT NULL 默认值的列一律带默认值，避免旧数据卡住。"""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(turns)")}
        if "meta" not in cols:
            self.conn.execute("ALTER TABLE turns ADD COLUMN meta TEXT NOT NULL DEFAULT ''")
        if "call_id" not in cols:
            self.conn.execute("ALTER TABLE turns ADD COLUMN call_id TEXT NOT NULL DEFAULT ''")

        fcols = {r["name"] for r in self.conn.execute("PRAGMA table_info(facts)")}
        for name, ddl in (
            ("mention_count", "INTEGER NOT NULL DEFAULT 1"),
            ("pinned", "INTEGER NOT NULL DEFAULT 0"),
            ("weight_override", "REAL"),
            ("retention", "TEXT NOT NULL DEFAULT '1y'"),
        ):
            if name not in fcols:
                self.conn.execute(f"ALTER TABLE facts ADD COLUMN {name} {ddl}")

        ncols = {r["name"] for r in self.conn.execute("PRAGMA table_info(notes)")}
        if "retention" not in ncols:
            self.conn.execute("ALTER TABLE notes ADD COLUMN retention TEXT NOT NULL DEFAULT '1m'")

    # ------------------------------------------------------------ 检索索引
    def _ensure_index(self) -> None:
        """索引是空库、正文不是 → 重建。

        老版本升级上来时走这条路：`mem_fts` 是新表，建出来是空的，
        而 facts 里已经有几十条记忆。不补这一步，用户会发现"升级完就搜不到
        以前记的东西了"，而原因只是索引没建。
        """
        try:
            n_fts = self.conn.execute("SELECT COUNT(*) FROM mem_fts").fetchone()[0]
            n_body = (self.conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
                      + self.conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0])
        except sqlite3.Error:
            self.fts_ok = False
            return
        if n_fts == 0 and n_body:
            self.reindex()

    def _index_doc(self, doc_id: str, text: str) -> None:
        """把一条记忆写进索引。**失败不影响写入** ——
        索引是可以重建的派生数据，正文才是事实。为了一份派生数据
        让"记住这件事"失败，是把主次搞反了。
        """
        if not self.fts_ok:
            return
        toks = index_tokens(text)
        try:
            self.conn.execute("DELETE FROM mem_fts WHERE doc_id=?", (doc_id,))
            if toks:
                self.conn.execute("INSERT INTO mem_fts(doc_id, tokens) VALUES(?,?)",
                                  (doc_id, " ".join(toks)))
        except sqlite3.Error:
            pass

    def _drop_doc(self, doc_id: str) -> None:
        if not self.fts_ok:
            return
        try:
            self.conn.execute("DELETE FROM mem_fts WHERE doc_id=?", (doc_id,))
        except sqlite3.Error:
            pass

    def reindex(self) -> dict:
        """全量重建索引。幂等，可以随时调。"""
        if not self.fts_ok:
            return {"ok": False, "reason": "没有 FTS5"}
        with self._lock:
            try:
                self.conn.execute("DELETE FROM mem_fts")
            except sqlite3.Error as e:
                return {"ok": False, "reason": str(e)}
            n = 0
            for r in self.conn.execute("SELECT key, value FROM facts").fetchall():
                self._index_doc(f"fact:{r['key']}", f"{r['key']} {r['value']}")
                n += 1
            for r in self.conn.execute("SELECT id, text, tags FROM notes").fetchall():
                self._index_doc(f"note:{r['id']}", f"{r['text']} {r['tags']}")
                n += 1
            self.conn.commit()
            self._rev += 1
            self._cache = None
            return {"ok": True, "docs": n}

    # ---------------------------------------------------------------- facts
    def remember(self, key: str, value: str, source: str = "user",
                 confidence: float = 1.0, retention: str | None = None) -> None:
        """记一条事实。同一个 key 再记一次 = 又提到了一次（mention_count +1）。

        提及次数是权重的主来源（SU-05）—— 所以"重复记同一件事"不是覆盖，
        而是加权。这也是唯一一处把"重复"当正面信号的地方。
        """
        ts = _now()
        ret = retention if retention in RETENTION else (
            self.manual_retention if source == "user" else self.default_retention
        )
        self.conn.execute(
            """INSERT INTO facts(key, value, confidence, source, created_at, updated_at,
                                 mention_count, retention)
               VALUES(?,?,?,?,?,?,1,?)
               ON CONFLICT(key) DO UPDATE SET
                 value=excluded.value, confidence=excluded.confidence,
                 source=excluded.source, updated_at=excluded.updated_at,
                 mention_count=facts.mention_count + 1""",
            (key.strip(), value.strip(), confidence, source, ts, ts, ret),
        )
        # 索引和正文在同一个 commit 里落地：分开提交的话，中间崩一次
        # 就会出现"记得住但搜不到"，而那种不一致没有任何自愈机制。
        self._index_doc(f"fact:{key.strip()}", f"{key.strip()} {value.strip()}")
        self.conn.commit()
        self._rev += 1
        self._cache = None

    def recall(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM facts WHERE key=?", (key.strip(),)).fetchone()
        return row["value"] if row else None

    def forget(self, key: str) -> bool:
        cur = self.conn.execute("DELETE FROM facts WHERE key=?", (key.strip(),))
        self._drop_doc(f"fact:{key.strip()}")
        self.conn.commit()
        self._rev += 1
        self._cache = None
        return cur.rowcount > 0

    # ------------------------------------------------------------ 权重与档位
    def pin(self, key: str, on: bool = True) -> bool:
        """置顶 / 取消置顶。置顶优先于一切自动权重。"""
        cur = self.conn.execute(
            "UPDATE facts SET pinned=? WHERE key=?", (1 if on else 0, key.strip())
        )
        self.conn.commit()
        self._rev += 1
        self._cache = None
        return cur.rowcount > 0

    def set_weight(self, key: str, weight: float | None) -> bool:
        """手动权重，范围 [-1, 1]，None = 恢复自动。

        自动条目视作 0，所以传 -1 一定能把它压到所有自动条目之下；
        传正数能提上去，但压不过置顶。手动值完全接管，不与提及次数混算 ——
        混算的话"我把它降权了"这个意图会被提及次数稀释掉。
        """
        if weight is not None:
            weight = max(-1.0, min(1.0, float(weight)))
        cur = self.conn.execute(
            "UPDATE facts SET weight_override=? WHERE key=?", (weight, key.strip())
        )
        self.conn.commit()
        self._rev += 1
        self._cache = None
        return cur.rowcount > 0

    def set_retention(self, key: str, tier: str) -> bool:
        if tier not in RETENTION:
            raise ValueError(f"未知档位 {tier}，可选 {RETENTION_ORDER}")
        cur = self.conn.execute(
            "UPDATE facts SET retention=? WHERE key=?", (tier, key.strip())
        )
        self.conn.commit()
        return cur.rowcount > 0

    def ranked_facts(self, limit: int = 50) -> list[dict]:
        """按权重排序取事实。

        顺序：置顶 > 手动权重 > 提及次数 > 更新时间。
        这就是 SU-05 那句"手动操作优先于自动权重"的落地形式。
        """
        rows = self.conn.execute(
            """SELECT key, value, confidence, source, updated_at, created_at,
                      mention_count, pinned, weight_override, retention
               FROM facts
               ORDER BY pinned DESC,
                        COALESCE(weight_override, 0) DESC,
                        mention_count DESC,
                        updated_at DESC
               LIMIT ?""",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def search(self, query: str, limit: int = 10) -> list[dict]:
        q = f"%{query.strip()}%"
        rows = self.conn.execute(
            """SELECT key, value, source, updated_at, mention_count, pinned
               FROM facts WHERE key LIKE ? OR value LIKE ?
               ORDER BY pinned DESC, mention_count DESC, updated_at DESC LIMIT ?""",
            (q, q, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def all_facts(self) -> list[dict]:
        rows = self.conn.execute(
            """SELECT key, value, confidence, source, updated_at, created_at,
                      mention_count, pinned, weight_override, retention
               FROM facts ORDER BY key"""
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ 关联
    def fact_links(self, limit: int = 260, min_w: float = 0.16) -> list[dict]:
        """两两记忆之间的关联度，给星海画连线用。

        **没有嵌入模型也能算关联** —— 本地跑不了 embedding，硬要"语义相似"
        就只能编。这里用两个信号，都是可解释的：

        1. **字面重合**：key+value 的 2-gram 集合做 Jaccard。
           "显卡 = AMD 7900XTX" 和 "显卡驱动 = 装最新版" 会连起来，
           因为都含"显卡"。
        2. **事件共现**：同一条 events 记录里出现过的两条记忆。
           这是真正"发生过的事"给的证据，权重给得比字面重合高。

        返回 [{a, b, w, why}]，按 w 降序取前 limit 条。
        星海只画这些线 —— 全连就是蜘蛛网，比不连更难看。
        """
        rows = self.conn.execute("SELECT key, value FROM facts").fetchall()
        if len(rows) < 2:
            return []
        items = [(str(r["key"]), f"{r['key']} {r['value']}") for r in rows]

        def grams(s: str) -> set[str]:
            # 中文没有空格，按字符 2-gram 切；英文单词也顺带被切碎，
            # 但这里只求"有没有共同片段"，不求语言学正确
            s = "".join(ch for ch in s.lower() if ch.isalnum())
            if len(s) < 2:
                return {s} if s else set()
            return {s[i:i + 2] for i in range(len(s) - 1)}

        gs = [grams(t) for _, t in items]

        # ---- 事件共现：一条事件里提到过的记忆，两两记一笔
        co: dict[tuple[int, int], int] = {}
        try:
            evs = self.conn.execute(
                "SELECT summary, entities FROM events WHERE deleted_at IS NULL"
            ).fetchall()
        except Exception:
            evs = []
        for ev in evs:
            blob = f"{ev['summary'] or ''} {ev['entities'] or ''}".lower()
            if not blob.strip():
                continue
            hit = [i for i, (k, _) in enumerate(items)
                   if k and k.lower() in blob]
            for x in range(len(hit)):
                for y in range(x + 1, len(hit)):
                    pair = (hit[x], hit[y])
                    co[pair] = co.get(pair, 0) + 1

        out: list[dict] = []
        n = len(items)
        for i in range(n):
            for j in range(i + 1, n):
                inter = len(gs[i] & gs[j])
                if not inter:
                    # 字面完全不沾，但同一条事件里出现过 —— 也算关联
                    c = co.get((i, j), 0)
                    if not c:
                        continue
                    out.append({"a": items[i][0], "b": items[j][0],
                                "w": min(1.0, 0.30 + 0.1 * c), "why": "event"})
                    continue
                uni = len(gs[i] | gs[j]) or 1
                w = 0.55 * (inter / uni)
                why = "text"
                c = co.get((i, j), 0)
                if c:
                    # 共现是强证据：字面只有一点点像、但确实一起出现过，
                    # 也值得连一条线
                    w += 0.30 + 0.10 * min(c, 3)
                    why = "both"
                if w < min_w:
                    continue
                out.append({"a": items[i][0], "b": items[j][0],
                            "w": round(min(1.0, w), 3), "why": why})

        out.sort(key=lambda x: -x["w"])
        return out[:limit]

    # ------------------------------------------------------------ 混合检索
    def search_hybrid(self, query: str, limit: int = 10, *,
                      kinds: tuple[str, ...] = ("fact", "note")) -> list[dict]:
        """C1：关键词 + 向量 + 权重 + 时间衰减，返回带解释的排序结果。

        `search()` 是 LIKE 子串匹配，保留给"我就要按字面找"的场合
        （界面上的搜索框、CLI 的 /recall）。两条路并存不冲突：
        LIKE 精确但不会排序，混合检索会排序但可能带出相关项。
        """
        kinds = tuple(kinds)
        # 缓存命中就别再查库：`_retrieval_docs` 会把全部记忆读出来、
        # 逐条建 dict，2000 条要花二十几毫秒 —— 而这句话每轮对话要问两次。
        # 索引本来就是全量的，没必要每次重建一遍再丢掉。
        c = self._cache
        if c is not None and c[0] == self._rev and c[1] == kinds:
            r = c[2]
        else:
            docs = self._retrieval_docs(kinds)
            if not docs:
                return []
            r = self._retriever(docs, kinds)
        bm = self._fts_bm25(query)
        return [h.as_dict() for h in r.search(query, limit=limit, bm25=bm)]

    def _retrieval_docs(self, kinds: tuple[str, ...]) -> list[dict]:
        docs: list[dict] = []
        if "fact" in kinds:
            for r in self.conn.execute(
                """SELECT key, value, updated_at, mention_count, pinned,
                          weight_override, source, confidence, retention
                   FROM facts"""
            ):
                docs.append({
                    "id": f"fact:{r['key']}", "kind": "fact", "key": r["key"],
                    "text": f"{r['key']}={r['value']}", "ts": r["updated_at"],
                    "pinned": r["pinned"], "weight_override": r["weight_override"],
                    "mention_count": r["mention_count"],
                    "raw": {"value": r["value"], "source": r["source"],
                            "confidence": r["confidence"], "retention": r["retention"]},
                })
        if "note" in kinds:
            for r in self.conn.execute(
                "SELECT id, ts, text, tags, retention FROM notes"
            ):
                docs.append({
                    "id": f"note:{r['id']}", "kind": "note", "key": str(r["id"]),
                    "text": f"{r['text']} {r['tags']}".strip(), "ts": r["ts"],
                    "pinned": 0, "weight_override": None, "mention_count": 1,
                    "raw": {"text": r["text"], "tags": r["tags"],
                            "retention": r["retention"]},
                })
        return docs

    def _retriever(self, docs: list[dict], kinds: tuple[str, ...]):
        """按 (版本号, kinds) 缓存。

        **两个都不能漏。** 只按条数缓存，改一条事实会拿到旧索引
        （表现为"我改了它还记得老的"）；只按版本号缓存，
        先查 fact 再查 fact+note 会拿到只有 fact 的那份索引
        （表现为"笔记搜不出来"，而且换个顺序又好了）。
        """
        c = self._cache
        if c is not None and c[0] == self._rev and c[1] == kinds:
            return c[2]
        cfg = self.retrieval_cfg
        r = Retriever(
            docs, synonyms=cfg["synonyms"],
            half_life_days=cfg["half_life_days"], decay_floor=cfg["decay_floor"],
            w_kw=cfg["w_kw"], w_sem=cfg["w_sem"], min_rel=cfg["min_rel"],
        )
        self._cache = (self._rev, kinds, r)
        return r

    def _fts_bm25(self, query: str) -> dict[str, float]:
        """FTS5 的原始 bm25，按 doc_id 返回（已取反，越大越相关）。

        查不到 / 没有 FTS5 都返回空 dict —— 调用方会退化成
        "向量 + 内存里数覆盖率"，不是"搜不到东西"。
        """
        if not self.fts_ok:
            return {}
        toks = expand(query_tokens(query), alias_map(self.retrieval_cfg["synonyms"]))
        if not toks:
            return {}
        # 每个 token 加引号：FTS5 的 and/or/not/NEAR 是关键字，
        # 不加引号时一条包含 "not" 的记忆会让整条 MATCH 语法出错。
        match = " OR ".join(f'"{t}"' for t in toks)
        try:
            rows = self.conn.execute(
                "SELECT doc_id, bm25(mem_fts) AS s FROM mem_fts WHERE mem_fts MATCH ?",
                (match,),
            ).fetchall()
        except sqlite3.Error:
            return {}
        return {r["doc_id"]: -float(r["s"]) for r in rows}

    # ---------------------------------------------------------------- events
    def add_event(self, type_: str, summary: str, *, ts: str = "",
                  entities: dict | None = None, source: str = "background",
                  confidence: float | None = None,
                  retention: str | None = None) -> str:
        """写一条结构化事件，返回它的 id。

        ## 为什么不是 add_note 的别名

        `notes` 存的是**原话**，`events` 存的是**结论**。两者是父子关系：
        一条 "明天三点跟张总开会，记得带报表" 会变成一条 note（原文）
        加三条 events（时间 / 人物+意图 / 待办）。提纯提错了，用户还能
        回看原文；如果只留 events，错的那次就永久污染了记忆。

        ## 去重靠 mention_count，不靠唯一索引

        同一件事被反复提到（"开会" 说了三次）不该变成三条记录 ——
        那会让检索结果里全是同一条的复读。所以先按 (type, summary)
        找一条**未删除**的，找到就把 `mention_count` 加一并更新 ts
        （"最近一次提到"才是它该有的时间）。加唯一索引做不到这件事：
        软删过的行还占着唯一键，用户删掉一条之后就再也记不回来了。

        ## id 为什么是文本

        表定义里 `id TEXT PRIMARY KEY`。用 `ev_<时间戳>_<随机>` 而不是
        自增整数：提纯可能并发跑（语音背景 + 对话结束各一条线程），
        自增键在 SQLite 里没问题，但将来要同步到别的设备时，
        两个设备的自增号会撞。文本 id 现在多花几字节，省掉以后一次迁移。
        """
        t = str(type_ or "other").strip() or "other"
        s = (summary or "").strip()
        if not s:
            raise ValueError("事件摘要为空")
        when = (ts or _now()).strip()
        ret = retention if retention in RETENTION else self.default_retention
        ents = json.dumps(entities or {}, ensure_ascii=False)

        row = self.conn.execute(
            "SELECT id, mention_count FROM events"
            " WHERE type=? AND summary=? AND deleted_at IS NULL"
            " ORDER BY ts DESC LIMIT 1", (t, s)).fetchone()
        if row:
            self.conn.execute(
                "UPDATE events SET mention_count=mention_count+1, ts=?,"
                " confidence=COALESCE(?, confidence) WHERE id=?",
                (when, confidence, row["id"]))
            self.conn.commit()
            self._rev += 1
            return str(row["id"])

        eid = f"ev_{int(time.time() * 1000):x}_{secrets.token_hex(3)}"
        self.conn.execute(
            "INSERT INTO events(id, ts, type, entities, summary, source,"
            " confidence, retention, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (eid, when, t, ents, s, str(source or "background"),
             confidence, ret, _now()))
        self._index_doc(f"event:{eid}", f"{s} {ents}")
        self.conn.commit()
        self._rev += 1
        self._cache = None
        return eid

    def recent_events(self, limit: int = 20, type_: str = "") -> list[dict]:
        if type_:
            rows = self.conn.execute(
                "SELECT * FROM events WHERE deleted_at IS NULL AND type=?"
                " ORDER BY ts DESC LIMIT ?", (type_, limit)).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM events WHERE deleted_at IS NULL"
                " ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["entities"] = json.loads(d.get("entities") or "{}")
            except (ValueError, TypeError):
                d["entities"] = {}
            out.append(d)
        return out

    def count_events(self) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE deleted_at IS NULL").fetchone()
        return int(row[0]) if row else 0

    # ---------------------------------------------------------------- notes
    def add_note(self, text: str, tags: str = "", retention: str | None = None) -> int:
        ret = retention if retention in RETENTION else self.default_retention
        cur = self.conn.execute(
            "INSERT INTO notes(ts, text, tags, retention) VALUES(?,?,?,?)",
            (_now(), text.strip(), tags.strip(), ret),
        )
        nid = int(cur.lastrowid)
        self._index_doc(f"note:{nid}", f"{text.strip()} {tags.strip()}")
        self.conn.commit()
        self._rev += 1
        self._cache = None
        return nid

    def recent_notes(self, limit: int = 10) -> list[dict]:
        rows = self.conn.execute(
            "SELECT id, ts, text, tags, retention FROM notes ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def count_notes(self, tag: str = "") -> int:
        """notes 条数。`tag` 给定时按子串匹配 tags。

        单独一个方法而不是 `len(recent_notes(9999))`：后者在 notes 上万条时
        会把整表捞进内存再数一遍，而界面每帧快照都要这个数。
        带 tag 的那个是为了回答"提纯到底写进去没有" —— 光看总数分不出
        "用户自己记的"和"提纯提的"。
        """
        if tag:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM notes WHERE tags LIKE ?", (f"%{tag}%",)
            ).fetchone()
        else:
            row = self.conn.execute("SELECT COUNT(*) FROM notes").fetchone()
        return int(row[0]) if row else 0

    # ---------------------------------------------------------------- turns
    def log_turn(self, session: str, role: str, content: str,
                 meta: dict | None = None, *, call_id: str = "") -> None:
        """记一轮对话。

        `call_id` 可选。**只加参数不加逻辑** —— 传了就存，没传就空。
        为什么这层也要它：记忆是"用户说过什么"的账本。事后要回答
        "这次执行之前用户是怎么说的、执行完之后系统说了什么"，
        得能从审计里那一条 call_id 走到这里来。只靠时间戳串，
        同一秒里的两条记录就分不清谁在前。
        """
        self.conn.execute(
            "INSERT INTO turns(ts, session, role, content, meta, call_id)"
            " VALUES(?,?,?,?,?,?)",
            (_now(), session, role, content,
             json.dumps(meta, ensure_ascii=False) if meta else "",
             str(call_id or "")),
        )
        self.conn.commit()

    def by_call(self, call_id: str) -> list[dict]:
        """按 call_id 取这一轮对话的全部记录（用户那句 + 系统那句）。"""
        want = str(call_id or "").strip()
        if not want:
            return []
        rows = self.conn.execute(
            "SELECT ts, session, role, content, meta, call_id FROM turns"
            " WHERE call_id=? ORDER BY id", (want,)
        ).fetchall()
        return [dict(r) for r in rows]

    def recent_turns(self, session: str, limit: int = 8) -> list[dict]:
        rows = self.conn.execute(
            "SELECT ts, role, content, meta, call_id FROM turns"
            " WHERE session=? ORDER BY id DESC LIMIT ?",
            (session, limit),
        ).fetchall()
        return [dict(r) for r in reversed(rows)]

    # ---------------------------------------------------------------- 清理
    def cleanup(self, *, now: datetime | None = None, forgotten_dir: Path | None = None,
                dry_run: bool = False) -> dict:
        """按 SU-11 的三类触发清理记忆。

        ① 超过档位期限
        ② 内容重复（仅 notes，以及非 user 来源的 facts）
        ③ 关联任务已停用 / 无启用痕迹 —— 目前没有任务模型，恒为 0

        会话记录（turns）**不参与**：它的留存规则由 SU-09 定义（主动对话留文字、
        背景聆听只留结构化记忆），等语音链路一起做。这里先不动，避免误删对话历史。

        审计**永远不参与**（SU-06）—— 它在另一个文件里，本函数碰不到。
        """
        now = now or datetime.now()
        expired: list[dict] = []
        duplicates: list[dict] = []

        with self._lock:
            # ① 超期
            for row in self.conn.execute("SELECT * FROM facts").fetchall():
                tier = row["retention"] if row["retention"] in RETENTION else self.default_retention
                base = _parse(row["updated_at"]) or _parse(row["created_at"])
                if base is None:
                    continue
                if now - base > timedelta(seconds=RETENTION[tier]):
                    expired.append({"table": "facts", "key": row["key"],
                                    "value": row["value"], "tier": tier,
                                    "reason": "超过保留档位"})

            for row in self.conn.execute("SELECT * FROM notes").fetchall():
                tier = row["retention"] if row["retention"] in RETENTION else self.default_retention
                base = _parse(row["ts"])
                if base is None:
                    continue
                if now - base > timedelta(seconds=RETENTION[tier]):
                    expired.append({"table": "notes", "id": row["id"],
                                    "value": row["text"], "tier": tier,
                                    "reason": "超过保留档位"})

            # ② 重复：notes 按文本归一化去重，保留最早一条
            seen: dict[str, int] = {}
            for row in self.conn.execute("SELECT id, text FROM notes ORDER BY id ASC"):
                norm = " ".join(row["text"].split()).lower()
                if not norm:
                    continue
                if norm in seen:
                    duplicates.append({"table": "notes", "id": row["id"],
                                       "value": row["text"], "reason": "内容重复"})
                else:
                    seen[norm] = row["id"]

            # ② 重复：facts 同值不同 key，仅当两边都不是用户亲手写时才合并。
            # 用户明确要求记住的条目，不因为"跟别的重复"被删。
            by_value: dict[str, list] = {}
            for row in self.conn.execute(
                "SELECT key, value, source, mention_count, pinned, weight_override FROM facts"
            ):
                norm = " ".join(row["value"].split()).lower()
                if norm:
                    by_value.setdefault(norm, []).append(row)

            for norm, rows in by_value.items():
                if len(rows) < 2:
                    continue
                if all(r["source"] != "user" for r in rows):
                    rows = sorted(rows, key=lambda r: (-r["mention_count"], r["key"]))
                    keep = rows[0]
                    for r in rows[1:]:
                        duplicates.append({"table": "facts", "key": r["key"],
                                           "value": r["value"],
                                           "reason": f"内容重复（并入 {keep['key']}）"})
                        if not dry_run:
                            self.conn.execute(
                                "UPDATE facts SET mention_count = mention_count + ? WHERE key=?",
                                (r["mention_count"], keep["key"]),
                            )

            result = {
                "at": now.strftime(_TS_FMT),
                "expired": expired,
                "duplicate": duplicates,
                "dormant": [],          # ③ 无任务模型，恒空
                "deleted": 0,
                "exported": "",
                "dry_run": dry_run,
            }

            if dry_run or not (expired or duplicates):
                return result

            # 删之前先留底
            if forgotten_dir is not None:
                forgotten_dir.mkdir(parents=True, exist_ok=True)
                out = forgotten_dir / f"forgotten-{now.strftime('%Y%m%d-%H%M%S')}.jsonl"
                with open(out, "w", encoding="utf-8") as f:
                    for item in expired + duplicates:
                        f.write(json.dumps(item, ensure_ascii=False) + "\n")
                result["exported"] = str(out)

            for item in expired + duplicates:
                if item["table"] == "facts":
                    self.conn.execute("DELETE FROM facts WHERE key=?", (item["key"],))
                    self._drop_doc(f"fact:{item['key']}")
                elif item["table"] == "notes":
                    self.conn.execute("DELETE FROM notes WHERE id=?", (item["id"],))
                    self._drop_doc(f"note:{item['id']}")
            self.conn.commit()
            self._rev += 1
            self._cache = None
            result["deleted"] = len(expired) + len(duplicates)
            return result

    # ---------------------------------------------------------------- 导出
    def export_json(self, out_path: str | Path) -> Path:
        payload = {
            "exported_at": _now(),
            "facts": self.all_facts(),
            "notes": self.recent_notes(limit=100000),
        }
        p = Path(out_path)
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return p

    def close(self) -> None:
        if self._shared_conn is not None:
            try:
                self._shared_conn.close()
            except sqlite3.Error:
                pass
        with self._conn_lock:
            conns, self._conns = self._conns, []
        for c in conns:
            try:
                c.close()
            except sqlite3.Error:
                pass
        self._tl.__dict__.pop("conn", None)
