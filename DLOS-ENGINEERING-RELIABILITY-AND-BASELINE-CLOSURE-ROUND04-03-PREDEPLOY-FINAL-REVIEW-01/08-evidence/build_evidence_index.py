#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Build 08-evidence/INDEX.json: every deliverable file with bytes + SHA-256."""
from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REVIEW = HERE.parent
OUT = HERE / "INDEX.json"
EXCLUDED_PREFIXES = ("11-archive/",)
EXCLUDED_FILES = {"08-evidence/INDEX.json", "08-evidence/archive-verification.json", "09-logs/build-archive.out"}


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha_file(p: Path):
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def main():
    rows = []
    for dp, dn, fns in os.walk(REVIEW):
        dn[:] = sorted(d for d in dn if d != "__pycache__")
        for fn in sorted(fns):
            if fn.endswith((".pyc", ".pyo")):
                continue
            p = Path(dp) / fn
            rel = p.relative_to(REVIEW).as_posix()
            if rel.startswith(EXCLUDED_PREFIXES) or rel in EXCLUDED_FILES:
                continue
            rows.append({"path": rel, "bytes": p.stat().st_size, "sha256": sha_file(p)})
    rows.sort(key=lambda r: r["path"])
    doc = {
        "schema": "dlos.prefinalreview.evidence-index.v1",
        "captured_utc": utcnow(),
        "count": len(rows),
        "total_bytes": sum(r["bytes"] for r in rows),
        "excluded": list(EXCLUDED_PREFIXES) + sorted(EXCLUDED_FILES) + ["__pycache__/*", "*.pyc", "*.pyo"],
        "note": "INDEX.json 自身与归档校验产物不计入本索引；完整归档清单见 11-archive/MANIFEST.json。",
        "files": rows,
    }
    OUT.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({"count": len(rows), "total_bytes": doc["total_bytes"], "out": str(OUT)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
