"""Job Object 沙箱 —— 把"命令跑飞"限制在一条可回收的绳子上。

**要挡的到底是什么。**
不是恶意软件（那需要另一套东西），是**最常见的伤害**：
`dir /s` 递归到某个网络盘、一段死循环、一个吃满内存的子进程、
一条 `python -c "while 1: pass"`。它们共同的特征是"合法但不该被允许
无限下去"，而 `subprocess.run(timeout=...)` 只杀得掉**直接子进程**：

    cmd.exe /c "node server.js"      ← run 拿到的是 cmd.exe
             └── node.exe            ← 真正的元凶，timeout 杀不到

于是超时之后 cmd.exe 没了，node 还在跑，占着端口、吃着 CPU，
下一次启动就"端口被占用"。这个坑在项目里出现过。

**Job Object 是 Windows 原生的答案。**
一个 job 是一组进程的容器，容器上的限额由内核执行：
- 内存上限（进程 / 整个 job）
- CPU 时间上限（超了内核直接终止，不需要我们轮询）
- 同时存活的进程数上限
- `TerminateJobObject` 一次杀光整棵树，不管嵌套几层
- `KILL_ON_JOB_CLOSE`：句柄一关，里面的进程全灭 —— 连 Core 崩了都不留孤儿

**为什么是 CREATE_SUSPENDED。**
进程创建到加入 job 之间有一个窗口期，这时候它已经可以 fork 子进程了 ——
那些子进程会落在 job 外面，限额就漏了。所以先建出来挂在"挂起"状态，
塞进 job，再放行。放行用 `NtResumeProcess`（ntdll，未文档化但所有 NT
版本都有），因为 `subprocess` 不把主线程句柄交出来。

**做不到的事，说清楚。**
Job Object 不管文件系统、不管网络、不管注册表。它能挡住"把机器拖死"，
挡不住"把文件删了"。文件那一层由 `core/review.py` 的白名单负责 ——
两层各管一段，不要指望其中一层包打天下。
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from ctypes import wintypes
from dataclasses import dataclass, field

IS_WINDOWS = sys.platform == "win32"

# ---- 常量（WinNT.h） ----
_JobObjectExtendedLimitInformation = 9

JOB_OBJECT_LIMIT_PROCESS_TIME = 0x00000002
JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

CREATE_SUSPENDED = 0x00000004
CREATE_NO_WINDOW = 0x08000000

# 100 纳秒一个单位。CPU 时间限额用这个刻度。
_100NS = 10_000_000


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


@dataclass
class Limits:
    """默认值故意宽松。过严的限额会把正常命令杀掉，那比不限额更糟 ——
    用户会学会"关掉沙箱"，然后就再也没有沙箱了。"""

    memory_mb: int = 2048          # 单进程
    job_memory_mb: int = 3072      # 整棵树
    cpu_seconds: int = 300         # 每个进程的 CPU 时间，不是墙钟
    max_processes: int = 8

    def as_dict(self) -> dict:
        return {
            "memory_mb": self.memory_mb,
            "job_memory_mb": self.job_memory_mb,
            "cpu_seconds": self.cpu_seconds,
            "max_processes": self.max_processes,
        }


@dataclass
class SandboxResult:
    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""
    timed_out: bool = False
    killed_tree: bool = False
    pid: int = 0
    # 这次到底走没走沙箱。没走的话，界面上要能说清"限额没生效"。
    sandboxed: bool = False
    note: str = ""

    @property
    def hit_limit(self) -> bool:
        return self.timed_out or self.killed_tree


def _setup_prototypes() -> None:
    """把会用到的 Win32 函数签名钉死。

    **不钉会出人命**：ctypes 默认把返回值当 `int`（32 位）。64 位下
    句柄是 64 位的，一旦值超过 2^31 就被截断 —— 表现是
    "CloseHandle 失败 / 偶尔杀掉别的进程"，而且只在特定机器上复现。
    这种 bug 找起来比重写一遍还贵。
    """
    if not IS_WINDOWS:
        return
    k32 = ctypes.windll.kernel32
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    k32.SetInformationJobObject.restype = wintypes.BOOL
    k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    k32.AssignProcessToJobObject.restype = wintypes.BOOL
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.TerminateJobObject.restype = wintypes.BOOL
    k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.OpenThread.restype = wintypes.HANDLE
    k32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.ResumeThread.restype = wintypes.DWORD
    k32.ResumeThread.argtypes = [wintypes.HANDLE]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    try:
        ctypes.windll.ntdll.NtResumeProcess.restype = ctypes.c_long
        ctypes.windll.ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
    except Exception:
        pass


_setup_prototypes()


class _Job:
    """一个 job 句柄。用完必须 close —— KILL_ON_JOB_CLOSE 靠的就是这个。"""

    def __init__(self, limits: Limits) -> None:
        self.limits = limits
        self.handle = ctypes.windll.kernel32.CreateJobObjectW(None, None)
        if not self.handle:
            raise OSError(ctypes.get_last_error(), "CreateJobObject 失败")
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        basic = info.BasicLimitInformation
        basic.LimitFlags = (
            JOB_OBJECT_LIMIT_PROCESS_TIME
            | JOB_OBJECT_LIMIT_PROCESS_MEMORY
            | JOB_OBJECT_LIMIT_JOB_MEMORY
            | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        )
        basic.PerProcessUserTimeLimit = limits.cpu_seconds * _100NS
        basic.ActiveProcessLimit = limits.max_processes
        info.ProcessMemoryLimit = limits.memory_mb * 1024 * 1024
        info.JobMemoryLimit = limits.job_memory_mb * 1024 * 1024

        ok = ctypes.windll.kernel32.SetInformationJobObject(
            self.handle, _JobObjectExtendedLimitInformation,
            ctypes.byref(info), ctypes.sizeof(info))
        if not ok:
            err = ctypes.get_last_error()
            self.close()
            raise OSError(err, "SetInformationJobObject 失败")

    def assign(self, pid_handle: int) -> bool:
        return bool(ctypes.windll.kernel32.AssignProcessToJobObject(
            self.handle, wintypes.HANDLE(pid_handle)))

    def kill(self, code: int = 1) -> None:
        ctypes.windll.kernel32.TerminateJobObject(self.handle, code)

    def close(self) -> None:
        if getattr(self, "handle", None):
            ctypes.windll.kernel32.CloseHandle(self.handle)
            self.handle = None


def _resume(proc: subprocess.Popen) -> bool:
    """放行一个 CREATE_SUSPENDED 起来的进程。

    优先 `NtResumeProcess`（拿进程句柄就能恢复全部线程，一行搞定）。
    它失败时退回到"枚举线程 + ResumeThread"，那条路慢但用的是文档化 API。
    """
    h = int(proc._handle)  # noqa: SLF001  subprocess 的私有句柄，这里只能这么拿
    try:
        nt = ctypes.windll.ntdll
        if nt.NtResumeProcess(wintypes.HANDLE(h)) == 0:
            return True
    except Exception:
        pass

    try:
        TH32CS_SNAPTHREAD = 0x00000004
        THREAD_SUSPEND_RESUME = 0x0002

        class _THREADENTRY32(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ThreadID", wintypes.DWORD),
                ("th32OwnerProcessID", wintypes.DWORD),
                ("tpBasePri", wintypes.LONG),
                ("tpDeltaPri", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
            ]

        k32 = ctypes.windll.kernel32
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
        if snap in (0, -1):
            return False
        try:
            entry = _THREADENTRY32()
            entry.dwSize = ctypes.sizeof(_THREADENTRY32)
            ok = k32.Thread32First(snap, ctypes.byref(entry))
            resumed = 0
            while ok:
                if entry.th32OwnerProcessID == proc.pid:
                    th = k32.OpenThread(THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                    if th:
                        k32.ResumeThread(th)
                        k32.CloseHandle(th)
                        resumed += 1
                entry.dwSize = ctypes.sizeof(_THREADENTRY32)
                ok = k32.Thread32Next(snap, ctypes.byref(entry))
            return resumed > 0
        finally:
            k32.CloseHandle(snap)
    except Exception:
        return False


class JobSandbox:
    """跑一条命令，套上 Job Object。非 Windows 上自动退化成普通 subprocess。"""

    def __init__(self, limits: Limits | None = None) -> None:
        self.limits = limits or Limits()

    def available(self) -> bool:
        return IS_WINDOWS

    def run(self, cmd: str, *, cwd: str | None = None, timeout_s: float = 30,
            env: dict | None = None) -> SandboxResult:
        if not IS_WINDOWS:
            return self._plain(cmd, cwd=cwd, timeout_s=timeout_s, env=env)

        job = None
        proc = None
        try:
            job = _Job(self.limits)
            proc = subprocess.Popen(
                cmd, shell=True, cwd=cwd, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=CREATE_SUSPENDED | CREATE_NO_WINDOW,
            )
            assigned = job.assign(int(proc._handle))  # noqa: SLF001
            if not assigned:
                # 常见原因：Core 自己已经在一个 job 里（某些终端/IDE 会这么干）。
                # 这时候**不能**假装沙箱生效 —— 说清楚，然后按普通方式跑完。
                err = ctypes.get_last_error()
                job.close()
                job = None
                _resume(proc)
                return self._finish_plain(proc, timeout_s,
                                          note=f"未能加入 Job Object（错误码 {err}），"
                                               f"本次只做了超时限制")

            if not _resume(proc):
                # 加进 job 了但没放行：进程会永远挂着。杀掉，走普通路径。
                job.kill()
                job.close()
                job = None
                return self._finish_plain(proc, timeout_s,
                                          note="无法恢复挂起的进程，已改走普通路径")

            try:
                out, err = proc.communicate(timeout=timeout_s)
                return SandboxResult(
                    returncode=proc.returncode, stdout=out or b"", stderr=err or b"",
                    pid=proc.pid, sandboxed=True,
                )
            except subprocess.TimeoutExpired:
                # 杀整棵树。只 terminate 直接子进程的话，孙子进程会活下来。
                job.kill()
                try:
                    out, err = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    out, err = b"", b""
                return SandboxResult(
                    returncode=-1, stdout=out or b"", stderr=err or b"",
                    timed_out=True, killed_tree=True, pid=proc.pid, sandboxed=True,
                    note=f"超过 {timeout_s:g} 秒未结束，已终止整个进程树",
                )
        except Exception as e:
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
            return SandboxResult(
                returncode=-1, timed_out=False, sandboxed=False,
                note=f"沙箱启动失败（{type(e).__name__}: {e}），本次未执行",
            )
        finally:
            if job is not None:
                job.close()

    # ------------------------------------------------------------------ 退化路径
    def _plain(self, cmd: str, *, cwd, timeout_s, env) -> SandboxResult:
        try:
            proc = subprocess.Popen(cmd, shell=True, cwd=cwd, env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as e:
            return SandboxResult(returncode=-1, note=f"无法启动命令：{e}")
        return self._finish_plain(proc, timeout_s, note="当前平台不支持 Job Object")

    def _finish_plain(self, proc: subprocess.Popen, timeout_s: float,
                      *, note: str = "") -> SandboxResult:
        try:
            out, err = proc.communicate(timeout=timeout_s)
            return SandboxResult(returncode=proc.returncode, stdout=out or b"",
                                 stderr=err or b"", pid=proc.pid,
                                 sandboxed=False, note=note)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                out, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                out, err = b"", b""
            return SandboxResult(returncode=-1, stdout=out or b"", stderr=err or b"",
                                 timed_out=True, pid=proc.pid, sandboxed=False,
                                 note=(note + "；" if note else "")
                                      + f"超过 {timeout_s:g} 秒未结束（只杀了直接子进程）")


__all__ = ["JobSandbox", "Limits", "SandboxResult", "IS_WINDOWS"]
