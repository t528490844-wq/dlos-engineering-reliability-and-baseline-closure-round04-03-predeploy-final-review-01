#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""F-ARG-ENV supplementary: inaccessible test root (ACL-denied) must be rejected
before any write, from both the plan layer and the real entry points."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(r"E:\DLOS-PREDEPLOY-FARG-NOPERM")
PY = sys.executable
CODE = Path(sys.argv[1]).resolve()
OUT = Path(sys.argv[2])


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def icacls(*args):
    return subprocess.run(["icacls", *args], capture_output=True)


def run_entry(entry_args, env_tr):
    env = dict(os.environ)
    env.pop("JARVIS_TEST_ROOT", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["JARVIS_HEADLESS"] = "1"
    if env_tr is not None:
        env["JARVIS_TEST_ROOT"] = env_tr
    p = subprocess.Popen([PY, "-B", *entry_args], cwd=str(CODE), env=env,
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out, err = p.communicate(timeout=25)
        timed_out = False
    except subprocess.TimeoutExpired:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
        out, err = p.communicate(timeout=10)
        timed_out = True
    text = (out or b"").decode("utf-8", "replace") + "\n" + (err or b"").decode("utf-8", "replace")
    return {"exit_code": p.returncode, "timed_out": timed_out, "tail": text.strip()[-500:]}


def main():
    if BASE.exists():
        subprocess.run(["icacls", str(BASE), "/remove:d", os.environ.get("USERNAME", "")], capture_output=True)
        shutil.rmtree(BASE, ignore_errors=True)
    locked = BASE / "locked"
    locked.mkdir(parents=True)
    user = os.environ.get("USERNAME", "")
    r = icacls(str(locked), "/deny", f"{user}:(OI)(CI)(W,AD)")
    acl_applied = r.returncode == 0
    results = []

    # plan level
    snippet = (
        "import json,sys; sys.path.insert(0, sys.argv[1]);"
        "from pathlib import Path; from jarvis.config import plan_config;"
        "raw, paths, rep, p = plan_config(Path(sys.argv[1]), test_root=sys.argv[2]);"
        "print(json.dumps({'mode':rep.get('mode'),'boundary_check':rep.get('boundary_check'),"
        "'violations':rep.get('violations')}, ensure_ascii=False))"
    )
    rp = subprocess.run([PY, "-B", "-c", snippet, str(CODE), str(locked)],
                        capture_output=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, timeout=60)
    try:
        d = json.loads((rp.stdout or b"").decode("utf-8", "replace").strip().splitlines()[-1])
    except Exception:
        d = {"error": (rp.stdout + rp.stderr).decode("utf-8", "replace")[-300:]}
    before = sorted(p.relative_to(locked).as_posix() for p in locked.rglob("*"))
    results.append({"id": "N01_plan_inaccessible", "actual": d.get("boundary_check"),
                    "pass": d.get("boundary_check") == "REJECTED" and d.get("mode") == "test",
                    "writes": before, "detail": d})

    # entry level: app.py --test-root locked
    e1 = run_entry(["app.py", "--port", "0", "--no-browser", "--no-model", "--test-root", str(locked)], None)
    after1 = sorted(p.relative_to(locked).as_posix() for p in locked.rglob("*"))
    results.append({"id": "N02_app_inaccessible_arg", "exit_code": e1["exit_code"],
                    "timed_out": e1["timed_out"], "writes": after1,
                    "pass": (not e1["timed_out"]) and e1["exit_code"] == 4 and not after1,
                    "tail": e1["tail"]})

    # entry level: env only
    e2 = run_entry(["app.py", "--port", "0", "--no-browser", "--no-model"], str(locked))
    after2 = sorted(p.relative_to(locked).as_posix() for p in locked.rglob("*"))
    results.append({"id": "N03_app_inaccessible_env", "exit_code": e2["exit_code"],
                    "timed_out": e2["timed_out"], "writes": after2,
                    "pass": (not e2["timed_out"]) and e2["exit_code"] == 4 and not after2,
                    "tail": e2["tail"]})

    # entry level: conflict + inaccessible (arg locked, env other safe)
    other = BASE / "other"
    other.mkdir(exist_ok=True)
    e3 = run_entry(["app.py", "--port", "0", "--no-browser", "--no-model", "--test-root", str(locked)], str(other))
    after3 = sorted(p.relative_to(locked).as_posix() for p in locked.rglob("*"))
    other_after = sorted(p.relative_to(other).as_posix() for p in other.rglob("*"))
    results.append({"id": "N04_app_inaccessible_conflict", "exit_code": e3["exit_code"],
                    "timed_out": e3["timed_out"], "writes": after3, "other_writes": other_after,
                    "pass": (not e3["timed_out"]) and e3["exit_code"] == 4 and not after3 and not other_after,
                    "tail": e3["tail"]})

    # cleanup ACL + tree
    icacls(str(locked), "/remove:d", user)
    icacls(str(locked), "/grant", f"{user}:(OI)(CI)F")
    shutil.rmtree(BASE, ignore_errors=True)

    passed = sum(1 for x in results if x["pass"])
    out = {"schema": "dlos.prefinalreview.farg-inaccessible.v1", "generated_utc": utcnow(),
           "code_root": str(CODE), "acl_applied": acl_applied, "user": user,
           "total": len(results), "passed": passed,
           "failed_ids": [x["id"] for x in results if not x["pass"]], "results": results}
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({"total": len(results), "passed": passed,
                      "failed": out["failed_ids"], "acl_applied": acl_applied}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
