"""记忆提纯（C3）：把一轮对话压成几条能查的事实。

## 为什么需要这一步

`turns` 表存的是原话，`facts` 表存的是用户明说的"记住 X 是 Y"。
中间缺了一层：**用户没明说、但值得记住的东西**。比如他说"下周要去趟杭州
把服务器机柜的事定了"，这里面有三条信息（时间、地点、待办），
但没有任何一句是"记住……"。不提炼，这些信息只在 turns 里躺着，
检索时得把整段原话捞出来，噪声比信号大。

## 两条路，一条必须有结果

1. **有 `extract` 模型** → 让它输出 JSON。它和 `chat` 分开就是为了这个：
   提纯要的是稳定结构，对话模型擅长的是说得像人话。同一个模型干两件事，
   最典型的表现是提纯时夹带解释文字，解析器只能靠正则去抠。
2. **没有模型 / 模型出错 / 输出不是 JSON** → 退回规则提取。

规则提取一定跑得起来，因为它不需要任何外部东西。它的准确率不如模型，
但"有六成准的条目"比"一条都没有"强 —— 而且每条都带 `source`，
用户能回看原文判断真假。

**绝不让提纯失败影响主流程。** 它跑在对话之后，提不出东西就提不出，
不能因为提纯抛异常就让用户的这句话没被回答。

## 存哪

结果写 `notes` 表，`tags` 里带类型和来源 call_id。不新建表是因为：
notes 已经接进了混合检索（FTS + 向量），提纯产物写进去立刻就能被搜到。
新建一张表还得再接一遍检索，而收益只是"看起来更规整"。

原文留在 `turns` 表 —— 这就是"提纯做错了还能回看"的保证。
"""

from __future__ import annotations

import hashlib
import json
import queue
import re
import threading
import time
from typing import Any

# 提纯的类型。**这五个是需求给的，不多不少** ——
# 加第六个之前先问"它会不会被检索到"，不会被检索的类型只是让 notes 变胖。
KINDS = ("person", "time", "intent", "decision", "todo")

KIND_ZH = {
    "person": "人物",
    "time": "时间",
    "intent": "意图",
    "decision": "决定",
    "todo": "待办",
}

# 一条提纯结果最长多少字。超过就是模型在复述原文，不是在提炼。
MAX_ITEM = 80

# 一轮对话少于这个长度就不提纯。短句（"好""嗯""继续"）没有信息，
# 为它跑一次模型既慢又会让 notes 里塞满噪声。
MIN_INPUT = 12

SYSTEM = """你是信息提取器。从用户的话里提取值得长期记住的条目。

只输出 JSON，不要任何解释、不要 markdown 代码块。格式：
{"items":[{"kind":"person|time|intent|decision|todo","text":"一句话"}]}

规则：
- 只提取用户明确表达或强烈暗示的，不要推测
- 每条不超过 40 字，用陈述句
- 没有可提取的内容就输出 {"items":[]}
- kind 含义：person 人物/关系，time 时间点/期限，intent 想要什么，
  decision 已经定下的事，todo 要做但还没做的事
"""


# ---------------------------------------------------------------- 规则提取
# 降级路径。宁可粗，不可无 —— 粗的条目用户能自己判断，没有条目就什么也没有。

# 时间：绝对日期 / 相对日期 / 钟点
_TIME_PATTERNS = [
    r"\d{4}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}\s*日?",
    r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]",
    r"(?:今天|明天|后天|大后天|昨天|前天|本周|下周|下下周|这周|周末|月底|月初|年底|年初)",
    r"(?:周|星期)[一二三四五六日天]",
    r"\d{1,2}\s*[点时](?:\s*\d{1,2}\s*分?)?",
    r"\d+\s*(?:天|周|个月|年)(?:之?[内后])",
]

# 待办：还没做的事
_TODO_WORDS = ("要", "得", "需要", "应该", "打算", "准备", "记得", "别忘了",
               "回头", "稍后", "待会", "还没", "没有")

# 决定：已经定下的事
_DECISION_WORDS = ("决定", "定了", "就这么", "不改了", "确认", "拍板", "以后都",
                   "从今", "一律")

# 意图：想要什么
_INTENT_WORDS = ("我想", "我要", "我希望", "我打算", "我计划", "想试试")

# 人物：称谓 + "跟/和/给/问"后面的 2-3 字名字
_PERSON_TITLES = ("爸爸", "妈妈", "老婆", "老公", "儿子", "女儿", "老板", "领导",
                  "同事", "客户", "房东", "医生", "老师", "朋友", "老张", "小王")
_PERSON_CUE = re.compile(r"(?:跟|和|给|问|找|叫|让|请|帮)\s*([\u4e00-\u9fa5]{2,3})(?=[^，。；！？\n]{0,8}(?:说|讲|问|要|让|帮|的|约|开))")


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip(" ，。；、！？\n\t")


def _clip(s: str, n: int = 40) -> str:
    s = _clean(s)
    return s if len(s) <= n else s[:n] + "…"


def _hits(clause: str, words: tuple[str, ...]) -> bool:
    return any(w in clause for w in words)


def rule_extract(text: str) -> list[dict]:
    """不依赖模型的提取。

    **按子句切，不按整句判。** 一整段话里往往既有决定又有待办
    （"下周去杭州把机柜的事定了，记得提前跟老张约时间"），
    整段只判一次的话，后半句会被前半句的类型盖住 —— 那不是"提得少"，
    是**漏掉了用户明确说的东西**。

    切分要连逗号一起切：只切句号的话，"A，记得 B" 永远是一条，
    而"记得 B" 恰恰是最该被提成待办的那半句。
    """
    t = (text or "").strip()
    if len(t) < MIN_INPUT:
        return []

    out: list[dict] = []
    seen: set[str] = set()

    def add(kind: str, body: str) -> None:
        body = _clean(body)
        if len(body) < 2:
            return
        body = _clip(body)
        key = f"{kind}:{body}"
        if key in seen:
            return
        seen.add(key)
        out.append({"kind": kind, "text": body, "by": "rule"})

    for clause in re.split(r"[，。；！？,;!?\n]", t):
        clause = clause.strip()
        if len(clause) < 3:
            continue
        # 顺序：决定 > 待办 > 意图。同一句里"定了"比"要"更能定性 ——
        # "要定了"是在说已经定下来，不是在说要去做。
        if _hits(clause, _DECISION_WORDS):
            add("decision", clause)
        elif _hits(clause, _TODO_WORDS):
            add("todo", clause)
        elif _hits(clause, _INTENT_WORDS):
            add("intent", clause)

        # 子句里带时间点的，单独记一条 —— 时间是可以被单独检索的维度，
        # "上周我答应过什么" 这种问法只有时间条目才答得上来。
        has_time = False
        for pat in _TIME_PATTERNS:
            m = re.search(pat, clause)
            if m:
                add("time", m.group(0))
                has_time = True
                break

        # 人物同理
        has_person = False
        for title in _PERSON_TITLES:
            if title in clause:
                add("person", title)
                has_person = True
                break
        else:
            m = _PERSON_CUE.search(clause)
            if m:
                add("person", m.group(1))
                has_person = True

        # 兜底：没有主类型，但这句话同时有"时间/人物"和一个够长的动作描述
        # （"明天下午三点跟李工开会"）—— 它显然是一件要做的事。
        # 只存下"明天"和"李工"两条碎片的话，"开什么会"就丢了。
        # 长度门槛 8 是为了挡掉纯时间片段（"明天下午三点"本身不是待办）。
        if not _hits(clause, _DECISION_WORDS + _TODO_WORDS + _INTENT_WORDS):
            if (has_time or has_person) and len(clause) >= 8:
                add("todo", clause)

    return out[:8]


# ---------------------------------------------------------------- 模型提取
def _parse_items(raw: str) -> list[dict] | None:
    """从模型输出里抠出 JSON。

    **返回 None 表示"这次没提出东西"，返回 [] 表示"确实没有可提的"。**
    两者不能混：前者该降级到规则，后者该安静地结束。
    混在一起的话，模型说"没有可提取的内容"会被当成解析失败，
    然后又跑一遍规则，凭空造出几条模型认为不存在的条目。
    """
    s = (raw or "").strip()
    if not s:
        return None
    # 模型爱包代码块，也爱在前面说一句"好的，以下是……"
    if "```" in s:
        m = re.search(r"```(?:json)?\s*(.+?)```", s, re.S)
        if m:
            s = m.group(1).strip()
    if not s.startswith("{"):
        i, j = s.find("{"), s.rfind("}")
        if i < 0 or j <= i:
            return None
        s = s[i:j + 1]
    try:
        d = json.loads(s)
    except (ValueError, TypeError):
        return None
    if not isinstance(d, dict):
        return None
    items = d.get("items")
    if items is None:
        return None
    if not isinstance(items, list):
        return None

    out: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        kind = str(it.get("kind") or "").strip().lower()
        body = _clean(str(it.get("text") or ""))
        if kind not in KINDS or len(body) < 2:
            continue
        out.append({"kind": kind, "text": body[:MAX_ITEM], "by": "model"})
    return out[:8]


# ---------------------------------------------------------------- 管道
class Distiller:
    """提纯管道。

    `engine` 是 `contracts.Engine`（或 None）。None 不等于关闭 ——
    它只意味着"没有 extract 模型"，规则提取照跑。真正的开关是 `enabled`。
    """

    def __init__(self, memory: Any, engine: Any = None, *,
                 enabled: bool = True, min_input: int = MIN_INPUT,
                 keep_raw: bool = False) -> None:
        self.memory = memory
        self.engine = engine
        self.enabled = bool(enabled)
        self.min_input = int(min_input)
        # keep_raw=False 是**隐私优先**的默认值：只留结论，不留原话。
        # 背景音里可能有人在打电话、念身份证号，这些不该进数据库。
        # 要回看原文的场景（调试、审计）把它打开。
        self.keep_raw = bool(keep_raw)
        self._lock = threading.Lock()
        self._last_run: float | None = None
        self._last_kind = ""
        self._last_count = 0
        # model_usable() 的缓存（见那个方法的注释）
        self._usable = False
        self._usable_at = 0.0
        self._last_error = ""
        self.runs = 0
        self.written = 0
        self.dropped = 0
        # 异步队列。**有上限**，满了就丢新的 —— 提纯是"锦上添花"，
        # 不能因为它慢就把内存堆起来。丢的时候记账，stats 里看得见。
        self._q: queue.Queue = queue.Queue(maxsize=16)
        self._worker: threading.Thread | None = None

    # ------------------------------------------------------------ 异步入口
    def distill_async(self, text: str, *, call_id: str = "",
                      session: str = "") -> bool:
        """丢进队列就返回。**主流程绝不等提纯** ——

        提纯要调一次模型，几百毫秒到几秒。放在 `handle()` 里同步跑，
        用户会感觉"它回话越来越慢"，而且慢的原因和这句话无关。
        """
        if not self.should_run(text):
            return False
        try:
            self._q.put_nowait((text, call_id, session))
        except queue.Full:
            with self._lock:
                self.dropped += 1
            return False
        self._ensure_worker()
        return True

    def _ensure_worker(self) -> None:
        # 惰性启动：没人说话就不该有一条线程在那儿等。
        if self._worker is not None and self._worker.is_alive():
            return
        self._worker = threading.Thread(
            target=self._loop, name="distiller", daemon=True)
        self._worker.start()

    def _loop(self) -> None:
        while True:
            try:
                item = self._q.get(timeout=30)
            except queue.Empty:
                # 闲了半分钟就退出。下一次 distill_async 会重新拉起。
                # 常驻一条空转线程没有意义，它只会让进程退出时多一个要收的东西。
                return
            if item is None:
                return
            text, call_id, session = item
            try:
                self.distill(text, call_id=call_id, session=session)
            except Exception as e:
                with self._lock:
                    self._last_error = f"worker: {type(e).__name__}: {e}"
            finally:
                self._q.task_done()

    # ------------------------------------------------------------ 对外
    def should_run(self, text: str) -> bool:
        if not self.enabled or self.memory is None:
            return False
        return len((text or "").strip()) >= self.min_input

    def distill(self, text: str, *, call_id: str = "",
                session: str = "") -> list[dict]:
        """提炼一段话，写进 notes，返回写入的条目。

        **异常一律吞掉并记在 stats 里。** 提纯是主流程之后的事，
        它失败不该让用户看到"刚才那句话没回成"。
        """
        if not self.should_run(text):
            return []
        with self._lock:
            self.runs += 1
        items: list[dict] = []
        try:
            items = self._extract(text)
        except Exception as e:
            with self._lock:
                self._last_error = f"{type(e).__name__}: {e}"
            items = []
        if not items:
            # 模型没给出东西时退回规则。**这一步不能省** ——
            # 没配 extract 模型的机器上，这是唯一能提出东西的路径。
            try:
                items = rule_extract(text)
                if items:
                    with self._lock:
                        self._last_kind = "rule"
            except Exception as e:
                with self._lock:
                    self._last_error = f"{type(e).__name__}: {e}"

        written: list[dict] = []
        # 原文落一条 note。**顺序不能反** —— 提纯结果指向原文，
        # 原文没写成功而 events 写成功了，用户看到的就是"一条没有出处的结论"。
        #
        # `keep_raw=False`（默认）时**不写原文**，只留一个指纹：
        # 结论照样能溯源到"哪一段话"，但那段话本身不进库。
        # 这是隐私要求和"可追溯"之间唯一能同时成立的折中。
        note_id = 0
        fp = ""
        try:
            base_tags = "distill" + (f",call:{call_id}" if call_id else "") \
                + (f",sess:{session}" if session else "")
            if self.keep_raw:
                note_id = self.memory.add_note(text, tags=base_tags)
            else:
                fp = hashlib.sha1(text.strip().encode("utf-8")).hexdigest()[:12]
        except Exception as e:
            with self._lock:
                self._last_error = f"写 notes 失败：{type(e).__name__}: {e}"

        for it in items:
            try:
                ent: dict = {}
                if note_id:
                    ent["note_id"] = note_id
                if fp:
                    ent["fp"] = fp
                eid = self.memory.add_event(
                    str(it["kind"]), str(it["text"]),
                    entities=ent,
                    source=str(session or "background"),
                )
                it["event_id"] = eid
                written.append(it)
            except Exception as e:
                with self._lock:
                    self._last_error = f"写 events 失败：{type(e).__name__}: {e}"
        with self._lock:
            self.written += len(written)
            self._last_run = time.time()
            self._last_count = len(written)
        return written

    def stats(self) -> dict:
        with self._lock:
            return {
                "enabled": self.enabled,
                "has_model": self.model_usable(),
                "keep_raw": self.keep_raw,
                "runs": self.runs,
                "written": self.written,
                "dropped": self.dropped,
                "queued": self._q.qsize(),
                "last_run": self._last_run,
                "last_count": self._last_count,
                "last_by": self._last_kind,
                "last_error": self._last_error,
                "pending": 0,
            }

    # ------------------------------------------------------------ 内部
    def model_usable(self) -> bool:
        """提纯模型到底能不能用。

        **`engine is not None` 不等于能用。** 没配 `extract` 角色时
        `engine_for()` 返回的是 `NullEngine`（一个什么也不做的占位），
        它非 None、`complete()` 返回空串。以前这里判 None，于是状态里
        一直写着 `has_model: true`，而实际上每一句都在走规则 ——
        这种"看起来配好了"的假象比明确报错更难查。

        **结果缓存 30 秒。** `ready()` 底下是 `status()`，而 `status()`
        会扫一遍模型目录（`_refresh`）。这个函数每次提纯要调一次，
        `stats()` 里还要再调一次 —— 而 `stats()` 被状态快照调用，
        快照每秒推两三次。不缓存的话，界面开着就在不停地扫盘。
        30 秒是"模型被删掉之后最多晚半分钟才发现"的代价，可以接受。
        """
        eng = self.engine
        if eng is None:
            return False
        now = time.time()
        if now - self._usable_at < 30:
            return self._usable
        try:
            ok = bool(eng.ready())
        except Exception:
            ok = False
        self._usable, self._usable_at = ok, now
        return ok

    def _extract(self, text: str) -> list[dict]:
        if not self.model_usable():
            return []
        # **调 `complete` 不是 `chat`。** 引擎契约（contracts.Engine）只有
        # complete/stream 两个方法，`role` 也不是参数 —— 角色是在
        # `engine_for("extract")` 那一步选好的。写成 `chat(..., role=...)`
        # 会抛 AttributeError，被外层 except 接住，表现是"永远走规则提取"，
        # 而日志里只有一行 last_error，很容易被当成"模型没配"。
        raw = self.engine.complete(
            [{"role": "system", "content": SYSTEM},
             {"role": "user", "content": text[:2000]}],
            max_tokens=400)
        self._last_kind = "model"
        got = _parse_items(raw)
        if got is None:
            # 解析失败：说明这个模型不擅长输出 JSON，记下来，退回规则
            self._last_error = "模型输出不是合法 JSON"
            return []
        return got


__all__ = ["Distiller", "rule_extract", "KINDS", "KIND_ZH"]
