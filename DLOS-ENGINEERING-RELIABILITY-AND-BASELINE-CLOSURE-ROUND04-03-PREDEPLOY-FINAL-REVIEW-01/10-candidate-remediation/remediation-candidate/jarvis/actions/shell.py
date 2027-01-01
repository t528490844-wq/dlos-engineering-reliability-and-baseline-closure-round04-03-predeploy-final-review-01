"""终端命令动作。

这是整个项目最危险的一个动作 —— 它等于把一台机器的 shell 交给
"用户 + 模型"的组合。所以设计上做了三层收束：

1. **默认 DESTRUCTIVE**：声明就是最高风险，任何命令都要人点头。
2. **复核先行**：`core/review.py` 会先扫一遍命令内容，命中
   `format` / `rm -rf` / `reg delete` / 启动解释器 之类直接禁止，
   连确认框都不弹。这一层在 handler 之前，所以不会有副作用。
3. **白名单只影响"要不要弹框"**，不影响"能不能执行"。
   命中白名单（`dir` / `git status` 这类只读诊断）时，
   在 `auto_confirm_medium = true` 的前提下可以免确认；
   但白名单永远无法让危险命令通过复核。

输出会截断到 8000 字符，避免 `dir /s` 把界面和审计一起撑爆。
超时默认 30 秒，最长 300 秒，超时即杀进程树。
"""

from __future__ import annotations

import os
from pathlib import Path

from ..core.policy import PolicyError, Risk
from ..sandbox import JobSandbox, Limits
from . import (
    ActionContext,
    ActionError,
    ActionResult,
    ActionSpec,
    ActionTimeout,
    ParamSpec,
    VerifyResult,
    register,
)

MAX_OUTPUT = 8000

# 沙箱是进程级的，一个就够。放在模块顶层是因为建 Job Object 有开销
# （内核对象 + 一次 SetInformation），每条命令重建一次纯属浪费。
# 真正隔离靠的是每次 run() 里新建的那个 job，这个对象只是"限额配置"的持有者。
_SANDBOX: JobSandbox | None = None


def sandbox_limits(cfg: dict | None = None) -> Limits:
    """从配置里读限额。写错任何一项都退回默认值 —— 限额配错不该让命令跑不了。"""
    c = cfg or {}
    def _i(key, default, lo, hi):
        try:
            v = int(c.get(key, default))
        except (TypeError, ValueError):
            return default
        return max(lo, min(hi, v))
    return Limits(
        memory_mb=_i("memory_mb", 2048, 256, 16384),
        job_memory_mb=_i("job_memory_mb", 3072, 512, 32768),
        cpu_seconds=_i("cpu_seconds", 300, 10, 3600),
        max_processes=_i("max_processes", 8, 1, 64),
    )


def configure_sandbox(cfg: dict | None) -> None:
    """启动时调一次，把 config.toml 里的 [sandbox] 装进去。"""
    global _SANDBOX
    _SANDBOX = JobSandbox(sandbox_limits(cfg))


def _sandbox() -> JobSandbox:
    global _SANDBOX
    if _SANDBOX is None:
        _SANDBOX = JobSandbox()
    return _SANDBOX


def _decode(raw: bytes) -> str:
    for enc in ("utf-8", "gbk", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _run_command_handler(args: dict, ctx: ActionContext) -> ActionResult:
    cmd = args["cmd"].strip()
    if not cmd:
        raise ActionError("命令为空")

    cwd = None
    if args.get("cwd"):
        try:
            cwd = ctx.policy.check_path(args["cwd"])
        except PolicyError as e:
            raise ActionError(str(e)) from e
        if not cwd.is_dir():
            raise ActionError(f"{cwd} 不是目录")

    timeout = int(args.get("timeout") or 30)

    # 走 Job Object：超时能杀掉整棵进程树，而 subprocess 的 timeout 只杀得掉
    # 直接子进程 —— `cmd /c node server.js` 那种情况下，node 会活下来占着端口。
    res = _sandbox().run(cmd, cwd=str(cwd) if cwd else None, timeout_s=timeout)

    out = _decode(res.stdout or b"")
    err = _decode(res.stderr or b"")
    merged = out + (("\n[stderr]\n" + err) if err.strip() else "")
    clipped = merged[:MAX_OUTPUT]

    if res.timed_out:
        raise ActionTimeout(
            res.note or f"命令超过 {timeout} 秒未结束，已终止整个进程树",
            data={"cmd": cmd, "timeout": timeout, "output": clipped,
                  "sandboxed": res.sandboxed, "pid": res.pid},
            sandboxed=res.sandboxed,
        )
    if res.returncode == -1 and not res.sandboxed and res.note:
        # 沙箱自己起不来（不是命令的问题）。如实报，别假装是命令失败。
        raise ActionError(res.note)

    note = ""
    if not res.sandboxed and res.note:
        note = f"（{res.note}）"
    return ActionResult(
        ok=res.returncode == 0,
        detail=(f"退出码 {res.returncode}"
                + ("，输出已截断" if len(merged) > MAX_OUTPUT else "") + note),
        data={
            "cmd": cmd,
            "returncode": res.returncode,
            "output": clipped,
            "truncated": len(merged) > MAX_OUTPUT,
            "cwd": str(cwd) if cwd else os.getcwd(),
            "sandboxed": res.sandboxed,
            "pid": res.pid,
        },
    )


def _run_command_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    rc = res.data.get("returncode")
    if rc is None:
        return VerifyResult(False, "没有拿到退出码，无法确认命令是否真的执行")
    if rc != 0:
        return VerifyResult(False, f"命令自身报错，退出码 {rc}")
    return VerifyResult(True, "退出码 0")


register(
    ActionSpec(
        name="run_command",
        desc="执行一条终端命令（默认需确认，只读诊断类命令可进白名单免确认）",
        params={
            "cmd": ParamSpec(str, "完整命令行", is_path=False),
            "cwd": ParamSpec(str, "工作目录（可选）", required=False, is_path=True),
            "timeout": ParamSpec(int, "超时秒数", required=False, minimum=1, maximum=300),
        },
        risk=Risk.DESTRUCTIVE,
        handler=_run_command_handler,
        verifier=_run_command_verify,
        summarize=lambda a: f"执行命令：{a.get('cmd')}",
    )
)
