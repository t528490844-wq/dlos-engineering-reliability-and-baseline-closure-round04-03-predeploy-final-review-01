"""B3 · Job Object 沙箱。

验收表：**run_command 跑死循环 → 到时限被杀，Core 不受影响**。

但"Core 不受影响"这句在单测里没法直接量，真正要钉住的是更狠的一条：
**孙进程也得死**。`subprocess.run(timeout=)` 只杀得掉直接子进程，
`cmd /c node server.js` 里的 node 会活下来 —— 项目里踩过这个坑。
所以这里造一个"爷爷 → 爸爸 → 孙子"的三层结构，孙子在 4 秒后写一个
标记文件；2 秒超时；等 6 秒后标记文件**不应该存在**。

不需要 pytest，直接 python tests/test_sandbox.py
"""

from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.sandbox import IS_WINDOWS, JobSandbox, Limits, _Job  # noqa: E402

PASS, FAIL = [], []


def check(name, fn):
    try:
        fn()
        PASS.append(name)
        print(f"  [ok]   {name}")
    except AssertionError as e:
        FAIL.append((name, str(e)))
        print(f"  [FAIL] {name} -> {e}")
    except Exception as e:
        FAIL.append((name, f"{type(e).__name__}: {e}"))
        print(f"  [FAIL] {name} -> {type(e).__name__}: {e}")


def _sb(**kw) -> JobSandbox:
    return JobSandbox(Limits(**kw))


# ---------------------------------------------------------------- 1. 正常路径

def t_plain_command():
    r = _sb().run("echo sandbox-ok", timeout_s=15)
    assert r.returncode == 0, r.returncode
    assert b"sandbox-ok" in r.stdout, r.stdout
    assert r.sandboxed is True, "正常命令竟然没走沙箱"


def t_stderr_captured():
    # 用一条必然报错的命令，确认 stderr 也抓得到（否则"失败但没输出"很难查）
    r = _sb().run("dir /nonexistent-xyz", timeout_s=15)
    assert r.returncode != 0
    assert r.stderr or r.stdout, "失败命令一点输出都没抓到"


def t_cwd():
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, "mark.txt").write_text("x", encoding="utf-8")
        r = _sb().run("dir /b", cwd=tmp, timeout_s=15)
        assert r.returncode == 0
        assert b"mark.txt" in r.stdout, r.stdout


def t_job_limits_accepted():
    """结构体布局对不对，只能靠"内核收下了"来证明。

    `SetInformationJobObject` 失败会直接抛 OSError —— 字段偏移错一个
    字节它就失败，所以这个断言比逐字段比对更有效。
    """
    job = _Job(Limits(memory_mb=1024, job_memory_mb=2048,
                      cpu_seconds=60, max_processes=4))
    try:
        assert job.handle
    finally:
        job.close()


# ---------------------------------------------------------------- 2. 超时

def t_timeout_kills():
    t0 = time.time()
    r = _sb().run("ping -n 20 127.0.0.1", timeout_s=2)
    took = time.time() - t0
    assert r.timed_out, "没有判定为超时"
    assert r.killed_tree, "没有杀进程树"
    assert took < 12, f"超时处理花了 {took:.1f} 秒，太久了"
    assert r.note, "超时要有说明文字，界面直接展示它"


def t_grandchild_dies():
    """核心断言：超时之后，孙子进程不能还活着继续干活。

    三层结构用**三个独立脚本文件**搭，不用 `python -c "..."` ——
    嵌套引号在 cmd.exe 下会互相打架，写出来的测试会先死在自己身上。
    """
    if not IS_WINDOWS:
        return
    with tempfile.TemporaryDirectory() as tmp:
        mark = Path(tmp, "alive.txt")
        grand = Path(tmp, "grand.py")
        spawner = Path(tmp, "spawner.py")
        # 孙子：睡 4 秒，然后写标记文件
        grand.write_text(
            "import time, pathlib\n"
            "time.sleep(4)\n"
            f"pathlib.Path(r'{mark}').write_text('alive')\n",
            encoding="utf-8",
        )
        # 爸爸：把孙子放出去，自己挂 30 秒
        spawner.write_text(
            "import subprocess, sys, time\n"
            f"subprocess.Popen([sys.executable, r'{grand}'])\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        r = _sb().run(f'"{sys.executable}" "{spawner}"', timeout_s=2)
        assert r.timed_out, f"父进程没被判超时（rc={r.returncode}, {r.stderr[:200]!r}）"
        time.sleep(6)
        assert not mark.exists(), "孙进程活下来了 —— 沙箱只杀掉了直接子进程"


def t_cpu_limit_kills():
    """CPU 时间上限由内核执行，不需要我们轮询。

    死循环不产生输出，墙钟超时设得很长，只有 CPU 限额能在几秒内终止它。
    """
    if not IS_WINDOWS:
        return
    t0 = time.time()
    r = _sb(cpu_seconds=1).run(
        f'"{sys.executable}" -c "while True: pass"', timeout_s=60)
    took = time.time() - t0
    assert took < 25, f"CPU 限额没生效，跑了 {took:.1f} 秒"
    assert r.returncode != 0, "死循环竟然正常退出"


# ---------------------------------------------------------------- 3. 边界

def t_limits_clamped_in_config():
    """配置里写错/写离谱的值，要退回默认而不是让命令跑不了。"""
    from jarvis.actions.shell import sandbox_limits
    lim = sandbox_limits({"memory_mb": "abc", "cpu_seconds": 999999,
                          "max_processes": 0})
    assert lim.memory_mb == 2048, lim.memory_mb
    assert lim.cpu_seconds == 3600, lim.cpu_seconds
    assert lim.max_processes == 1, lim.max_processes


if __name__ == "__main__":
    print("B3 · 沙箱\n")
    for name, fn in sorted(list(globals().items())):
        if name.startswith("t_") and callable(fn):
            check(name[2:].replace("_", " "), fn)

    print(f"\n通过 {len(PASS)} / {len(PASS) + len(FAIL)}")
    if FAIL:
        print("\n失败项：")
        for n, msg in FAIL:
            print(f"  - {n}: {msg}")
        raise SystemExit(1)
    print("全部通过。")
