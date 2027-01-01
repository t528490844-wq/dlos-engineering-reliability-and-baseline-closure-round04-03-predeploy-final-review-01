"""独立风险复核 —— 不信技能自己报的风险等级。

为什么需要它：`ActionSpec.risk` 是技能作者自己写的，等于让被审的人
自己写判决书。新加一个动作时把 `risk=Risk.SAFE` 写错，整条闸门就
形同虚设，而且没人会发现 —— 因为闸门只读那个字段。

复核的职责是**按参数内容独立判一遍**，与声明值取高者：

    生效风险 = max(声明风险, 复核风险)

三条铁律：

1. **只升不降。** 复核说 safe、声明说 destructive，按 destructive 走。
   允许降级的话，这一层就变成了免责声明。
2. **命中禁止项直接拒绝**，不弹确认框。有些操作不该给"再点一下"的机会
   —— 比如删系统目录、改注册表、命令里塞 `format`。
3. **理由要能给人看。** 拒绝时告诉用户"因为参数 X 落在了 Y"，而不是
   一句"风险过高"。说不清理由的安全策略，最后都会被绕过。

复核不执行任何 IO 副作用（只做路径解析与字符串匹配），所以它可以在
任何阶段被调用，包括确认之前。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from .policy import Policy, Risk

_ORDER = {Risk.SAFE: 0, Risk.MEDIUM: 1, Risk.DESTRUCTIVE: 2}


def _rank(r: Risk) -> int:
    return _ORDER.get(r, 2)


def _max_risk(a: Risk, b: Risk) -> Risk:
    return a if _rank(a) >= _rank(b) else b


class Verdict(str, Enum):
    ALLOW = "allow"        # 维持声明等级
    ESCALATE = "escalate"  # 升级（要确认，但仍可执行）
    FORBID = "forbid"      # 禁止执行，不给确认机会


@dataclass(frozen=True)
class Review:
    risk: Risk                      # 复核后的风险（已与声明值取高）
    declared: Risk                  # 技能声明的原始值
    verdict: Verdict
    reasons: tuple[str, ...] = ()
    # 是否命中"用户显式配置的白名单"（目前只有命令白名单会置位）。
    # 这是唯一允许把生效风险降到 medium 的通道 —— 因为白名单是用户
    # 亲手写进 config.toml 的决定，不是技能自称的。置位后仍需
    # auto_confirm_medium=true 才会真正免确认，否则照样弹框。
    sanctioned: bool = False

    @property
    def forbidden(self) -> bool:
        return self.verdict is Verdict.FORBID

    @property
    def escalated(self) -> bool:
        return _rank(self.risk) > _rank(self.declared)

    def as_dict(self) -> dict:
        return {
            "verdict": self.verdict.value,
            "declared": self.declared.value,
            "effective": self.risk.value,
            "reasons": list(self.reasons),
            "sanctioned": self.sanctioned,
        }

    def render(self) -> str:
        if not self.reasons:
            return ""
        return "；".join(self.reasons)


# ---------------------------------------------------------------- 静态规则表

# 系统目录：写入即禁止。只读也升级。
_SYSTEM_ROOTS = (
    "c:/windows",
    "c:/program files",
    "c:/program files (x86)",
    "c:/programdata",
    "c:/$recycle.bin",
    "c:/system volume information",
    "c:/recovery",
    "c:/boot",
    "c:/perflogs",
)

# 凭证 / 身份类文件与目录：碰都不该碰
_SENSITIVE = frozenset({
    ".ssh", ".aws", ".gnupg", ".kube", ".docker", "id_rsa", "id_ed25519",
    "known_hosts", "credentials", "login data", "cookies", "ntuser.dat",
    "sam", "system", "security", "web data",
})

# 命令行高危片段。命中即禁止 —— 这些没有"确认一下就能做"的余地。
_DANGEROUS_CMD = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"\brm\s+-[a-z]*[rf]",
    r"\bdel\s+/[sq]",
    r"\brd\s+/s",
    r"\brmdir\s+/s",
    r"\bformat\s+[a-z]:",
    r"\bmkfs\b",
    r"\bdiskpart\b",
    r"\bbcdedit\b",
    r"\bvssadmin\s+delete",
    r"\breg\s+delete",
    r"\bnet\s+user\b.*\s/add",
    r"\bcipher\s+/w",
    r"\btakeown\b",
    r"\bicacls\b.*\bdeny\b",
    r"\bshutdown\b",
    r"\btaskkill\b.*\s/f\b",
    r"\bremove-item\b.*-recurse",
    r"\bstop-computer\b",
    r"\brestart-computer\b",
    r"\binvoke-expression\b",
    r"\b(iex|iwr)\b",
    r"powershell[^\n]*-enc",
    r"curl[^|\n]*\|\s*(ba)?sh",
    r"wget[^|\n]*\|\s*(ba)?sh",
    r">\s*[a-z]:[\\/](windows|program files)",
    r"&+\s*(powershell|cmd)\b",
))

# 默认允许免确认执行的命令头（只读诊断类）。故意不包含 python / node /
# git commit / npm install —— 它们能间接执行任意代码，等于把白名单开成后门。
DEFAULT_COMMAND_WHITELIST = (
    "dir", "type", "findstr", "where", "tasklist", "ipconfig", "systeminfo",
    "whoami", "ver", "echo", "more", "tree", "chcp",
    "git status", "git log", "git diff", "git branch",
)

_PATH_HINT = ("path", "dir", "file", "src", "dst", "target", "folder")
_BATCH_HINT = ("count", "limit", "num", "n")


class RiskReviewer:
    """按参数内容独立判级。无 IO 副作用，可随时调用。"""

    def __init__(
        self,
        policy: Policy,
        *,
        command_whitelist: list[str] | None = None,
        max_effect: int = 50,
    ) -> None:
        self.policy = policy
        self.command_whitelist = tuple(
            c.lower() for c in (command_whitelist or DEFAULT_COMMAND_WHITELIST)
        )
        self.max_effect = max_effect

    # ------------------------------------------------------------------ 主入口
    def review(self, spec: Any, args: dict) -> Review:
        declared = spec.risk
        risk = declared
        reasons: list[str] = []
        forbid = False
        sanctioned = False

        for name, ps in spec.params.items():
            if name not in args:
                continue
            val = args[name]
            is_path = bool(getattr(ps, "is_path", False)) or (
                isinstance(val, str) and any(h in name.lower() for h in _PATH_HINT)
            )

            hit = None
            if is_path and isinstance(val, str):
                # path_scope=False 的动作（如 disk_free）只把路径当设备定位，
                # 不做白名单校验 —— 但系统目录/敏感位置仍由下面这条统一拦。
                if getattr(spec, "path_scope", True):
                    hit = self._check_path(spec, name, val)
                else:
                    hit = self._check_system_path(name, val)
            elif isinstance(val, str) and self._looks_like_command(name, val):
                hit = self._check_command(name, val)
                if hit is None:
                    sanctioned = True
                    reasons.append(f"命令命中白名单（{val.strip().split()[0]}）")
            elif isinstance(val, str) and self._looks_like_url(name, val):
                hit = self._check_url(name, val)
            elif isinstance(val, (int, float)) and not isinstance(val, bool):
                if any(h in name.lower() for h in _BATCH_HINT) and val > self.max_effect:
                    hit = (Risk.DESTRUCTIVE,
                           f"{name}={val} 超过单次影响上限 {self.max_effect}", False)

            if hit is None:
                continue
            r, why, block = hit
            risk = _max_risk(risk, r)
            reasons.append(why)
            forbid = forbid or block

        if forbid:
            verdict = Verdict.FORBID
        elif _rank(risk) > _rank(declared) or reasons:
            verdict = Verdict.ESCALATE
        else:
            verdict = Verdict.ALLOW

        # 白名单豁免：只对"命令类动作 + 命中白名单 + 未被禁止"生效。
        if sanctioned and not forbid and verdict is not Verdict.FORBID:
            risk = Risk.MEDIUM
            verdict = Verdict.ESCALATE

        return Review(risk=risk, declared=declared, verdict=verdict,
                      reasons=tuple(reasons), sanctioned=sanctioned)

    # ------------------------------------------------------------------ 分项规则
    @staticmethod
    def _check_system_path(name: str, raw: str) -> tuple[Risk, str, bool] | None:
        """只看系统目录与敏感位置，不管白名单。给 path_scope=False 的动作用。"""
        try:
            rp = Path(raw).expanduser().resolve()
        except Exception:
            return (Risk.DESTRUCTIVE, f"{name} 无法解析为路径：{raw!r}", True)
        low = str(rp).replace("\\", "/").lower()
        parts = [p for p in low.split("/") if p]
        for root in _SYSTEM_ROOTS:
            if low == root or low.startswith(root + "/"):
                return (Risk.DESTRUCTIVE, f"{name} 指向系统目录：{rp}", True)
        for seg in parts:
            if seg in _SENSITIVE:
                return (Risk.DESTRUCTIVE, f"{name} 触及凭证/敏感位置：{rp}", True)
        return None

    def _check_path(self, spec: Any, name: str, raw: str) -> tuple[Risk, str, bool] | None:
        try:
            rp = Path(raw).expanduser().resolve()
        except Exception:
            return (Risk.DESTRUCTIVE, f"{name} 无法解析为路径：{raw!r}", True)

        low = str(rp).replace("\\", "/").lower()
        parts = [p for p in low.split("/") if p]

        for root in _SYSTEM_ROOTS:
            if low == root or low.startswith(root + "/"):
                return (Risk.DESTRUCTIVE, f"{name} 指向系统目录：{rp}", True)

        for seg in parts:
            if seg in _SENSITIVE:
                return (Risk.DESTRUCTIVE, f"{name} 触及凭证/敏感位置：{rp}", True)

        # 盘符根：读写都不该直接对整个盘动手
        if len(parts) <= 1:
            return (Risk.DESTRUCTIVE, f"{name} 指向盘符根目录：{rp}", True)

        allowed = self.policy.dir_whitelist
        if not allowed:
            return (Risk.DESTRUCTIVE, "目录白名单为空，拒绝任何路径操作", True)

        inside = any(rp == a or a in rp.parents for a in allowed)
        if not inside:
            # 白名单之外一律拒绝，读也不放行。
            # 曾考虑"只读越界升级到需确认"，但那等于把白名单变成黑名单：
            # 用户会习惯性点确定，白名单就失去意义了。要读别的盘，
            # 就去 config.toml 把目录加进白名单 —— 那是一次显式决定。
            mode = "只读" if spec.risk is Risk.SAFE else "写入"
            return (Risk.DESTRUCTIVE, f"{name} 不在允许目录内（{mode}）：{rp}", True)
        return None

    @staticmethod
    def _looks_like_command(name: str, val: str) -> bool:
        key = name.lower()
        if key in ("cmd", "command", "shell", "script", "line"):
            return True
        return "command" in key or "cmd" in key

    def _check_command(self, name: str, cmd: str) -> tuple[Risk, str, bool] | None:
        if "\x00" in cmd or "\n" in cmd or "\r" in cmd:
            return (Risk.DESTRUCTIVE, f"{name} 含控制字符（疑似命令注入）", True)
        for rx in _DANGEROUS_CMD:
            m = rx.search(cmd)
            if m:
                return (Risk.DESTRUCTIVE, f"{name} 含高危片段「{m.group(0).strip()}」", True)

        head = cmd.strip().split()[0].strip("\"'") if cmd.strip() else ""
        low = cmd.strip().lower()
        for w in self.command_whitelist:
            if low == w or low.startswith(w + " "):
                return None
        if head.lower() in ("cmd", "powershell", "pwsh", "bash", "sh"):
            return (Risk.DESTRUCTIVE, f"{name} 试图启动解释器「{head}」", True)
        return (Risk.DESTRUCTIVE, f"命令「{head}」不在白名单，需逐条确认", False)

    @staticmethod
    def _looks_like_url(name: str, val: str) -> bool:
        return name.lower() in ("url", "uri", "href", "link") or val.startswith(("http://", "https://"))

    @staticmethod
    def _check_url(name: str, url: str) -> tuple[Risk, str, bool] | None:
        low = url.strip().lower()
        if low.startswith(("javascript:", "data:", "file:", "vbscript:")):
            return (Risk.DESTRUCTIVE, f"{name} 使用了非 http(s) 协议", True)
        if not low.startswith(("http://", "https://")):
            return (Risk.MEDIUM, f"{name} 不是完整网址，将按搜索处理", False)
        # 形如 https://user:pass@host/ —— 把凭证写进 URL 的，一律拒绝
        rest = low.split("://", 1)[1]
        authority = rest.split("/", 1)[0]
        if "@" in authority:
            return (Risk.DESTRUCTIVE, f"{name} 网址内嵌凭证", True)
        return None


__all__ = [
    "Review",
    "RiskReviewer",
    "Verdict",
    "DEFAULT_COMMAND_WHITELIST",
]
