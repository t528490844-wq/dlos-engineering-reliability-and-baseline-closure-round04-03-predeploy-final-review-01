#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""WP04 step 1: build an independent, object-separate test root for this
review round (Owner D-02: independent copy, per-file SHA-256, no hardlinks).

Source of large objects: E:\\Jarvis (read-only). config.toml comes from the
remediated candidate so the test runs the candidate configuration.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

REVIEW = Path(__file__).resolve().parent.parent
SRC = Path(r"E:\Jarvis")
CAND = REVIEW / "10-candidate-remediation" / "remediation-candidate"
TEST_ROOT = Path(r"E:\DLOS-PREDEPLOY-REVIEW-TEST")
OUT = Path(__file__).resolve().parent


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha_file(p: Path):
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def main():
    if TEST_ROOT.exists():
        # 精确清理本工具创建的测试根（无重解析点、名称固定前缀）
        for dp, dn, fns in os.walk(TEST_ROOT):
            for fn in fns:
                try:
                    os.chmod(os.path.join(dp, fn), stat.S_IWRITE)
                except OSError:
                    pass
        shutil.rmtree(TEST_ROOT)
    (TEST_ROOT / "models").mkdir(parents=True)
    (TEST_ROOT / "runtime").mkdir(parents=True)

    rows = []

    def add(cat, src: Path, dst: Path):
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        s = os.stat(src)
        d = os.stat(dst)
        src_sha = sha_file(src)
        dst_sha = sha_file(dst)
        same_object = (s.st_dev == d.st_dev and s.st_ino == d.st_ino) or os.path.samefile(src, dst)
        rows.append({
            "category": cat, "source": str(src), "dest": str(dst),
            "bytes": d.st_size,
            "source_sha256": src_sha, "dest_sha256": dst_sha,
            "sha_match": src_sha == dst_sha,
            "source_nlink": s.st_nlink, "dest_nlink": d.st_nlink,
            "same_file_object": bool(same_object),
            "dest_is_reparse": bool(getattr(d, "st_file_attributes", 0) & 0x400),
            "result": "PASS" if (src_sha == dst_sha and not same_object and d.st_nlink == 1
                                 and not (getattr(d, "st_file_attributes", 0) & 0x400)) else "FAIL",
        })

    add("model", SRC / "models" / "Qwen3-8B-Q4_K_M.gguf", TEST_ROOT / "models" / "Qwen3-8B-Q4_K_M.gguf")
    for p in sorted((SRC / "runtime").iterdir()):
        if p.is_file():
            add("runtime", p, TEST_ROOT / "runtime" / p.name)
    add("config", CAND / "config.toml", TEST_ROOT / "config.toml")

    ok = all(r["result"] == "PASS" for r in rows)
    out = {"schema": "dlos.prefinalreview.test-root-copy.v1", "generated_utc": utcnow(),
           "test_root": str(TEST_ROOT), "file_count": len(rows),
           "total_bytes": sum(r["bytes"] for r in rows), "all_ok": ok, "files": rows}
    (OUT / "test-root-manifest.json").write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n",
                                                 encoding="utf-8", newline="\n")
    print(json.dumps({"test_root": str(TEST_ROOT), "files": len(rows), "bytes": out["total_bytes"],
                      "all_ok": ok,
                      "categories": {c: sum(1 for r in rows if r["category"] == c) for c in ("model", "runtime", "config")}},
                     ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
