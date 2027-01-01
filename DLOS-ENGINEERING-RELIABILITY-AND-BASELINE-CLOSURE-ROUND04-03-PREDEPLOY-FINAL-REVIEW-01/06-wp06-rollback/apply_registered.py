# -*- coding: utf-8 -*-
"""WP06 复核用精确应用/回滚脚本（仅作用于 10 个登记文件，语义与 POST 包
07-rollback/apply_registered.py 一致，但登记表与目标前缀换成本轮）。

安全约束：
  - 绝不作用于正式源码目录 C:\\Users\\SHAONVDEMENG\\Desktop\\Jarvis 与正式数据目录 E:\\Jarvis
  - 目标目录名必须以 DLOS-PREDEPLOY-REVIEW- 开头（且解析后仍满足）
  - 版本不匹配即停止：写前对全部登记文件做 SHA 核验，任何不符 → 零写入退出 3
  - 不宽泛递归删除；回滚新增文件时仅精确删除该登记文件（DeleteFileW，不经回收站）
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
MANIFEST = HERE / "backup-manifest.json"
CAND_FILES = HERE / "candidate-files"
BACKUP = HERE / "pre-deploy-backup"
FORBIDDEN_TARGETS = {
    Path(r"C:\Users\SHAONVDEMENG\Desktop\Jarvis").resolve(),
    Path(r"E:\Jarvis").resolve(),
}
REQUIRED_PREFIX = "DLOS-PREDEPLOY-REVIEW-"


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256(p: Path):
    if not p.is_file():
        return None
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def delete_file_exact(p: Path) -> None:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.DeleteFileW.argtypes = [ctypes.c_wchar_p]
    k32.DeleteFileW.restype = ctypes.c_int
    if not k32.DeleteFileW(str(p)):
        raise OSError(ctypes.get_last_error(), f"DeleteFileW failed: {p}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("deploy", "rollback"), required=True)
    ap.add_argument("--target", required=True)
    ap.add_argument("--report", default=None)
    args = ap.parse_args()

    target = Path(args.target).resolve()
    report = {"schema": "dlos.prefinalreview.apply-registered.v1", "captured_utc": utcnow(),
              "mode": args.mode, "target": str(target), "ok": False}
    if (target in FORBIDDEN_TARGETS or not target.name.startswith(REQUIRED_PREFIX)
            or any(target == f or f in target.parents for f in FORBIDDEN_TARGETS)):
        report["stopped_reason"] = "target_not_allowed"
        print("REFUSE: target not allowed:", target)
        if args.report:
            Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 2

    files = json.loads(MANIFEST.read_text(encoding="utf-8"))["files"]
    rows, mismatches = [], []
    for f in files:
        rel = f["path"]
        p = target / rel
        cur = sha256(p)
        expected_before = f["site_before_sha256"] if args.mode == "deploy" else f["candidate_sha256"]
        if cur != expected_before:
            mismatches.append({"path": rel, "expected": expected_before, "actual": cur})
        rows.append({"path": rel, "before_sha256": cur, "expected_before_sha256": expected_before})
    report["precheck_mismatches"] = mismatches
    if mismatches:
        report["stopped_reason"] = "version_mismatch_no_writes"
        print("STOP: version mismatch, no writes performed:", mismatches[:3])
        if args.report:
            Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 3

    for row in rows:
        rel = row["path"]
        p = target / rel
        f = next(x for x in files if x["path"] == rel)
        if args.mode == "deploy":
            expected_after = f["candidate_sha256"]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes((CAND_FILES / rel).read_bytes())
        else:
            if f["site_before_exists"]:
                expected_after = f["site_before_sha256"]
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes((BACKUP / rel).read_bytes())
            else:
                expected_after = None
                if p.exists():
                    delete_file_exact(p)
        actual_after = sha256(p)
        row["expected_after_sha256"] = expected_after
        row["after_sha256"] = actual_after
        row["ok"] = actual_after == expected_after
        if not row["ok"]:
            report["stopped_reason"] = "post_verify_mismatch"
            report["files"] = rows
            if args.report:
                Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return 4

    report["files"] = rows
    report["file_count"] = len(rows)
    report["ok"] = True
    print(args.mode, "OK:", len(rows), "registered files, all SHA verified")
    if args.report:
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
