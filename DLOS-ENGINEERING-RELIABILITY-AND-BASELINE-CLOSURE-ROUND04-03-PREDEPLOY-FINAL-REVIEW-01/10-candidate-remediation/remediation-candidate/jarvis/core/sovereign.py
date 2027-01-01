"""L4 / SOVEREIGN 最高授权 —— 接口与令牌定义（S1.6 预留，本轮不接入执行链路）。

**这一层是什么。** 主用户通过密码 + 声纹 + 人脸三重认证后，对**明确授权范围
内**的操作拥有最高决策权。有效 L4 令牌可以覆盖普通 L0–L3 策略、普通风险
拦截和常规审批 —— 但**不能**绕过身份真实性、授权范围、参数绑定、防重放和
过期校验，也**不能**把一次授权扩展成无限制授权。

**这一轮只做预留，不接线。** `review.py` / `policy.py` / `levels.py` /
`executor.py` 一行没改：`SovereignGuard` 默认关闭（`ReserveFlags` 全 False），
`issue()` 在关闭时直接抛 `SovereignDisabled`。等 S1.5.1 闭环、进入 S1.6 后，
执行链路才在 `review` 之前调用 `verify()` + `evaluate_l4_override()`。

**为什么令牌必须由独立安全模块签发。**
模型、插件、网页、渲染层、自我学习模块都在同一条不可信边界里 —— 它们能读
到令牌长什么样，但不能拿到签名密钥。所以：

    签发者   jarvis.security.sovereign（本模块，独立 SQLite 凭证库 + HMAC 密钥）
    持有者   Core 执行链路（只验证、消费）
    无权签发 渲染层 / 模型 / 插件 / 网页 / 自我学习

**令牌字段（冻结）。** 对应总纲第三节：

    master_directive_id          本次最高指令的 ID
    triple_bio_ok                三项因子是否全部真实通过
    grace_period_ms              缓冲段时长（0 = 立即，仍需走状态机）
    cancelable                   缓冲期内是否允许取消/修改
    auto_execute_on_timeout      到期未取消/未修改是否自动执行
    params_hash                  参数规范化 JSON 的 SHA-256
    resource_scope               绑定的动作 + 目标（精确匹配，不扩展）
    issued_at / expires_at       签发/过期时间（短时有效）
    nonce                        一次性随机数（防重放）
    execution_status             issued / consumed / completed / failed / canceled

**独立授权凭证记录（`CredentialStore`）。**
普通审计是 jsonl（HMAC 链），可被主用户清理/导出/关闭；授权凭证是另一个
SQLite 文件 `sovereign_credentials.db`，只追加、自带哈希链。L4 执行前**先**
写凭证，再尝试写普通审计；普通审计异常或关闭不得否决合法授权，也不能把
独立凭证一起抹掉（总纲一.5、二.8）。

**执行判定顺序（冻结，见 `verify()` + `grace.py`）：**
1. 是否存在有效 L4 令牌（功能开关 + 令牌对象）
2. 验证三重认证结果及令牌真实性（签发者、签名、triple_bio_ok）
3. 验证指令与参数哈希（directive_hash + params_hash）
4. 验证动作/目标是否在 resource_scope 内
5. 检查是否过期、是否已经消费（nonce）
6. 进入缓冲段或立即执行（`grace.GraceMachine`）
7. 记录授权及执行结果（凭证 + 审计）
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import posixpath
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

from .reserve_flags import ReserveFlags
from .redlines import Redlines

LEVEL = "L4"
LEVEL_NAME = "SOVEREIGN"
ISSUER = "jarvis.security.sovereign"
BIO_SOURCE = "jarvis.security.gate"
DEFAULT_TTL_S = 120          # 令牌短时有效：默认 2 分钟
DEFAULT_GRACE_MS = 10_000

# 允许出现"最高授权"的签发来源只有门禁；这些名字出现在 BioProof.source 里一律拒绝
_UNTRUSTED_SOURCES = frozenset({
    "model", "llm", "plugin", "plugins", "web", "browser", "page", "render",
    "renderer", "self_learning", "self-learning", "learning", "ui", "dom",
    "holo", "card", "voice_cmd", "script",
})


class SovereignDisabled(RuntimeError):
    """L4 功能开关关闭（默认）。"""


class SovereignError(RuntimeError):
    """授权被拒绝：因子不全/过期/伪造、参数不匹配、范围外、已消费等。"""

    def __init__(self, message: str, reasons: tuple[str, ...] = ()):
        super().__init__(message)
        self.reasons = reasons


# ---------------------------------------------------------------- 规范化 / 哈希

def canonical_json(obj: object) -> str:
    """键序固定、无多余空白的 JSON —— 哈希必须跨进程稳定。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)


def _strict_params(obj: object, depth: int = 0) -> object:
    """把 params 收敛为严格 JSON 值域（Qoder P1：params 碰撞）。

    旧实现 `params or {}` + `default=str` 会把不同输入折叠成同一哈希：
    `None`/`{}`/`[]`/`""` 都是 `{}`；`Path("x")` 与 `"x"` 都是 `"x"`；
    `{"1": 1}` 与 `{1: 1}` 都是 `{"1":1}`；`NaN` 输出非标准 `NaN`。
    现在：只接受 dict/None、键必须是 str、值必须是 JSON 原生类型（list/tuple
    归一为 list）、浮点必须有限；否则直接拒绝哈希。
    """
    if depth > 64:
        raise SovereignError("params 嵌套过深，拒绝哈希")
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            raise SovereignError("params 含非有限浮点数（NaN/Inf），拒绝哈希")
        return obj
    if isinstance(obj, (list, tuple)):
        return [_strict_params(x, depth + 1) for x in obj]
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if not isinstance(k, str):
                raise SovereignError(f"params 的键必须是字符串：{k!r}")
            out[k] = _strict_params(v, depth + 1)
        return out
    raise SovereignError(f"params 含不可哈希类型：{type(obj).__name__}")


def params_hash(params: dict | None) -> str:
    """参数哈希：`params` 的任何增删改都会改变哈希（指令绑定）。"""
    if params is not None and not isinstance(params, dict):
        raise SovereignError(f"params 必须是 dict 或 None，实际 {type(params).__name__}")
    body = _strict_params({} if params is None else params)
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def directive_hash(directive: str) -> str:
    """原始指令文本的哈希：改一个字，原令牌就不匹配。"""
    return hashlib.sha256(str(directive or "").encode("utf-8")).hexdigest()


def normalize_target(target: str) -> str:
    """资源目标规范化：统一斜杠、小写、词法折叠 `.` / `..`、去尾部斜杠。

    不做 `resolve()`：目标可能还不存在，而且范围判定不应依赖文件系统状态。
    但 `..` 必须做**词法**折叠（Qoder P1：路径 `..` 绕过）——否则
    `~/Desktop/../Windows/System32` 以 `~/Desktop/` 前缀通过范围检查。
    """
    s = str(target or "").strip().replace("\\", "/").lower()
    while "//" in s:
        s = s.replace("//", "/")
    if s:
        s = posixpath.normpath(s)
        if len(s) == 2 and s[1] == ":":      # normpath("c:/") -> "c:"，补回盘根斜杠
            s += "/"
    if len(s) > 1 and s.endswith("/") and not (len(s) == 3 and s[1] == ":"):
        s = s.rstrip("/")
    return s


def _target_under(target: str, entry: str) -> bool:
    t = normalize_target(target)
    e = normalize_target(entry)
    if not t or not e:
        return False
    if t == e:
        return True
    # 目录前缀匹配：只有"目录条目 + /"才算包含；且 c:/ 这类盘根只包含 c:/ 下的路径
    prefix = e if e.endswith("/") else e + "/"
    return t.startswith(prefix)


@dataclass(frozen=True)
class ResourceScope:
    """授权范围：动作精确匹配 + 目标在列出的路径/资源之下。

    空列表 = 什么都不覆盖（默认拒绝）。不做通配、不做"整个盘"推导 ——
    "删除 ~/Desktop/a.txt" 的授权不会覆盖 "C:/Windows/System32"，
    也不会覆盖 `format_disk` 这个动作。
    """

    actions: tuple[str, ...] = ()
    targets: tuple[str, ...] = ()

    def covers(self, action: str, target: str) -> bool:
        if not self.actions or not self.targets:
            return False
        if str(action) not in self.actions:
            return False
        return any(_target_under(target, e) for e in self.targets)

    def as_dict(self) -> dict:
        return {"actions": list(self.actions), "targets": list(self.targets)}

    @classmethod
    def from_dict(cls, raw: dict | None) -> "ResourceScope":
        raw = raw or {}
        return cls(actions=tuple(raw.get("actions") or ()),
                   targets=tuple(raw.get("targets") or ()))


# ---------------------------------------------------------------- 三重生物认证

@dataclass(frozen=True)
class BioProof:
    """三重生物认证的结果证明。**只应由 `jarvis.security.gate` 产出。**

    `source` 不是门禁（例如 model / plugin / web / self_learning）一律视为
    伪造；`forged=True`、任一因子为 False、或 `expires_at` 已过都不得进入 L4。

    **`proof_mac` 是防伪造的关键**：光有 `source="jarvis.security.gate"` 字段
    谁都能填 —— 普通脚本 `BioProof(source=BIO_SOURCE, password_ok=True, ...)`
    就能自称通过认证。所以门禁必须用与 `SovereignGuard` 共享的密钥对证明签名
    （`SovereignGuard.sign_bio_proof()`），`issue()` 里用常量时间比较校验 MAC。
    模型/插件/网页/普通脚本拿不到密钥，造不出合法 `proof_mac`。
    """

    password_ok: bool = False
    voice_ok: bool = False
    face_ok: bool = False
    voice_score: float = 0.0
    face_score: float = 0.0
    verified_at: float = 0.0
    expires_at: float = 0.0
    source: str = ""
    proof_id: str = ""
    forged: bool = False
    proof_mac: str = ""

    def problems(self, now: float) -> tuple[str, ...]:
        out: list[str] = []
        if self.source in _UNTRUSTED_SOURCES or self.source != BIO_SOURCE:
            out.append(f"认证来源不可信：{self.source or '空'}")
        if self.forged:
            out.append("认证结果被标记为伪造")
        for name, ok in (("密码", self.password_ok), ("声纹", self.voice_ok),
                         ("人脸", self.face_ok)):
            if not ok:
                out.append(f"缺少/未通过：{name}")
        if not self.expires_at or self.expires_at <= now:
            out.append("认证结果已过期")
        if self.verified_at and self.verified_at > now + 1.0:
            out.append("认证时间晚于当前时间")
        return tuple(out)

    def ok(self, now: float) -> bool:
        return not self.problems(now)

    def signing_payload(self) -> str:
        d = self.as_dict()
        d.pop("proof_mac", None)
        return "bio-proof-v1|" + canonical_json(d)

    def as_dict(self) -> dict:
        return {
            "password_ok": self.password_ok, "voice_ok": self.voice_ok,
            "face_ok": self.face_ok, "voice_score": self.voice_score,
            "face_score": self.face_score, "verified_at": self.verified_at,
            "expires_at": self.expires_at, "source": self.source,
            "proof_id": self.proof_id, "forged": self.forged,
            "proof_mac": self.proof_mac,
        }


# ---------------------------------------------------------------- 令牌

@dataclass(frozen=True)
class SovereignToken:
    """L4 令牌（冻结字段）。签名覆盖除 `signature` 外的全部字段。"""

    master_directive_id: str
    triple_bio_ok: bool
    grace_period_ms: int
    cancelable: bool
    auto_execute_on_timeout: bool
    params_hash: str
    resource_scope: ResourceScope = field(default_factory=ResourceScope)
    issued_at: float = 0.0
    expires_at: float = 0.0
    nonce: str = ""
    execution_status: str = "issued"
    # 绑定字段：改指令/改目标/改参数都过不了 verify
    subject: str = "master"          # 绑定用户（主用户）；verify 要求等于红线归属
    directive: str = ""
    directive_hash: str = ""
    action: str = ""
    target: str = ""
    issuer: str = ""
    signature: str = ""

    def signing_payload(self) -> str:
        d = self.to_dict()
        d.pop("signature", None)
        return canonical_json(d)

    def to_dict(self) -> dict:
        return {
            "master_directive_id": self.master_directive_id,
            "triple_bio_ok": self.triple_bio_ok,
            "grace_period_ms": self.grace_period_ms,
            "cancelable": self.cancelable,
            "auto_execute_on_timeout": self.auto_execute_on_timeout,
            "params_hash": self.params_hash,
            "resource_scope": self.resource_scope.as_dict(),
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "nonce": self.nonce,
            "execution_status": self.execution_status,
            "subject": self.subject,
            "directive": self.directive,
            "directive_hash": self.directive_hash,
            "action": self.action,
            "target": self.target,
            "issuer": self.issuer,
            "signature": self.signature,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "SovereignToken":
        return cls(
            master_directive_id=str(d.get("master_directive_id", "")),
            triple_bio_ok=bool(d.get("triple_bio_ok", False)),
            grace_period_ms=int(d.get("grace_period_ms", 0)),
            cancelable=bool(d.get("cancelable", True)),
            auto_execute_on_timeout=bool(d.get("auto_execute_on_timeout", False)),
            params_hash=str(d.get("params_hash", "")),
            resource_scope=ResourceScope.from_dict(d.get("resource_scope")),
            issued_at=float(d.get("issued_at", 0.0)),
            expires_at=float(d.get("expires_at", 0.0)),
            nonce=str(d.get("nonce", "")),
            execution_status=str(d.get("execution_status", "issued")),
            subject=str(d.get("subject", "master")),
            directive=str(d.get("directive", "")),
            directive_hash=str(d.get("directive_hash", "")),
            action=str(d.get("action", "")),
            target=str(d.get("target", "")),
            issuer=str(d.get("issuer", "")),
            signature=str(d.get("signature", "")),
        )


@dataclass(frozen=True)
class VerifyResult:
    """令牌校验结果。`mode="normal"` 表示"没有有效 L4，继续走 L0–L3"。"""

    ok: bool
    mode: str = "normal"             # "sovereign" | "normal"
    reasons: tuple[str, ...] = ()
    token: SovereignToken | None = None

    @property
    def sovereign(self) -> bool:
        return self.ok and self.mode == "sovereign"


# ---------------------------------------------------------------- 独立授权凭证库

_CRED_SCHEMA = """
CREATE TABLE IF NOT EXISTS sovereign_credentials (
    seq                   INTEGER PRIMARY KEY AUTOINCREMENT,
    nonce                 TEXT NOT NULL UNIQUE,
    master_directive_id   TEXT NOT NULL,
    directive             TEXT NOT NULL,
    directive_hash        TEXT NOT NULL,
    action                TEXT NOT NULL,
    target                TEXT NOT NULL,
    params_hash           TEXT NOT NULL,
    scope_json            TEXT NOT NULL,
    triple_bio_ok         INTEGER NOT NULL,
    factors_json          TEXT NOT NULL,
    grace_period_ms       INTEGER NOT NULL,
    cancelable            INTEGER NOT NULL,
    auto_execute_on_timeout INTEGER NOT NULL,
    issued_at             REAL NOT NULL,
    expires_at            REAL NOT NULL,
    execution_status      TEXT NOT NULL DEFAULT 'issued',
    consumed_at           REAL,
    finished_at           REAL,
    outcome               TEXT,
    recovery_status       TEXT,
    overridden_reasons_json TEXT,
    audit_status          TEXT,
    record_hash           TEXT NOT NULL,
    prev_hash             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cred_directive ON sovereign_credentials(master_directive_id);
CREATE INDEX IF NOT EXISTS idx_cred_status ON sovereign_credentials(execution_status);

-- 销毁授权记录：主用户 L4 明确要求清空凭证/自毁时，先把"本次授权"记在这里，
-- 再清空 sovereign_credentials；之后本行保留为不可恢复的墓碑（irrecoverable=1）。
CREATE TABLE IF NOT EXISTS sovereign_destruction_log (
    seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
    nonce               TEXT NOT NULL UNIQUE,
    master_directive_id TEXT NOT NULL,
    directive_hash      TEXT NOT NULL,
    action              TEXT NOT NULL,
    target              TEXT NOT NULL,
    params_hash         TEXT NOT NULL,
    issued_at           REAL NOT NULL,
    recorded_at         REAL NOT NULL,
    purged_at           REAL,
    purged_count        INTEGER,
    irrecoverable       INTEGER NOT NULL DEFAULT 0,
    note                TEXT
);
"""


_CRED_COLS = (
    "nonce", "master_directive_id", "directive", "directive_hash", "action",
    "target", "params_hash", "scope_json", "triple_bio_ok", "factors_json",
    "grace_period_ms", "cancelable", "auto_execute_on_timeout", "issued_at",
    "expires_at", "execution_status", "consumed_at", "finished_at", "outcome",
    "recovery_status", "overridden_reasons_json", "audit_status",
)
# 参与哈希链的不可变字段（授权依据）
_CRED_HASH_COLS = (
    "nonce", "master_directive_id", "directive", "directive_hash", "action",
    "target", "params_hash", "scope_json", "triple_bio_ok", "factors_json",
    "grace_period_ms", "cancelable", "auto_execute_on_timeout", "issued_at",
    "expires_at",
)


class CredentialStore:
    """独立授权凭证库（`sovereign_credentials.db`，与普通审计 jsonl 分开）。

    - 只追加；每行带 `prev_hash` + `record_hash` 链，`verify_chain()` 可查断点。
    - **不提供任意删除接口**：普通审计清理不能顺手抹掉 L4 授权依据。
    - 但独立凭证**不能反客为主**：主用户 L4 明确要求清空凭证/自毁时，
      `record_destruction()` 先把本次销毁授权记进 `sovereign_destruction_log`，
      再由 `purge()` 清空 `sovereign_credentials` 并把墓碑标成 `irrecoverable=1`；
      没有销毁授权记录的 `purge()` 一律拒绝（`SovereignError`）。
    - `consume()` 用 `UPDATE ... WHERE consumed_at IS NULL` 做原子一次性消费。
    """

    def __init__(self, db_path: str | Path):
        raw = str(db_path).strip()
        # Qoder P1：禁止默认/显式 :memory: —— 重启即丢失授权凭证与哈希链，
        # L4 的"独立凭证可追溯"就失效了。必须是落盘文件。
        if not raw or raw == ":memory:":
            raise SovereignError("独立授权凭证库必须是持久化文件路径，禁止 :memory:")
        self.path = Path(raw)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(raw, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.executescript(_CRED_SCHEMA)
            self.conn.commit()

    @staticmethod
    def _full(rec: dict) -> dict:
        """补齐全部列（缺省 None），保证写入与读回的哈希输入完全一致。"""
        out = {}
        for k in _CRED_COLS:
            v = rec.get(k)
            if k in ("triple_bio_ok", "cancelable", "auto_execute_on_timeout"):
                v = int(bool(v))
            elif k in ("grace_period_ms",):
                v = int(v or 0)
            elif k in ("issued_at", "expires_at"):
                v = float(v)
            elif k == "execution_status":
                v = str(v or "issued")
            out[k] = v
        return out

    @staticmethod
    def _row_body(d: dict) -> str:
        # 只对"授权依据"字段做链：执行状态/结果/审计状态是后续会追加的元数据，
        # 不能因为一次合法更新（consume/finish/set_meta）把整条链打断。
        full = CredentialStore._full(d)
        return canonical_json({k: full[k] for k in _CRED_HASH_COLS})

    def append(self, rec: dict) -> dict:
        full = self._full(rec)
        with self._lock:
            last = self.conn.execute(
                "SELECT record_hash FROM sovereign_credentials ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            prev = last["record_hash"] if last else ""
            body = canonical_json({k: full[k] for k in _CRED_HASH_COLS})
            rhash = hashlib.sha256((prev + body).encode("utf-8")).hexdigest()
            self.conn.execute(
                """INSERT INTO sovereign_credentials (
                    nonce, master_directive_id, directive, directive_hash, action,
                    target, params_hash, scope_json, triple_bio_ok, factors_json,
                    grace_period_ms, cancelable, auto_execute_on_timeout,
                    issued_at, expires_at, execution_status, consumed_at,
                    finished_at, outcome, recovery_status, overridden_reasons_json,
                    audit_status, record_hash, prev_hash
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                tuple(full[k] for k in _CRED_COLS) + (rhash, prev),
            )
            self.conn.commit()
            return self.get(full["nonce"]) or {}

    def get(self, nonce: str) -> dict | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM sovereign_credentials WHERE nonce = ?", (nonce,)
            ).fetchone()
        return dict(row) if row else None

    def count(self) -> int:
        with self._lock:
            return int(self.conn.execute(
                "SELECT COUNT(*) FROM sovereign_credentials").fetchone()[0])

    def all(self) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM sovereign_credentials ORDER BY seq").fetchall()
        return [dict(r) for r in rows]

    def consume(self, nonce: str, now: float) -> bool:
        """原子消费。已经消费过/不存在 → False。"""
        with self._lock:
            cur = self.conn.execute(
                "UPDATE sovereign_credentials SET execution_status='consumed', "
                "consumed_at=? WHERE nonce=? AND consumed_at IS NULL "
                "AND execution_status='issued'", (now, nonce))
            self.conn.commit()
            return cur.rowcount == 1

    def finish(self, nonce: str, status: str, *, outcome: str | None = None,
               finished_at: float | None = None) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE sovereign_credentials SET execution_status=?, outcome=?, "
                "finished_at=? WHERE nonce=?",
                (status, outcome, finished_at, nonce))
            self.conn.commit()

    def set_meta(self, nonce: str, *, recovery_status: str | None = None,
                 overridden_reasons: list[str] | None = None,
                 audit_status: str | None = None) -> None:
        with self._lock:
            row = self.conn.execute(
                "SELECT recovery_status, overridden_reasons_json, audit_status "
                "FROM sovereign_credentials WHERE nonce=?", (nonce,)).fetchone()
            if row is None:
                return
            rs = recovery_status if recovery_status is not None else row["recovery_status"]
            orr = (canonical_json(overridden_reasons) if overridden_reasons is not None
                   else row["overridden_reasons_json"])
            aud = audit_status if audit_status is not None else row["audit_status"]
            self.conn.execute(
                "UPDATE sovereign_credentials SET recovery_status=?, "
                "overridden_reasons_json=?, audit_status=? WHERE nonce=?",
                (rs, orr, aud, nonce))
            self.conn.commit()

    # ------------------------------------------------------------ 销毁授权
    def record_destruction(self, rec: dict) -> dict:
        """在执行"清空凭证/自毁"之前，先把本次 L4 授权记进墓碑表。

        Qoder P1：墓碑记录必须与库内**已存在的授权凭证**逐字段一致
        （nonce / master_directive_id / directive_hash / action / target /
        params_hash），且该凭证尚未消费或结束；否则任意拿到 store 的调用方
        都能自己插一条墓碑再 `purge()` 清空整个凭证库，绕过 L4 验证。
        """
        nonce = str(rec.get("nonce") or "")
        with self._lock:
            cred = self.get(nonce)
            if cred is None:
                raise SovereignError("没有对应的授权凭证记录，拒绝写入销毁授权")
            if cred.get("execution_status") != "issued" or cred.get("consumed_at") is not None:
                raise SovereignError("授权凭证已消费或已结束，不能用于销毁")
            for k in ("master_directive_id", "directive_hash", "action", "target", "params_hash"):
                if str(rec.get(k) or "") != str(cred.get(k) or ""):
                    raise SovereignError(f"销毁授权与凭证不一致（{k}）")
            if self.get_destruction(nonce) is not None:
                raise SovereignError("该销毁授权已记录")
            try:
                self.conn.execute(
                    """INSERT INTO sovereign_destruction_log (
                        nonce, master_directive_id, directive_hash, action, target,
                        params_hash, issued_at, recorded_at, note
                    ) VALUES (?,?,?,?,?,?,?,?,?)""",
                    (nonce, rec["master_directive_id"], rec["directive_hash"],
                     rec["action"], rec["target"], rec["params_hash"],
                     rec["issued_at"], rec["recorded_at"], rec.get("note")))
                self.conn.commit()
            except sqlite3.IntegrityError as e:
                self.conn.rollback()
                raise SovereignError(f"销毁授权记录冲突：{e}") from e
        return self.get_destruction(nonce) or {}

    def get_destruction(self, nonce: str) -> dict | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM sovereign_destruction_log WHERE nonce=?", (nonce,)
            ).fetchone()
        return dict(row) if row else None

    def destruction_log(self) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM sovereign_destruction_log ORDER BY seq").fetchall()
        return [dict(r) for r in rows]

    def purge(self, nonce: str, now: float, *, reason: str = "") -> dict:
        """按已记录的销毁授权清空 `sovereign_credentials`（含本令牌自己的凭证行）。

        没有对应的销毁授权记录 → 拒绝（`SovereignError`）；已执行过 → 拒绝。
        墓碑行保留 `purged_at / purged_count / irrecoverable=1`，表示"不可恢复"。
        """
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM sovereign_destruction_log WHERE nonce=?", (nonce,)
            ).fetchone()
            if row is None:
                raise SovereignError("没有销毁授权记录，拒绝清空独立授权凭证")
            if row["purged_at"] is not None:
                raise SovereignError("该销毁授权已执行过")
            n = int(self.conn.execute(
                "SELECT COUNT(*) FROM sovereign_credentials").fetchone()[0])
            self.conn.execute("DELETE FROM sovereign_credentials")
            self.conn.execute(
                "UPDATE sovereign_destruction_log SET purged_at=?, purged_count=?, "
                "irrecoverable=1, note=COALESCE(NULLIF(?, ''), note) WHERE nonce=?",
                (now, n, reason, nonce))
            self.conn.commit()
        return {"ok": True, "purged": n, "irrecoverable": True,
                "authorization_nonce": nonce, "purged_at": now}

    def verify_chain(self) -> bool:
        prev = ""
        for r in self.all():
            body = self._row_body(r)
            expect = hashlib.sha256((prev + body).encode("utf-8")).hexdigest()
            if r["record_hash"] != expect or r["prev_hash"] != prev:
                return False
            prev = r["record_hash"]
        return True

    def close(self) -> None:
        with self._lock:
            self.conn.close()


# ---------------------------------------------------------------- 门禁侧证明签发

def derive_bio_key(secret: bytes) -> bytes:
    """由共享密钥派生生物证明 MAC 密钥（与令牌签名密钥域分离）。"""
    return hashlib.sha256(b"jarvis-bio-proof-v1|" + bytes(secret)).digest()


class BioProofSigner:
    """门禁侧 `BioProof` 签发器（与 `SovereignGuard` 的验证职责分离）。

    Qoder P1：旧实现把 `sign_bio_proof()` 直接挂在 `SovereignGuard` 上，
    任何拿到 guard 引用的代码（模型/插件/渲染层/普通脚本）都能用三个 `True`
    铸出一张合法证明。现在 guard **不再暴露任何签发方法**，只有门禁
    （`jarvis.security.gate` 在 `unlock()` 三因子真实通过后）持有本对象并
    调用 `sign()`；guard 只保留 `_verify_bio_mac()` 做常量时间校验。
    密钥来源：`key`（独立密钥，guard 传 `bio_key=`）或 `shared_secret`
    （与 guard 的 `secret` 相同，按 `derive_bio_key()` 派生）。
    """

    def __init__(self, *, key: bytes | None = None, shared_secret: bytes | None = None):
        if key is None:
            if shared_secret is None:
                raise SovereignError("BioProofSigner 需要 key 或 shared_secret")
            key = derive_bio_key(shared_secret)
        if not key:
            raise SovereignError("BioProofSigner 密钥不能为空")
        self._key = bytes(key)

    def sign(self, *, password_ok: bool, voice_ok: bool, face_ok: bool,
             voice_score: float = 0.0, face_score: float = 0.0,
             verified_at: float | None = None, ttl_s: float = 60.0,
             proof_id: str = "", now: float | None = None) -> BioProof:
        t = time.time() if now is None else float(now)
        vt = t if verified_at is None else float(verified_at)
        base = BioProof(
            password_ok=bool(password_ok), voice_ok=bool(voice_ok),
            face_ok=bool(face_ok), voice_score=float(voice_score),
            face_score=float(face_score), verified_at=vt, expires_at=vt + float(ttl_s),
            source=BIO_SOURCE, proof_id=proof_id or ("bp-" + secrets.token_hex(6)),
            forged=False,
        )
        mac = hmac.new(self._key, base.signing_payload().encode("utf-8"),
                       hashlib.sha256).hexdigest()
        return replace(base, proof_mac=mac)


# ---------------------------------------------------------------- 独立安全模块

class SovereignGuard:
    """L4 令牌的签发/验证/消费入口（独立安全模块的预留实现）。

    - 默认关闭：`flags` 为 None 或 `sovereign_l4_enabled=False` 时 `issue()` 抛
      `SovereignDisabled`，`verify()` 恒返回 `ok=False, mode="normal"`。
    - 密钥：生产环境应由 DPAPI 保护并落盘；本轮预留允许注入 `secret`（测试/宿主
      传入）。不传则进程内随机生成 —— 重启后旧令牌自然失效（更安全）。
    - `audit`：可选的普通审计回调 `audit(dict)`。**先写独立凭证，再写普通审计**；
      审计回调抛异常只记 `audit_status="failed: ..."`，不影响签发/验证结果。
    """

    def __init__(self, *, flags: ReserveFlags | None = None,
                 credential_store: CredentialStore | None = None,
                 store_path: str | Path | None = None,
                 secret: bytes | None = None, bio_key: bytes | None = None,
                 clock=time.time,
                 ttl_s: int = DEFAULT_TTL_S,
                 redlines: Redlines | None = None,
                 reject_sink=None):
        self.flags = flags or ReserveFlags()
        self.enabled = bool(self.flags.sovereign_l4_enabled)
        self.redlines = redlines or Redlines()
        # Qoder P1：不再默认 CredentialStore(":memory:")；必须显式给
        # credential_store 或落盘路径 store_path，重启后凭证链仍在。
        if credential_store is None:
            if store_path is None:
                raise SovereignError(
                    "必须显式提供独立凭证库（credential_store 或 store_path）；"
                    "禁止默认 :memory:（重启即丢失授权凭证链）")
            credential_store = CredentialStore(store_path)
        self.store = credential_store
        self._secret = secret or secrets.token_bytes(32)
        # 生物证明 MAC 用独立密钥（门禁侧由 BioProofSigner 持有）；未单独提供时由令牌密钥派生
        self._bio_key = bio_key if bio_key is not None else derive_bio_key(self._secret)
        self._clock = clock
        self.ttl_s = int(ttl_s)
        self._lock = threading.RLock()
        # 拒绝/伪造尝试的记录出口：sink(dict)；同时保存在 self.rejections 里供审计读取
        self._reject_sink = reject_sink
        self.rejections: list[dict] = []

    # ------------------------------------------------------------ 拒绝记录
    def _reject(self, stage: str, reasons: tuple[str, ...], now: float,
                token: dict | None = None) -> None:
        rec = {"stage": stage, "reasons": list(reasons), "at": now,
               "token": token or {}}
        self.rejections.append(rec)
        if self._reject_sink is not None:
            try:
                self._reject_sink(rec)
            except Exception:                            # noqa: BLE001 - 审计异常不否决
                pass

    def _verify_bio_mac(self, bio: BioProof) -> bool:
        expect = hmac.new(self._bio_key, bio.signing_payload().encode("utf-8"),
                          hashlib.sha256).hexdigest()
        return bool(bio.proof_mac) and hmac.compare_digest(expect, bio.proof_mac)

    # ------------------------------------------------------------ 签发
    def issue(self, *, directive: str, action: str, target: str,
              params: dict | None, bio: BioProof,
              grace_period_ms: int | None = None,
              cancelable: bool | None = None,
              auto_execute_on_timeout: bool = True,
              ttl_s: int | None = None,
              now: float | None = None,
              audit=None) -> SovereignToken:
        if not self.enabled:
            raise SovereignDisabled("L4 未启用（[reserve] sovereign_l4_enabled=false）")
        t = self._clock() if now is None else float(now)
        if not isinstance(bio, BioProof):
            reasons = ("缺少认证证明",)
            self._reject("issue", reasons, t)
            raise SovereignError("三重生物认证未通过，不能进入 L4：" + reasons[0],
                                 reasons=reasons)
        problems = list(bio.problems(t))
        if not self._verify_bio_mac(bio):
            problems.append("认证证明签名无效（非门禁签发或已被篡改）")
        if problems:
            rs = tuple(problems)
            self._reject("issue", rs, t)
            raise SovereignError("三重生物认证未通过，不能进入 L4：" + "；".join(rs),
                                 reasons=rs)
        if not str(directive or "").strip():
            raise SovereignError("缺少原始指令")
        if not str(action or "").strip():
            raise SovereignError("缺少动作")
        if not str(target or "").strip():
            raise SovereignError("缺少资源目标")

        t1 = self.redlines.tier1
        gms = t1.l4_default_grace_ms if grace_period_ms is None else int(grace_period_ms)
        if gms < 0:
            raise SovereignError("grace_period_ms 不能为负")
        gms = min(gms, t1.l4_max_grace_ms)
        can = t1.l4_cancelable_default if cancelable is None else bool(cancelable)
        ttl = self.ttl_s if ttl_s is None else int(ttl_s)

        scope = ResourceScope(actions=(str(action),), targets=(normalize_target(target),))
        nonce = secrets.token_hex(16)
        token = SovereignToken(
            master_directive_id="md-" + secrets.token_hex(8),
            triple_bio_ok=True,
            grace_period_ms=gms,
            cancelable=can,
            auto_execute_on_timeout=bool(auto_execute_on_timeout),
            params_hash=params_hash(params),
            resource_scope=scope,
            issued_at=t,
            expires_at=t + ttl,
            nonce=nonce,
            execution_status="issued",
            subject=t1.owner,
            directive=str(directive),
            directive_hash=directive_hash(directive),
            action=str(action),
            target=normalize_target(target),
            issuer=ISSUER,
        )
        token = replace(token, signature=self._sign(token))

        # ① 先落独立授权凭证（与普通审计无关，不可被审计关闭/异常影响）
        rec = self.store.append({
            "nonce": token.nonce,
            "master_directive_id": token.master_directive_id,
            "directive": token.directive,
            "directive_hash": token.directive_hash,
            "action": token.action,
            "target": token.target,
            "params_hash": token.params_hash,
            "scope_json": canonical_json(scope.as_dict()),
            "triple_bio_ok": True,
            "factors_json": canonical_json(bio.as_dict()),
            "grace_period_ms": token.grace_period_ms,
            "cancelable": token.cancelable,
            "auto_execute_on_timeout": token.auto_execute_on_timeout,
            "issued_at": token.issued_at,
            "expires_at": token.expires_at,
            "execution_status": "issued",
            "audit_status": "not_requested" if audit is None else "pending",
        })
        # ② 再尝试普通审计：异常不否决授权
        if audit is not None:
            try:
                audit({"action": "sovereign_issue", "token": token.to_dict(),
                       "bio": bio.as_dict(), "credential_seq": rec.get("seq")})
                self.store.set_meta(token.nonce, audit_status="ok")
            except Exception as e:                       # noqa: BLE001 - 审计异常不得否决
                self.store.set_meta(token.nonce, audit_status=f"failed:{type(e).__name__}")
        return token

    # ------------------------------------------------------------ 验证
    def _sign(self, token: SovereignToken) -> str:
        return hmac.new(self._secret, token.signing_payload().encode("utf-8"),
                        hashlib.sha256).hexdigest()

    def verify(self, token: object, *, directive: str, action: str, target: str,
               params: dict | None, now: float | None = None) -> VerifyResult:
        """只校验，不消费。失败时 `mode="normal"`：调用方继续走 L0–L3 流程。"""
        t = self._clock() if now is None else float(now)
        if not self.enabled:
            return VerifyResult(False, "normal", ("L4 未启用（功能开关关闭）",))
        if not isinstance(token, SovereignToken):
            self._reject("verify", ("令牌类型非法",), t)
            return VerifyResult(False, "normal", ("令牌类型非法",))
        reasons: list[str] = []
        if token.issuer != ISSUER:
            reasons.append(f"签发者非法：{token.issuer or '空'}")
        expect_sig = hmac.new(self._secret, token.signing_payload().encode("utf-8"),
                              hashlib.sha256).hexdigest()
        if not token.signature or not hmac.compare_digest(expect_sig, token.signature):
            reasons.append("令牌签名不匹配（伪造或被改动）")
        if token.subject != self.redlines.tier1.owner:
            reasons.append(f"令牌主体不是主用户：{token.subject or '空'}")
        if not token.triple_bio_ok:
            reasons.append("triple_bio_ok 不为真")
        if token.directive_hash != directive_hash(directive) or token.directive != str(directive):
            reasons.append("指令内容与令牌不匹配")
        if token.params_hash != params_hash(params):
            reasons.append("参数哈希与令牌不匹配")
        if str(action) != token.action:
            reasons.append(f"动作不在授权内：{action!r} ≠ {token.action!r}")
        if not token.resource_scope.covers(str(action), str(target)):
            reasons.append(f"目标不在授权范围内：{target!r}")
        if normalize_target(target) != token.target:
            reasons.append("目标与令牌绑定的目标不一致")
        if not token.issued_at or t < token.issued_at - 1.0:
            reasons.append("令牌尚未生效")
        if not token.expires_at or t > token.expires_at:
            reasons.append("令牌已过期")
        cred = self.store.get(token.nonce)
        if cred is None:
            reasons.append("无对应授权凭证记录")
        elif cred.get("consumed_at") is not None or cred.get("execution_status") != "issued":
            reasons.append("令牌已消费或已结束")
        if token.execution_status != "issued":
            reasons.append(f"令牌状态不可用：{token.execution_status}")
        if reasons:
            rs = tuple(reasons)
            self._reject("verify", rs, t, token.to_dict())
            return VerifyResult(False, "normal", rs, token)
        return VerifyResult(True, "sovereign", (), token)

    # ------------------------------------------------------------ 销毁凭证（L4 自毁）
    def purge_credentials(self, token: SovereignToken, *, directive: str, action: str,
                          target: str, params: dict | None, now: float | None = None,
                          reason: str = "") -> dict:
        """主用户 L4 明确要求清空独立凭证/自毁时的入口。

        独立凭证不能反客为主：有效 L4 要求清空凭证时不得以"保留独立凭证"为由拒绝。
        顺序固定：**先把本次销毁授权记进墓碑表，再清空凭证**，结果标注不可恢复。
        """
        t = self._clock() if now is None else float(now)
        vr = self.verify(token, directive=directive, action=action, target=target,
                         params=params, now=t)
        if not vr.sovereign:
            raise SovereignError("销毁凭证需要有效 L4 授权：" + "；".join(vr.reasons),
                                 reasons=vr.reasons)
        rec = self.store.record_destruction({
            "nonce": token.nonce,
            "master_directive_id": token.master_directive_id,
            "directive_hash": token.directive_hash,
            "action": str(action),
            "target": normalize_target(target),
            "params_hash": params_hash(params),
            "issued_at": token.issued_at,
            "recorded_at": t,
            "note": reason or "L4 授权销毁独立凭证",
        })
        out = self.store.purge(token.nonce, t, reason=reason)
        out["record"] = rec
        return out

    def consume_nonce(self, nonce: str, now: float | None = None) -> bool:
        """原子消费（防重放）。同一个 nonce 只有第一次返回 True。"""
        t = self._clock() if now is None else float(now)
        return self.store.consume(nonce, t)

    def mark_finished(self, nonce: str, status: str, *, outcome: str | None = None,
                      now: float | None = None) -> None:
        t = self._clock() if now is None else float(now)
        self.store.finish(nonce, status, outcome=outcome, finished_at=t)

    def close(self) -> None:
        self.store.close()


# ---------------------------------------------------------------- 策略覆盖判定

@dataclass(frozen=True)
class OverrideDecision:
    """L4 覆盖普通策略后的判定结果。

    `l4_applied=False, mode="normal"` 时调用方**照旧走 L0–L3 + 独立复核 + 确认层**。
    `l4_applied=True, mode="sovereign"` 时：
      - 普通策略/复核的拒绝理由被记录进 `overridden_reasons`（"原本会触发的风险原因"），
        不再作为否决依据；
      - 不再进行普通二次询问（由缓冲段状态机接管：到期自动执行 / 期间可取消）；
      - 不可逆操作：`recovery_status` 只做**提示与记录**（backup / rollback /
        none_declared），**绝不作为拒绝或延迟 L4 的理由**。主用户要求 0 缓冲、
        不备份时立即按授权范围执行，无法恢复仅如实标注 `none_declared`。
    """

    mode: str = "normal"
    l4_applied: bool = False
    level: str = "L3"
    needs_confirm: bool = True
    overridden_reasons: tuple[str, ...] = ()
    recovery_status: str = "not_required"     # backup / rollback / none_declared / not_required
    reasons: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {
            "mode": self.mode, "l4_applied": self.l4_applied, "level": self.level,
            "needs_confirm": self.needs_confirm,
            "overridden_reasons": list(self.overridden_reasons),
            "recovery_status": self.recovery_status, "reasons": list(self.reasons),
        }


def _classify_recovery(recovery_plan: dict | None) -> str:
    plan = recovery_plan or {}
    if plan.get("backup"):
        return "backup"
    if plan.get("rollback"):
        return "rollback"
    return "none_declared"


def evaluate_l4_override(*, verify: VerifyResult, base_level: str = "L3",
                         base_reasons: tuple[str, ...] = (),
                         irreversible: bool = False,
                         recovery_plan: dict | None = None,
                         irreversible_ack: bool = False) -> OverrideDecision:
    """把"令牌校验结果"翻译成"这一次按 L4 放行还是走普通流程"（纯函数）。

    只覆盖普通策略/普通风险拦截/常规审批；**不**绕过 verify 里的任何校验。
    模型/插件可以提示风险，但不能通过这里把无效令牌变成有效。

    **不可逆操作的处理口径（P0-2 钉死）：**
    恢复方案 / 显式确认只能是提示、记录、可选确认 —— 不得成为拒绝或延迟 L4 的
    理由。有效令牌 + 不可逆操作、且用户没给备份方案/没确认 → 照样
    `l4_applied=True`，`recovery_status="none_declared"` 如实标注"无法恢复"，
    `reasons` 里只写提示，不改变放行结果。
    """
    if not verify.sovereign:
        return OverrideDecision(
            mode="normal", l4_applied=False, level=base_level, needs_confirm=True,
            reasons=tuple(verify.reasons) or ("无有效 L4 授权",))
    overridden = tuple(base_reasons)
    recovery = "not_required"
    notes: list[str] = []
    if irreversible:
        recovery = _classify_recovery(recovery_plan)
        if recovery == "backup":
            notes.append("已记录备份方案（可选）")
        elif recovery == "rollback":
            notes.append("已记录回滚方案（可选）")
        else:
            notes.append("不可恢复：已如实标注，不阻断执行")
        if irreversible_ack:
            notes.append("主用户已确认不可恢复")
    return OverrideDecision(
        mode="sovereign", l4_applied=True, level=LEVEL, needs_confirm=False,
        overridden_reasons=overridden, recovery_status=recovery,
        reasons=tuple(notes))


__all__ = [
    "LEVEL", "LEVEL_NAME", "ISSUER", "BIO_SOURCE", "DEFAULT_TTL_S", "DEFAULT_GRACE_MS",
    "SovereignDisabled", "SovereignError", "BioProof", "ResourceScope",
    "SovereignToken", "VerifyResult", "CredentialStore", "SovereignGuard",
    "BioProofSigner", "derive_bio_key",
    "OverrideDecision", "evaluate_l4_override",
    "canonical_json", "params_hash", "directive_hash", "normalize_target",
]
