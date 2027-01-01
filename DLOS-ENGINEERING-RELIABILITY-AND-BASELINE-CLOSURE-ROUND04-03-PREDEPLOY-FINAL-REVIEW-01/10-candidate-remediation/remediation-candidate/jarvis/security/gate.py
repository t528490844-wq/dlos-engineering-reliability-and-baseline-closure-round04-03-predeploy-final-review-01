"""门禁：把三个因子组合成"能不能用这台管家"的判断。

设计要点：

1. **默认最严**：密码 + 至少一项生物特征。想放宽必须显式改策略，
   而且改策略这件事本身要密码。
2. **失败要付代价**：连续失败 5 次锁 5 分钟，之后每次失败翻倍，上限 1 小时。
   生物识别不是密码，猜不出来，但密码可以被穷举 —— 锁定是对密码的保护。
3. **会话在内存里**：进程重启即全部失效，必须重新认证。
   不写磁盘，就没有"会话文件被复制走"这个问题。
4. **会话有闲置超时**：默认 30 分钟。人走开忘了锁，门自己关上。
"""

from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, field

from . import face as face_mod
from . import voice as voice_mod
from .vault import POLICIES, Vault, VaultError

SESSION_TTL = 1800          # 闲置 30 分钟自动锁
FACE_THRESHOLD = 0.82
VOICE_THRESHOLD = 0.80


class GateError(Exception):
    pass


@dataclass
class Session:
    token: str
    factors: list[str]
    created_at: float
    last_seen: float
    # 生物因子的验证相似度，便于在界面上如实展示"像不像"
    scores: dict = field(default_factory=dict)

    def touch(self) -> None:
        self.last_seen = time.time()

    def expired(self, ttl: int) -> bool:
        return (time.time() - self.last_seen) > ttl


class Gate:
    def __init__(self, vault: Vault, ttl: int = SESSION_TTL):
        self.vault = vault
        self.ttl = ttl
        self._sessions: dict[str, Session] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------- 状态
    def status(self) -> dict:
        st = self.vault.status()
        st.update({
            "hardware": {
                "face": face_mod.status(),
                "voice": {
                    "mic_count": voice_mod.mic_count(),
                    "ready": voice_mod.mic_count() > 0,
                },
            },
            "thresholds": {"face": FACE_THRESHOLD, "voice": VOICE_THRESHOLD},
            "session_ttl": self.ttl,
            "active_sessions": len(self._sessions),
            "policies": POLICIES,
        })
        return st

    # ------------------------------------------------------------- 解锁
    def unlock(self, *, password: str | None = None,
               face_image=None, voice_audio=None,
               face_from_camera: bool = False,
               voice_from_mic: bool = False) -> dict:
        """按策略校验因子。

        返回结构固定，前端不需要猜：
            ok           是否放行
            session      会话令牌（ok 时才有）
            passed       通过的因子
            wrong        提交了但不匹配的因子   ← 只有非空才算"失败"
            missing      策略要求但没满足的因子 ← 密码对了但缺一项，属于"还没做完"
            unavailable  设备不可用
            reason_code  机器可读的原因，前端据此给准确文案

        因子三种结局必须分开：
          passed      通过
          mismatch    采到了，但不像你 —— 这是安全事件，必须拒绝
          unavailable 根本没采到（没麦克风/没摄像头/设备被占用）—— 这是设备故障

        为什么区分：设备坏了也拒绝，用户会被永久锁在门外（死锁）。
        所以设备故障时允许"密码单独放行"，标记 degraded 并写审计；
        "采到了但不像"绝不降级 —— 那可能是有人冒充。

        另外一条容易搞错的：**密码正确但缺第二因子，不是失败**。
        早期版本在这里无条件记一次失败，结果用户输对了密码、只是没刷脸，
        连点五次就被锁 5 分钟 —— 正确密码把人关在门外，属于设计缺陷。
        现在只有 wrong 非空（真的错了）才计入失败次数。
        """
        empty = {"ok": False, "passed": [], "wrong": [], "missing": [],
                 "unavailable": [], "scores": {}}

        if not self.vault.initialized:
            return {**empty, "reason_code": "not_initialized",
                    "reason": "尚未设置主密码", "locked_for": 0}

        wait = self.vault.locked_for()
        if wait > 0:
            return {**empty, "reason_code": "locked", "locked_for": wait,
                    "reason": f"连续失败过多，请等待 {wait} 秒"}

        policy = self.vault.policy
        passed: list[str] = []
        wrong: list[str] = []
        unavailable: list[str] = []
        scores: dict = {}
        notes: list[str] = []

        # ---- 密码
        if password is not None:
            try:
                pw_ok = self.vault.verify_password(password)
            except Exception as e:                     # scrypt 不可用等环境问题
                return {**empty, "reason_code": "crypto_error",
                        "reason": f"密码校验无法进行：{e}", "locked_for": 0}
            if pw_ok:
                passed.append("password")
                self.vault.log_attempt("password", True)
            else:
                wrong.append("password")
                self.vault.log_attempt("password", False, "密码错误")
                notes.append("密码不正确")

        # ---- 人脸
        if face_image is not None or face_from_camera:
            tpl = self._template("face")
            if tpl is None:
                unavailable.append("face")
                notes.append("还没有录入人脸")
            else:
                try:
                    img = face_mod.capture() if face_from_camera else face_image
                    emb = face_mod.embed(img)
                    sim = face_mod.similarity(emb, tpl)
                    scores["face"] = round(sim, 4)
                    if sim >= FACE_THRESHOLD:
                        passed.append("face")
                        self.vault.log_attempt("face", True, f"相似度 {sim:.3f}")
                    else:
                        wrong.append("face")
                        self.vault.log_attempt("face", False, f"相似度 {sim:.3f} 低于阈值")
                        notes.append(f"人脸不匹配（{sim:.2f} < {FACE_THRESHOLD}）")
                except face_mod.FaceError as e:
                    unavailable.append("face")
                    notes.append(f"人脸采集失败：{e}")
                    self.vault.log_attempt("face", False, f"不可用：{e}")

        # ---- 声纹
        if voice_audio is not None or voice_from_mic:
            tpl = self._template("voice")
            if tpl is None:
                unavailable.append("voice")
                notes.append("还没有录入声纹")
            else:
                try:
                    audio = voice_mod.record() if voice_from_mic else voice_audio
                    emb = voice_mod.embed(audio)
                    sim = voice_mod.similarity(emb, tpl)
                    scores["voice"] = round(sim, 4)
                    if sim >= VOICE_THRESHOLD:
                        passed.append("voice")
                        self.vault.log_attempt("voice", True, f"相似度 {sim:.3f}")
                    else:
                        wrong.append("voice")
                        self.vault.log_attempt("voice", False, f"相似度 {sim:.3f} 低于阈值")
                        notes.append(f"声纹不匹配（{sim:.2f} < {VOICE_THRESHOLD}）")
                except voice_mod.VoiceError as e:
                    unavailable.append("voice")
                    notes.append(f"声纹采集失败：{e}")
                    self.vault.log_attempt("voice", False, f"不可用：{e}")

        ok, degraded = self._decide(policy, passed, unavailable)
        if ok:
            self.vault.reset_failures()
            token = self._new_session(passed, scores)
            out = {"ok": True, "session": token, "passed": passed, "factors": passed,
                   "wrong": [], "missing": [], "unavailable": unavailable,
                   "scores": scores, "policy": policy, "notes": notes,
                   "ttl": self.ttl, "locked_for": 0, "reason_code": "ok"}
            if degraded:
                out["degraded"] = True
                out["notes"] = notes + ["生物因子不可用，已降级为仅密码放行（本次已记入审计）"]
                self.vault.log_attempt("degraded", True,
                                       "生物因子不可用，仅密码放行：" + "；".join(notes))
            return out

        missing = self._missing(policy, passed, unavailable)
        locked = self.vault.record_failure() if wrong else self.vault.locked_for()

        if wrong:
            reason_code = "bad_password" if "password" in wrong else "mismatch"
        elif missing:
            reason_code = "need_factor"
        else:
            reason_code = "denied"

        return {
            "ok": False, "passed": passed, "wrong": wrong, "missing": missing,
            "unavailable": unavailable, "scores": scores, "policy": policy,
            "notes": notes, "locked_for": locked, "reason_code": reason_code,
            "reason": "；".join(notes) or self._missing_text(missing),
        }

    def reauth(self, password: str) -> dict:
        """危险操作前的密码复核。**不发会话、不动已有会话、不看生物策略。**

        它只回答一个问题：现在坐在这台机器前的还是不是那个人。
        L3 的动作不可逆，光凭"半小时前解锁过"不够 —— 人可能忘了锁屏就走了。
        所以这里故意比 unlock 严格：不认生物因子、不认降级，
        只认主密码。也不 reset_failures，失败照样累计。
        """
        out = {"ok": False, "locked_for": 0, "reason_code": "bad_password"}
        if not self.vault.initialized:
            return {**out, "reason_code": "not_initialized",
                    "reason": "尚未设置主密码"}
        wait = self.vault.locked_for()
        if wait > 0:
            return {**out, "reason_code": "locked", "locked_for": wait,
                    "reason": f"连续失败过多，请等待 {wait} 秒"}
        try:
            ok = self.vault.verify_password(password or "")
        except Exception as e:
            return {**out, "reason_code": "crypto_error",
                    "reason": f"密码校验无法进行：{e}"}
        if ok:
            self.vault.log_attempt("password", True, "L3 危险操作复核")
            return {"ok": True, "locked_for": 0, "reason_code": "ok"}
        locked = self.vault.record_failure()
        self.vault.log_attempt("password", False, "L3 危险操作复核失败")
        return {"ok": False, "locked_for": locked, "reason_code": "bad_password",
                "reason": "密码不正确"}

    @staticmethod
    def _missing(policy: str, passed: list[str], unavailable: list[str]) -> list[str]:
        """策略还差哪些因子。用于告诉用户"密码是对的，还缺一项"，而不是笼统报错。"""
        p = set(passed)
        down = set(unavailable) & {"face", "voice"}
        if policy == "password":
            return [] if "password" in p else ["password"]
        if policy == "password+biometric":
            out = []
            if "password" not in p:
                out.append("password")
            if not (p & {"face", "voice"}) and not down:
                out.append("face|voice")
            return out
        if policy == "biometric":
            return [] if (p & {"face", "voice"}) else ["face|voice"]
        if policy == "any":
            return [] if (p or down) else ["password|face|voice"]
        return []

    @staticmethod
    def _missing_text(missing: list[str]) -> str:
        name = {"password": "密码", "face|voice": "人脸或声纹",
                "password|face|voice": "任意一项因子"}
        return "还需要：" + "、".join(name.get(m, m) for m in missing) if missing else "认证未通过"

    def _template(self, factor: str):
        try:
            raw = self.vault.get_template(factor)
        except VaultError as e:
            raise GateError(str(e)) from e
        if raw is None:
            return None
        return face_mod.from_bytes(raw) if factor == "face" else voice_mod.from_bytes(raw)

    @staticmethod
    def _decide(policy: str, passed: list[str],
                unavailable: list[str]) -> tuple[bool, bool]:
        """返回 (是否放行, 是否降级)。

        降级只发生在"生物因子设备不可用"时，绝不在"不匹配"时发生。
        """
        p = set(passed)
        has_pw = "password" in p
        has_bio = bool(p & {"face", "voice"})
        bio_down = bool(set(unavailable) & {"face", "voice"})

        if policy == "password":
            return has_pw, False
        if policy == "password+biometric":
            if has_pw and has_bio:
                return True, False
            if has_pw and bio_down:
                return True, True          # 设备坏了，不让用户被锁死
            return False, False
        if policy == "biometric":
            return has_bio, False
        if policy == "any":
            return has_pw or has_bio, False
        return False, False

    # ------------------------------------------------------------- 会话
    def _new_session(self, factors: list[str], scores: dict) -> str:
        tok = secrets.token_urlsafe(32)
        now = time.time()
        with self._lock:
            self._sessions[tok] = Session(tok, list(factors), now, now, dict(scores))
        return tok

    def check(self, token: str | None) -> bool:
        """校验会话；有效则续期。"""
        if not token:
            return False
        with self._lock:
            s = self._sessions.get(token)
            if s is None:
                return False
            if s.expired(self.ttl):
                self._sessions.pop(token, None)
                return False
            s.touch()
            return True

    def session_info(self, token: str | None) -> dict | None:
        with self._lock:
            s = self._sessions.get(token or "")
            if s is None or s.expired(self.ttl):
                return None
            return {"factors": s.factors, "scores": s.scores,
                    "idle_s": int(time.time() - s.last_seen),
                    "ttl": self.ttl}

    def lock(self, token: str | None = None) -> int:
        """锁定：不传 token 就锁全部。返回清掉的会话数。"""
        with self._lock:
            if token is None:
                n = len(self._sessions)
                self._sessions.clear()
                return n
            return 1 if self._sessions.pop(token, None) else 0

    def prune(self) -> None:
        with self._lock:
            dead = [t for t, s in self._sessions.items() if s.expired(self.ttl)]
            for t in dead:
                self._sessions.pop(t, None)
