"""模型注册表：把"哪个模型干什么"从文件名里解耦出来。

为什么需要它：v0.11 只有一个模型，角色硬编码成 `chat`。等视觉、代码模型进来，
上层（路由层）必须能问"有没有能写代码的模型"，而不是靠文件名里有没有 "coder"
去猜 —— 靠文件名猜出来的角色，改个名字就失效，而且没人知道它什么时候失效。

一条配置长这样：

    [[models]]
    name   = "Bonsai-27B"        # 给人看的名字，也是池里的键
    match  = "Bonsai"            # 文件名里包含这个就算它（不区分大小写）
    roles  = ["chat", "code"]    # 这个模型能干什么
    n_ctx  = 32768               # 不写就沿用 [inference] 的全局值
    n_gpu_layers = 99

三个刻意的决定：

1. **配置写错不能阻断启动。** 少一个字段、roles 写成字符串、文件不存在，
   都退化成"这个模型不可用"，而不是抛异常让整个程序起不来。管家不能因为
   一张清单写错了就罢工。
2. **注册表留空 = v0.11 的行为。** 没有 `[[models]]` 时，仍然"挑 models 目录里
   排序第一个 gguf，角色 chat"。老配置原样能用。
3. **match 只做子串匹配，不做 glob。** glob 看起来更强大，但 `*` 会把
   "Qwen2.5-Coder" 和 "Qwen2.5-Chat" 同时匹配上，然后按路径排序挑一个 ——
   结果取决于文件名，不取决于配置，这比不支持 glob 更糟。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

from ..contracts import KNOWN_ROLES

DEFAULT_ROLE = "chat"


@dataclass(frozen=True)
class ModelSpec:
    """一个模型的声明 + 解析后的真实路径。

    frozen 是刻意的：注册表是"事实"，池在运行时改的是自己那份状态，
    不该回头去改事实 —— 否则两个角色共用同一个 spec 时会互相覆盖。
    """

    name: str
    match: str = ""
    roles: tuple[str, ...] = (DEFAULT_ROLE,)
    n_ctx: int = 4096
    n_gpu_layers: int = 99
    path: str = ""            # 解析后填；空 = 磁盘上没找到
    # 子模型依赖（CA-05）。**现在只存不用。**
    #
    # 存它的理由：等编排器真的需要"写完代码要过一遍审查模型"时，
    # 这个关系应该从配置里读出来，而不是硬编码在编排逻辑里。硬编码的
    # 依赖关系一旦要改，改的是代码；配置里的依赖关系改的是 toml。
    #
    # 不用的理由：现在没有任何东西会去解析它。填了也不会让模型真的串起来 ——
    # 假装支持比不支持更糟，用户会以为配了就生效了。
    #
    # 存的是**角色名**不是模型名：同一个角色可以换模型，依赖关系不该跟着变。
    depends_on: tuple[str, ...] = ()

    @property
    def found(self) -> bool:
        return bool(self.path)

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "roles": list(self.roles),
            "path": self.path,
            "found": self.found,
            "n_ctx": self.n_ctx,
            "n_gpu_layers": self.n_gpu_layers,
            "depends_on": list(self.depends_on),
        }


def _as_roles(v) -> tuple[str, ...]:
    """roles 写成字符串、列表、还是漏了，都收。"""
    if v is None:
        return (DEFAULT_ROLE,)
    out = _as_names(v)
    return out or (DEFAULT_ROLE,)


def _as_names(v) -> tuple[str, ...]:
    """和 _as_roles 一样收，但**空就是空**，不兜底成 chat。

    depends_on 用它：依赖关系没有"默认依赖 chat"这回事，
    把空值兜底成 chat 等于凭空造出一条依赖。
    """
    if v is None:
        return ()
    if isinstance(v, str):
        items = [x.strip() for x in v.replace(";", ",").split(",")]
    elif isinstance(v, (list, tuple, set)):
        items = [str(x).strip() for x in v]
    else:
        return ()
    return tuple(dict.fromkeys(x for x in items if x))


class ModelRegistry:
    """一份模型清单，以及"哪个角色归哪个模型"的索引。

    解析分两步：先按配置建 spec（此时还没有路径），再扫一遍模型目录
    把 match 落到具体文件上。分开是因为"清单里有"和"磁盘上有"是两件事，
    界面要能同时显示这两件事（配了但没下载 / 下载了但没配）。
    """

    def __init__(self, models_dir: Path, specs=None, *,
                 default_n_ctx: int = 4096, default_n_gpu_layers: int = 99) -> None:
        self.models_dir = Path(models_dir)
        self._default_ctx = int(default_n_ctx)
        self._default_layers = int(default_n_gpu_layers)
        self.specs: list[ModelSpec] = []
        for raw in (specs or []):
            spec = self._parse(raw)
            if spec is not None:
                self.specs.append(spec)
        self._resolve()

    # -------------------------------------------------------------- 解析
    def _parse(self, raw: dict) -> ModelSpec | None:
        if not isinstance(raw, dict):
            return None
        match = str(raw.get("match") or "").strip()
        name = str(raw.get("name") or "").strip() or match
        match = match or name
        if not name and not match:
            return None                      # 连名字都没有，跳过这一条
        try:
            n_ctx = int(raw.get("n_ctx") or self._default_ctx)
        except (TypeError, ValueError):
            n_ctx = self._default_ctx
        try:
            layers = int(raw.get("n_gpu_layers", self._default_layers))
        except (TypeError, ValueError):
            layers = self._default_layers
        return ModelSpec(name=name, match=match, roles=_as_roles(raw.get("roles")),
                         n_ctx=n_ctx, n_gpu_layers=layers,
                         # CA-05：依赖声明落进 spec，但**没有任何代码读它**。
                         # 唯一的作用是让 C 阶段的编排器有个地方能读到它，
                         # 而不必那时候再改 ModelSpec 的形状（形状是最难改的）。
                         depends_on=_as_names(raw.get("depends_on")))

    def _resolve(self) -> None:
        """把 match 落到真实文件。找不到就留空路径，不删这条 spec ——
        "配置里有、磁盘上没有"是要显示给用户看的状态。"""
        if not self.specs:
            return
        files: list[Path] = []
        try:
            files = sorted(self.models_dir.rglob("*.gguf"))
        except OSError:
            files = []
        lowered = [(p, p.name.lower()) for p in files]
        for i, spec in enumerate(self.specs):
            key = (spec.match or spec.name).lower()
            if not key:
                continue
            for p, lname in lowered:
                if key in lname:
                    self.specs[i] = replace(spec, path=str(p))
                    break

    # -------------------------------------------------------------- 查询
    @property
    def roles(self) -> tuple[str, ...]:
        out: list[str] = []
        for s in self.specs:
            for r in s.roles:
                if r not in out:
                    out.append(r)
        return tuple(out)

    def for_role(self, role: str = DEFAULT_ROLE) -> ModelSpec | None:
        """这个角色归哪个模型。

        优先返回**磁盘上有**的那个；都找不到时返回第一个声明了该角色的 spec，
        这样界面能说出"code 角色配了 Qwen-Coder，但文件没找到"，
        而不是一句"没有可用模型"。
        """
        role = str(role or DEFAULT_ROLE)
        declared: ModelSpec | None = None
        for s in self.specs:
            if role not in s.roles:
                continue
            if s.found:
                return s
            declared = declared or s
        return declared

    def as_list(self) -> list[dict]:
        return [s.as_dict() for s in self.specs]

    def missing(self) -> list[str]:
        return [s.name for s in self.specs if not s.found]

    def unknown_roles(self) -> list[tuple[str, str]]:
        """配置里写了、但 `KNOWN_ROLES` 里没有的角色。返回 (模型名, 角色名)。

        **不阻断启动，只是让它看得见。** 一个拼错的角色（`extarct`）不会报错，
        只会安静地多出一个没人查的角色 —— 表现是"我明明配了提纯模型，
        为什么它不用"，而配置看起来完全正常。这类问题没有提示就只能靠猜。

        反过来也不能拒绝启动：将来某个后端自带新角色（`rerank`）时，
        用旧版本代码跑它不该起不来。所以这里只收集，由调用方决定是打日志
        还是在界面上标黄。
        """
        known = set(KNOWN_ROLES)
        return [(s.name, r) for s in self.specs for r in s.roles if r not in known]
