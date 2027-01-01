#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""WP06: build the rollback registry for the *remediated* candidate (10 files).

- candidate-files/ : byte copies of the 10 remediated candidate files
- pre-deploy-backup/: byte copies of the current formal-site originals (9 files)
- backup-manifest.json : site_before_* (formal site, read-only) and candidate_* (remediated)

Refuses to write if any source byte differs from what it records.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

REVIEW = Path(__file__).resolve().parent.parent
SITE = Path(r"C:\Users\SHAONVDEMENG\Desktop\Jarvis")
CAND = REVIEW / "10-candidate-remediation" / "remediation-candidate"
HERE = Path(__file__).resolve().parent

DEPLOY_FILES = [".uishot/gate_on_verify.py", "app.py", "core_main.py", "inference_main.py",
                "jarvis/cli.py", "jarvis/config.py", "jarvis/entry.py", "jarvis/isolation.py",
                "jarvis/supervisor.py", "launch.pyw"]


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha(p: Path):
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None


def main():
    cf = HERE / "candidate-files"
    bk = HERE / "pre-deploy-backup"
    if cf.exists():
        shutil.rmtree(cf)
    if bk.exists():
        shutil.rmtree(bk)
    rows = []
    for rel in DEPLOY_FILES:
        src = CAND / rel
        dst = cf / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        cand_sha = sha(dst)
        assert cand_sha == sha(src)
        sp = SITE / rel
        if sp.is_file():
            bdst = bk / rel
            bdst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(sp, bdst)
            assert sha(bdst) == sha(sp)
            rows.append({"path": rel, "site_before_exists": True,
                         "site_before_bytes": sp.stat().st_size, "site_before_sha256": sha(sp),
                         "backup_path": f"pre-deploy-backup/{rel}",
                         "candidate_path": f"candidate-files/{rel}",
                         "candidate_bytes": dst.stat().st_size, "candidate_sha256": cand_sha})
        else:
            rows.append({"path": rel, "site_before_exists": False,
                         "site_before_bytes": None, "site_before_sha256": None,
                         "backup_path": None,
                         "candidate_path": f"candidate-files/{rel}",
                         "candidate_bytes": dst.stat().st_size, "candidate_sha256": cand_sha})
    man = {"schema": "dlos.prefinalreview.rollback-manifest.v1", "generated_utc": utcnow(),
           "source_site": str(SITE), "candidate_root": str(CAND),
           "file_count": len(rows),
           "note": "仅登记本轮 10 个候选文件；不包含正式数据目录、快捷方式、ACL、运行中进程状态。",
           "files": rows}
    (HERE / "backup-manifest.json").write_text(json.dumps(man, ensure_ascii=False, indent=2) + "\n",
                                               encoding="utf-8", newline="\n")
    print(json.dumps({"file_count": len(rows),
                      "existing": sum(1 for r in rows if r["site_before_exists"]),
                      "added": [r["path"] for r in rows if not r["site_before_exists"]]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
