#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""WP00: freeze the POST-CORRECTION-01-CLOSURE input package and verify its
internal consistency (MANIFEST / SHA256SUMS / ZIP sidecar).

Read-only with respect to the input package. Writes only into the review
workspace's 00-input-frozen directory.
"""
import hashlib
import json
import os
import sys
import zipfile
from datetime import datetime, timezone

INPUT_ROOT = r"C:\Users\SHAONVDEMENG\Desktop\DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-POST-CORRECTION-01-CLOSURE"
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)))

EXCLUDED_PREFIXES = ("11-archive/",)
EXCLUDED_FILES = {"09-evidence/archive-verification.json", "10-logs/build-archive.out"}


def sha256_file(path, chunk=4 * 1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            b = fh.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def now_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def main():
    result = {
        "schema": "dlos.prefinalreview.input-freeze.v1",
        "generated_utc": now_utc(),
        "input_root": INPUT_ROOT,
        "checks": {},
        "status": "PASS",
        "findings": [],
    }

    # ---- 1. enumerate disk -------------------------------------------------
    disk = {}
    for root, dirs, files in os.walk(INPUT_ROOT):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in files:
            if name.endswith((".pyc", ".pyo")):
                continue
            full = os.path.join(root, name)
            rel = os.path.relpath(full, INPUT_ROOT).replace("\\", "/")
            disk[rel] = full

    # ---- 2. verify MANIFEST ------------------------------------------------
    manifest_path = os.path.join(INPUT_ROOT, "11-archive", "MANIFEST.json")
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    manifest_entries = {e["path"]: e for e in manifest["files"]}

    m_ok = m_bad = 0
    m_mismatch = []
    m_missing = []
    for rel, ent in manifest_entries.items():
        full = disk.get(rel)
        if full is None:
            m_missing.append(rel)
            continue
        size = os.path.getsize(full)
        if size != ent["bytes"]:
            m_mismatch.append({"path": rel, "reason": "bytes", "expected": ent["bytes"], "actual": size})
            m_bad += 1
            continue
        digest = sha256_file(full)
        if digest != ent["sha256"]:
            m_mismatch.append({"path": rel, "reason": "sha256", "expected": ent["sha256"], "actual": digest})
            m_bad += 1
        else:
            m_ok += 1

    excluded_seen = []
    for rel in sorted(set(disk) - set(manifest_entries)):
        if rel.startswith(EXCLUDED_PREFIXES) or rel in EXCLUDED_FILES:
            excluded_seen.append(rel)
        else:
            result["findings"].append({"kind": "extra_file_not_in_manifest", "path": rel})

    result["checks"]["manifest"] = {
        "path": "11-archive/MANIFEST.json",
        "sha256": sha256_file(manifest_path),
        "declared_files": len(manifest_entries),
        "declared_bytes": manifest.get("counts", {}).get("total_bytes"),
        "ok": m_ok,
        "bad": m_bad,
        "missing": m_missing,
        "mismatch": m_mismatch,
        "excluded_on_disk": excluded_seen,
        "status": "PASS" if (m_bad == 0 and not m_missing and len(excluded_seen) == len(disk) - len(manifest_entries)) else "FAIL",
    }

    # ---- 3. verify SHA256SUMS ---------------------------------------------
    sums_path = os.path.join(INPUT_ROOT, "11-archive", "SHA256SUMS.txt")
    s_ok = s_bad = 0
    s_mismatch = []
    s_lines = 0
    with open(sums_path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line.strip():
                continue
            s_lines += 1
            digest, rel = line.split("  ", 1)
            full = disk.get(rel)
            if full is None:
                s_bad += 1
                s_mismatch.append({"path": rel, "reason": "missing"})
                continue
            actual = sha256_file(full)
            if actual != digest:
                s_bad += 1
                s_mismatch.append({"path": rel, "reason": "sha256", "expected": digest, "actual": actual})
            else:
                s_ok += 1
    result["checks"]["sha256sums"] = {
        "path": "11-archive/SHA256SUMS.txt",
        "sha256": sha256_file(sums_path),
        "lines": s_lines,
        "ok": s_ok,
        "bad": s_bad,
        "mismatch": s_mismatch,
        "status": "PASS" if s_bad == 0 else "FAIL",
    }

    # ---- 4. verify ZIP -----------------------------------------------------
    sidecar_path = os.path.join(INPUT_ROOT, "11-archive",
                                "DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-POST-CORRECTION-01.zip.sha256.json")
    with open(sidecar_path, "r", encoding="utf-8") as fh:
        sidecar = json.load(fh)
    zip_path = os.path.join(INPUT_ROOT, "11-archive",
                            "DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-POST-CORRECTION-01.zip")
    zip_sha = sha256_file(zip_path)
    zip_bytes = os.path.getsize(zip_path)
    zc = {"path": "11-archive/...zip", "sha256": zip_sha, "bytes": zip_bytes,
          "declared_sha256": sidecar["zip"]["sha256"], "declared_bytes": sidecar["zip"]["bytes"]}
    zc["sha_match"] = (zip_sha == sidecar["zip"]["sha256"])
    zc["bytes_match"] = (zip_bytes == sidecar["zip"]["bytes"])
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            zc["member_count"] = len(names)
            zc["declared_member_count"] = sidecar["zip"]["member_count"]
            zc["member_count_match"] = (len(names) == sidecar["zip"]["member_count"])
            bad = zf.testzip()
            zc["crc_bad_member"] = bad
            zc["uncompressed_bytes"] = sum(i.file_size for i in zf.infolist())
            zc["declared_uncompressed_bytes"] = sidecar["zip"]["uncompressed_bytes"]
            zc["uncompressed_match"] = (zc["uncompressed_bytes"] == sidecar["zip"]["uncompressed_bytes"])
    except Exception as exc:  # pragma: no cover - defensive
        zc["zip_error"] = repr(exc)
    zc["status"] = "PASS" if (zc.get("sha_match") and zc.get("bytes_match") and zc.get("member_count_match")
                              and zc.get("uncompressed_match") and zc.get("crc_bad_member") is None
                              and "zip_error" not in zc) else "FAIL"
    result["checks"]["zip"] = zc

    # ---- 5. full disk freeze ----------------------------------------------
    freeze_files = []
    total = 0
    for rel in sorted(disk):
        size = os.path.getsize(disk[rel])
        total += size
        freeze_files.append({"path": rel, "bytes": size, "sha256": sha256_file(disk[rel])})
    result["input_freeze"] = {
        "file_count_including_excluded": len(freeze_files),
        "total_bytes_including_excluded": total,
        "manifest_scoped_file_count": len(manifest_entries),
        "manifest_scoped_total_bytes": sum(e["bytes"] for e in manifest_entries.values()),
        "files": freeze_files,
    }

    for name in ("manifest", "sha256sums", "zip"):
        if result["checks"][name]["status"] != "PASS":
            result["status"] = "FAIL"
    if result["findings"]:
        result["status"] = "FAIL" if any(f["kind"] == "extra_file_not_in_manifest" for f in result["findings"]) else result["status"]

    out_path = os.path.join(OUT_DIR, "input-freeze.json")
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    summary = {
        "status": result["status"],
        "manifest": {k: result["checks"]["manifest"][k] for k in ("declared_files", "ok", "bad", "status")},
        "sha256sums": {k: result["checks"]["sha256sums"][k] for k in ("lines", "ok", "bad", "status")},
        "zip": {k: result["checks"]["zip"].get(k) for k in ("sha256", "bytes", "member_count", "crc_bad_member", "status")},
        "disk_files": len(freeze_files),
        "disk_bytes": total,
        "findings": result["findings"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
