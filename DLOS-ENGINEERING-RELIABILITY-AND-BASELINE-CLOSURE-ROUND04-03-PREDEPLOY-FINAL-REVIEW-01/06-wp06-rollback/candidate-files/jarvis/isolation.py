"""AUTH-07 · 测试环境数据与运行目录隔离（纯预检 + 启动前硬检查 + 目录固定）。

安全顺序（任何启动入口都必须遵守）：
    冻结输入 → 纯路径预检（不创建目录/文件、不打开日志写入）→ 权限与路径边界验证
    → 建立隔离运行环境（创建并固定目录）→ 运行时初始化 → 允许写入隔离目录。

关键约束：
- 正式根目录固定为 E:\\Jarvis；正常生产启动行为不变（生产模式不激活边界检查）。
- 测试模式只能由显式 JARVIS_TEST_ROOT / --test-root / [isolation] test_root 激活。
- 测试模式下全部可写路径统一派生自测试根，禁止任何默认回退到正式根。
- 预检函数 pure_preflight() 绝对不产生文件系统写入：只做路径解析、stat/lstat、
  重解析点检测和只读权限探测（CreateFileW 打开目录句柄后立即关闭，不创建/修改任何对象）。
- 重解析点（符号链接/目录联接等）策略：拒绝。测试根路径链或任何可写路径链上
  存在重解析点即判违规。
- 预检后路径替换竞态：initialize_test_paths() 创建目录后立即以不带 FILE_SHARE_DELETE
  的目录句柄固定测试根与各可写目录，并在关键写入前用 DirectoryGuard.verify() 复核
  文件身份（volume serial + file index）。残余 TOCTOU 窗口在报告中如实披露。
"""
from __future__ import annotations

import ctypes
import os
import re
import stat
from ctypes import wintypes
from pathlib import Path

PROD_ROOT = Path(r"E:\Jarvis").resolve()
ENV_TEST_ROOT = "JARVIS_TEST_ROOT"
FILE_ATTRIBUTE_REPARSE_POINT = 0x400

# Win32 常量
_FILE_READ_ATTRIBUTES = 0x0080
_FILE_LIST_DIRECTORY = 0x0001
_FILE_ADD_FILE = 0x0002
_FILE_ADD_SUBDIRECTORY = 0x0004
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_FILE_SHARE_DELETE = 0x00000004
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000

_IS_WIN = os.name == "nt"
if _IS_WIN:
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    _k32.CreateFileW.restype = ctypes.c_void_p
    _k32.CloseHandle.argtypes = [ctypes.c_void_p]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.DeleteFileW.argtypes = [wintypes.LPCWSTR]
    _k32.DeleteFileW.restype = wintypes.BOOL
    _k32.RemoveDirectoryW.argtypes = [wintypes.LPCWSTR]
    _k32.RemoveDirectoryW.restype = wintypes.BOOL
    _INVALID_HANDLE = ctypes.c_void_p(-1).value


class IsolationError(RuntimeError):
    """路径越界、重解析点或隔离配置非法，必须在任何写入前终止启动。"""


# ---------------------------------------------------------------- 路径基础
def normalize(value: str | Path) -> Path:
    """规范化路径：展开变量与 ~，转为绝对路径并解析 .. 与符号链接/目录联接。"""
    return Path(os.path.expandvars(os.path.expanduser(str(value)))).resolve(strict=False)


def lexical_absolute(value: str | Path) -> Path:
    """不做符号链接解析的词法绝对路径（用于检测路径链上的重解析点）。"""
    s = os.path.expandvars(os.path.expanduser(str(value)))
    return Path(os.path.abspath(s))


def is_within(child: str | Path, parent: str | Path) -> bool:
    c, p = normalize(child), normalize(parent)
    try:
        return c == p or c.is_relative_to(p)
    except Exception:
        return False


def _path_syntax_violations(raw: object, label: str) -> list[str]:
    s = str(raw)
    out: list[str] = []
    if not s or not s.strip():
        return [f"{label}: empty path"]
    if "\x00" in s:
        out.append(f"{label}: NUL byte in path")
    if s.startswith("\\\\") or s.startswith("//"):
        out.append(f"{label}: UNC/network path rejected: {s}")
    # 驱动器相对路径（E:foo）语义含糊，拒绝
    if re.match(r"^[A-Za-z]:(?![\\/])", s):
        out.append(f"{label}: drive-relative path rejected: {s}")
    # 逐段检查尾随空格/点（Windows 会静默剥离，形成别名绕过）
    parts = re.split(r"[\\/]+", s)
    for comp in parts:
        if comp in ("", ".", ".."):
            continue
        if re.fullmatch(r"[A-Za-z]:", comp):
            continue
        if comp.endswith(" ") or comp.endswith("."):
            out.append(f"{label}: component with trailing space/dot rejected: {comp!r} in {s!r}")
        if re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\..*)?$", comp, re.I):
            out.append(f"{label}: reserved device name rejected: {comp!r}")
    return out


def find_reparse_components(value: str | Path) -> list[str]:
    """返回词法路径链上所有已存在的重解析点（符号链接/目录联接等）。"""
    p = lexical_absolute(value)
    parts = p.parts
    if not parts:
        return []
    cur = Path(parts[0])
    found: list[str] = []
    for part in parts[1:]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or (
            getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT
        ):
            found.append(str(cur))
    return found


def nearest_existing(value: str | Path) -> Path | None:
    p = normalize(value)
    for cand in (p, *p.parents):
        if cand.exists():
            return cand
    return None


# ---------------------------------------------------------------- Win32 访问探测
_PRIV_DROPPED: dict | None = None


def disable_elevated_file_privileges() -> dict:
    """从当前进程令牌移除 SeBackup/SeRestore/SeTakeOwnership 特权（一次性）。

    管理员/备份权限会绕过文件 ACL 写入检查（SeRestorePrivilege）或读取检查
    （SeBackupPrivilege），使权限探测与写保护测试失真。测试模式启动前移除这些
    特权，让权限检查反映真实普通进程的访问结果；移除是单向的，仅影响本进程。
    """
    global _PRIV_DROPPED
    if _PRIV_DROPPED is not None:
        return _PRIV_DROPPED
    result: dict = {"dropped": [], "not_present": [], "errors": [], "available": _IS_WIN}
    _PRIV_DROPPED = result
    if not _IS_WIN:
        return result
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    TOKEN_ADJUST_PRIVILEGES = 0x0020
    TOKEN_QUERY = 0x0008
    SE_PRIVILEGE_REMOVED = 0x00000004

    class LUID(ctypes.Structure):
        _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

    class LUID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Luid", LUID), ("Attributes", wintypes.DWORD)]

    class TOKEN_PRIVILEGES(ctypes.Structure):
        _fields_ = [("PrivilegeCount", wintypes.DWORD),
                    ("Privileges", LUID_AND_ATTRIBUTES * 1)]

    k32.GetCurrentProcess.restype = wintypes.HANDLE
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.LookupPrivilegeValueW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.POINTER(LUID)]
    advapi32.LookupPrivilegeValueW.restype = wintypes.BOOL
    advapi32.AdjustTokenPrivileges.argtypes = [
        wintypes.HANDLE, wintypes.BOOL, ctypes.POINTER(TOKEN_PRIVILEGES),
        wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID,
    ]
    advapi32.AdjustTokenPrivileges.restype = wintypes.BOOL

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(k32.GetCurrentProcess(), TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY,
                                     ctypes.byref(token)):
        result["errors"].append(f"OpenProcessToken failed: {ctypes.get_last_error()}")
        return result
    try:
        for name in ("SeBackupPrivilege", "SeRestorePrivilege", "SeTakeOwnershipPrivilege"):
            luid = LUID()
            if not advapi32.LookupPrivilegeValueW(None, name, ctypes.byref(luid)):
                result["not_present"].append(name)
                continue
            tp = TOKEN_PRIVILEGES()
            tp.PrivilegeCount = 1
            tp.Privileges[0].Luid = luid
            tp.Privileges[0].Attributes = SE_PRIVILEGE_REMOVED
            ctypes.set_last_error(0)
            ok = advapi32.AdjustTokenPrivileges(token, False, ctypes.byref(tp), 0, None, None)
            err = ctypes.get_last_error()
            if ok and err == 0:
                result["dropped"].append(name)
            elif ok and err == 1300:  # ERROR_NOT_ALL_ASSIGNED：令牌本就没有该特权
                result["not_present"].append(name)
            else:
                result["errors"].append(f"{name}: winerror={err}")
    finally:
        k32.CloseHandle(token)
    return result


def can_write_directory(path: str | Path) -> tuple[bool, int]:
    """只读探测：当前进程对目录是否有创建文件/子目录权限。

    通过 CreateFileW 以 FILE_ADD_FILE|FILE_ADD_SUBDIRECTORY 打开目录句柄后立即关闭；
    不创建、不修改任何文件系统对象。返回 (ok, winerror)。
    """
    p = normalize(path)
    if not p.is_dir():
        return False, 0
    if not _IS_WIN:
        return os.access(p, os.W_OK), 0
    h = _k32.CreateFileW(
        str(p), _FILE_ADD_FILE | _FILE_ADD_SUBDIRECTORY,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
        None, _OPEN_EXISTING, _FILE_FLAG_BACKUP_SEMANTICS, None,
    )
    if h is None or h == _INVALID_HANDLE:
        return False, ctypes.get_last_error()
    _k32.CloseHandle(h)
    return True, 0


def open_dir_pin(path: str | Path) -> int:
    """打开不带 FILE_SHARE_DELETE 的目录句柄，阻止该目录被重命名/删除/替换。"""
    p = normalize(path)
    if not _IS_WIN:
        raise IsolationError("DirectoryGuard 仅支持 Windows")
    h = _k32.CreateFileW(
        str(p), _FILE_LIST_DIRECTORY | _FILE_READ_ATTRIBUTES,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE,   # 故意不带 FILE_SHARE_DELETE
        None, _OPEN_EXISTING, _FILE_FLAG_BACKUP_SEMANTICS, None,
    )
    if h is None or h == _INVALID_HANDLE:
        err = ctypes.get_last_error()
        raise IsolationError(f"无法固定目录 {p}（winerror={err}）")
    return int(h)


def close_handle(handle: int) -> None:
    if _IS_WIN and handle:
        try:
            _k32.CloseHandle(ctypes.c_void_p(handle))
        except Exception:
            pass


def dir_identity(path: str | Path) -> dict:
    p = normalize(path)
    st = os.stat(p)
    return {
        "path": str(p),
        "st_dev": int(st.st_dev),
        "st_ino": int(st.st_ino),
        "is_dir": stat.S_ISDIR(st.st_mode),
    }


class DirectoryGuard:
    """固定测试根与已创建的可写目录，阻止预检后的目录替换。"""

    def __init__(self, test_root: str | Path, planned: dict[str, Path] | None = None):
        self.test_root = normalize(test_root)
        self.handles: list[tuple[str, Path, int]] = []
        # 固定记录与句柄分离：close() 后仍可对已记录的目录身份做 verify() 复核
        self.records: list[tuple[str, Path]] = []
        self.identities: dict[str, dict] = {}
        self._pin(self.test_root, "test_root")
        for name, p in (planned or {}).items():
            q = normalize(p)
            if q.exists() and q.is_dir():
                self._pin(q, name)

    def _pin(self, path: Path, label: str) -> None:
        if find_reparse_components(path):
            raise IsolationError(f"拒绝固定重解析点目录：{path}")
        ident = dir_identity(path)
        h = open_dir_pin(path)
        self.handles.append((label, path, h))
        self.records.append((label, path))
        self.identities[str(path)] = {**ident, "label": label, "handle": h}

    def verify(self) -> tuple[bool, list[str]]:
        problems: list[str] = []
        for label, path in self.records:
            try:
                cur = dir_identity(path)
            except OSError as e:
                problems.append(f"{label}: {path} stat failed: {e}")
                continue
            rec = self.identities.get(str(path))
            if rec and (cur["st_dev"] != rec["st_dev"] or cur["st_ino"] != rec["st_ino"]):
                problems.append(
                    f"{label}: identity changed {rec['st_dev']}:{rec['st_ino']} -> "
                    f"{cur['st_dev']}:{cur['st_ino']} at {path}"
                )
        return (not problems), problems

    def close(self) -> None:
        for _label, _p, h in self.handles:
            close_handle(h)
        self.handles.clear()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


_ACTIVE_GUARDS: list[DirectoryGuard] = []


def active_guard() -> DirectoryGuard | None:
    return _ACTIVE_GUARDS[-1] if _ACTIVE_GUARDS else None


def release_guards() -> None:
    while _ACTIVE_GUARDS:
        _ACTIVE_GUARDS.pop().close()


# ---------------------------------------------------------------- 纯预检
def effective_test_root(test_root: str | Path | None = None,
                        config_test_root: str | None = None) -> Path | None:
    """显式激活测试根；未激活返回 None（生产行为不变）。"""
    raw = test_root or os.environ.get(ENV_TEST_ROOT) or config_test_root
    if not raw or not str(raw).strip():
        return None
    return normalize(raw)


def test_root_conflicts(*, explicit: str | Path | None = None,
                        env: str | None = None,
                        config: str | None = None) -> list[str]:
    """F-ARG-ENV：检测多个测试根来源之间的矛盾（纯函数，不做任何写入）。

    - explicit 为 None 表示未给出 --test-root；显式空值（""/空白）不是"未给出"，
      而是非法值，直接报告。
    - env / config 为 None 或空白表示未设置（与既有语义一致）。
    - 任意两个非空来源规范化后指向不同目录 → 矛盾，调用方必须拒绝启动，
      不得用静默优先级掩盖。
    """
    out: list[str] = []
    sources: dict[str, str] = {}
    if explicit is not None:
        s = str(explicit)
        if not s.strip():
            out.append("explicit --test-root is empty (omit the option instead of passing an empty value)")
        else:
            sources["--test-root"] = s
    if env is not None and str(env).strip():
        sources[ENV_TEST_ROOT] = str(env)
    if config is not None and str(config).strip():
        sources["config.toml [isolation].test_root"] = str(config)
    if len(sources) > 1:
        normalized: dict[str, str] = {}
        for k, v in sources.items():
            try:
                normalized[k] = str(normalize(v))
            except Exception:
                normalized[k] = f"<unresolvable:{v!r}>"
        if len(set(normalized.values())) > 1:
            detail = "; ".join(f"{k}={v!r} -> {normalized[k]}" for k, v in sources.items())
            out.append(f"test_root_conflict: multiple sources disagree ({detail})")
    return out


def _planned_from_test_root(test_root: Path, data_dir: str | Path | None = None) -> dict[str, Path]:
    r = test_root
    paths = {
        "root": r,
        "data": r / "data",
        "models": r / "models",
        "runtime": r / "runtime",
        "deps": r / "deps",
        "logs": r / "logs",
        "browser_profile": r / "browser-profile",
        "cache": r / "cache",
        "outputs": r / "outputs",
        "audit": r / "data" / "audit.jsonl",
    }
    if data_dir:
        paths["data"] = normalize(data_dir)
        paths["audit"] = paths["data"] / "audit.jsonl"
    return paths


def pure_preflight(*, test_root: str | Path | None = None,
                   config_test_root: str | None = None,
                   planned_paths: dict[str, Path] | None = None,
                   data_dir: str | Path | None = None,
                   config_source: str | Path | None = None,
                   extra_paths: dict[str, Path] | None = None) -> dict:
    """纯路径预检：绝对不创建目录/文件、不写日志/审计/配置。

    返回机器可读报告；违规时 boundary_check="REJECTED"，由调用方决定拒绝或抛错。
    """
    env_tr = os.environ.get(ENV_TEST_ROOT)
    conflicts = test_root_conflicts(explicit=test_root, env=env_tr, config=config_test_root)
    if test_root is not None and str(test_root).strip():
        raw_tr = test_root
    elif env_tr is not None and str(env_tr).strip():
        raw_tr = env_tr
    else:
        raw_tr = config_test_root
    raw_tr_str = "" if raw_tr is None else str(raw_tr)
    report: dict = {
        "schema": "dlos.isolation.preflight.v2",
        "writes_performed": False,
        "prod_root": str(PROD_ROOT),
        "raw_test_root": raw_tr_str,
        "mode": "test" if (raw_tr_str.strip() or conflicts) else "production",
        "test_root": None,
        "resolved_paths": {},
        "extra_paths": {},
        "permission_checks": [],
        "reparse_points": [],
        "violations": list(conflicts),
        "test_root_conflicts": conflicts,
        "boundary_check": "REJECTED" if conflicts else "NOT_APPLICABLE_PRODUCTION_MODE",
    }
    if not raw_tr_str.strip():
        return report

    # 测试模式：先移除会绕过 ACL 的备份/还原特权，保证权限探测与写入真实受 ACL 约束
    report["privilege_drop"] = disable_elevated_file_privileges()

    tr = normalize(raw_tr_str)
    report["test_root"] = str(tr)
    violations: list[str] = list(conflicts)
    violations += _path_syntax_violations(raw_tr_str, "test_root")
    if data_dir:
        violations += _path_syntax_violations(data_dir, "data_dir")

    # 1) 与正式根的关系（相等、子目录、父目录、交叉均拒绝）
    if tr == PROD_ROOT:
        violations.append(f"test_root_equals_prod_root: {tr}")
    elif is_within(tr, PROD_ROOT):
        violations.append(f"test_root_inside_prod_root: {tr} vs {PROD_ROOT}")
    elif is_within(PROD_ROOT, tr):
        violations.append(f"test_root_is_ancestor_of_prod_root: {tr} contains {PROD_ROOT}")

    # 2) 重解析点：测试根路径链（词法与规范化后）一律拒绝
    reparse: list[str] = []
    for cand in {lexical_absolute(raw_tr_str), tr}:
        for rp in find_reparse_components(cand):
            if rp not in reparse:
                reparse.append(rp)
    if reparse:
        violations.append(f"reparse_point_rejected in test_root chain: {reparse}")
    report["reparse_points"] = reparse

    # 3) 计划路径
    planned = {k: normalize(v) for k, v in (planned_paths or _planned_from_test_root(tr, data_dir)).items()}
    report["resolved_paths"] = {k: str(v) for k, v in planned.items()}
    extras = {k: normalize(v) for k, v in (extra_paths or {}).items()}
    report["extra_paths"] = {k: str(v) for k, v in extras.items()}
    if config_source:
        report["extra_paths"]["config_source"] = str(normalize(config_source))

    for name, path in planned.items():
        if not is_within(path, tr):
            violations.append(f"{name}: {path} outside test_root {tr}")
        if is_within(path, PROD_ROOT):
            violations.append(f"{name}: {path} intersects prod_root {PROD_ROOT}")
        if name != "audit":
            rp2 = find_reparse_components(path)
            for rp in rp2:
                if rp not in reparse:
                    reparse.append(rp)
            if rp2:
                violations.append(f"{name}: reparse_point_rejected: {rp2}")
        # 语法：planned 由 test_root 派生，若 data_dir 显式给出再查一次
        if name == "data" and data_dir:
            violations += _path_syntax_violations(data_dir, "data_dir")
    for name, path in extras.items():
        if not is_within(path, tr):
            violations.append(f"{name}: {path} outside test_root {tr}")
        if is_within(path, PROD_ROOT):
            violations.append(f"{name}: {path} intersects prod_root {PROD_ROOT}")
        rp2 = find_reparse_components(path)
        for rp in rp2:
            if rp not in reparse:
                reparse.append(rp)
        if rp2:
            violations.append(f"{name}: reparse_point_rejected: {rp2}")

    # 4) 目录/父目录可写权限探测（只读，不创建任何东西）
    candidates: list[tuple[str, Path]] = [("test_root", tr)] + list(planned.items()) + list(extras.items())
    seen: set[str] = set()
    for label, path in candidates:
        # 文件型目标（如 audit.jsonl、tmp config.toml）以父目录作为权限锚点
        anchor_target = path.parent if (label == "audit" or (path.exists() and path.is_file())) else path
        anchor = nearest_existing(anchor_target)
        if anchor is None:
            violations.append(f"{label}: no existing ancestor for {path}")
            continue
        if anchor.exists() and not anchor.is_dir():
            violations.append(f"{label}: existing ancestor is not a directory: {anchor}")
            continue
        key = str(anchor)
        if key in seen:
            continue
        seen.add(key)
        ok, winerr = can_write_directory(anchor)
        report["permission_checks"].append({
            "label": label, "target": str(path), "existing_ancestor": key,
            "writable": ok, "winerror": winerr,
        })
        if not ok:
            violations.append(f"{label}: no write permission on existing ancestor {anchor} (winerror={winerr})")

    if reparse:
        # 去重后写回
        report["reparse_points"] = reparse
    if violations:
        report["boundary_check"] = "REJECTED"
        report["violations"] = violations
    else:
        report["boundary_check"] = "PASS"
    return report


def enforce_isolation(paths, *, test_root: str | Path | None = None,
                      data_dir: str | Path | None = None,
                      config_source: str | Path | None = None,
                      extra_paths: dict[str, Path] | None = None) -> dict:
    """对实际 Paths 对象执行纯预检；测试模式违规时抛 IsolationError。"""
    report = pure_preflight(
        test_root=test_root, planned_paths=paths.writable_paths(),
        data_dir=data_dir, config_source=config_source, extra_paths=extra_paths,
    )
    if report["mode"] == "test" and report["boundary_check"] != "PASS":
        raise IsolationError("隔离边界检查失败，拒绝启动：\n  - " + "\n  - ".join(report["violations"]))
    return report


def create_isolated_dir(test_root: str | Path, path: str | Path) -> Path:
    """在测试根内创建单个目录（创建前再次验证边界与重解析点）。"""
    tr = normalize(test_root)
    p = normalize(path)
    if not is_within(p, tr):
        raise IsolationError(f"拒绝在测试根外创建目录：{p}（test_root={tr}）")
    if is_within(p, PROD_ROOT):
        raise IsolationError(f"拒绝在正式目录内创建目录：{p}")
    if find_reparse_components(p) or find_reparse_components(lexical_absolute(path)):
        raise IsolationError(f"拒绝通过重解析点创建目录：{p}")
    if p.exists() and not p.is_dir():
        raise IsolationError(f"目标路径已存在且不是目录：{p}")
    p.mkdir(parents=True, exist_ok=True)
    # 创建后再验证一次（防止创建期间被替换为重解析点）
    if find_reparse_components(p) or not is_within(p, tr):
        raise IsolationError(f"目录创建后边界复核失败：{p}")
    return p


def initialize_test_paths(paths) -> dict:
    """测试模式：创建全部可写目录、固定目录句柄并复核。

    必须在纯预检 PASS 之后调用；任何一步失败都抛 IsolationError。
    """
    tr = normalize(paths.root)
    report = pure_preflight(test_root=tr, planned_paths=paths.writable_paths())
    if report["boundary_check"] != "PASS":
        raise IsolationError("初始化前复核失败：\n  - " + "\n  - ".join(report["violations"]))
    create_isolated_dir(tr, tr)
    for name, p in paths.writable_paths().items():
        target = normalize(p)
        if name == "audit":
            create_isolated_dir(tr, target.parent)
        else:
            create_isolated_dir(tr, target)
    # 固定目录句柄（不带 FILE_SHARE_DELETE），阻止预检后目录被重命名/替换
    guard = DirectoryGuard(tr, {k: normalize(v) for k, v in paths.writable_paths().items() if k != "audit"})
    _ACTIVE_GUARDS.append(guard)
    ok, problems = guard.verify()
    if not ok:
        raise IsolationError("目录身份复核失败：" + "; ".join(problems))
    # 固定后再做一次纯预检（重解析点/边界）
    report2 = pure_preflight(test_root=tr, planned_paths=paths.writable_paths())
    if report2["boundary_check"] != "PASS":
        raise IsolationError("初始化后复核失败：\n  - " + "\n  - ".join(report2["violations"]))
    report2["guarded_dirs"] = sorted(guard.identities.keys())
    return report2


def remove_isolated_tree(path: str | Path, *, test_root: str | Path,
                         required_prefix: str | None = None) -> dict:
    """精确删除本轮在测试根内创建的临时目录树（不使用宽泛递归删除）。

    仅允许：目标位于 test_root 内、不等于 test_root、路径链无重解析点、
    名称以 required_prefix 开头（若给出）；遍历时遇到重解析点立即拒绝。
    通过 Win32 DeleteFileW/RemoveDirectoryW 删除登记对象本身，不经过回收站。
    """
    tr = normalize(test_root)
    p = normalize(path)
    if not is_within(p, tr) or p == tr:
        raise IsolationError(f"拒绝删除测试根外或测试根本身：{p}（test_root={tr}）")
    if find_reparse_components(p) or find_reparse_components(lexical_absolute(path)):
        raise IsolationError(f"拒绝删除重解析点路径：{p}")
    if required_prefix and not p.name.startswith(required_prefix):
        raise IsolationError(f"目录名不符合登记前缀 {required_prefix!r}：{p.name}")
    removed = {"files": 0, "dirs": 0, "errors": []}
    if not p.exists():
        return removed

    def _walk(q: Path) -> None:
        st = os.lstat(q)
        if stat.S_ISLNK(st.st_mode) or (getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT):
            raise IsolationError(f"清理时遇到重解析点，拒绝继续：{q}")
        if stat.S_ISDIR(st.st_mode):
            for child in list(q.iterdir()):
                _walk(child)
            ok = _k32.RemoveDirectoryW(str(q))
            if not ok:
                removed["errors"].append(f"RemoveDirectoryW {q}: winerror={ctypes.get_last_error()}")
            else:
                removed["dirs"] += 1
        else:
            ok = _k32.DeleteFileW(str(q))
            if not ok:
                removed["errors"].append(f"DeleteFileW {q}: winerror={ctypes.get_last_error()}")
            else:
                removed["files"] += 1

    _walk(p)
    return removed


def validate_output_path(path: str | Path, *, test_root: str | Path | None = None,
                         allow_outside_test_root: bool = False) -> Path:
    """校验显式输出/端点路径：测试模式下默认必须在测试根内且不得在正式目录内。"""
    p = normalize(path)
    if find_reparse_components(path) or find_reparse_components(p):
        raise IsolationError(f"输出路径含重解析点，拒绝写入：{p}")
    if is_within(p, PROD_ROOT):
        raise IsolationError(f"拒绝写入正式目录：{p}")
    if test_root is not None:
        tr = normalize(test_root)
        if not allow_outside_test_root and not is_within(p, tr):
            raise IsolationError(f"输出路径越界（test_root={tr}）：{p}")
    return p
