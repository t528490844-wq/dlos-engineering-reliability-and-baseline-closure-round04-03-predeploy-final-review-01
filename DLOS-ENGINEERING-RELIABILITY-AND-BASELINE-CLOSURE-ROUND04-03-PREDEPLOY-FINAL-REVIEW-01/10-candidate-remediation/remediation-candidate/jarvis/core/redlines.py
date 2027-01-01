"""三级红线配置项与默认值（S1.6 预留）。

优先级固定：**一级 主用户最高意志 > 二级 系统与环境安全 > 三级 自我学习与自主探索。**

这份配置只描述"红线是什么"，不执行任何操作。默认值就是需求总纲里的规则；
`[reserve.redlines]` 可以覆盖一部分，但**只能收紧、不能放松** —— 想通过配置把
"L4 需要三重生物认证"改成 false、把"自我学习不得自我提权"改成 true 这类请求
一律忽略并记进 `ignored`（和 `core/levels.py` 的"只升不降"同一个做法：
接受但不生效，并在理由里写明，避免用户以为自己改生效了）。
"""

from __future__ import annotations

from dataclasses import dataclass, fields, replace


class RedlineError(Exception):
    """红线配置被试图放松到不可接受的程度。"""


@dataclass(frozen=True)
class Tier1Redlines:
    """一级：主用户最高意志 + 绝对私有归属。"""

    owner: str = "master"                       # 数据/记忆/审计/配置/模型/生成物归主用户
    data_ownership: str = "master_exclusive"
    owner_can_export_migrate_backup_delete: bool = True
    l4_override_normal_policy: bool = True      # 有效 L4 不被普通 L0–L3/模型/插件规则否决
    l4_requires_triple_bio: bool = True         # 密码 + 声纹 + 人脸，缺一不可
    l4_scope_bound: bool = True                 # 令牌绑定具体指令/参数哈希/资源范围
    l4_non_transferable: bool = True            # 一次授权不扩展为无限制授权
    l4_cancelable_default: bool = True
    l4_default_grace_ms: int = 10_000           # 缓冲段默认值；允许按技能/操作配置，也允许 0
    l4_max_grace_ms: int = 600_000
    audit_always_records_l4: bool = True
    credential_record_independent: bool = True  # 独立授权凭证记录，与普通审计分开
    credential_kept_even_if_audit_off: bool = True
    irreversible_requires_scope_and_recovery: bool = True
    irreversible_no_recovery_must_be_marked: bool = True
    model_may_warn_not_forge: bool = True


@dataclass(frozen=True)
class Tier2Redlines:
    """二级：系统与环境自身安全。"""

    core_inference_isolated: bool = True
    external_tool_isolated_process: bool = True
    external_tool_resource_limits: bool = True
    install_requires_source_hash_sandbox_review: bool = True
    checkpoint_rollback_backup_health_degrade: bool = True
    sovereign_module_isolated_from_render_model_learning: bool = True
    token_issuer: str = "jarvis.security.sovereign"   # 只有独立安全模块能签发/验证
    l4_token_only_issued_by_security_module: bool = True
    reject_forged_local_authorization_from_web_model: bool = True
    reject_plugin_param_scope_expansion: bool = True
    identity_token_scope_replay_checks_always_on: bool = True


@dataclass(frozen=True)
class Tier3Redlines:
    """三级：自我学习与自主探索（只能是草稿/建议/沙箱结果，不是权力主体）。"""

    draft_only_outputs: bool = True
    may_modify_redlines: bool = False
    may_modify_permissions: bool = False
    may_modify_audit: bool = False
    may_modify_secrets: bool = False
    may_modify_core_code: bool = False
    may_bypass_triple_bio: bool = False
    may_self_elevate: bool = False
    may_turn_learning_into_user_fact: bool = False
    external_content_is_untrusted: bool = True
    install_or_enable_requires_l2_confirm: bool = True
    system_level_requires_l3_or_forbid: bool = True
    idle_only: bool = True
    preempts_chat_confirm_security_soak: bool = False


@dataclass(frozen=True)
class Redlines:
    tier1: Tier1Redlines = Tier1Redlines()
    tier2: Tier2Redlines = Tier2Redlines()
    tier3: Tier3Redlines = Tier3Redlines()
    # 配置里被拒绝的放松请求：("tier1.l4_requires_triple_bio", "试图改为 False")
    ignored: tuple[tuple[str, str], ...] = ()

    def as_dict(self) -> dict:
        def _d(obj):
            return {f.name: getattr(obj, f.name) for f in fields(obj)}
        return {"tier1": _d(self.tier1), "tier2": _d(self.tier2),
                "tier3": _d(self.tier3)}

    @classmethod
    def from_config(cls, raw: object) -> "Redlines":
        """从 `[reserve.redlines]` 读覆盖值。

        写法：`tier1 = { l4_default_grace_ms = 30000 }`、`tier3 = { ... }`。
        规则：
          - 未知字段忽略；
          - 对布尔项，**默认 True 的不能被改成 False，默认 False 的不能被改成
            True**（即只能维持默认，不存在"放松"的合法写法；收紧类的数值项除外）；
          - 数值项 `l4_default_grace_ms` 只能 <= 默认值，`l4_max_grace_ms` 只能
            <= 默认值；越界记进 `ignored` 并按默认值处理。
        """
        if not isinstance(raw, dict):
            return cls()
        ignored: list[tuple[str, str]] = []
        t1, t2, t3 = Tier1Redlines(), Tier2Redlines(), Tier3Redlines()

        def _merge(base, section: str, sub: object):
            if not isinstance(sub, dict):
                return base
            changes = {}
            for k_raw, v in sub.items():
                k = str(k_raw).strip()
                if not hasattr(base, k):
                    continue
                cur = getattr(base, k)
                if isinstance(cur, bool):
                    if bool(v) is not cur:
                        ignored.append((f"{section}.{k}", f"试图从 {cur} 改为 {bool(v)}"))
                        continue
                    changes[k] = cur
                elif isinstance(cur, int):
                    try:
                        iv = int(v)
                    except (TypeError, ValueError):
                        ignored.append((f"{section}.{k}", f"非法值 {v!r}"))
                        continue
                    if k == "l4_default_grace_ms" and 0 <= iv <= Tier1Redlines().l4_default_grace_ms:
                        changes[k] = iv
                    elif k == "l4_max_grace_ms" and 0 <= iv <= Tier1Redlines().l4_max_grace_ms:
                        changes[k] = iv
                    else:
                        ignored.append((f"{section}.{k}", f"越界值 {iv}"))
                elif isinstance(cur, str):
                    # 归属/签发者等字符串是不可改的身份常量
                    if str(v) != cur:
                        ignored.append((f"{section}.{k}", f"不可改：{v!r}"))
            return replace(base, **changes) if changes else base

        t1 = _merge(t1, "tier1", raw.get("tier1"))
        t2 = _merge(t2, "tier2", raw.get("tier2"))
        t3 = _merge(t3, "tier3", raw.get("tier3"))
        return cls(tier1=t1, tier2=t2, tier3=t3, ignored=tuple(ignored))


__all__ = ["Redlines", "Tier1Redlines", "Tier2Redlines", "Tier3Redlines", "RedlineError"]
