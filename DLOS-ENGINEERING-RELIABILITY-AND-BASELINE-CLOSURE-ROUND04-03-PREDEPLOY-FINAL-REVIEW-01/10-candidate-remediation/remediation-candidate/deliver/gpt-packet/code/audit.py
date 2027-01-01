"""审计日志 —— 追加写、防篡改、可校验。

设计原则：模型不负责汇报，汇报由审计记录渲染生成。

为什么要哈希链：原来只是"追加写 + fsync"，这只能防丢，不能防改。
任何人拿记事本删掉一行、改一个字段，文件看起来依然正常 ——
"不可静默篡改"这句话就成了空话。

现在的每一行都带：

    prev  上一行的 mac（第一行为空串）
    mac   HMAC-SHA256(key, prev + 本条内容)

于是删一行、改一个字段、调换顺序，都会在链条上留下断点，
`verify()` 能一路走到底并指出第一处断点在第几行。

为什么用 HMAC 而不是加密：审计要**可查询、可读**。加密之后每次
tail 都要解密，还会让"人肉核对审计"变得不可能。这里要的是完整性
（integrity），不是机密性（confidentiality）—— 密钥本身由 DPAPI
按当前 Windows 用户保护，别的账户拿到文件也伪造不出合法 mac。

密钥文件：`data/audit.key`（32 字节随机数，DPAPI 保护）。
丢失它等于旧记录无法再校验 —— 这比"自动重建"更安全：
自动重建会让攻击者删掉密钥再重建，链条就白做了。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..security import dpapi

_ENTROPY = b"jarvis-audit-key-v1"


@dataclass
class AuditRecord:
    ts: str
    request: str
    action: str
    args: dict
    risk: str
    status: str            # 八类：见 executor.STATUSES
    exec_ok: bool | None
    verify_ok: bool | None
    detail: str
    duration_ms: int
    # 一次调用的身份证。同一次指令如果既被拒绝过又被确认执行过，
    # 两条记录的 call_id 是同一个 —— 这是把"意图 → 判定 → 执行 → 结果"
    # 串起来的唯一办法。旧记录没有这个字段，读回来是空串。
    call_id: str = ""
    # 这次调用属于哪个任务（需求 item 6）。**可空** —— A 阶段没有编排器，
    # 每一行都是空串。加它的理由和 call_id 一样：事后要按任务查
    # "这个任务一共动过哪些东西"，而"历史上那些记录属于哪个任务"
    # 是补不出来的，只能从第一天开始记。
    task_id: str = ""
    # 状态迁移（需求 item 6）。形如 "running→succeeded"，可空。
    #
    # **为什么这个字段要落在审计里，而不是只留在 tasks.db 的 task_events。**
    # task_events 记的是"任务状态怎么变的"，审计记的是"系统做了什么"。
    # 两者的读者不同：前者是调度器回看依赖，后者是人事后追责。
    # 一旦出事，人翻的是审计；如果审计里只有"执行了一次 mv"，
    # 却说不出这次 mv 是在哪个状态变化之后发生的，那条链就断在这里。
    status_transition: str = ""
    # ---- 首字延迟（v0.24 加列，**前期不写**）
    #
    # 需求把"首字延迟"拆成两段，这个拆法是对的，因为它们是两件事：
    #
    #   perceived_first_token_ms  用户说完 → 界面出现第一个字
    #                             （含 ASR、路由、模型预填充）
    #   response_first_token_ms   模型开始生成 → 第一个 token 出来
    #                             （纯推理速度，与语音链路无关）
    #
    # 合成一个数就永远说不清"慢在听、慢在想、还是慢在说"。分开记，
    # 三个环节各自的可优化空间立刻就能看出来。
    #
    # **为什么加在审计里而不是新建 metrics 表**：这两个值天然属于
    # "这一次调用"，而审计已经有 call_id / task_id / duration_ms，
    # 关联关系是现成的。单开一张表要么冗余存一遍 call_id，要么靠时间戳
    # 做 join —— 后者在同一秒多条记录时必然出错。
    #
    # **为什么现在加而不是等埋点**：jsonl 是 schema-less 的，加字段本身
    # 不花钱；但"从哪一天开始有延迟数据"是补不出来的。先有列，
    # 埋点接上那天起就有数；没有列，那天还得先改表再等数据积累。
    #
    # 两个都是 None 时写进 jsonl 是 null。**不要**在 to_line/body 里
    # 剔掉空值 —— 两处逻辑必须完全一致，否则写入时的 mac 和校验时
    # 重算的 mac 会对不上，整条链从这一天起全部验签失败。
    perceived_first_token_ms: int | None = None
    response_first_token_ms: int | None = None
    extra: dict = field(default_factory=dict)
    # 链字段：写入时由 AuditLog 填，调用方不用管
    prev: str = ""
    mac: str = ""

    def body(self) -> str:
        """参与 mac 计算的部分：除 mac 之外的全部字段，键序固定。"""
        d = asdict(self)
        d.pop("mac", None)
        return json.dumps(d, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def to_line(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


def _canon(obj: dict) -> str:
    d = dict(obj)
    d.pop("mac", None)
    return json.dumps(d, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class AuditLog:
    def __init__(self, path: str | Path, key_path: str | Path | None = None):
        self._lock = threading.Lock()
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.touch()
        self.key_path = Path(key_path) if key_path else self.path.with_suffix(".key")
        # 先看日志里有没有签名记录：有说明这套链已经在用，密钥就不能自动重建
        signed = self._has_signed()
        self._key = self._load_key(create=not signed)
        self._head = self._last_mac()

    # ------------------------------------------------------------------ 密钥
    def _has_signed(self) -> bool:
        """日志里是否已经有带 mac 的记录。"""
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return False
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                return True      # 有坏行也当作"已在用"，宁可不解锁也不重建
            return bool(obj.get("mac"))
        return False

    def _load_key(self, *, create: bool = True) -> bytes | None:
        """读密钥。首次部署才生成；已有签名记录时缺失就保持缺失。"""
        if self.key_path.exists():
            raw = self.key_path.read_bytes()
            if raw:
                plain = dpapi.unprotect(raw, _ENTROPY) if dpapi.available() else raw
                if plain and len(plain) == 32:
                    return plain
                # 密钥坏了：不重建。重建会让已写记录的 mac 全部失效，
                # 等于给"删掉密钥重来"开了一扇门。
                return None
        if not create:
            return None
        key = os.urandom(32)
        blob = dpapi.protect(key, _ENTROPY) if dpapi.available() else key
        try:
            self.key_path.write_bytes(blob or key)
        except OSError:
            return None
        return key

    def _last_mac(self) -> str:
        """取最后一条记录的 mac，作为下一条的 prev。"""
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return ""
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                return ""
            return str(obj.get("mac") or "")
        return ""

    def _mac(self, body: str) -> str:
        if not self._key:
            return ""
        return hmac.new(self._key, body.encode("utf-8"), hashlib.sha256).hexdigest()

    # ------------------------------------------------------------------ 写
    def write(self, rec: AuditRecord) -> None:
        with self._lock:
            rec.prev = self._head
            rec.mac = self._mac(rec.body())
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(rec.to_line() + "\n")
                f.flush()
                os.fsync(f.fileno())
            self._head = rec.mac

    # ------------------------------------------------------------------ 读
    def tail(self, n: int = 20) -> list[dict]:
        lines = self.path.read_text(encoding="utf-8").splitlines()
        out = []
        for line in lines[-n:]:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def count(self) -> int:
        return sum(1 for line in self.path.read_text(encoding="utf-8").splitlines() if line.strip())

    def by_call(self, call_id: str) -> list[dict]:
        """按 call_id 取这一次调用的全部记录（按写入顺序）。

        一次调用可能留下不止一条：先被拒绝、用户改了参数再来一次、
        或者复核拒绝后又确认执行。它们共享同一个 call_id，
        这个函数就是把散落的几段拼回一条完整时间线。
        """
        want = str(call_id or "").strip()
        if not want:
            return []
        out = []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            cid = obj.get("call_id") or (obj.get("extra") or {}).get("call_id")
            if cid == want:
                out.append(obj)
        return out

    def by_task(self, task_id: str) -> list[dict]:
        """按 task_id 取这个任务下的全部记录。

        一个任务可以有多次调用（迭代、重试、子调用），所以这是 by_call 的
        上一级：先看任务线，再顺着 line 里的 call_id 看某一次具体调用。

        **读旧记录不能报错。** 加 task_id 之前的行没有这个键，
        老记录的 task_id 按空串处理 —— 于是"按任务查"永远查不到它们。
        这是可接受的：那些记录本来就不属于任何任务（那时候还没有任务）。
        """
        want = str(task_id or "").strip()
        if not want:
            return []
        out = []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if str(obj.get("task_id") or "") == want:
                out.append(obj)
        return out

    # ------------------------------------------------------------------ 校验
    def verify(self) -> dict:
        """从头走一遍链。

        返回 {ok, checked, legacy, first_bad, detail}。
        first_bad 是 1 起算的行号，便于人直接跳过去看。
        """
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError as e:
            return {"ok": False, "checked": 0, "legacy": 0, "first_bad": 0,
                    "detail": f"读取失败：{e}"}

        prev = ""
        checked = 0
        legacy = 0
        for i, line in enumerate(lines, 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                return {"ok": False, "checked": checked, "legacy": legacy, "first_bad": i,
                        "detail": f"第 {i} 行不是合法 JSON（被截断或改坏）"}

            mac = str(obj.get("mac") or "")
            if not mac:
                # 旧格式记录：无法校验内容，只能计数。之后重新起链。
                legacy += 1
                prev = ""
                continue

            if not self._key:
                return {"ok": False, "checked": checked, "legacy": legacy, "first_bad": i,
                        "detail": "审计密钥缺失或损坏，无法校验"}

            if str(obj.get("prev") or "") != prev:
                return {"ok": False, "checked": checked, "legacy": legacy, "first_bad": i,
                        "detail": f"第 {i} 行的 prev 与上一条不衔接（中间有记录被删或换序）"}

            if not hmac.compare_digest(self._mac(_canon(obj)), mac):
                return {"ok": False, "checked": checked, "legacy": legacy, "first_bad": i,
                        "detail": f"第 {i} 行内容被改过（mac 不匹配）"}

            prev = mac
            checked += 1

        detail = f"已校验 {checked} 条"
        if legacy:
            detail += f"，另有 {legacy} 条为旧格式（无 mac，仅追加写保护）"
        return {"ok": True, "checked": checked, "legacy": legacy, "first_bad": 0,
                "detail": detail}


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
