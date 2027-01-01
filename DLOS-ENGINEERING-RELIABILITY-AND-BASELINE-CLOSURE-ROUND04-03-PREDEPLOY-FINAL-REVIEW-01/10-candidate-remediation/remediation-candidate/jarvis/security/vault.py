"""身份仓库：密码、生物特征模板、访问策略、失败锁定。

三个文件，各管一件事：

    data/identity.json   密码哈希 + 策略 + 加密后的模板 + 锁定状态（可公开看，看不出秘密）
    data/identity.key    DPAPI 保护的主密钥（换 Windows 账户即失效）
    data/auth.jsonl      每次认证尝试的流水（谁、何时、用哪个因子、成败）

为什么密码和生物模板分开加密：
- 密码用 scrypt 哈希，**不可逆**，只用于"你知不知道密码"；
- 模板用主密钥加密，**可逆**（比对需要原始向量），受 DPAPI 保护。

所以即使有人拿到 identity.json，既拿不到密码，也解不开模板。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

from . import crypto, dpapi

MAX_FAILURES = 5
LOCK_SECONDS = 300

# 策略模式：需要哪些因子才能解锁
POLICIES = {
    "password": "只验密码",
    "password+biometric": "密码 + 至少一项生物特征",
    "biometric": "任意一项生物特征（不验密码）",
    "any": "任意一项因子",
}


class VaultError(Exception):
    pass


@dataclass
class AuthResult:
    ok: bool
    reason: str = ""
    factors_passed: list[str] = None
    locked_for: int = 0

    def __post_init__(self):
        if self.factors_passed is None:
            self.factors_passed = []

    def as_dict(self) -> dict:
        return {"ok": self.ok, "reason": self.reason,
                "factors": self.factors_passed, "locked_for": self.locked_for}


class Vault:
    def __init__(self, data_dir: Path):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.json_path = self.dir / "identity.json"
        self.key_path = self.dir / "identity.key"
        self.log_path = self.dir / "auth.jsonl"
        self._data: dict = self._load()
        self._master: bytes | None = None

    # ------------------------------------------------------------- 持久化
    def _load(self) -> dict:
        if not self.json_path.exists():
            return {}
        try:
            return json.loads(self.json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            # 文件损坏不能静默当成"没设置过"，否则等于绕过认证
            raise VaultError("identity.json 损坏，拒绝启动。请恢复备份或手动删除后重新初始化")

    def _save(self) -> None:
        tmp = self.json_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.json_path)

    # ------------------------------------------------------------- 初始化
    @property
    def initialized(self) -> bool:
        return bool(self._data.get("password"))

    def create(self, password: str, policy: str = "password") -> None:
        if self.initialized:
            raise VaultError("已经初始化过了，不能重复创建")
        if len(password) < 8:
            raise VaultError("密码至少 8 位")
        if policy not in POLICIES:
            raise VaultError(f"未知策略 {policy}")

        master = crypto.random_token(32).encode()[:32]
        master = os.urandom(32)
        wrapped = dpapi.protect(master)
        if wrapped is None:
            raise VaultError("DPAPI 不可用，无法安全保存主密钥（当前系统不支持或策略限制）")
        self.key_path.write_bytes(wrapped)
        self._master = master

        self._data = {
            "version": 1,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "policy": policy,
            # 用户有没有**显式**选过策略。创建时的默认值不算显式选择 ——
            # 见 policy 属性里那段说明，这决定了"录了人脸会不会把密码用户挡在门外"。
            "policy_explicit": False,
            "password": crypto.password_hash(password),
            "factors": {},
            "lockout": {"failures": 0, "until": 0},
            "key_protection": "dpapi",
        }
        self._save()

    # ------------------------------------------------------------- 主密钥
    def master_key(self) -> bytes:
        if self._master is not None:
            return self._master
        if not self.key_path.exists():
            raise VaultError("identity.key 不存在，无法解密生物特征")
        raw = self.key_path.read_bytes()
        mk = dpapi.unprotect(raw)
        if mk is None:
            raise VaultError("主密钥解不开：可能换了 Windows 账户，或 identity.key 被替换")
        if len(mk) != 32:
            raise VaultError("主密钥长度异常")
        self._master = mk
        return mk

    # ------------------------------------------------------------- 密码
    def verify_password(self, password: str) -> bool:
        rec = self._data.get("password")
        if not rec:
            return False
        return crypto.verify_password(password, rec)

    def change_password(self, old: str, new: str) -> None:
        """改密码要连模板一起重新加密 —— 否则旧密码仍是后门。"""
        if not self.verify_password(old):
            raise VaultError("原密码不正确")
        if len(new) < 8:
            raise VaultError("新密码至少 8 位")
        mk = self.master_key()
        templates = {k: self.get_template(k) for k in self._data.get("factors", {})}
        self._data["password"] = crypto.password_hash(new)
        for name, tpl in templates.items():
            if tpl is not None:
                self._data["factors"][name]["sealed"] = crypto.seal_raw(mk, tpl)
        self._save()

    # ------------------------------------------------------------- 生物模板
    def set_template(self, factor: str, template: bytes, meta: dict | None = None) -> None:
        if factor not in ("face", "voice"):
            raise VaultError(f"未知生物因子 {factor}")
        mk = self.master_key()
        self._data.setdefault("factors", {})[factor] = {
            "enabled": True,
            "sealed": crypto.seal_raw(mk, template),
            "meta": meta or {},
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        self._save()

    def get_template(self, factor: str) -> bytes | None:
        rec = (self._data.get("factors") or {}).get(factor)
        if not rec or not rec.get("enabled"):
            return None
        try:
            return crypto.open_raw(self.master_key(), rec["sealed"])
        except crypto.CryptoError as e:
            raise VaultError(f"{factor} 模板解不开：{e}") from e

    def factor_meta(self, factor: str) -> dict:
        rec = (self._data.get("factors") or {}).get(factor) or {}
        return rec.get("meta") or {}

    def remove_template(self, factor: str) -> bool:
        factors = self._data.get("factors") or {}
        if factor in factors:
            del factors[factor]
            self._save()
            return True
        return False

    def enabled_factors(self) -> list[str]:
        return [k for k, v in (self._data.get("factors") or {}).items() if v.get("enabled")]

    # ------------------------------------------------------------- 策略
    @property
    def policy(self) -> str:
        """当前**生效**的解锁策略。

        这里有一条很容易踩的坑，必须写清楚：

        "录入了一项生物特征" ≠ "用户同意每次解锁都要刷脸"。
        如果录入动作能悄悄把策略从「仅密码」升级成「密码+生物」，
        用户下次输密码就会被判为"因子不足"——在他看来就是"密码明明是对的却报错"，
        而且连续几次还会触发失败锁定，等于被自己的设备关在门外。

        所以规则是：
        - 用户没显式选过策略 → 永远只验密码，录了什么生物特征都不改变这一点；
        - 用户显式选了需要生物的策略 → 尊重它；
        - 但若策略需要生物、却一项都没录入 → 降级为仅密码，避免死锁。
        """
        p = self._data.get("policy", "password")
        if not self._data.get("policy_explicit"):
            return "password"
        if p not in POLICIES:
            return "password"
        if p != "password" and not self.enabled_factors():
            return "password"
        return p

    def set_policy(self, policy: str) -> None:
        if policy not in POLICIES:
            raise VaultError(f"未知策略 {policy}")
        if policy in ("password+biometric", "biometric", "any") and not self.enabled_factors():
            raise VaultError("还没有录入任何生物特征，不能启用生物策略")
        self._data["policy"] = policy
        self._data["policy_explicit"] = True
        self._save()

    # ------------------------------------------------------------- 锁定
    def locked_for(self) -> int:
        lo = self._data.get("lockout") or {}
        until = float(lo.get("until", 0))
        return max(0, int(until - time.time()))

    def record_failure(self) -> int:
        lo = self._data.setdefault("lockout", {"failures": 0, "until": 0})
        lo["failures"] = int(lo.get("failures", 0)) + 1
        if lo["failures"] >= MAX_FAILURES:
            # 失败越多锁越久，上限 1 小时
            over = lo["failures"] - MAX_FAILURES
            lo["until"] = time.time() + min(LOCK_SECONDS * (2 ** over), 3600)
        self._save()
        return self.locked_for()

    def reset_failures(self) -> None:
        self._data["lockout"] = {"failures": 0, "until": 0}
        self._save()

    # ------------------------------------------------------------- 认证流水
    def log_attempt(self, factor: str, ok: bool, detail: str = "") -> None:
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "factor": factor,
            "ok": ok,
            "detail": detail,
        }
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def recent_attempts(self, n: int = 20) -> list[dict]:
        if not self.log_path.exists():
            return []
        lines = self.log_path.read_text(encoding="utf-8").splitlines()[-n:]
        out = []
        for ln in lines:
            try:
                out.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
        return out

    # ------------------------------------------------------------- 概览
    def status(self) -> dict:
        return {
            "initialized": self.initialized,
            "policy": self.policy,
            "policy_text": POLICIES.get(self.policy, ""),
            "policy_explicit": bool(self._data.get("policy_explicit")),
            "factors": {
                name: {
                    "enabled": True,
                    "updated_at": rec.get("updated_at", ""),
                    "meta": rec.get("meta") or {},
                }
                for name, rec in (self._data.get("factors") or {}).items()
            },
            "enabled_factors": self.enabled_factors(),
            "locked_for": self.locked_for(),
            "key_protection": self._data.get("key_protection", "unknown"),
            "dpapi": dpapi.available(),
            "created_at": self._data.get("created_at", ""),
        }
