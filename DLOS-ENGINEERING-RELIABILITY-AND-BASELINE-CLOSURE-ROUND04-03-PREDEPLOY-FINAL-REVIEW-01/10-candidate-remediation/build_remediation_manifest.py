#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Produce the remediation diff (frozen candidate -> remediated candidate) and
identity manifests for both trees."""
from __future__ import annotations

import difflib
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

FROZEN = Path(r"C:\Users\SHAONVDEMENG\Desktop\DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-POST-CORRECTION-01-CLOSURE\03-remediation-validation\candidate-code")
REM = Path(__file__).resolve().parent / "remediation-candidate"
OUT = Path(__file__).resolve().parent


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha(b):
    return hashlib.sha256(b).hexdigest()


def norm(b):
    return b.replace(b"\r\n", b"\n")


def main():
    files = sorted(p.relative_to(REM).as_posix() for p in REM.rglob("*")
                   if p.is_file() and "__pycache__" not in p.parts and not p.name.endswith((".pyc", ".pyo")))
    changed, rows = [], []
    for rel in files:
        a = (FROZEN / rel).read_bytes() if (FROZEN / rel).is_file() else None
        b = (REM / rel).read_bytes()
        rows.append({"path": rel, "bytes": len(b), "sha256": sha(b),
                     "frozen_sha256": sha(a) if a is not None else None,
                     "changed": a is not None and sha(a) != sha(b)})
        if a is not None and sha(a) != sha(b):
            changed.append(rel)
    digest = hashlib.sha256("\n".join(f"{r['path']}:{r['sha256']}" for r in rows).encode()).hexdigest()
    frozen_digest = hashlib.sha256("\n".join(
        f"{r['path']}:{r['frozen_sha256']}" for r in rows if r["frozen_sha256"]).encode()).hexdigest()

    diffs = []
    for rel in changed:
        a = norm((FROZEN / rel).read_bytes()).decode("utf-8", "replace").splitlines(keepends=True)
        b = norm((REM / rel).read_bytes()).decode("utf-8", "replace").splitlines(keepends=True)
        diffs.append("".join(difflib.unified_diff(a, b, fromfile="candidate-frozen/" + rel,
                                                  tofile="candidate-remediated/" + rel, n=3)))
    (OUT / "remediation.diff").write_text("\n".join(diffs), encoding="utf-8", newline="\n")

    manifest = {
        "schema": "dlos.prefinalreview.remediation-candidate.v1",
        "generated_utc": utcnow(),
        "frozen_source": str(FROZEN),
        "remediated_root": str(REM),
        "file_count": len(rows),
        "total_bytes": sum(r["bytes"] for r in rows),
        "digest_sha256": digest,
        "frozen_digest_sha256": frozen_digest,
        "changed_files": changed,
        "changed_count": len(changed),
        "files": rows,
    }
    (OUT / "remediation-manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                                   encoding="utf-8", newline="\n")
    print(json.dumps({"file_count": len(rows), "changed": changed, "digest": digest,
                      "frozen_digest": frozen_digest,
                      "total_bytes": manifest["total_bytes"]}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
