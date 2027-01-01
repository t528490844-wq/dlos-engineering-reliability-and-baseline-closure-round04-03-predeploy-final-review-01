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

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_ROOT = r"E:\Jarvis"


@dataclass
class Paths:
    root: Path
    data: Path
    models: Path
    runtime: Path
    deps: Path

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

    def ensure(self) -> None:
        for d in (self.data, self.models, self.runtime, self.deps):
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


def load(root_dir: Path) -> Config:
    """读 config.toml；缺失的段落用默认值补齐，不让配置错误阻断启动。"""
    p = Path(root_dir) / "config.toml"
    raw: dict = {}
    if p.exists():
        with open(p, "rb") as f:
            raw = tomllib.load(f)

    pc = raw.get("paths", {})
    paths = Paths.resolve(pc.get("root", DEFAULT_ROOT))
    # 允许逐项覆盖
    if pc.get("data_dir"):
        paths.data = Path(os.path.expandvars(pc["data_dir"]))
    if pc.get("models_dir"):
        paths.models = Path(os.path.expandvars(pc["models_dir"]))
    if pc.get("runtime_dir"):
        paths.runtime = Path(os.path.expandvars(pc["runtime_dir"]))
    if pc.get("deps_dir"):
        paths.deps = Path(os.path.expandvars(pc["deps_dir"]))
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
