"""给前端的一帧「现在是什么样」。

**事件流回答"发生了什么"，快照回答"现在是什么样"。** 这两件事不能互相替代。
只靠事件流重建状态的界面有三个必然的坑：

1. 丢帧。`pump` 的队列满过一次，中间那段就没了 —— 前端按增量算出来的状态
   和真实状态从此永久偏差，而且它自己不知道。
2. 刷新。F5 之后前端从零开始，它得把历史全部重放一遍才能知道"现在是几点"。
   历史有几千条，重放要几秒，中间界面是空的。
3. 补不齐。`resync` 只说明"你漏了"，不说明"现在是什么"。前端拿到 resync
   除了清空重来没有别的选择。

所以快照是**锚点**：拿到它，前端就等于拿到了全部真相，增量事件只负责让它保持新鲜。
每次 `state` 帧都是完整快照，不做增量补丁 —— 补丁要维护"第几版"，
一旦版本错位就是永久错位，而全量只有几十 KB，省这点带宽不值。

## 六个域

| 域 | 回答的问题 |
|---|---|
| `inference` | 模型在不在、加载没加载、什么角色 |
| `voice` | 现在是在听、在想、在说，还是闲着 |
| `tasks` | 编排器开没开、有几条在跑、每条到哪一步了 |
| `checkpoint` | 有几条能撤回 |
| `features` | 五个开关各是什么状态（决定走新路还是老路） |
| `memory` | 记了多少条、提纯跑了没 |

**字段一旦发出去就是协议。** 删字段等于破坏老前端；加字段是安全的，
前端不认识就忽略。所以这里的 dict 只增不减，注释写清每个字段为什么在。
"""

from __future__ import annotations

import time
from typing import Any

from .. import __version__


# 语音状态机的取值。和 index.html 的 `#presence[data-tone]` 一一对应，
# 也和 desktop/ball.py 的 STATE_COLOR 一一对应 —— 三处不一致的话，
# 用户会看到"界面上是青色、桌面上是灰色"。
VOICE_STATES = ("idle", "listen", "think", "talk", "confirm")


def _inference(st: Any) -> dict:
    """推理域。

    `online` / `ready` / `loading` 是三个不同的问题，不能合成一个布尔：
    - online  进程在不在（分离模式下 Inference 可能整个挂了）
    - ready   模型加载完了没（服务在、模型还在装，是两个状态）
    - loading 正在装（前端要转圈，而不是显示"离线"让人去重启）
    """
    gw = getattr(st, "inference", None)
    ep: dict = {}
    if gw is not None:
        try:
            ep = gw.endpoint() or {}
        except Exception as e:
            ep = {"error": f"{type(e).__name__}: {e}"}

    backend: dict = {}
    try:
        backend = (gw.status() if gw is not None else None) or {}
    except Exception as e:
        backend = {"error": f"{type(e).__name__}: {e}"}

    return {
        # 分离模式下 reachable 是健康检查的结果；本地模式恒 true。
        "online": bool(ep.get("reachable", True)),
        "ready": bool(ep.get("ready")),
        "loading": bool(ep.get("loading")),
        "mode": ep.get("mode", ""),
        "url": ep.get("url", ""),
        "error": ep.get("error", "") or backend.get("error", ""),
        # 写错的角色名。它不会变（除非改配置重启），但少了它，
        # "我配的 extract 为什么没生效"只能靠翻启动日志。
        "unknown_roles": ep.get("unknown_roles") or [],
        "backend": backend,
    }


def _voice(st: Any) -> dict:
    """语音域。

    没有语音模块时返回 `available: False` 而不是缺字段 —— 前端少一个字段
    就得写 `state.voice?.state || "idle"`，那种可选链会在某个时刻漏掉一处。
    字段永远在，值是"没有"。
    """
    v = getattr(st, "voice", None)
    if v is None:
        return {
            "available": False,
            "state": "idle",
            "note": "语音模块未装配",
            "asr": {"ready": False, "model": ""},
            "tts": {"ready": False, "voice": ""},
            "mode": "ptt",
            "level": 0.0,
            "last_text": "",
            "last_error": "",
        }
    try:
        d = v.snapshot()
    except Exception as e:
        return {
            "available": False, "state": "idle",
            "note": f"语音状态读取失败：{type(e).__name__}: {e}",
            "asr": {"ready": False, "model": ""},
            "tts": {"ready": False, "voice": ""},
            "mode": "ptt", "level": 0.0, "last_text": "", "last_error": "",
        }
    # 兜底：模块自己漏了哪个字段，这里补齐，前端不用写可选链
    base = {
        "available": True, "state": "idle",
        "asr": {"ready": False, "model": ""},
        "tts": {"ready": False, "voice": ""},
        "mode": "ptt", "level": 0.0, "last_text": "", "last_error": "",
    }
    base.update(d or {})
    if base.get("state") not in VOICE_STATES:
        base["state"] = "idle"
    return base


def _tasks(st: Any, limit: int) -> dict:
    """编排域。

    `list` 给的是**最近 N 条的明细**，不只是计数 —— 前端要画任务卡片，
    光有 `{tasks: 3, by_state: {running: 1}}` 画不出来。
    """
    tm = getattr(getattr(st, "brain", None), "orchestrator", None)
    store = getattr(st, "tasks", None)

    if store is None:
        return {
            "available": False,
            "enabled": False,
            "note": "任务表未启用",
            "stats": {"tasks": 0, "events": 0, "by_state": {}},
            "list": [],
            "concurrent": False,
            "workers": 0,
            "in_flight": 0,
            "stopped": False,
        }

    try:
        stats = store.stats()
    except Exception as e:
        stats = {"tasks": 0, "events": 0, "by_state": {},
                 "error": f"{type(e).__name__}: {e}"}

    try:
        rows = store.list(None, limit=limit)
    except Exception:
        rows = []

    desc = {}
    if tm is not None:
        try:
            desc = tm.describe() or {}
        except Exception:
            desc = {}

    # 明细只留前端画卡片要用的字段。整行发过去有 20 多个字段（含 args、
    # depends_on、result 全文），20 条就是几十 KB，而前端一条卡片只用得上六七个。
    # **主键叫 task_id，不是 id** —— 表里就是这么定义的，
    # 这里如果顺手写成 `id`，前端拿到的全是 null，而任务条看起来只是"没数据"。
    slim = [{
        "task_id": r.get("task_id"),
        "call_id": r.get("call_id") or "",
        "kind": r.get("type") or r.get("kind"),
        "skill": r.get("skill") or "",
        "state": r.get("state"),
        "title": (r.get("title") or r.get("request") or r.get("skill") or "")[:120],
        "created_at": r.get("created_at"),
        "updated_at": r.get("updated_at"),
        "parent_task_id": r.get("parent_task_id") or "",
        "error": (r.get("error") or "")[:200],
    } for r in rows]

    return {
        "available": True,
        "enabled": tm is not None,
        "note": "" if tm is not None else "编排器未启用（[features] orchestrator_enabled）",
        "stats": stats,
        "list": slim,
        "concurrent": bool(desc.get("concurrent")),
        "workers": int(desc.get("workers") or 0),
        "in_flight": int(desc.get("in_flight") or 0),
        "stopped": bool(desc.get("stopped")),
        "max_steps": int(desc.get("max_steps") or 0),
    }


def _checkpoint(st: Any) -> dict:
    cp = getattr(st, "checkpoints", None)
    if cp is None:
        return {"available": False, "note": "检查点未启用（[features] checkpoint_enabled）"}
    try:
        d = dict(cp.stats() or {})
        d["recent"] = cp.recent_tasks(5)
        d["available"] = True
        return d
    except Exception as e:
        return {"available": False, "note": f"{type(e).__name__}: {e}"}


def _features(st: Any) -> dict:
    fl = getattr(st, "flags", None)
    if fl is None:
        return {"flags": {}, "list": [], "note": "", "unknown": [], "legacy": []}
    try:
        return {
            "flags": fl.as_dict(),
            "list": fl.describe(),
            "note": fl.fallback_note(),
            "unknown": list(fl.unknown),
            "legacy": list(fl.legacy),
        }
    except Exception as e:
        return {"flags": {}, "list": [], "note": f"{type(e).__name__}: {e}",
                "unknown": [], "legacy": []}


def _memory(st: Any) -> dict:
    """记忆域。

    `facts` 和 `notes` 分开数：前者是"它记住的事"，后者是"提纯出来的条目"。
    合成一个总数的话，"提纯到底有没有在写"这件事就看不出来了 ——
    而提纯是本阶段要跑通的东西，必须可见。
    """
    mem = getattr(st, "memory", None)
    out: dict = {"available": mem is not None, "facts": 0, "notes": 0,
                 "distill": {"enabled": False, "last_run": None, "pending": 0}}
    if mem is None:
        return out
    try:
        out["facts"] = len(mem.all_facts())
    except Exception:
        pass
    try:
        out["notes"] = mem.count_notes()
    except Exception:
        pass
    d = getattr(st, "distiller", None)
    if d is not None:
        try:
            out["distill"] = d.stats()
            out["distill"]["enabled"] = True
        except Exception as e:
            out["distill"] = {"enabled": True, "error": f"{type(e).__name__}: {e}",
                              "last_run": None, "pending": 0}
    return out


def _system(st: Any) -> dict:
    """机器域。**给全息卡用的。**

    人形在思考时会在胸前浮出一张卡，上面写"系统状态、磁盘空间"。
    这些数字必须是真的 —— 一张永远显示 "—" 的卡比没有卡更糟，
    因为它会让人以为"监控在跑，只是没数据"。

    只读、不缓存、单次几毫秒（`disk_usage` 是一次 statfs 系统调用）。
    取不到就报 `available: False` + 原因，前端据此把整块收起来。
    """
    out: dict = {"available": True}
    try:
        import shutil as _sh
        u = _sh.disk_usage(str(getattr(st.cfg.paths, "data", ".")))
        out["disk"] = {
            "free_gb": round(u.free / (1024 ** 3), 1),
            "total_gb": round(u.total / (1024 ** 3), 1),
            "used_pct": round(u.used / u.total * 100, 1) if u.total else 0.0,
        }
    except Exception as e:
        out["disk"] = None
        out["note"] = f"{type(e).__name__}: {e}"

    try:
        import psutil  # 可选依赖，没装就走下面的 Windows 回退
        vm = psutil.virtual_memory()
        out["ram"] = {"used_pct": round(vm.percent, 1),
                      "used_gb": round(vm.used / (1024 ** 3), 1),
                      "total_gb": round(vm.total / (1024 ** 3), 1)}
        out["cpu_pct"] = round(psutil.cpu_percent(interval=None), 1)
    except Exception:
        out["ram"] = _ram_win32()

    try:
        out["uptime_s"] = int(time.time() - st.started_at)
    except Exception:
        out["uptime_s"] = None
    return out


def _ram_win32() -> dict | None:
    """没有 psutil 时的内存读数。

    **为什么值得写这段**：全息卡上"内存"那一行如果常年显示「—」，
    用户会以为监控在跑、只是没数据；显示一个真数字，卡才可信。
    `GlobalMemoryStatusEx` 是一次内核调用，不需要任何依赖。
    """
    try:
        import ctypes

        class _MEM(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        m = _MEM()
        m.dwLength = ctypes.sizeof(_MEM)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return None
        gb = 1024 ** 3
        return {"used_pct": float(m.dwMemoryLoad),
                "used_gb": round((m.ullTotalPhys - m.ullAvailPhys) / gb, 1),
                "total_gb": round(m.ullTotalPhys / gb, 1)}
    except Exception:
        return None


def build(st: Any, *, session: dict | None = None, task_limit: int = 20) -> dict:
    """整帧快照。调用方负责包成 WS 的 `state` 帧。

    `session` 传进来而不是自己去查 —— 快照不该关心 HTTP 请求，
    它只描述"服务端现在是什么样"，会话信息由调用方按需附加。
    """
    d: dict = {
        "version": __version__,
        "ts": time.time(),
        "inference": _inference(st),
        "voice": _voice(st),
        "tasks": _tasks(st, task_limit),
        "checkpoint": _checkpoint(st),
        "features": _features(st),
        "memory": _memory(st),
        "system": _system(st),
    }
    if session is not None:
        d["session"] = session
    return d


__all__ = ["build", "VOICE_STATES"]
