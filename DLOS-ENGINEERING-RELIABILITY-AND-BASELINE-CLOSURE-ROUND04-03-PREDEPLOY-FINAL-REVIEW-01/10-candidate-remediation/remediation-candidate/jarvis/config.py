r"""配置与路径。

代码留在 C 盘（很小），大文件全在 E 盘：
    E:\Jarvis\models    GGUF 模型
    E:\Jarvis\runtime   llama.cpp Vulkan 运行时
    E:\Jarvis\data      记忆、审计、身份、截图
    E:\Jarvis\deps      numpy / opencv

这样 C 盘不会被模型和依赖撑爆，而 E 盘的读取速度（实测 3 GB/s）
足以让模型加载时间保持在一秒级。
"""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .isolation import (ENV_TEST_ROOT, IsolationError, initialize_test_paths, normalize,
                        pure_preflight, test_root_conflicts)

DEFAULT_ROOT = r"E:\Jarvis"


@dataclass
class Paths:
    root: Path
    data: Path
    models: Path
    runtime: Path
    deps: Path
    logs: Path | None = None
    browser_profile: Path | None = None
    cache: Path | None = None
    outputs: Path | None = None
    audit: Path | None = None

    def __post_init__(self) -> None:
        r = self.root
        if self.logs is None:
            self.logs = r / "logs"
        if self.browser_profile is None:
            self.browser_profile = r / "browser-profile"
        if self.cache is None:
            self.cache = r / "cache"
        if self.outputs is None:
            self.outputs = r / "outputs"
        if self.audit is None:
            self.audit = self.data / "audit.jsonl"

    @staticmethod
    def resolve(root: str | Path) -> "Paths":
        r = Path(os.path.expandvars(os.path.expanduser(str(root))))
        return Paths(
            root=r,
            data=r / "data",
            models=r / "models",
            runtime=r / "runtime",
            deps=r / "deps",
        )

    def writable_paths(self) -> dict[str, Path]:
        """全部可写路径的唯一来源（规范化前）。"""
        return {
            "root": self.root,
            "data": self.data,
            "models": self.models,
            "runtime": self.runtime,
            "deps": self.deps,
            "logs": self.logs,
            "browser_profile": self.browser_profile,
            "cache": self.cache,
            "outputs": self.outputs,
            "audit": self.audit,
        }

    def ensure(self) -> None:
        for d in (self.data, self.models, self.runtime, self.deps):
            d.mkdir(parents=True, exist_ok=True)

    def ensure_all(self) -> None:
        """测试模式：创建全部可写目录及父目录（审计文件本身不预建）。"""
        for d in self.writable_paths().values():
            if d == self.audit:
                d.parent.mkdir(parents=True, exist_ok=True)
            else:
                d.mkdir(parents=True, exist_ok=True)


@dataclass
class InferenceCfg:
    n_ctx: int = 4096
    n_gpu_layers: int = 99
    threads: int = 0          # 0 = 让 llama.cpp 自己决定
    temperature: float = 0.2
    startup_load: bool = True
    auto_model: str = ""      # 留空则加载 models 目录下第一个
    # 同时驻留几个模型。16GB 单卡通常只够一个；写 2 就是"切角色时把另一个也留着"，
    # 内存不够会直接 OOM —— 这个数字是给用户的显存开关，不是性能旋钮。
    max_loaded: int = 1
    # 模型注册表。留空 = 只有一个模型、角色 chat（v0.11 的行为）。
    # 每项形如 {name, match, roles, n_ctx, n_gpu_layers}，见 jarvis/inference/registry.py。
    models: list[dict] = field(default_factory=list)


@dataclass
class SecurityCfg:
    require_auth: bool = True
    session_ttl_s: int = 1800
    face_threshold: float = 0.82
    voice_threshold: float = 0.80


@dataclass
class VoiceCfg:
    """语音（D 阶段）。

    **默认全关。** 关着的时候 `st.voice is None`，快照里 `voice.available`
    是 false，界面把麦克风按钮置灰 —— 行为和"这个功能还没做"完全一样。
    打开需要两件事都到位：模型文件在、依赖装好。少一样就会在启动时
    打一行提示说清缺什么，而不是等到用户点麦克风才发现。
    """
    enabled: bool = False
    asr_model: str = ""
    mode: str = "ptt"          # ptt / vad
    tts: bool = True
    tts_rate: int = 1
    tts_volume: int = 100
    device: int = -1           # -1 = 用系统默认输入
    threads: int = 2
    # 采集点。`local` = 服务端声卡（sounddevice）；`remote` = 浏览器推 PCM。
    #
    # **默认 remote**：网页版是主要入口，而浏览器采集不需要给 Python 装
    # 音频驱动，也不会有"服务端进程独占麦克风"的问题。想在命令行里
    # 直接对着麦克风说话（不开浏览器）时才改成 local。
    source: str = "remote"
    # 唤醒词。只在 mode = "vad"（常开）时生效，PTT 模式按键即唤醒。
    wake: bool = False
    wake_words: tuple = ()
    # 离线唤醒（KWS）。开着的话音频流直接进 KeywordSpotter，喊一声就亮
    # （~30ms），不用等整句 ASR；关掉或模型缺失时落回"转写后在文本里查词"。
    kws: bool = False
    kws_model: str = ""
    kws_keywords: str = ""     # 留空 = <模型目录>/keywords.txt
    # 触发阈值。**越大越难触发** —— 调高是治误唤醒，调低是治喊不应。
    kws_threshold: float = 0.25
    # 关键词加分。句子越吵、词越短，越需要把它往上抬一点才压得住 beam。
    kws_score: float = 1.0


@dataclass
class Config:
    paths: Paths
    inference: InferenceCfg = field(default_factory=InferenceCfg)
    security: SecurityCfg = field(default_factory=SecurityCfg)
    voice: VoiceCfg = field(default_factory=VoiceCfg)
    policy: dict = field(default_factory=dict)
    router: dict = field(default_factory=dict)
    llm: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)


def plan_config(root_dir: Path, *, test_root: str | Path | None = None,
                data_dir: str | Path | None = None) -> tuple[dict, Paths, dict, Path]:
    """纯配置规划：只读 config.toml 并解析路径，不创建目录、不写任何文件。

    返回 (raw, paths, preflight_report, config_path)。供启动器/门禁在任何写入前
    调用；越界由 report["boundary_check"]=="REJECTED" 表示，由调用方决定拒绝。
    """
    p = Path(root_dir) / "config.toml"
    raw: dict = {}
    if p.exists():
        with open(p, "rb") as f:
            raw = tomllib.load(f)

    pc = raw.get("paths", {})
    iso = raw.get("isolation", {})
    env_tr = os.environ.get(ENV_TEST_ROOT)
    cfg_tr = iso.get("test_root")
    # F-ARG-ENV：显式 --test-root / 环境变量 / config [isolation].test_root 互相矛盾时
    # 一律拒绝启动（边界检查 REJECTED），不再用静默优先级掩盖。
    conflicts = test_root_conflicts(explicit=test_root, env=env_tr, config=cfg_tr)
    if test_root is not None and str(test_root).strip():
        raw_tr = str(test_root)
    elif env_tr is not None and str(env_tr).strip():
        raw_tr = env_tr
    else:
        raw_tr = cfg_tr or ""
    tr = normalize(raw_tr) if str(raw_tr).strip() else None
    explicit_data = data_dir or pc.get("data_dir")

    if tr is not None:
        # 测试模式：根与全部可写子目录均来自测试根，禁止配置默认值回退正式根。
        paths = Paths.resolve(tr)
        if explicit_data:
            paths.data = Path(os.path.expandvars(os.path.expanduser(str(explicit_data))))
    else:
        paths = Paths.resolve(pc.get("root", DEFAULT_ROOT))
        # 允许逐项覆盖（生产行为保持不变）
        if explicit_data:
            paths.data = Path(os.path.expandvars(os.path.expanduser(str(explicit_data))))
        if pc.get("models_dir"):
            paths.models = Path(os.path.expandvars(pc["models_dir"]))
        if pc.get("runtime_dir"):
            paths.runtime = Path(os.path.expandvars(pc["runtime_dir"]))
        if pc.get("deps_dir"):
            paths.deps = Path(os.path.expandvars(pc["deps_dir"]))

    report = pure_preflight(
        test_root=(str(raw_tr) if str(raw_tr).strip() else None),
        config_test_root=(str(cfg_tr) if (cfg_tr is not None and str(cfg_tr).strip()) else None),
        planned_paths=paths.writable_paths(),
        data_dir=(str(explicit_data) if explicit_data else None),
        config_source=p,
    )
    if conflicts:
        report["mode"] = "test"
        report["boundary_check"] = "REJECTED"
        report["test_root_conflicts"] = list(conflicts)
        existing = list(report.get("violations") or [])
        for item in conflicts:
            if item not in existing:
                existing.append(item)
        report["violations"] = existing
    return raw, paths, report, p


def load(root_dir: Path, *, test_root: str | Path | None = None,
         data_dir: str | Path | None = None) -> Config:
    """读 config.toml；缺失的段落用默认值补齐，不让配置错误阻断启动。

    AUTH-07：显式测试根存在时，先做纯路径预检（不创建任何目录），PASS 之后
    才建立隔离目录并固定句柄；越界抛 IsolationError，不产生任何写入。
    生产模式行为保持不变。
    """
    raw, paths, report, p = plan_config(root_dir, test_root=test_root, data_dir=data_dir)

    # 硬检查必须在任何 mkdir / 数据库 / 审计写入之前执行
    if report["mode"] == "test" and report["boundary_check"] != "PASS":
        raise IsolationError("隔离边界检查失败，拒绝启动：\n  - " + "\n  - ".join(report["violations"]))
    os.environ.setdefault("JARVIS_ISOLATION_REPORT", "")
    os.environ["JARVIS_ISOLATION_MODE"] = report["mode"]
    os.environ["JARVIS_ISOLATION_REPORT_JSON"] = json.dumps(report, ensure_ascii=False)
    if report["mode"] == "test":
        init_report = initialize_test_paths(paths)
        report = {**report, "initialized": True,
                  "guarded_dirs": init_report.get("guarded_dirs", [])}
        os.environ["JARVIS_ISOLATION_REPORT_JSON"] = json.dumps(report, ensure_ascii=False)
    else:
        paths.ensure()

    os.environ.setdefault("JARVIS_DEPS", str(paths.deps))

    ic = raw.get("inference", {})
    inf = InferenceCfg(
        n_ctx=int(ic.get("n_ctx", 4096)),
        n_gpu_layers=int(ic.get("n_gpu_layers", 99)),
        threads=int(ic.get("threads", 0)),
        temperature=float(ic.get("temperature", 0.2)),
        startup_load=bool(ic.get("startup_load", True)),
        auto_model=str(ic.get("auto_model", "")),
        max_loaded=max(1, int(ic.get("max_loaded", 1))),
        # 只做浅拷贝：注册表是"配置原文"，解析交给 registry.py。
        # config 不认识 ModelSpec，也不该认识 —— 否则改模型清单要动配置层。
        models=[dict(x) for x in (ic.get("models") or []) if isinstance(x, dict)],
    )

    sc = raw.get("security", {})
    sec = SecurityCfg(
        require_auth=bool(sc.get("require_auth", True)),
        session_ttl_s=int(sc.get("session_ttl_s", 1800)),
        face_threshold=float(sc.get("face_threshold", 0.82)),
        voice_threshold=float(sc.get("voice_threshold", 0.80)),
    )

    vc = raw.get("voice", {})
    voice = VoiceCfg(
        enabled=bool(vc.get("enabled", False)),
        asr_model=str(vc.get("asr_model", "")),
        mode=str(vc.get("mode", "ptt") or "ptt"),
        tts=bool(vc.get("tts", True)),
        tts_rate=int(vc.get("tts_rate", 1)),
        tts_volume=int(vc.get("tts_volume", 100)),
        device=int(vc.get("device", -1)),
        threads=int(vc.get("threads", 2)),
        source=str(vc.get("source", "remote") or "remote"),
        wake=bool(vc.get("wake", False)),
        wake_words=tuple(vc.get("wake_words") or ()),
        kws=bool(vc.get("kws", False)),
        kws_model=str(vc.get("kws_model", "")),
        kws_keywords=str(vc.get("kws_keywords", "")),
        kws_threshold=float(vc.get("kws_threshold", 0.25)),
        kws_score=float(vc.get("kws_score", 1.0)),
    )

    return Config(
        paths=paths,
        inference=inf,
        security=sec,
        voice=voice,
        policy=raw.get("policy", {}),
        router=raw.get("router", {}),
        llm=raw.get("llm", {}),
        raw=raw,
    )
