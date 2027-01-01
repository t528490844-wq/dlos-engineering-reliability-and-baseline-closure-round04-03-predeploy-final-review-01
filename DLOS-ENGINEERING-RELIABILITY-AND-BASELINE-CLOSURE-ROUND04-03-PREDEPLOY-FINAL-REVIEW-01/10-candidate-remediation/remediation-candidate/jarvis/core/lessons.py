"""编排经验记忆（CA-07）—— 独立表，v0.24 只建不写。

**它记的不是"用户说过什么"，是"系统自己踩过什么坑"。**

    用户记忆（facts / notes / events）  我的显卡是 RX 9070 XT
    编排经验（agent_lessons）           路由把"查一下磁盘"派给了网页搜索

两件事的读者不同、生命周期不同、隐私等级也不同：用户记忆是"关于你"，
编排经验是"关于我"。混在一张表里会同时坏掉两件事 —— 用户翻记忆时
看到一堆"路由误判"的条目，而编排器按用户偏好去排序自己的教训。

**为什么单独一个库文件，而不是 memory.db 里多一张表。**
同一张库里多一张表，隔离靠的是"清理代码别碰它"（`MEMORY_TABLES` 常量）。
那是约定，不是结构。SU-06 给审计定的规矩就是"最可靠的保证是清理代码
根本不知道它的存在" —— 编排经验同理：清理程序连这个文件都打不开。
代价是多一个连接、多一个文件要备份，这个代价换一条结构保证，值。

**为什么现在建表不写入。**
表形状是最难改的东西。等编排器真的要写"这条路由又错了"时才发现没有地方放，
那时要么塞进 facts（key 存模式、value 存细节，于是按 agent 和按命中次数
都查不了），要么新建表 + 迁移 + 改检索。现在建是零成本：空表不占空间，
不参与任何查询，也没有任何代码路径会读它。

**字段的语义，现在定死：**

    agent          哪个环节学到的：router / coder / vision / planner / ...
    pattern        失败模式或有效策略，一句话。**要能被检索**，所以别写成
                   "那次那个问题" —— 三个月后自己都看不懂
    context        JSON，当时的输入特征（用户原话、候选动作、参数）
    hit_count      这条教训应验过几次。编排器每次命中 +1，用来决定要不要
                   继续拿它当依据
    last_hit_at    最后一次应验时间。**和 hit_count 一起看**：一条命中 20 次
                   但最后一次在半年前的教训，权重该降了
    importance     初始 1.0，可升可降。自动降权就是改它 —— 不删。
                   **教训不该被删掉**：一条"这条规则偶尔失效"的记录，
                   比"什么都没有"有用得多
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_lessons (
    id           TEXT PRIMARY KEY,
    agent        TEXT NOT NULL,
    pattern      TEXT NOT NULL,
    context      TEXT,
    hit_count    INTEGER NOT NULL DEFAULT 1,
    last_hit_at  TEXT,
    importance   REAL NOT NULL DEFAULT 1.0,
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_lessons_agent ON agent_lessons(agent);
CREATE INDEX IF NOT EXISTS idx_lessons_importance ON agent_lessons(importance);
"""


class LessonStore:
    """编排经验库。**v0.24 只有建表和计数，没有任何写入方法。**

    不提供 `add()` / `bump()` 是刻意的：接口一旦存在，就会有人先接上再说，
    而"接上"意味着要定"什么时候算命中""降权降到多少算够" —— 那些是编排器
    的语义，不是存储层该替它决定的。等 F 阶段的编排器真的需要时，
    写方法跟着它的使用方式一起长出来，比现在凭空设计一个形状靠谱。
    """

    def __init__(self, db_path: str | Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def stats(self) -> dict:
        """给 /api/state 用。空库返回 0 条，说明"表已就绪、还没有数据"。"""
        with self._lock:
            total = self.conn.execute(
                "SELECT COUNT(*) FROM agent_lessons").fetchone()[0]
            by_agent = {r["agent"]: r["n"] for r in self.conn.execute(
                "SELECT agent, COUNT(*) AS n FROM agent_lessons GROUP BY agent")}
        return {"lessons": total, "by_agent": by_agent}

    def close(self) -> None:
        with self._lock:
            self.conn.close()


__all__ = ["LessonStore", "SCHEMA"]
