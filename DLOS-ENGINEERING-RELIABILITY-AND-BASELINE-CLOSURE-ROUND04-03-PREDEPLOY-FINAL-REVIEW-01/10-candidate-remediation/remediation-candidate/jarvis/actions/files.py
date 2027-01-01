"""文件类动作：列目录、找文件、读、写、删、批量移动、批量重命名。

所有路径都强制走白名单校验，越界直接拒绝。
移动、重命名、写入、删除都会生成撤销函数，并写入审计。

删除走**回收站**（SHFileOperationW + FOF_ALLOWUNDO），不是硬删。
理由很实际：用户点错一次，硬删就是不可逆的；进回收站还能捞回来。
"可撤销"如果不是默认行为，就只是个宣传词。
"""

from __future__ import annotations

import ctypes
import fnmatch
import os
import shutil
import tempfile
from ctypes import wintypes
from pathlib import Path

from ..core.policy import PolicyError, Risk
from . import (
    ActionContext,
    ActionError,
    ActionRefused,
    ActionResult,
    ActionSpec,
    ParamSpec,
    VerifyResult,
    register,
)


def _allowed(ctx: ActionContext, raw: str) -> Path:
    try:
        return ctx.policy.check_path(raw)
    except PolicyError as e:
        raise ActionError(str(e)) from e


def _match(d: Path, pattern: str) -> list[Path]:
    """目录里匹配通配符的文件，按名字排。

    **抽出来是为了让 handler 和检查点声明用同一份匹配逻辑。**
    两边各写一遍的话，某天改了一处（比如开始跳过隐藏文件），
    另一处不会跟着变 —— 结果就是"备份的"和"实际动的"不是同一批文件，
    而这种偏差平时完全看不出来，只在回滚时才暴露，那时已经晚了。
    """
    if not d.is_dir():
        return []
    return [p for p in sorted(d.iterdir())
            if p.is_file() and fnmatch.fnmatch(p.name.lower(), pattern.lower())]


# ---------------------------------------------------------------------- list_dir

def _list_dir_handler(args: dict, ctx: ActionContext) -> ActionResult:
    d = _allowed(ctx, args["dir"])
    if not d.is_dir():
        raise ActionError(f"{d} 不是目录")
    entries = []
    for p in sorted(d.iterdir(), key=lambda x: (x.is_file(), x.name.lower()))[:200]:
        try:
            size = p.stat().st_size if p.is_file() else 0
        except OSError:
            size = -1
        entries.append({"name": p.name, "is_dir": p.is_dir(), "size": size})
    return ActionResult(
        ok=True,
        detail=f"{d} 下 {len(entries)} 项",
        data={"dir": str(d), "entries": entries},
    )


def _list_dir_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    d = Path(res.data.get("dir", ""))
    if not d.is_dir():
        return VerifyResult(False, "目标目录在操作后不存在")
    if not isinstance(res.data.get("entries"), list):
        return VerifyResult(False, "返回结构异常")
    return VerifyResult(True, f"目录可读，{len(res.data['entries'])} 项")


register(
    ActionSpec(
        name="list_dir",
        desc="列出目录内容（最多 200 项）",
        params={"dir": ParamSpec(str, "目录路径", is_path=True)},
        risk=Risk.SAFE,
        handler=_list_dir_handler,
        verifier=_list_dir_verify,
        summarize=lambda a: f"列出 {a.get('dir')}",
    )
)


# -------------------------------------------------------------------- find_files

def _find_files_handler(args: dict, ctx: ActionContext) -> ActionResult:
    d = _allowed(ctx, args["dir"])
    pattern = args.get("pattern") or "*"
    hits: list[str] = []
    for root, dirs, files in os.walk(d):
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        for f in files:
            if fnmatch.fnmatch(f.lower(), pattern.lower()):
                hits.append(str(Path(root) / f))
                if len(hits) >= 300:
                    break
        if len(hits) >= 300:
            break
    return ActionResult(ok=True, detail=f"找到 {len(hits)} 个文件", data={"files": hits})


def _find_files_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    files = res.data.get("files")
    if not isinstance(files, list):
        return VerifyResult(False, "返回结构异常")
    bad = [f for f in files if not Path(f).exists()]
    if bad:
        return VerifyResult(False, f"{len(bad)} 个结果路径实际不存在")
    return VerifyResult(True, f"{len(files)} 个结果全部可访问")


register(
    ActionSpec(
        name="find_files",
        desc="在目录内按文件名通配符递归查找",
        params={
            "dir": ParamSpec(str, "起始目录", is_path=True),
            "pattern": ParamSpec(str, "通配符，如 *.pdf", required=False),
        },
        risk=Risk.SAFE,
        handler=_find_files_handler,
        verifier=_find_files_verify,
        summarize=lambda a: f"在 {a.get('dir')} 查找 {a.get('pattern') or '*'}",
    )
)


# ------------------------------------------------------------------- move_files

def _move_files_handler(args: dict, ctx: ActionContext) -> ActionResult:
    src = _allowed(ctx, args["src_dir"])
    dst = _allowed(ctx, args["dst_dir"])
    pattern = args.get("pattern") or "*"
    if not src.is_dir():
        raise ActionError(f"{src} 不是目录")
    dst.mkdir(parents=True, exist_ok=True)

    moved: list[tuple[str, str]] = []
    for p in _match(src, pattern):
        target = dst / p.name
        if target.exists():
            raise ActionError(f"目标已存在同名文件，拒绝覆盖：{target.name}")
        shutil.move(str(p), str(target))
        moved.append((str(p), str(target)))

    if not moved:
        raise ActionError(f"{src} 下没有匹配 {pattern} 的文件，未做任何改动")

    def _undo() -> str:
        restored = 0
        for old, new in moved:
            try:
                shutil.move(new, old)
                restored += 1
            except OSError:
                pass
        return f"已撤销移动，恢复 {restored}/{len(moved)} 个文件"

    return ActionResult(
        ok=True,
        detail=f"移动 {len(moved)} 个文件到 {dst}",
        data={"moved": moved, "dst": str(dst)},
        undo=_undo,
    )


def _move_files_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    moved = res.data.get("moved") or []
    if not moved:
        return VerifyResult(False, "没有实际移动任何文件")
    problems = []
    for old, new in moved:
        if not Path(new).exists():
            problems.append(f"目标缺失 {Path(new).name}")
        elif Path(old).exists():
            problems.append(f"源文件仍存在 {Path(old).name}")
    if problems:
        return VerifyResult(False, "; ".join(problems[:3]))
    return VerifyResult(True, f"{len(moved)} 个文件已确认落在目标目录，源目录已无残留")


def _move_touches(args: dict, ctx: ActionContext) -> list[str]:
    src = _allowed(ctx, args["src_dir"])
    return [str(p) for p in _match(src, args.get("pattern") or "*")]


def _move_creates(args: dict, res: ActionResult, ctx: ActionContext) -> list[str]:
    # 目标那一份是"新出现的路径"。不记的话，回滚会把内容放回源目录，
    # 而目标目录里那份还在 —— 用户要的是撤销，拿到的是复制。
    return [str(new) for _old, new in (res.data.get("moved") or [])]


register(
    ActionSpec(
        name="move_files",
        desc="把目录内匹配的文件移动到另一个目录（不覆盖同名文件）",
        params={
            "src_dir": ParamSpec(str, "源目录", is_path=True),
            "dst_dir": ParamSpec(str, "目标目录", is_path=True),
            "pattern": ParamSpec(str, "通配符，如 *.jpg", required=False),
        },
        risk=Risk.MEDIUM,
        handler=_move_files_handler,
        verifier=_move_files_verify,
        summarize=lambda a: f"移动 {a.get('pattern') or '*'} 从 {a.get('src_dir')} 到 {a.get('dst_dir')}",
        touches=_move_touches,
        creates=_move_creates,
        # 源和目标都整目录独占：目标目录里新出现的文件名由 `creates`
        # 在执行后才知道，执行前算不出来。
        dir_scope=("src_dir", "dst_dir"),
    )
)


# ----------------------------------------------------------------- rename_batch

def _rename_plan(d: Path, pattern: str, prefix: str, find: str,
                 repl: str) -> list[tuple[Path, Path]]:
    """算出"哪个文件要改成什么名"。**不校验**重名/已存在，那是 handler 的事。

    抽出来的理由和 `_match` 一样：检查点要备份的正是这一批旧文件，
    两边必须算同一份名单。校验留在 handler 里，是因为 touches 钩子
    在执行前跑，那时报错会被当成"动作失败"，而真正的原因是参数不合法。
    """
    plan: list[tuple[Path, Path]] = []
    for p in _match(d, pattern):
        stem, ext = p.stem, p.suffix
        new_stem = f"{prefix}{stem}" if prefix else stem
        if find:
            new_stem = new_stem.replace(find, repl)
        new_name = new_stem + ext
        if new_name != p.name:
            plan.append((p, d / new_name))
    return plan


def _rename_batch_handler(args: dict, ctx: ActionContext) -> ActionResult:
    d = _allowed(ctx, args["dir"])
    pattern = args.get("pattern") or "*"
    prefix = args.get("add_prefix") or ""
    find = args.get("replace_from") or ""
    repl = args.get("replace_to") or ""
    if not prefix and not find:
        raise ActionError("至少需要 add_prefix 或 replace_from 之一，否则改动为空")

    raw = _rename_plan(d, pattern, prefix, find, repl)
    plan = [(str(a), str(b)) for a, b in raw]

    if not plan:
        raise ActionError("没有文件名需要变更")

    targets = [Path(n) for _, n in plan]
    if len(set(targets)) != len(targets):
        raise ActionError("重命名后会出现重名，已中止")
    for t in targets:
        if t.exists():
            raise ActionError(f"目标名已存在：{t.name}")

    done: list[tuple[str, str]] = []
    for old, new in plan:
        os.rename(old, new)
        done.append((old, new))

    def _undo() -> str:
        n = 0
        for old, new in reversed(done):
            try:
                os.rename(new, old)
                n += 1
            except OSError:
                pass
        return f"已撤销重命名，恢复 {n}/{len(done)} 个文件"

    return ActionResult(
        ok=True,
        detail=f"重命名 {len(done)} 个文件",
        data={"renamed": done},
        undo=_undo,
    )


def _rename_batch_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    done = res.data.get("renamed") or []
    if not done:
        return VerifyResult(False, "没有实际改名")
    problems = []
    for old, new in done:
        if not Path(new).exists():
            problems.append(f"新名不存在 {Path(new).name}")
        elif Path(old).exists():
            problems.append(f"旧名仍在 {Path(old).name}")
    if problems:
        return VerifyResult(False, "; ".join(problems[:3]))
    return VerifyResult(True, f"{len(done)} 个文件改名已确认生效")


def _rename_touches(args: dict, ctx: ActionContext) -> list[str]:
    d = _allowed(ctx, args["dir"])
    plan = _rename_plan(d, args.get("pattern") or "*",
                        args.get("add_prefix") or "",
                        args.get("replace_from") or "",
                        args.get("replace_to") or "")
    return [str(old) for old, _new in plan]


def _rename_creates(args: dict, res: ActionResult, ctx: ActionContext) -> list[str]:
    return [str(new) for _old, new in (res.data.get("renamed") or [])]


register(
    ActionSpec(
        name="rename_batch",
        desc="批量给文件名加前缀或做字符串替换",
        params={
            "dir": ParamSpec(str, "目录", is_path=True),
            "pattern": ParamSpec(str, "通配符，如 *.jpg", required=False),
            "add_prefix": ParamSpec(str, "加在文件名前的前缀", required=False),
            "replace_from": ParamSpec(str, "要替换的字符串", required=False),
            "replace_to": ParamSpec(str, "替换成什么", required=False),
        },
        risk=Risk.MEDIUM,
        handler=_rename_batch_handler,
        verifier=_rename_batch_verify,
        summarize=lambda a: f"批量重命名 {a.get('pattern') or '*'}（前缀={a.get('add_prefix') or '无'}）",
        touches=_rename_touches,
        creates=_rename_creates,
        # 改名会往同一目录里造出新名字。那些名字执行前算不出来
        # （要等 `_rename_plan` 跑完），只能整目录圈起来。
        dir_scope=("dir",),
    )
)


# ---------------------------------------------------------------------- read_file

_TEXT_LIMIT = 2 * 1024 * 1024      # 超过 2MB 不整读，避免把内存吃光


def _read_text(p: Path, max_bytes: int = _TEXT_LIMIT) -> tuple[str, str]:
    """按 utf-8 → gbk → latin-1 顺序试编码。返回 (文本, 实际编码)。"""
    raw = p.read_bytes()[:max_bytes]
    for enc in ("utf-8-sig", "utf-8", "gbk", "latin-1"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace"), "utf-8(replace)"


def _read_file_handler(args: dict, ctx: ActionContext) -> ActionResult:
    p = _allowed(ctx, args["path"])
    if not p.is_file():
        raise ActionError(f"{p} 不是文件")
    size = p.stat().st_size
    max_chars = int(args.get("max_chars") or 4000)
    text, enc = _read_text(p)
    clipped = text[:max_chars]
    truncated = len(text) > len(clipped)
    return ActionResult(
        ok=True,
        detail=(f"{p.name} · {size / 1024:.1f} KB · {enc}"
                + (" · 已截断" if truncated else "")),
        data={
            "path": str(p),
            "size": size,
            "encoding": enc,
            "lines": text.count("\n") + 1,
            "text": clipped,
            "truncated": truncated,
            "sha256": _sha256(p),
        },
    )


def _read_file_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    p = Path(res.data.get("path", ""))
    if not p.is_file():
        return VerifyResult(False, "读取后文件不存在")
    if not isinstance(res.data.get("text"), str):
        return VerifyResult(False, "返回内容不是文本")
    if res.data.get("size", 0) > 0 and not res.data.get("text"):
        return VerifyResult(False, "文件非空但读到了空内容")
    return VerifyResult(True, f"{res.data.get('lines', 0)} 行，编码 {res.data.get('encoding')}")


register(
    ActionSpec(
        name="read_file",
        desc="读取文本文件内容（自动识别编码，超长截断）",
        params={
            "path": ParamSpec(str, "文件路径", is_path=True),
            "max_chars": ParamSpec(int, "最多返回多少字符", required=False,
                                   minimum=100, maximum=50000),
        },
        risk=Risk.SAFE,
        handler=_read_file_handler,
        verifier=_read_file_verify,
        summarize=lambda a: f"读取 {a.get('path')}",
    )
)


def _sha256(p: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(256 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# --------------------------------------------------------------------- write_file

def _write_file_handler(args: dict, ctx: ActionContext) -> ActionResult:
    p = _allowed(ctx, args["path"])
    content = args["content"]
    overwrite = bool(args.get("overwrite"))
    if p.exists() and not overwrite:
        raise ActionRefused(f"{p.name} 已存在，需要 overwrite=true 才覆盖")
    if not p.parent.is_dir():
        raise ActionRefused(f"上级目录不存在：{p.parent}")

    backup: Path | None = None
    existed = p.exists()
    if existed:
        # 覆盖前留一份，撤销与误改都有退路
        backup = p.with_name(p.name + ".bak")
        shutil.copy2(p, backup)

    # 原子写：先写同目录临时文件，再 os.replace。中途断电不会留下半个文件。
    fd, tmp_name = tempfile.mkstemp(dir=str(p.parent), prefix=".jw-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, p)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    def _undo() -> str:
        if backup is not None and backup.exists():
            os.replace(backup, p)
            return f"已恢复 {p.name} 覆盖前的内容"
        try:
            p.unlink()
            return f"已删除新建的 {p.name}"
        except OSError as e:
            return f"撤销失败：{e}"

    return ActionResult(
        ok=True,
        detail=f"写入 {p.name} · {len(content)} 字符"
               + ("（已覆盖，原文件备份为 .bak）" if existed else ""),
        data={"path": str(p), "bytes": len(content.encode("utf-8")),
              "overwrote": existed, "backup": str(backup) if backup else ""},
        undo=_undo,
    )


def _write_file_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    p = Path(res.data.get("path", ""))
    if not p.is_file():
        return VerifyResult(False, "写入后文件不存在")
    got = p.read_text(encoding="utf-8", errors="replace")
    if got != args["content"]:
        return VerifyResult(False, f"回读内容与写入不一致（{len(got)} vs {len(args['content'])} 字符）")
    return VerifyResult(True, f"回读一致，{res.data.get('bytes', 0)} 字节")


def _write_touches(args: dict, ctx: ActionContext) -> list[str]:
    # 只声明目标文件。**不需要 creates**：检查点在执行前会自己判断
    # "这个文件原本在不在"—— 不在就记成 create，回滚时删掉。
    # 在这里再声明一遍"我会新建它"，等于把同一个判断做两次。
    return [str(_allowed(ctx, args["path"]))]


register(
    ActionSpec(
        name="write_file",
        desc="写入文本文件（原子写，覆盖前自动备份，可撤销）",
        params={
            "path": ParamSpec(str, "文件路径", is_path=True),
            "content": ParamSpec(str, "要写入的文本"),
            "overwrite": ParamSpec(bool, "文件已存在时是否覆盖", required=False),
        },
        risk=Risk.MEDIUM,
        handler=_write_file_handler,
        verifier=_write_file_verify,
        summarize=lambda a: f"写入 {a.get('path')}（{len(a.get('content') or '')} 字符）",
        touches=_write_touches,
    )
)


# ------------------------------------------------------------------- delete_files

class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", wintypes.LPCWSTR),
        ("pTo", wintypes.LPCWSTR),
        ("fFlags", ctypes.c_uint16),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


_FO_DELETE = 3
_FOF_SILENT = 0x0004
_FOF_NOCONFIRMATION = 0x0010
_FOF_ALLOWUNDO = 0x0040       # 进回收站
_FOF_NOERRORUI = 0x0400


def _to_recycle(paths: list[Path]) -> None:
    """送进回收站。失败就抛错，绝不退化成硬删。"""
    if os.name != "nt":
        raise ActionError("回收站删除仅在 Windows 上支持")
    # pFrom 需要双 \0 结尾
    buf = "\0".join(str(p) for p in paths) + "\0\0"
    op = _SHFILEOPSTRUCTW(
        hwnd=None, wFunc=_FO_DELETE, pFrom=buf, pTo=None,
        fFlags=_FOF_ALLOWUNDO | _FOF_NOCONFIRMATION | _FOF_SILENT | _FOF_NOERRORUI,
        fAnyOperationsAborted=False, hNameMappings=None, lpszProgressTitle=None,
    )
    rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if rc != 0:
        raise ActionError(f"移入回收站失败（代码 {rc}），未删除任何文件")
    if op.fAnyOperationsAborted:
        raise ActionError("移入回收站被中断，请检查是否有文件被占用")


def _delete_files_handler(args: dict, ctx: ActionContext) -> ActionResult:
    d = _allowed(ctx, args["dir"])
    pattern = args.get("pattern") or "*"
    if not d.is_dir():
        raise ActionError(f"{d} 不是目录")

    targets = _match(d, pattern)
    if not targets:
        raise ActionRefused(f"{d} 下没有匹配 {pattern} 的文件")
    if len(targets) > 50:
        raise ActionRefused(f"一次最多删除 50 个，本次匹配到 {len(targets)} 个，请缩小范围")

    _to_recycle(targets)
    return ActionResult(
        ok=True,
        detail=f"{len(targets)} 个文件已移入回收站（可从回收站还原）",
        data={"dir": str(d), "pattern": pattern,
              "deleted": [str(p) for p in targets], "count": len(targets)},
        undo=lambda: "删除已进回收站，请到回收站手动还原",
    )


def _delete_touches(args: dict, ctx: ActionContext) -> list[str]:
    # 删除也进检查点。这不是重复保险 —— 回收站和备份的**保留期不一样**：
    # 回收站会被系统定期清空，而检查点库按 `prune(days)` 清。
    # 用户三天后想起来要撤，回收站可能已经空了。
    d = _allowed(ctx, args["dir"])
    return [str(p) for p in _match(d, args.get("pattern") or "*")]


def _delete_files_verify(args: dict, res: ActionResult, ctx: ActionContext) -> VerifyResult:
    left = [p for p in (res.data.get("deleted") or []) if Path(p).exists()]
    if left:
        return VerifyResult(False, f"{len(left)} 个文件仍在原处：{[Path(x).name for x in left[:3]]}")
    if not res.data.get("count"):
        return VerifyResult(False, "没有实际删除任何文件")
    return VerifyResult(True, f"{res.data['count']} 个文件已从原目录消失（在回收站）")


register(
    ActionSpec(
        name="delete_files",
        desc="把目录内匹配的文件移入回收站（可还原，不是硬删）",
        params={
            "dir": ParamSpec(str, "目录", is_path=True),
            "pattern": ParamSpec(str, "通配符，如 *.tmp", required=False),
        },
        risk=Risk.DESTRUCTIVE,
        handler=_delete_files_handler,
        verifier=_delete_files_verify,
        summarize=lambda a: f"把 {a.get('dir')} 下 {a.get('pattern') or '*'} 移入回收站",
        touches=_delete_touches,
        # 删除是**不可逆**的。touches 只报"此刻匹配到的文件"，
        # 而并发写可能刚好在那个目录里造出一个同名文件 —— 它不在
        # touches 里，于是会被漏掉或者删到一半。整目录圈起来。
        dir_scope=("dir",),
    )
)
