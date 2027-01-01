"""ComfyUI 接入预留 —— 适配器接口、工作流 Schema、资源与安全规则（S1.6 预留）。

**本轮只冻结接口与注册位，不实现真实调用。** 没有 HTTP 客户端、没有进程启动、
没有 Web UI 嵌入；`ComfyAdapter` 的每个方法都抛 `NotImplementedError`，
`ComfyService.submit()` 在功能开关关闭时抛 `ComfyDisabled`。

定位（总纲第四节）：
- ComfyUI 是本地生成能力引擎（图像/视频/工作流），接在 Action/Tool 层与
  模型/引擎适配层，**不替代主界面、不硬嵌进 Experience Layer**。
- 独立进程/服务，通过本地回环 API 适配；Core 不加载 ComfyUI 业务代码。
- 注册到能力清单、模型注册表和技能注册表；工作流封装为技能/任务。
- 生成结果存受控目录；工作流/模型/参数/种子/结果哈希写审计。
- Echo 状态可联动 THINKING/PRESENTATION，全息卡只展示进度与结果，
  不与形态引擎强耦合。

资源规则（RX 9070 XT 16GB）：主对话/代码/路由/安全优先；按需启动/卸载；
显存不足排队或拒绝并说明；ComfyUI 崩溃不能拖垮 Core（独立进程 + 超时强杀）；
`admit_resources()` 是这条规则的纯函数预留。

安全规则：自定义节点默认禁止自动安装/自动执行；安装需来源白名单 + 哈希/签名 +
依赖清单 + 沙箱试运行 + 最小权限 + 可卸载 + 审计；未知节点/工作流默认 L2/L3
确认；禁止自动读密钥/系统目录/浏览器凭据/默认外发；L4 可覆盖普通安装审批，
但不得自动扩大授权目标 —— `WorkflowRegistry.authorize()` 用 `l4_scope_ok`
表达"令牌是否精确绑定了这个 workflow_id"。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .reserve_flags import ReserveFlags


class ComfyDisabled(RuntimeError):
    """ComfyUI 能力开关关闭（默认）。"""


class ComfyError(RuntimeError):
    """ComfyUI 适配器/工作流被拒绝或调用失败。"""


# 能力清单登记位（给未来的 registry 读；本轮不接线）
CAPABILITY = {
    "id": "comfyui",
    "kind": "generation",
    "title": "ComfyUI 本地生成（图像/视频/工作流）",
    "flag": "comfyui_enabled",
    "adapter": "jarvis.core.comfy.ComfyAdapter",
    "risk_default": "L2",
    "isolated_process": True,
}

# 内置可信节点（预留白名单；不在表里的节点一律按"自定义节点"走审核）
BUILTIN_NODES = frozenset({
    "CheckpointLoaderSimple", "CLIPTextEncode", "KSampler", "VAEDecode",
    "VAEEncode", "EmptyLatentImage", "SaveImage", "LoadImage", "ImageScale",
    "LoraLoader", "CLIPSetLastLayer", "ConditioningCombine",
})

ALLOWED_SOURCES = frozenset({"builtin", "user"})


@dataclass(frozen=True)
class ComfyConfig:
    enabled: bool = False
    endpoint: str = "http://127.0.0.1:8188"      # 只允许回环
    max_vram_mb: int = 4096
    reserve_vram_mb: int = 1024                  # 给主模型留的显存地板
    max_concurrent: int = 1
    timeout_s: int = 300
    idle_unload_s: int = 120                     # 空闲多久卸载
    output_dir: str = "data/comfy_out"           # 受控目录
    allow_custom_nodes: bool = False             # 默认禁止自动安装/执行自定义节点
    auto_install: bool = False                   # 永不自动安装（预留字段恒 False）

    @classmethod
    def from_config(cls, raw: object) -> "ComfyConfig":
        if not isinstance(raw, dict):
            return cls()
        out = cls()
        for k, v in raw.items():
            if not hasattr(out, k):
                continue
            cur = getattr(out, k)
            if isinstance(cur, bool):
                if k == "auto_install":
                    continue                     # 不允许通过配置打开自动安装
                if isinstance(v, bool):
                    out = _replace(out, k, v)
            elif isinstance(cur, int) and isinstance(v, (int, float)) and not isinstance(v, bool):
                out = _replace(out, k, int(v))
            elif isinstance(cur, str) and isinstance(v, str):
                if k == "endpoint" and not (v.startswith("http://127.0.0.1") or
                                            v.startswith("http://localhost") or
                                            v.startswith("http://[::1]")):
                    continue                     # 非回环地址拒绝（禁止默认外发）
                out = _replace(out, k, v)
        return out


def _replace(obj: ComfyConfig, k: str, v: Any) -> ComfyConfig:
    from dataclasses import replace
    return replace(obj, **{k: v})


@dataclass(frozen=True)
class WorkflowSpec:
    """一个 ComfyUI 工作流的声明（冻结 Schema）。"""

    workflow_id: str
    title: str
    params_schema: dict = field(default_factory=dict)
    risk: str = "L2"                  # L2 确认 / L3 强认证；未知节点默认 L3
    source: str = "user"              # builtin / user / unknown
    nodes: tuple[str, ...] = ()
    workflow_sha256: str = ""
    output_dir: str = ""
    timeout_s: int = 300
    max_vram_mb: int = 4096
    enabled: bool = True
    approved: bool = False            # 审核通过（来源/哈希/签名/沙箱试运行）
    seed_field: str = "seed"

    def has_custom_nodes(self) -> bool:
        return any(n not in BUILTIN_NODES for n in self.nodes)

    def to_dict(self) -> dict:
        return {
            "workflow_id": self.workflow_id, "title": self.title,
            "params_schema": self.params_schema, "risk": self.risk,
            "source": self.source, "nodes": list(self.nodes),
            "workflow_sha256": self.workflow_sha256,
            "output_dir": self.output_dir, "timeout_s": self.timeout_s,
            "max_vram_mb": self.max_vram_mb, "enabled": self.enabled,
            "approved": self.approved,
        }


@dataclass(frozen=True)
class AuthResult:
    allowed: bool
    requires_confirmation: bool
    risk: str
    reasons: tuple[str, ...] = ()
    level_needed: str = "L2"

    def as_dict(self) -> dict:
        return {"allowed": self.allowed,
                "requires_confirmation": self.requires_confirmation,
                "risk": self.risk, "reasons": list(self.reasons),
                "level_needed": self.level_needed}


class WorkflowRegistry:
    """工作流注册表 + 授权判定（纯内存，预留）。"""

    def __init__(self) -> None:
        self._items: dict[str, WorkflowSpec] = {}

    def register(self, spec: WorkflowSpec) -> WorkflowSpec:
        if not spec.workflow_id or not str(spec.workflow_id).strip():
            raise ComfyError("workflow_id 不能为空")
        sha = str(spec.workflow_sha256 or "").lower()
        if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            raise ComfyError("workflow_sha256 必须是 64 位十六进制（来源/哈希校验的预留字段）")
        if spec.source not in ALLOWED_SOURCES and spec.source != "unknown":
            raise ComfyError(f"未知来源：{spec.source!r}")
        if spec.output_dir and (".." in spec.output_dir.replace("\\", "/").split("/")):
            raise ComfyError("output_dir 不允许路径穿越")
        self._items[spec.workflow_id] = spec
        return spec

    def get(self, workflow_id: str) -> WorkflowSpec | None:
        return self._items.get(workflow_id)

    def list(self) -> list[WorkflowSpec]:
        return list(self._items.values())

    def authorize(self, workflow_id: str, *, l4_scope_ok: bool = False,
                  allow_custom: bool | None = None) -> AuthResult:
        """能不能执行这个工作流。

        - 未注册 → 拒绝（未授权工作流不得执行）。
        - 禁用 → 拒绝。
        - 含未审核自定义节点 / 来源未知 → 默认拒绝并要求 L2/L3 确认；即使
          `allow_custom` 为真也只是"允许进入确认"，不会自动执行；只有
          `l4_scope_ok=True`（L4 令牌精确绑定这个 workflow_id）才直接放行。
        - 已审核（approved=True）且来源可信 → 放行（仍按 risk 走确认）。
        """
        spec = self.get(workflow_id)
        if spec is None:
            return AuthResult(False, False, "L3", ("未注册的工作流，不得执行",), "L3")
        if not spec.enabled:
            return AuthResult(False, False, spec.risk, ("工作流已禁用",), spec.risk)
        custom = spec.has_custom_nodes()
        risky = custom or spec.source == "unknown" or not spec.approved
        if risky:
            if l4_scope_ok:
                return AuthResult(True, False, "L4",
                                  ("L4 令牌精确绑定该工作流，覆盖普通安装审批",), "L4")
            if custom and not (allow_custom if allow_custom is not None else False):
                return AuthResult(False, True, "L3",
                                  ("含未审核自定义节点，禁止自动执行（需来源/哈希/沙箱审核）",),
                                  "L3")
            if spec.source == "unknown":
                return AuthResult(False, True, "L3", ("工作流来源未知，禁止执行",), "L3")
            if spec.source == "builtin":
                # 内置工作流不含自定义节点：按声明风险走确认，不要求额外审核
                return AuthResult(True, spec.risk in ("L2", "L3"), spec.risk,
                                  ("内置工作流，按风险等级确认",), spec.risk)
            # 用户工作流尚未审核：需要 L2/L3 确认，不自动执行
            return AuthResult(False, True, "L3" if custom else "L2",
                              ("工作流尚未通过审核（来源/哈希/沙箱试运行）",),
                              "L3" if custom else "L2")
        return AuthResult(True, spec.risk in ("L2", "L3"), spec.risk,
                          ("已审核工作流",), spec.risk)


@dataclass
class ComfyJob:
    """一次生成任务的状态（全息卡/审计读这个，不碰形态引擎）。"""

    job_id: str
    workflow_id: str
    status: str = "queued"   # queued/running/done/failed/canceled/timeout/oom
    params_hash: str = ""
    seed: int | None = None
    created_at: float = 0.0
    started_at: float | None = None
    finished_at: float | None = None
    result_paths: list[str] = field(default_factory=list)
    result_hash: str = ""
    error: str = ""

    def audit_fields(self) -> dict:
        """写审计的字段（工作流/模型/参数/种子/结果哈希）。"""
        return {
            "workflow_id": self.workflow_id,
            "params_hash": self.params_hash,
            "seed": self.seed,
            "result_paths": list(self.result_paths),
            "result_hash": self.result_hash,
            "status": self.status,
            "job_id": self.job_id,
            "error": self.error,
        }


def admit_resources(need_vram_mb: int, free_vram_mb: int, *,
                    reserve_mb: int = 1024,
                    chat_priority: bool = True) -> str:
    """显存准入纯函数：`run` / `queue` / `refuse`。

    - 主对话/确认优先：留出 `reserve_mb` 地板后还够 → run；
    - 够用但会吃掉地板 → queue（排队等空闲/等主模型释放）；
    - 连任务本身都不够 → refuse（并应在界面上说明原因）。
    """
    need = max(0, int(need_vram_mb))
    free = max(0, int(free_vram_mb))
    floor = max(0, int(reserve_mb)) if chat_priority else 0
    if free >= need + floor:
        return "run"
    if free >= need:
        return "queue"
    return "refuse"


class ComfyAdapter:
    """ComfyUI 适配器接口（冻结）。S1.6 才实现，本轮只定义方法签名。

    实现约束：
      - 独立进程/服务，通过 `http://127.0.0.1:8188` 回环 API 调用；
      - 超时可强制终止独立进程；崩溃不得影响 Core；
      - 结果写入受控目录（`ComfyConfig.output_dir`），中间产物可清理；
      - 每次执行返回 `ComfyJob`，由调用方写审计。
    """

    name = "comfyui"
    version = "0"

    def probe(self) -> dict:
        """探测服务是否可用、空闲显存、模型列表。"""
        raise NotImplementedError("ComfyUI 适配器 S1.6 才实现（本轮仅预留接口）")

    def list_workflows(self) -> list[WorkflowSpec]:
        raise NotImplementedError("ComfyUI 适配器 S1.6 才实现（本轮仅预留接口）")

    def submit(self, workflow_id: str, params: dict, *,
               timeout_s: int | None = None, task_id: str = "") -> ComfyJob:
        raise NotImplementedError("ComfyUI 适配器 S1.6 才实现（本轮仅预留接口）")

    def status(self, job_id: str) -> ComfyJob:
        raise NotImplementedError("ComfyUI 适配器 S1.6 才实现（本轮仅预留接口）")

    def cancel(self, job_id: str) -> bool:
        raise NotImplementedError("ComfyUI 适配器 S1.6 才实现（本轮仅预留接口）")

    def collect(self, job_id: str) -> ComfyJob:
        raise NotImplementedError("ComfyUI 适配器 S1.6 才实现（本轮仅预留接口）")

    def unload(self) -> None:
        """卸载模型、释放显存（按需启动/卸载）。"""
        raise NotImplementedError("ComfyUI 适配器 S1.6 才实现（本轮仅预留接口）")


class ComfyService:
    """ComfyUI 能力的注册位 + 开关门（本轮不接任何调用方）。"""

    def __init__(self, flags: ReserveFlags | None = None, *,
                 adapter: ComfyAdapter | None = None,
                 config: ComfyConfig | None = None,
                 registry: WorkflowRegistry | None = None):
        self.flags = flags or ReserveFlags()
        self.enabled = bool(self.flags.comfyui_enabled)
        self.adapter = adapter
        self.config = config or ComfyConfig(enabled=self.enabled)
        self.registry = registry or WorkflowRegistry()

    def status(self) -> dict:
        return {
            "enabled": self.enabled,
            "adapter_registered": self.adapter is not None,
            "workflows": [w.workflow_id for w in self.registry.list()],
            "note": ("" if self.enabled else
                     "未启用（[reserve] comfyui_enabled=false）"),
            "config": {
                "endpoint": self.config.endpoint,
                "max_vram_mb": self.config.max_vram_mb,
                "reserve_vram_mb": self.config.reserve_vram_mb,
                "output_dir": self.config.output_dir,
                "allow_custom_nodes": self.config.allow_custom_nodes,
                "auto_install": False,
            },
        }

    def submit(self, workflow_id: str, params: dict, *, l4_scope_ok: bool = False,
               free_vram_mb: int | None = None, task_id: str = "") -> ComfyJob:
        if not self.enabled:
            raise ComfyDisabled("ComfyUI 未启用（[reserve] comfyui_enabled=false）")
        if self.adapter is None:
            raise ComfyError("未注册 ComfyUI 适配器")
        auth = self.registry.authorize(workflow_id, l4_scope_ok=l4_scope_ok)
        if not auth.allowed:
            raise ComfyError("工作流未获授权：" + "；".join(auth.reasons))
        spec = self.registry.get(workflow_id)
        if free_vram_mb is not None:
            verdict = admit_resources(spec.max_vram_mb, free_vram_mb,
                                      reserve_mb=self.config.reserve_vram_mb)
            if verdict != "run":
                raise ComfyError(f"显存不足（{verdict}）：需要 {spec.max_vram_mb} MB，"
                                 f"空闲 {free_vram_mb} MB")
        return self.adapter.submit(workflow_id, params,
                                   timeout_s=self.config.timeout_s, task_id=task_id)


__all__ = [
    "CAPABILITY", "BUILTIN_NODES", "ALLOWED_SOURCES", "ComfyDisabled", "ComfyError",
    "ComfyConfig", "WorkflowSpec", "AuthResult", "WorkflowRegistry", "ComfyJob",
    "ComfyAdapter", "ComfyService", "admit_resources",
]
