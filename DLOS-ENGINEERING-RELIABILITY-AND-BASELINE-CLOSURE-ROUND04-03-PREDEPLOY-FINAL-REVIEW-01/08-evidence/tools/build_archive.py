#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Build 11-archive/{MANIFEST.json,SHA256SUMS.txt,<package>.zip,<package>.zip.sha256.json}
and verify the archive by extracting it to a temp directory.

Exclusions (mirrors the input baseline convention):
  11-archive/*, 08-evidence/archive-verification.json, 09-logs/build-archive.out,
  __pycache__/*, *.pyc, *.pyo
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REVIEW = HERE.parent.parent
PACKAGE = "DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-PREDEPLOY-FINAL-REVIEW-01"
ARCHIVE = REVIEW / "11-archive"
MANIFEST = ARCHIVE / "MANIFEST.json"
SUMS = ARCHIVE / "SHA256SUMS.txt"
ZIP_PATH = ARCHIVE / f"{PACKAGE}.zip"
SIDECAR = ARCHIVE / f"{PACKAGE}.zip.sha256.json"
VERIFY_OUT = REVIEW / "08-evidence" / "archive-verification.json"

EXCLUSIONS = [
    "11-archive/*",
    "08-evidence/archive-verification.json",
    "09-logs/build-archive.out",
    "09-logs/build-archive.err",
    "__pycache__/*",
    "*.pyc",
    "*.pyo",
]
EXCLUDED_FILES = {"08-evidence/archive-verification.json", "09-logs/build-archive.out", "09-logs/build-archive.err"}


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha_file(p: Path):
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def collect():
    rows = []
    for dp, dn, fns in os.walk(REVIEW):
        dn[:] = sorted(d for d in dn if d != "__pycache__")
        for fn in sorted(fns):
            if fn.endswith((".pyc", ".pyo")):
                continue
            p = Path(dp) / fn
            rel = p.relative_to(REVIEW).as_posix()
            if rel.startswith("11-archive/") or rel in EXCLUDED_FILES:
                continue
            rows.append({"path": rel, "bytes": p.stat().st_size, "sha256": sha_file(p)})
    rows.sort(key=lambda r: r["path"])
    return rows


def main():
    t0 = time.time()
    ARCHIVE.mkdir(exist_ok=True)
    print("collecting and hashing workspace files...", flush=True)
    rows = collect()
    total = sum(r["bytes"] for r in rows)
    manifest = {
        "schema": "dlos.prefinalreview.manifest.v1",
        "package": PACKAGE,
        "generated_utc": utcnow(),
        "root": str(REVIEW),
        "counts": {"files": len(rows), "total_bytes": total},
        "exclusions": EXCLUSIONS,
        "files": rows,
    }
    MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    man_sha = sha_file(MANIFEST)
    man_bytes = MANIFEST.stat().st_size
    lines = [f"{man_sha}  {MANIFEST.relative_to(REVIEW).as_posix()}"]
    for r in rows:
        lines.append(f"{r['sha256']}  {r['path']}")
    SUMS.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    sums_sha = sha_file(SUMS)
    sums_bytes = SUMS.stat().st_size
    print(f"files: {len(rows)} bytes: {total} hash time: {time.time() - t0:.1f} s", flush=True)

    members = [(r["path"], REVIEW / r["path"]) for r in rows]
    members.append(("11-archive/MANIFEST.json", MANIFEST))
    members.append(("11-archive/SHA256SUMS.txt", SUMS))
    members.sort(key=lambda x: x[0])
    with zipfile.ZipFile(ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as zf:
        for arc, p in members:
            zf.write(p, arc)
    zip_sha = sha_file(ZIP_PATH)
    zip_bytes = ZIP_PATH.stat().st_size
    with zipfile.ZipFile(ZIP_PATH) as zf:
        infos = zf.infolist()
        uncompressed = sum(i.file_size for i in infos)
        member_count = len(infos)
    print(f"zip: {zip_bytes} B {member_count} members, time: {time.time() - t0:.1f} s", flush=True)

    sidecar = {
        "schema": "dlos.prefinalreview.archive-sidecar.v1",
        "package": PACKAGE,
        "generated_utc": utcnow(),
        "zip": {"path": ZIP_PATH.name, "sha256": zip_sha, "bytes": zip_bytes,
                "member_count": member_count, "uncompressed_bytes": uncompressed},
        "manifest": {"path": "11-archive/MANIFEST.json", "sha256": man_sha, "bytes": man_bytes, "files": len(rows)},
        "sha256sums": {"path": "11-archive/SHA256SUMS.txt", "sha256": sums_sha, "bytes": sums_bytes, "lines": len(lines)},
    }
    SIDECAR.write_text(json.dumps(sidecar, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

    # ---- verify: extract to temp dir and compare ----
    vroot = Path(tempfile.mkdtemp(prefix="dlos-predeploy-review-verify-"))
    missing, mismatches, extra = [], [], []
    crc_ok = False
    try:
        with zipfile.ZipFile(ZIP_PATH) as zf:
            crc_bad = zf.testzip()
            crc_ok = crc_bad is None
            zf.extractall(vroot)
            names = [i.filename for i in zf.infolist()]
        expected = {r["path"]: r for r in rows}
        expected["11-archive/MANIFEST.json"] = {"bytes": man_bytes, "sha256": man_sha}
        expected["11-archive/SHA256SUMS.txt"] = {"bytes": sums_bytes, "sha256": sums_sha}
        extracted = {}
        for dp, dn, fns in os.walk(vroot):
            for fn in fns:
                p = Path(dp) / fn
                extracted[p.relative_to(vroot).as_posix()] = p
        for k, meta in expected.items():
            p = extracted.get(k)
            if p is None:
                missing.append(k)
            elif p.stat().st_size != meta["bytes"] or sha_file(p) != meta["sha256"]:
                mismatches.append(k)
        for k in extracted:
            if k not in expected:
                extra.append(k)
        # verify SHA256SUMS against extracted files
        sums_ok = 0
        sums_bad = []
        for ln in SUMS.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            h, rel = ln.split("  ", 1)
            p = extracted.get(rel)
            if p is not None and sha_file(p) == h:
                sums_ok += 1
            else:
                sums_bad.append(rel)
        actual_bytes = sum(p.stat().st_size for p in extracted.values())
        key_files = ["07-reports/12-final-deployment-decision-evidence.md",
                     "08-evidence/test-execution-ledger.json",
                     "10-candidate-remediation/remediation-manifest.json"]
        key_ok = all(k in extracted and sha_file(extracted[k]) == expected[k]["sha256"] for k in key_files)
        checks = {
            "zip_crc_test": "OK" if crc_ok else "BAD",
            "member_count": member_count,
            "expected_member_count": len(expected),
            "member_count_match": member_count == len(expected),
            "declared_uncompressed_bytes": uncompressed,
            "actual_extracted_bytes": actual_bytes,
            "bytes_match": uncompressed == actual_bytes,
            "manifest_sha_ok": sha_file(extracted["11-archive/MANIFEST.json"]) == man_sha if "11-archive/MANIFEST.json" in extracted else False,
            "sha256sums_sha_ok": sha_file(extracted["11-archive/SHA256SUMS.txt"]) == sums_sha if "11-archive/SHA256SUMS.txt" in extracted else False,
            "sha256sums_lines_ok": sums_ok,
            "sha256sums_lines_bad": sums_bad,
            "missing": missing,
            "mismatches": mismatches,
            "extra": extra,
            "key_files_byte_identical": key_ok,
            "verify_root_cleaned": False,
        }
        checks["all_ok"] = bool(crc_ok and checks["member_count_match"] and checks["bytes_match"]
                                and checks["manifest_sha_ok"] and checks["sha256sums_sha_ok"]
                                and not sums_bad and not missing and not mismatches and not extra and key_ok)
    finally:
        shutil.rmtree(vroot, ignore_errors=True)
    checks["verify_root_cleaned"] = not vroot.exists()
    ver = {
        "schema": "dlos.prefinalreview.archive-verification.v1",
        "captured_utc": utcnow(),
        "zip_path": str(ZIP_PATH),
        "zip_sha256": zip_sha,
        "zip_bytes": zip_bytes,
        "checks": checks,
        "all_ok": checks["all_ok"] and checks["verify_root_cleaned"],
    }
    VERIFY_OUT.write_text(json.dumps(ver, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print("ARCHIVE VERIFY all_ok=", ver["all_ok"], "checks=", checks, flush=True)
    return 0 if ver["all_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
