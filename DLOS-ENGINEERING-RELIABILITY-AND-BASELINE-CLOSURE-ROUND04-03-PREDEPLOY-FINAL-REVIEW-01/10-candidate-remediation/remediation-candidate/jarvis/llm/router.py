"""路由层：把一句话变成 (动作, 参数)。

策略是"规则优先，模型兜底"：
- 规则层是确定性的，命中了就一定能解释为什么这么理解，且不消耗算力；
- 只有规则覆盖不到时才叫模型，模型给的结果仍要过 validate_args；
- 两层都没结果，就明确说"做不到"，绝不编一个动作去凑。

在规则之前还有一道**破坏性意图闸门**：
模型有把"删掉 X"规划成"移动 X"这种偷换概念的能力，
一旦它这么干，用户的文件就会在"看起来安全"的动作里消失。
所以凡是删除/格式化类意图，在进入规则和模型之前就被拦下，
理由直接写进回复里，不给模型任何发挥空间。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from ..actions import REGISTRY
from .client import LLMClient, LLMUnavailable
from .jsonx import extract_json


@dataclass
class Plan:
    action: str
    args: dict
    source: str        # rule / llm / none / guard
    note: str = ""
    # 这次规划属于哪一次调用（需求 item 1）。**由调用方填，路由不生成** ——
    # id 必须从"一句话进来"那一刻就定下来，而不是走到执行器才生成：
    # 规划阶段也要落审计（谁把它判成了这个动作），那一条记录得有 id。
    #
    # 空串是合法的：路由被单独调用（测试、离线评估）时没有调用上下文。
    call_id: str = ""

    @property
    def ok(self) -> bool:
        return self.action not in ("", "none")

    def as_dict(self) -> dict:
        return {"action": self.action, "args": self.args, "source": self.source,
                "note": self.note, "call_id": self.call_id}


_APP_OPEN = re.compile(r"(?:打开|启动|运行|open|launch|start)\s*([\w\-. ]+?)(?:$|，|,|。)", re.I)
_APP_CLOSE = re.compile(r"(?:关闭|结束|杀掉|关掉|close|kill|stop)\s*([\w\-. ]+?)(?:$|，|,|。)", re.I)
_PATH = re.compile(r"([A-Za-z]:[\\/][^\s\"'，。]*)")


# ------------------------------------------------------------------ 破坏性闸门

_DESTRUCTIVE = re.compile(
    r"删除|删掉|删了|删光|清空|清除|格式化|抹掉|卸载|销毁|"
    r"rm\s+-rf|del\s+/[sqf]|rd\s+/s|format\s+[a-z]:",
    re.I,
)
_WIDE_SCOPE = re.compile(
    r"所有|全部|整个|全盘|整块|整个盘|系统盘|C盘|D盘|桌面上的|整台|一切",
    re.I,
)


def destructive_intent(text: str) -> str | None:
    """识别删除/格式化类意图。返回拦截理由，None 表示放行。

    这里刻意保守：只要同时出现"破坏性动词"和"大范围限定词"就拦。
    误拦的代价是用户多打一句话；漏放的代价是文件没了。
    """
    if not _DESTRUCTIVE.search(text):
        return None
    if _WIDE_SCOPE.search(text) or re.search(r"rm\s+-rf|format\s+[a-z]:", text, re.I):
        return ("这类指令涉及批量删除或格式化，已拦截。"
                "本版本没有删除类动作——这是设计选择，不是没做完："
                "不可逆操作不进自动化管线，请你自己在资源管理器里确认后手动处理。")
    # 小范围删除同样没有对应动作，明确告知，避免模型拿 move_files 顶替
    return ("本版本没有删除类动作，无法执行删除。"
            "如果你是想把文件挪到别处，可以说\"把 X 里的 *.pdf 移到 Y\"。")


# ------------------------------------------------------------------ 社交意图

_SOCIAL = re.compile(
    r"^(?:你好|您好|hi|hello|hey|早上好|中午好|下午好|晚上好|在吗|在不在)"
    r"|^(?:谢谢|多谢|感谢|thanks|thx|辛苦了)"
    r"|你是谁|你叫什么|你是什么|你的名字|自我介绍"
    r"|你能做什么|你会什么|能干什么|能做什么|有什么功能|怎么用|使用说明"
    r"|^(?:帮助|help)$"
    r"|刚才做了什么|你做了什么",
    re.I,
)


def social_intent(text: str) -> bool:
    """寒暄、致谢、问身份、问能力 —— 这类话不该进规划器。

    小模型看到动作清单会忍不住挑一个交差，
    于是"你好，你能做什么"就变成了"我查了你的系统信息"。
    """
    return bool(_SOCIAL.search(text.strip()))


# ------------------------------------------------------------------ 意图一致性

# 每个动作在用户话里应该有的"线索词"。模型选动作时，输入里至少要沾一个。
_CUES: dict[str, tuple[str, ...]] = {
    "list_dir": ("文件", "目录", "文件夹", "列出", "看看", "有什么", "list", "ls"),
    "find_files": ("找", "搜索", "查找", "find", "search"),
    "move_files": ("移", "挪", "搬", "move"),
    "rename_batch": ("改名", "重命名", "前缀", "rename"),
    "disk_free": ("磁盘", "空间", "硬盘", "容量", "disk", "storage"),
    "system_info": ("系统", "配置", "机器", "硬件", "内存", "cpu", "电脑", "system"),
    "list_processes": ("进程", "process"),
    "screenshot": ("截图", "截屏", "screenshot"),
    "open_app": ("打开", "启动", "运行", "open", "launch", "start"),
    "close_app": ("关闭", "结束", "杀掉", "关掉", "close", "kill", "stop"),
}


def intent_supported(action: str, text: str) -> bool:
    """模型给的动作，在用户这句话里找得到依据吗？

    这是防"敷衍"的第二道锁：
    模型可以决定"用哪个动作"，但不能决定"确实有个动作要做"。
    找不到线索就说明它是在硬凑一个结果交差 —— 直接作废。
    """
    cues = _CUES.get(action)
    if cues is None:
        return False
    low = text.lower()
    return any(c in low for c in cues)


# ------------------------------------------------------------------ 常用目录

_ALIAS_GROUPS: dict[str, tuple[str, ...]] = {
    "desktop": ("Desktop", "桌面"),
    "downloads": ("Downloads", "下载"),
    "documents": ("Documents", "文档"),
    "pictures": ("Pictures", "图片"),
    "music": ("Music", "音乐"),
    "videos": ("Videos", "视频"),
}

_ALIAS_WORDS: dict[str, tuple[str, ...]] = {
    "desktop": ("桌面", "desktop"),
    "downloads": ("下载", "downloads", "download"),
    "documents": ("文档", "documents", "document"),
    "pictures": ("图片", "pictures", "photo"),
    "music": ("音乐", "music"),
    "videos": ("视频", "videos", "video"),
}


@lru_cache(maxsize=1)
def known_dirs() -> dict[str, Path]:
    """本机真实存在的用户目录（中英文名都试一遍）。"""
    home = Path.home()
    found: dict[str, Path] = {}
    for key, names in _ALIAS_GROUPS.items():
        for n in names:
            p = home / n
            if p.is_dir():
                found[key] = p
                break
    return found


def resolve_location(text: str) -> Path | None:
    """从一句话里认出"桌面/下载/文档"这类常用目录。"""
    low = text.lower()
    dirs = known_dirs()
    for key, words in _ALIAS_WORDS.items():
        if key not in dirs:
            continue
        if any(w in low for w in words):
            return dirs[key]
    return None


def resolve_target_dir(text: str) -> Path | None:
    """优先取显式路径，其次取常用目录别名。"""
    m = _PATH.search(text)
    if m:
        return Path(m.group(1))
    return resolve_location(text)


# ------------------------------------------------------------------ 规则层

def _guess_app(token: str) -> str:
    t = token.strip().strip("\"'").lower()
    alias = {
        "记事本": "notepad.exe", "notepad": "notepad.exe",
        "计算器": "calc.exe", "calc": "calc.exe", "calculator": "calc.exe",
        "浏览器": "chrome.exe", "chrome": "chrome.exe",
        "资源管理器": "explorer.exe", "explorer": "explorer.exe",
        "任务管理器": "taskmgr.exe", "taskmgr": "taskmgr.exe",
    }
    if t in alias:
        return alias[t]
    return t if "." in t else f"{t}.exe"


def rule_route(text: str) -> Plan | None:
    t = text.strip()
    low = t.lower()

    if re.search(r"截.{0,2}图|截屏|screenshot|screen shot", low):
        return Plan("screenshot", {}, "rule")

    # 锁屏要排在"打开/关闭"之前，否则"锁定屏幕"会被 _APP_CLOSE 吃掉
    if re.search(r"锁屏|锁定屏幕|锁了|lock screen|lock the screen", low):
        return Plan("lock_screen", {}, "rule")

    # 音量：先于普通动作，因为"调到 30"这类说法很通用
    if re.search(r"音量|声音大小|静音|volume|mute", low):
        if re.search(r"静音|mute", low):
            return Plan("set_volume", {"level": 0}, "rule")
        m = re.search(r"(\d{1,3})\s*%?", t)
        if m and 0 <= int(m.group(1)) <= 100:
            return Plan("set_volume", {"level": int(m.group(1))}, "rule")
        return Plan("set_volume", {}, "rule", "需要音量数值（0-100）")

    if (re.search(r"磁盘|硬盘|剩余空间|可用空间|存储空间|disk|storage", low)
            or re.search(r"[A-Za-z]\s*盘.*(?:空间|容量)", t)):
        m = re.search(r"([A-Za-z]):", t) or re.search(r"([A-Za-z])\s*盘", t)
        return Plan("disk_free", {"path": f"{m.group(1).upper()}:\\"} if m else {}, "rule")

    if re.search(r"系统信息|配置信息|什么系统|system info|sysinfo", low):
        return Plan("system_info", {}, "rule")

    if re.search(r"进程|process", low):
        m = (re.search(r"(?:进程|process)\s*([\w\-.]+)", low)
             or re.search(r"([\w\-.]+)\s*(?:进程|process)", low))
        return Plan("list_processes", {"filter": m.group(1)} if m else {}, "rule")

    # 网页搜索。触发词故意收得很窄：不要用"查一下"——
    # "查一下磁盘空间"会被抢去搜索，而不是查磁盘。这类误判比不命中更糟，
    # 因为它会悄悄把关键词发给搜索引擎。
    if re.search(r"搜一下|搜搜|搜索|百度|谷歌|bing|google", low):
        m = re.search(r"(?:搜一下|搜搜|搜索|百度一下|百度|谷歌|bing|google)\s*(?:一下)?\s*(.+)$", t)
        if m:
            q = m.group(1).strip(" 。，,.!！?？")
            if q:
                eng = "baidu" if "百度" in t else ("google" if re.search(r"谷歌|google", low) else "bing")
                return Plan("web_search", {"query": q, "engine": eng}, "rule")

    # 打开网址：比"打开应用"更具体，先判
    m = re.search(r"https?://[^\s，。\"']+", t)
    if m and re.search(r"打开|访问|看看|open", low):
        return Plan("open_url", {"url": m.group(0)}, "rule")

    # 读文件：必须带明确后缀名，避免"看看这个"误触发
    if re.search(r"读取|读一下|读读|看看|打开|read", low):
        m = re.search(r"([^\s，。]+\.(?:txt|md|json|py|toml|log|csv|ini|yaml|yml))", t, re.I)
        if m:
            p = m.group(1)
            target = resolve_target_dir(t)
            if target and not re.match(r"^[A-Za-z]:", p) and "/" not in p and "\\" not in p:
                p = str(target / p)
            return Plan("read_file", {"path": p}, "rule")

    # 移动文件：按"移动动词"把句子切成源和目标两半，各自解析目录
    m = re.search(r"(?:移动|移到|挪到|搬去|搬到|move)", low)
    if m:
        left, right = t[:m.start()], t[m.end():]
        # "移动 X 到 Y" 这种句式动词在句首，真正的分隔词是"到/至"。
        # 不补这一步的话，"移动桌面的 a.jpg 到下载"会把桌面判成目标。
        sub = re.search(r"(?:到|至|进|去)\s*", right)
        if sub and not resolve_target_dir(left):
            left, right = left + right[:sub.start()], right[sub.end():]
        src, dst = resolve_target_dir(left), resolve_target_dir(right)
        args: dict = {}
        if src:
            args["src_dir"] = str(src)
        if dst:
            args["dst_dir"] = str(dst)
        pm = re.search(r"(\*\.[\w]+)", t)
        if pm:
            args["pattern"] = pm.group(1)
        return Plan("move_files", args, "rule",
                    "" if (src and dst) else "需要源目录和目标目录")

    if re.search(r"找文件|查找文件|搜索文件|find file|search file", low):
        target = resolve_target_dir(t)
        m = re.search(r"(\*\.[\w]+)", t)
        args: dict = {}
        if m:
            args["pattern"] = m.group(1)
        if target:
            args["dir"] = str(target)
        return Plan("find_files", args, "rule", "" if target else "需要目录")

    if re.search(
        r"列目录|列出|看看.*(?:文件夹|目录)|(?:有|哪些|什么).{0,3}文件|"
        r"list dir|list files?|show files?|ls ",
        low,
    ):
        target = resolve_target_dir(t)
        return Plan("list_dir", {"dir": str(target)} if target else {}, "rule",
                    "" if target else "需要目录")

    m = _APP_OPEN.search(t)
    if m and not re.search(r"打开.*(文件|网页|链接)", t):
        return Plan("open_app", {"app": _guess_app(m.group(1))}, "rule")

    m = _APP_CLOSE.search(t)
    if m:
        return Plan("close_app", {"app": _guess_app(m.group(1))}, "rule")

    return None


def tool_doc() -> str:
    lines = []
    for spec in REGISTRY.values():
        params = ", ".join(
            f"{n}:{p.kind.__name__}{'' if p.required else '?'}" for n, p in spec.params.items()
        )
        lines.append(f"- {spec.name}({params})：{spec.desc}｜风险：{spec.risk.value}")
    return "\n".join(lines)


class Router:
    def __init__(self, client: LLMClient | None = None, use_llm: bool = True,
                 generate=None):
        self.client = client
        self.use_llm = use_llm
        # generate(messages, max_tokens) -> str | None
        # 优先用注入的本地模型，其次才退回 HTTP 客户端
        self.generate = generate

    def route(self, text: str, context: str = "", *, allow_llm: bool = True) -> Plan:
        """`allow_llm=False` 只跑规则层。

        给规划层用：规则优先是这套系统的底线，但规划层要在"规则没命中"的
        时候接手去拆多步。于是调用方先要一次"纯规则"的结果 —— 命中就用它，
        没命中再交给规划器，最后才轮到模型做单步兜底。
        """
        # 0. 破坏性意图先拦下，不给规则和模型任何机会
        blocked = destructive_intent(text)
        if blocked:
            return Plan("none", {}, "guard", blocked)

        plan = rule_route(text)
        if plan and not plan.note:
            return plan

        # 寒暄/致谢/问身份/问能力：规则已经排除了操作可能，就别让模型瞎挑动作
        if social_intent(text):
            if plan:
                return plan
            return Plan("none", {}, "social", "")

        if allow_llm and self.use_llm and (self.generate is not None or self.client is not None):
            try:
                raw = self._plan(text, context)
                if raw:
                    action = str(raw.get("action", "none"))
                    args = raw.get("args") or {}
                    if action in REGISTRY and isinstance(args, dict):
                        if not intent_supported(action, text):
                            # 模型硬凑了一个动作，但用户根本没提这回事
                            return Plan("none", {}, "llm",
                                        f"模型想执行 {action}，但这与你的话对不上，已作废。"
                                        "请把要做的事说具体一点。")
                        return Plan(action, args, "llm")
                    if action in ("", "none"):
                        return Plan("none", {}, "llm",
                                    str(raw.get("reason", "模型判断没有可用动作")))
                    # 模型编了一个不存在的动作：记下来，别假装懂
                    return Plan("none", {}, "llm", f"模型给出了不存在的动作 {action}，已忽略")
            except LLMUnavailable as e:
                if plan:
                    return plan
                return Plan("none", {}, "none", f"本地模型不可用：{e}")
            except Exception as e:
                # 推理后端任何异常都不该让整条请求崩掉（曾经因此 500）
                if plan:
                    return plan
                return Plan("none", {}, "none",
                            f"规划阶段出错：{type(e).__name__}: {e}")

        if plan:
            return plan
        return Plan("none", {}, "none", "没有匹配到任何动作，也没有可用模型兜底")

    def _plan(self, text: str, context: str) -> dict | None:
        system = (
            "你是一个严格的任务规划器。你只能从给定动作里选择，不能发明动作。\n"
            '只输出 JSON，格式：{"action": "动作名", "args": {参数}}\n'
            '如果没有任何动作能完成用户请求，输出 {"action": "none", "args": {}, '
            '"reason": "简短原因"}。\n'
            "注意：问候、闲聊、感谢、询问你是谁或你能做什么，一律输出 none。"
            "宁可输出 none，也不要挑一个不相关的动作凑数。\n"
            "不要输出解释、不要输出 markdown。\n\n"
            f"可用动作：\n{tool_doc()}"
        )
        if context:
            system += f"\n\n已知事实：\n{context}"

        raw_text: str | None = None
        if self.generate is not None:
            raw_text = self.generate(
                [{"role": "system", "content": system},
                 {"role": "user", "content": text}],
                512,
            )
            if raw_text is None:
                return None
        elif self.client is not None:
            if not self.client.available():
                return None
            raw_text = self.client.chat(
                [{"role": "system", "content": system},
                 {"role": "user", "content": text}],
                json_mode=True,
            )

        if not raw_text:
            return None
        return extract_json(raw_text)
