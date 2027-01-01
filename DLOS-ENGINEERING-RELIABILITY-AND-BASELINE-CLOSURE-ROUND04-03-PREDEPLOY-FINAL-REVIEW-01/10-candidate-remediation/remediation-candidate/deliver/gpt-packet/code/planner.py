"""规划层：把一句话拆成多个任务（C 阶段的规划侧）。

执行侧（`core/orchestrator.py`）已经能跑串行 DAG 了，但**没有任何东西会
生成它** —— `Brain` 永远只下发一个动作。这个文件补的就是那一段。

**三层，按顺序，前面成了就不走后一层：**

    1. 拆句（纯规则）    "列出 D 盘，然后写到 x.txt" → 两个子句 → 各走规则
    2. 模型规划          拆不出来时问模型，要它给 1–6 步
    3. 退回单步          规划失败就交回 Router，行为和以前完全一样

**为什么拆句放在模型前面。** 带"然后/接着/最后"的句子，用户已经把边界
说清楚了，不需要模型猜。规则拆得开就用规则拆 —— 确定性、零算力、
而且失败时能说清"是第几个子句没认出来"。

**为什么校验这么狠。** 一个 5 步计划里错一步，用户看到的是"前四步都成了、
第五步炸了"，而前四步已经动过他的文件。所以：

    - 动作名必须在 REGISTRY 里（模型编名字很常见）
    - 参数必须过 `validate_args`（**提交前**淘汰，不是执行时才发现）
    - 依赖只能指向**更早**的步骤（环因此在结构上不可能出现）
    - 步骤数有上限（6）—— 模型很愿意给 20 步，而每一步都是真实的系统操作
    - **任何一步不合法 → 整个计划作废**，不做"能跑几步跑几步"

最后那条最容易引起争议。半个计划比没有计划更危险：用户以为归档完了，
实际只移了一半文件，而且他不知道从哪一步开始不对。

**不可逆标记由代码判定，不由模型声明。** 模型说"这步不可逆"可能是错的，
说"这步安全"更可能是错的。这里直接看 `ActionSpec.risk == destructive`——
技能的声明是技能作者写死的，比模型的自我评估可靠。

**不猜路径。** 参数里的路径必须能在用户原话里找到痕迹（`_traceable`）。
模型很擅长补全一个"看起来合理"的路径（`C:\\Users\\你\\Downloads`），
而猜错的路径要么不存在（白跑一趟），要么存在但不是用户的（动了别人的文件）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from ..actions import REGISTRY, validate_args
from ..actions import ActionError
from ..core.policy import Risk
from .jsonx import extract_json
from .router import Plan, rule_route, intent_supported, tool_doc

# 一步计划能有多长。6 不是拍脑袋：一个计划要人从头看到尾并点头，
# 超过 6 行就没人真的在看了，而"没看就点确定"比"没有计划"更糟。
MAX_STEPS = 6

# 拆句用的连接词。**刻意只收这几个**：
#   - "再"单独出现太容易误伤（再次、再见、再试一次），只收"然后再"
#   - "并且/同时"表示并列，先后关系不明确，但仍然值得拆开
#   - 顿号不拆：那是并列的参数，不是并列的步骤
_SPLIT = re.compile(r"(?:，|,)?\s*(?:然后|接着|之后|随后|最后|并且|同时)\s*")


@dataclass(frozen=True)
class Step:
    """计划里的一步。**和 TaskSpec 不是一回事** —— 这一步还没有 id，
    依赖用下标表示，因为它还没被建成任务。"""

    skill: str
    args: dict
    # 依赖**更早**步骤的下标。0 起。
    depends_on: tuple[int, ...] = ()
    # 由代码按技能声明的风险判定，不采信模型的说法。
    irreversible: bool = False
    why: str = ""

    def as_dict(self) -> dict:
        return {
            "skill": self.skill,
            "args": dict(self.args),
            "depends_on": list(self.depends_on),
            "irreversible": self.irreversible,
            "why": self.why,
        }


@dataclass
class PlanSet:
    """一次规划的结果。名字带 Set 是为了和 router.Plan（单步）区分开。"""

    steps: list[Step] = field(default_factory=list)
    source: str = ""          # rule / llm / none
    note: str = ""
    call_id: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.steps)

    @property
    def multi(self) -> bool:
        """是不是"多步"。单步计划等价于一次普通动作，走老路更省事。"""
        return len(self.steps) > 1

    @property
    def level(self) -> int:
        """计划级档位。有一步不可逆 → 3。"""
        return 3 if any(s.irreversible for s in self.steps) else 2

    def as_dict(self) -> dict:
        return {
            "steps": [s.as_dict() for s in self.steps],
            "source": self.source,
            "note": self.note,
            "call_id": self.call_id,
            "level": self.level,
        }


def _irreversible(skill: str) -> bool:
    spec = REGISTRY.get(skill)
    return bool(spec is not None and spec.risk == Risk.DESTRUCTIVE)


def _traceable(value: str, text: str) -> bool:
    """这个参数值在用户原话里找得到依据吗？

    **只对路径和命令这类"猜错了会出事"的参数用。** 内容、模式、数量之类
    本来就可以由模型补全（用户说"写个 hello"，内容当然是 hello）。

    三种算找到依据：
        1. 原值出现在原话里（忽略大小写和斜杠方向）
        2. **盘符根**：`C:\\` ← 用户说的是"C 盘"。这是规则层自己的写法，
           不认它会把一条完全正常的计划判成"猜路径"
        3. **末段**：`D:\\a\\b\\报告.docx` ← 原话里出现了"报告.docx"
    """
    v = value.strip().strip('"\'')
    if not v:
        return True
    norm = lambda s: s.replace("/", "\\").lower()
    if norm(v) in norm(text):
        return True

    m = re.fullmatch(r"([A-Za-z]):(?:\\+)?", v)
    if m:
        letter = m.group(1).lower()
        return bool(re.search(rf"{letter}\s*盘|{letter}:", text, re.I))

    base = re.split(r"[\\/]", v.rstrip("\\/"))[-1]
    return bool(base) and base.lower() in text.lower()


# ------------------------------------------------------------------ 1. 拆句

def split_clauses(text: str) -> list[str]:
    """按连接词切成子句。切不出来就返回空列表（**不是返回原文**）。

    返回原文会让调用方误以为"拆成功了，只有一句"，于是拿着整句去走规则，
    又把复合指令当成单步。返回空 = 明确表示"这条句子没有可拆的边界"。
    """
    parts = [p.strip() for p in _SPLIT.split(text or "")]
    parts = [p for p in parts if p]
    return parts if len(parts) >= 2 else []


def plan_by_rules(text: str) -> PlanSet:
    """把复合句按连接词切开，每个子句走一遍规则。

    **任何一个子句认不出来就整体放弃**，交给模型。理由：规则拆出来的
    计划是可解释的，而"两个子句认出一个"的计划是不可解释的 ——
    用户会以为后半句被理解了，实际没有。
    """
    clauses = split_clauses(text)
    if not clauses:
        return PlanSet(source="rule", note="没有可拆的边界")

    steps: list[Step] = []
    for i, clause in enumerate(clauses):
        p: Plan | None = rule_route(clause)
        if p is None or not p.ok or p.note:
            return PlanSet(source="rule",
                           note=f"第 {i + 1} 句没认出来：{clause}")
        steps.append(Step(skill=p.action, args=dict(p.args),
                          depends_on=(i - 1,) if i else (),
                          irreversible=_irreversible(p.action),
                          why=clause))
    if len(steps) > MAX_STEPS:
        return PlanSet(source="rule", note=f"拆出 {len(steps)} 步，超过上限")
    return PlanSet(steps=steps, source="rule")


# ------------------------------------------------------------------ 2. 模型

_PROMPT = (
    "你是一个严格的任务规划器。把用户的一句话拆成 1 到 {max} 个可执行步骤。\n"
    '只输出 JSON，格式：{{"steps":[{{"skill":"动作名","args":{{}},"depends_on":[0],'
    '"why":"一句话说明这一步在做什么"}}]}}\n'
    "规则：\n"
    "- skill 只能从下面的动作清单里选，**不能发明动作名**\n"
    "- depends_on 里只能出现**更早**步骤的序号（从 0 开始），不能引用自己或后面的步骤\n"
    "- 参数必须能在用户的话里找到依据；找不到依据就留空，**不要编造路径或文件名**\n"
    "- 如果一句话只需要一个动作，就只输出一步\n"
    "- 如果没有动作能完成，输出 {{\"steps\":[]}}\n"
    "不要输出解释，不要输出 markdown。\n\n"
    "可用动作：\n{doc}"
)


def _parse_steps(raw: object, text: str) -> tuple[list[Step], str]:
    """把模型吐的东西变成步骤。返回 (steps, 拒绝理由)。

    **返回空列表时理由必须能说出口** —— 这条路径上失败的原因（编了动作名、
    参数不合法、依赖指错）恰恰是调 prompt 时最需要知道的东西。
    """
    if not isinstance(raw, dict):
        return [], "模型输出不是 JSON 对象"
    items = raw.get("steps")
    if not isinstance(items, list):
        return [], "模型输出里没有 steps 数组"
    if not items:
        return [], "模型判断没有可用动作"
    if len(items) > MAX_STEPS:
        return [], f"模型给了 {len(items)} 步，超过上限 {MAX_STEPS}"

    out: list[Step] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            return [], f"第 {i + 1} 步不是对象"
        skill = str(item.get("skill") or "").strip()
        if skill not in REGISTRY:
            return [], f"第 {i + 1} 步的动作 {skill or '(空)'} 不在动作清单里"

        args = item.get("args")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return [], f"第 {i + 1} 步的 args 不是对象"

        # 参数在**提交前**校验。放到执行时才发现的话，用户已经为一个
        # 注定失败的 5 步计划点过头了。
        try:
            args = validate_args(REGISTRY[skill], args)
        except ActionError as e:
            return [], f"第 {i + 1} 步（{skill}）参数不合法：{e}"

        # 路径类参数不许猜。**只对会动系统的动作查** —— 只读动作猜错一个
        # 路径，最坏结果是"报个错"或者"列了别的目录"；而写/删/移动猜错
        # 路径，是"动了不是你要动的东西"。两者的代价差着量级。
        if REGISTRY[skill].risk != Risk.SAFE:
            for key in ("path", "src", "dst", "dir", "src_dir", "dst_dir",
                        "target", "cmd"):
                v = args.get(key)
                if isinstance(v, str) and not _traceable(v, text):
                    return [], f"第 {i + 1} 步的 {key} 在你的话里找不到依据：{v}"

        deps: list[int] = []
        for d in (item.get("depends_on") or []):
            try:
                di = int(d)
            except (TypeError, ValueError):
                return [], f"第 {i + 1} 步的 depends_on 里有非数字：{d!r}"
            # **只能指更早的步骤。** 这条约束把环从结构上排除了 ——
            # 不需要查环算法，也不需要模型理解拓扑排序。
            if not (0 <= di < i):
                return [], f"第 {i + 1} 步依赖了 {di}（只能依赖更早的步骤）"
            deps.append(di)

        out.append(Step(
            skill=skill, args=args,
            depends_on=tuple(dict.fromkeys(deps)),
            irreversible=_irreversible(skill),
            why=str(item.get("why") or "")[:80],
        ))
    return out, ""


class Planner:
    """规则优先，模型兜底。和 Router 同一个思路，只是粒度从"一个动作"
    变成了"一串动作"。"""

    def __init__(self, generate=None, *, max_steps: int = MAX_STEPS):
        # generate(messages, max_tokens) -> str | None，和 Router 一样
        self.generate = generate
        self.max_steps = max(1, int(max_steps))

    def plan(self, text: str, context: str = "") -> PlanSet:
        text = (text or "").strip()
        if not text:
            return PlanSet(source="none", note="空指令")

        by_rule = plan_by_rules(text)
        if by_rule.ok:
            return by_rule

        if self.generate is None:
            return PlanSet(source="none", note=by_rule.note or "没有可用模型")

        try:
            raw = self.generate(
                [{"role": "system",
                  "content": _PROMPT.format(max=self.max_steps, doc=tool_doc())},
                 {"role": "user", "content": text}],
                800)
        except Exception as e:
            return PlanSet(source="none", note=f"规划模型出错：{type(e).__name__}")

        data = extract_json(raw or "")
        steps, why = _parse_steps(data, text)
        if not steps:
            return PlanSet(source="none", note=why)

        # 只有一步时，要求"这句话里确实提到了这个动作" —— 和 Router 里
        # `intent_supported` 是同一道锁。多步计划不能这么做：像"归档"
        # 这种意图，中间的 create_dir 在原话里当然找不到词。
        if len(steps) == 1 and not intent_supported(steps[0].skill, text):
            return PlanSet(source="none",
                           note=f"模型想执行 {steps[0].skill}，但这与你的话对不上")
        return PlanSet(steps=steps, source="llm")


__all__ = ["Planner", "PlanSet", "Step", "split_clauses", "plan_by_rules",
           "MAX_STEPS"]
