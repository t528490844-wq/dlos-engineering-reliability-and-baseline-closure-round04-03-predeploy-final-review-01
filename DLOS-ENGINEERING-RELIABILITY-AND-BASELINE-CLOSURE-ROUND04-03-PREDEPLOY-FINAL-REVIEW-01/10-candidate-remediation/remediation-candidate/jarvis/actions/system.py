"""系统类动作：进程、磁盘、截图、开关程序。

全部只依赖标准库，Windows 原生可跑。
"""

from __future__ import annotations

import csv
import io
import os
import platform
import shutil
import subprocess
import time
from pathlib import Path

from ..core.policy import PolicyError, Risk
from . import (
    ActionContext,
    ActionError,
    ActionResult,
    ActionSpec,
    ParamSpec,
    VerifyResult,
    register,
)


def _run(cmd: list[str], timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        encoding="mbcs" if os.name == "nt" else "utf-8",
        errors="replace",
    )


def _process_names() -> set[str]:
    """返回当前所有进程的可执行文件名（小写）。"""
    if os.name != "nt":
        raise ActionError("当前仅实现 Windows 进程查询")
    cp = _run(["tasklist", "/FO", "CSV", "/NH"], timeout=20)
    names: set[str] = set()
    reader = csv.reader(io.StringIO(cp.stdout))
    for row in reader:
        if row:
            names.add(row[0].strip().lower())
    return names


# ---------------------------------------------------------------- list_processes

def _list_processes_handler(args: dict, ctx: ActionContext) -> ActionResult:
    names = sorted(_process_names())
    kw = (args.get("filter") or "").lower()
    if kw:
        names = [n for n in names if kw in n]
    return ActionResult(ok=True, detail=f"匹配 {len(names)} 个进程", data={"processes": names})


def _list_processes_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    procs = res.data.get("processes")
    if not isinstance(procs, list):
        return VerifyResult(False, "返回结构异常，未拿到进程列表")
    if len(procs) == 0 and not args.get("filter"):
        return VerifyResult(False, "系统至少应有若干进程，结果为空说明查询失败")
    return VerifyResult(True, f"进程表读取正常，{len(procs)} 条")


register(
    ActionSpec(
        name="list_processes",
        desc="列出正在运行的进程，可按关键字过滤",
        params={"filter": ParamSpec(str, "进程名关键字", required=False)},
        risk=Risk.SAFE,
        handler=_list_processes_handler,
        verifier=_list_processes_verify,
        summarize=lambda a: f"列出进程（过滤：{a.get('filter') or '无'}）",
    )
)


# --------------------------------------------------------------------- disk_free

def _disk_free_handler(args: dict, ctx: ActionContext) -> ActionResult:
    target = args.get("path") or "C:\\"
    usage = shutil.disk_usage(target)
    return ActionResult(
        ok=True,
        detail=f"{target} 可用 {usage.free / 1024**3:.1f} GB / 共 {usage.total / 1024**3:.1f} GB",
        data={
            "path": target,
            "free_gb": round(usage.free / 1024**3, 1),
            "total_gb": round(usage.total / 1024**3, 1),
            "used_pct": round(usage.used / usage.total * 100, 1),
        },
    )


def _disk_free_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    total = res.data.get("total_gb", 0)
    free = res.data.get("free_gb", -1)
    if total <= 0:
        return VerifyResult(False, "总容量为 0，读取失败")
    if not (0 <= free <= total):
        return VerifyResult(False, f"可用容量 {free} 不在合理范围")
    return VerifyResult(True, f"容量读数自洽（{free} / {total} GB）")


register(
    ActionSpec(
        name="disk_free",
        desc="查询磁盘剩余空间",
        params={"path": ParamSpec(str, "盘符或路径", required=False)},
        risk=Risk.SAFE,
        handler=_disk_free_handler,
        verifier=_disk_free_verify,
        summarize=lambda a: f"查询磁盘空间 {a.get('path') or 'C:'}",
        path_scope=False,
    )
)


# ------------------------------------------------------------------- system_info

def _system_info_handler(args: dict, ctx: ActionContext) -> ActionResult:
    data = {
        "os": f"{platform.system()} {platform.release()}",
        "machine": platform.machine(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "hostname": platform.node(),
    }
    return ActionResult(ok=True, detail=f"{data['os']} / {data['cpu_count']} 核", data=data)


def _system_info_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    missing = [k for k in ("os", "cpu_count") if not res.data.get(k)]
    if missing:
        return VerifyResult(False, f"缺少字段 {missing}")
    return VerifyResult(True, "系统信息字段完整")


register(
    ActionSpec(
        name="system_info",
        desc="读取本机系统信息",
        params={},
        risk=Risk.SAFE,
        handler=_system_info_handler,
        verifier=_system_info_verify,
        summarize=lambda a: "读取系统信息",
    )
)


# -------------------------------------------------------------------- screenshot

def _screenshot_handler(args: dict, ctx: ActionContext) -> ActionResult:
    out_dir = Path(ctx.data_dir) / "screenshots"
    out_dir.mkdir(parents=True, exist_ok=True)
    name = args.get("name") or time.strftime("shot_%Y%m%d_%H%M%S")
    target = (out_dir / f"{name}.png").resolve()

    ps = (
        "Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
        "$b=[System.Windows.Forms.Screen]::PrimaryScreen.Bounds;"
        "$bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height;"
        "$g=[System.Drawing.Graphics]::FromImage($bmp);"
        "$g.CopyFromScreen($b.Location,[System.Drawing.Point]::Empty,$b.Size);"
        f"$bmp.Save('{str(target).replace(os.sep, '/')}');"
        "$g.Dispose();$bmp.Dispose()"
    )
    cp = _run(["powershell", "-NoProfile", "-Command", ps], timeout=30)
    if cp.returncode != 0:
        raise ActionError(f"截图失败：{cp.stderr.strip()[:200]}")
    return ActionResult(ok=True, detail=f"已保存 {target.name}", data={"path": str(target)})


def _screenshot_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    p = Path(res.data.get("path", ""))
    if not p.exists():
        return VerifyResult(False, "截图文件不存在")
    size = p.stat().st_size
    if size < 10240:
        return VerifyResult(False, f"文件仅 {size} 字节，疑似空白或写入失败")
    return VerifyResult(True, f"文件存在，{size // 1024} KB")


register(
    ActionSpec(
        name="screenshot",
        desc="截取主屏幕并保存到数据目录",
        params={"name": ParamSpec(str, "文件名（不含扩展名）", required=False)},
        risk=Risk.SAFE,
        handler=_screenshot_handler,
        verifier=_screenshot_verify,
        summarize=lambda a: "截屏",
    )
)


# ---------------------------------------------------------------------- open_app

def _open_app_handler(args: dict, ctx: ActionContext) -> ActionResult:
    app = args["app"]
    try:
        ctx.policy.check_app(app)
    except PolicyError as e:
        raise ActionError(str(e)) from e
    subprocess.Popen(
        ["cmd", "/c", "start", "", app],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    time.sleep(2.5)
    return ActionResult(ok=True, detail=f"已发出启动指令：{app}", data={"app": app})


def _open_app_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    app = res.data.get("app", "").lower()
    if app not in _process_names():
        return VerifyResult(
            False,
            f"已发出启动指令，但 2.5 秒后进程表中没有 {app}。可能启动失败或该程序未常驻进程",
        )
    return VerifyResult(True, f"进程表中已出现 {app}")


register(
    ActionSpec(
        name="open_app",
        desc="启动白名单内的程序",
        params={"app": ParamSpec(str, "可执行文件名，如 notepad.exe")},
        risk=Risk.MEDIUM,
        handler=_open_app_handler,
        verifier=_open_app_verify,
        summarize=lambda a: f"启动 {a.get('app')}",
    )
)


# --------------------------------------------------------------------- close_app

def _close_app_handler(args: dict, ctx: ActionContext) -> ActionResult:
    app = args["app"]
    cp = _run(["taskkill", "/IM", app, "/F"], timeout=20)
    if cp.returncode != 0:
        raise ActionError(f"结束进程失败：{(cp.stderr or cp.stdout).strip()[:200]}")
    time.sleep(1.0)
    return ActionResult(ok=True, detail=f"已结束 {app}", data={"app": app})


def _close_app_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    app = res.data.get("app", "").lower()
    if app in _process_names():
        return VerifyResult(False, f"进程 {app} 仍在运行")
    return VerifyResult(True, f"进程 {app} 已消失")


register(
    ActionSpec(
        name="close_app",
        desc="强制结束指定进程（可能丢失未保存内容）",
        params={"app": ParamSpec(str, "可执行文件名，如 notepad.exe")},
        risk=Risk.DESTRUCTIVE,
        handler=_close_app_handler,
        verifier=_close_app_verify,
        summarize=lambda a: f"强制结束 {a.get('app')}",
    )
)


# -------------------------------------------------------------------- set_volume

def _wave_device() -> object:
    import ctypes

    return ctypes.windll.winmm


def _volume_level() -> int | None:
    """读当前系统音量（0-100）。读不到返回 None，不猜。"""
    import ctypes

    buf = ctypes.c_uint32(0)
    rc = _wave_device().waveOutGetVolume(None, ctypes.byref(buf))
    if rc != 0:
        return None
    left = buf.value & 0xFFFF
    return round(left * 100 / 0xFFFF)


def _set_volume_handler(args: dict, ctx: ActionContext) -> ActionResult:
    import ctypes

    level = int(args["level"])
    before = _volume_level()
    packed = ((level * 0xFFFF // 100) & 0xFFFF)
    packed = (packed << 16) | packed
    rc = _wave_device().waveOutSetVolume(None, ctypes.c_uint32(packed))
    if rc != 0:
        raise ActionError(f"设置音量失败（MMSYSERR {rc}）：当前音频设备不支持该接口")
    after = _volume_level()
    return ActionResult(
        ok=True,
        detail=f"音量 {before if before is not None else '?'} → {after if after is not None else '?'}",
        data={"before": before, "target": level, "after": after},
    )


def _set_volume_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    after = res.data.get("after")
    if after is None:
        return VerifyResult(False, "设置后读不回音量，无法确认生效")
    target = int(res.data.get("target", -1))
    if abs(after - target) > 2:
        return VerifyResult(False, f"读回 {after}，与目标 {target} 不符")
    return VerifyResult(True, f"读回音量 {after}，与目标一致")


register(
    ActionSpec(
        name="set_volume",
        desc="设置系统音量（0-100），设置后读回校验",
        params={"level": ParamSpec(int, "音量百分比", minimum=0, maximum=100)},
        risk=Risk.MEDIUM,
        handler=_set_volume_handler,
        verifier=_set_volume_verify,
        summarize=lambda a: f"把音量调到 {a.get('level')}",
    )
)


# ------------------------------------------------------------------- lock_screen

def _lock_screen_handler(args: dict, ctx: ActionContext) -> ActionResult:
    import ctypes

    ok = bool(ctypes.windll.user32.LockWorkStation())
    if not ok:
        raise ActionError("锁定工作站失败：系统拒绝了请求")
    return ActionResult(ok=True, detail="已锁定工作站", data={"locked": True})


def _lock_screen_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    # 锁屏之后进程还能继续跑，所以这里只能验证"调用被系统接受"。
    # 不写"已验证屏幕已锁" —— 那是验证不了的。
    if not res.data.get("locked"):
        return VerifyResult(False, "系统未接受锁定请求")
    return VerifyResult(True, "锁定请求已被系统接受")


register(
    ActionSpec(
        name="lock_screen",
        desc="锁定当前 Windows 工作站",
        params={},
        risk=Risk.MEDIUM,
        handler=_lock_screen_handler,
        verifier=_lock_screen_verify,
        summarize=lambda a: "锁定工作站",
    )
)
