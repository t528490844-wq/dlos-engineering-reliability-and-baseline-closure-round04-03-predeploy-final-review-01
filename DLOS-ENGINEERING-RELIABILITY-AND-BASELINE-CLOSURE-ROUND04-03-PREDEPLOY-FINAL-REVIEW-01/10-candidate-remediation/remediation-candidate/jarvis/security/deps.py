"""把第三方依赖目录挂进 sys.path。

**为什么依赖不在 site-packages 里。**
C 盘是系统盘，装个 numpy + opencv + PyQt5 就要吃掉三四百兆，而且
pip 默认往用户目录塞，重装系统就全没了。所以这些东西一律装在 E 盘，
主程序通过挂 sys.path 来用 —— 换机器只要把目录拷过去，环境就齐了。

**为什么是 E:\\0。**
用户指定的位置。这条不能改：以后"缺什么自己下"的东西都往这里放，
路径写死在别处，下次装的时候又得问一遍。

**为什么留旧路径回退。**
早期版本装在 E:\\Jarvis\\deps，已经有 numpy / opencv 在里面。
迁移是一个"拷贝 + 删旧"的动作，中间任何一步失败都不该让程序起不来 ——
多试一个目录的成本是一次 is_dir()，代价比"启动失败"小得多。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# 按顺序找，第一个存在的就用。JARVIS_DEPS 环境变量优先级最高，
# 方便临时指到别处（比如试装新版本时不想污染主目录）。
CANDIDATES = [
    r"E:\0\pydeps",
    r"E:\Jarvis\deps",
]


def deps_dir() -> Path:
    """返回实际生效的依赖目录。都不存在时返回首选路径（哪怕它是空的）。"""
    env = os.environ.get("JARVIS_DEPS")
    if env:
        return Path(env)
    for c in CANDIDATES:
        p = Path(c)
        if p.is_dir():
            return p
    return Path(CANDIDATES[0])


def ensure_deps() -> bool:
    """把所有存在的依赖目录插到 sys.path 最前面。返回是否至少挂上一个。

    全都挂而不是只挂第一个：迁移期间新旧两个目录各有一半包是常见状态，
    只挂一个会出现"numpy 找得到、cv2 找不到"这种一半能跑的怪现象。

    **JARVIS_DEPS 是"优先"，不是"只认它"。** 这一点踩过：config.py 会把
    它设成 `paths.deps`（默认 E:\\Jarvis\\deps），目录一挪，这个环境变量
    就指向一个不存在的地方，而代码只认它 —— 结果 numpy 明明在 E:\\0\\pydeps
    里躺着，子进程照样 ModuleNotFoundError。环境变量排最前面，候选路径
    跟在后面兜底，两边都不丢。
    """
    env = os.environ.get("JARVIS_DEPS")
    dirs = ([env] if env else []) + CANDIDATES
    hit = False
    for d in dirs:
        p = Path(d)
        if not p.is_dir():
            continue
        s = str(p)
        if s not in sys.path:
            sys.path.insert(0, s)
        _add_dll_dir(p)
        hit = True
    return hit


def _add_dll_dir(p: Path) -> None:
    """把依赖目录里的原生 DLL 目录挂进搜索路径。

    **`--target` 安装的包不会执行 .pth 文件**，而 pywin32 正是靠
    `pywin32.pth` 做两件事：把 `win32/lib` 挂进 sys.path（`pywintypes.py`
    在那儿），以及把 `pywin32_system32` 挂进 DLL 搜索路径。两件缺一件，
    表现都是 `import win32com.client` → `No module named 'pywintypes'` ——
    看起来像"没装 pywin32"，其实是装了但路径没接上。

    Python 3.8 起，扩展模块的 DLL 搜索不再看 PATH，必须显式
    `os.add_dll_directory()`。而它只在 Windows 上存在，别的平台没有。
    """
    # pywin32 的 .pth 里是**两行**：`win32` 和 `win32/lib`。
    # 两行缺一不可 —— `win32/` 放 `_win32sysloader.pyd`（扩展模块本身），
    # `win32/lib/` 放 `pywintypes.py` 和 `pythoncom.py`（Python 包装层）。
    # 只挂后者的话，import 会卡在 `No module named '_win32sysloader'`。
    for sub in ("win32", "win32/lib"):
        d = p / sub
        if d.is_dir() and str(d) not in sys.path:
            sys.path.insert(0, str(d))

    if not hasattr(os, "add_dll_directory"):
        return
    for sub in ("pywin32_system32", "win32", ".", "bin"):
        d = p / sub
        if not d.is_dir():
            continue
        try:
            os.add_dll_directory(str(d))
        except Exception:
            # 同一个目录挂两次会抛，或者路径不可用 —— 都不影响别的目录
            pass


def have(module: str) -> bool:
    ensure_deps()
    try:
        __import__(module)
        return True
    except Exception:
        return False
