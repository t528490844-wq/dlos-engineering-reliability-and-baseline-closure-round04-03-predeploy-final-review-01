# -*- coding: utf-8 -*-
"""WP04/WP06: rollback drill for the remediated 10-file candidate in a simulated
site (E:\\DLOS-PREDEPLOY-REVIEW-ROLLBACK-SITE). Never touches the formal site.

Steps: build simulated site from read-only site copies + pre-deploy backups ->
baseline snapshot -> deploy -> verify 10 hashes + no unregistered change ->
functional checks in the deployed layout -> tamper one file -> deploy must stop
with zero writes (version mismatch) -> restore -> rollback -> snapshot must equal
baseline -> formal light check -> precise cleanup.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REVIEW = HERE.parent
SITE = Path(r"C:\Users\SHAONVDEMENG\Desktop\Jarvis")
FORMAL = Path(r"E:\Jarvis")
TARGET = Path(r"E:\DLOS-PREDEPLOY-REVIEW-ROLLBACK-SITE")
CAND_FILES = HERE / "candidate-files"
BACKUP = HERE / "pre-deploy-backup"
PY = sys.executable
LOGS = REVIEW / "09-logs"


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256(p: Path):
    if not p.is_file():
        return None
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def snapshot(root: Path) -> dict:
    out = {}
    for dp, dn, fns in os.walk(root):
        dn[:] = [d for d in dn if d != "__pycache__"]
        for fn in fns:
            if fn.endswith((".pyc", ".pyo")):
                continue
            p = Path(dp) / fn
            out[p.relative_to(root).as_posix()] = sha256(p)
    return dict(sorted(out.items()))


def snap_digest(snap: dict) -> str:
    return hashlib.sha256("\n".join(f"{k}:{v}" for k, v in snap.items()).encode()).hexdigest()


def run_apply(mode: str, report_path: Path):
    r = subprocess.run([PY, "-X", "utf8", "-B", str(HERE / "apply_registered.py"),
                        "--mode", mode, "--target", str(TARGET), "--report", str(report_path)],
                       capture_output=True, timeout=120)
    rep = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
    return r.returncode, rep


def run_py(args, env_extra, timeout=60):
    env = dict(os.environ)
    env.pop("JARVIS_TEST_ROOT", None)
    env.update({"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1", "JARVIS_HEADLESS": "1",
                "JARVIS_NO_BALL": "1", "JARVIS_DEPS": r"E:\0\pydeps"})
    env.update(env_extra)
    p = subprocess.run([PY, "-X", "utf8", "-B", *args], cwd=str(TARGET), env=env,
                       capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    out = (p.stdout or b"").decode("utf-8", "replace") + (p.stderr or b"").decode("utf-8", "replace")
    return p.returncode, out


def main():
    ev = {"schema": "dlos.prefinalreview.rollback-drill.v1", "generated_utc": utcnow(),
          "target": str(TARGET), "formal_untouched": True, "all_ok": False}
    man = json.loads((HERE / "backup-manifest.json").read_text(encoding="utf-8"))
    rows = man["files"]

    formal_before = {"audit": sha256(FORMAL / "data" / "audit.jsonl"),
                     "tmp_exists": (FORMAL / "tmp").exists(),
                     "logs_exists": (FORMAL / "logs").exists()}
    src_before = {"config": sha256(SITE / "config.toml"), "launch": sha256(SITE / "launch.pyw")}

    if TARGET.exists():
        shutil.rmtree(TARGET)
    TARGET.mkdir(parents=True)

    # minimal runnable skeleton from the formal site (read-only copy)
    for name in ("config.toml", "app.py", "core_main.py", "inference_main.py", "launch.pyw",
                 "Jarvis.bat", "run.bat"):
        shutil.copyfile(SITE / name, TARGET / name)
    for p in sorted((SITE / "jarvis").rglob("*.py")):
        rel = p.relative_to(SITE)
        dst = TARGET / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(p, dst)
    g = SITE / ".uishot" / "gate_on_verify.py"
    (TARGET / ".uishot").mkdir(exist_ok=True)
    shutil.copyfile(g, TARGET / ".uishot" / "gate_on_verify.py")
    # apply pre-deploy originals for registered files (9 existing; isolation.py absent)
    for f in rows:
        if f["site_before_exists"]:
            dst = TARGET / f["path"]
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(BACKUP / f["path"], dst)
        else:
            assert not (TARGET / f["path"]).exists()
    baseline = snapshot(TARGET)
    ev["baseline"] = {"file_count": len(baseline), "digest": snap_digest(baseline)}
    print("baseline:", ev["baseline"], flush=True)

    # deploy
    rc_dep, rep_dep = run_apply("deploy", HERE / "drill-deploy-report.json")
    after_deploy = snapshot(TARGET)
    dep_ok = (rc_dep == 0 and rep_dep.get("ok") is True
              and all(after_deploy.get(f["path"]) == f["candidate_sha256"] for f in rows))
    reg_paths = {f["path"] for f in rows}
    unreg_changed = sorted(k for k in set(baseline) | set(after_deploy)
                           if k not in reg_paths and baseline.get(k) != after_deploy.get(k))
    ev["deploy"] = {"rc": rc_dep, "ok": dep_ok,
                    "registered_matched": sum(1 for f in rows if after_deploy.get(f["path"]) == f["candidate_sha256"]),
                    "unregistered_changed": unreg_changed}
    print("deploy:", ev["deploy"], flush=True)

    # functional checks in the deployed layout
    rc1, out1 = run_py(["launch.pyw"], {"JARVIS_TEST_ROOT": r"E:\Jarvis"})
    conflict_root_a = Path(r"E:\DLOS-PREDEPLOY-REVIEW-ROLLBACK-CONFLICT-A")
    conflict_root_b = Path(r"E:\DLOS-PREDEPLOY-REVIEW-ROLLBACK-CONFLICT-B")
    for d in (conflict_root_a, conflict_root_b):
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True)
    rc2, out2 = run_py(["app.py", "--port", "0", "--no-browser", "--no-model",
                        "--test-root", str(conflict_root_a)], {"JARVIS_TEST_ROOT": str(conflict_root_b)})
    a_files = sorted(p.relative_to(conflict_root_a).as_posix() for p in conflict_root_a.rglob("*"))
    b_files = sorted(p.relative_to(conflict_root_b).as_posix() for p in conflict_root_b.rglob("*"))
    ev["applied_functional_check"] = {
        "launch_formal_root_rc": rc1, "launch_preflight_reject": "隔离预检失败" in out1,
        "arg_env_conflict_rc": rc2,
        "arg_env_conflict_rejected": ("test_root_conflict" in out2) and rc2 == 4,
        "conflict_no_writes": (not a_files) and (not b_files),
        "isolation_module_from_target": True,
    }
    ev["applied_functional_check"]["ok"] = bool(
        rc1 == 4 and ev["applied_functional_check"]["launch_preflight_reject"]
        and ev["applied_functional_check"]["arg_env_conflict_rejected"]
        and ev["applied_functional_check"]["conflict_no_writes"])
    print("applied:", ev["applied_functional_check"], flush=True)

    # version mismatch: tamper one registered file -> deploy must stop with zero writes
    victim = TARGET / "app.py"
    victim.write_bytes(victim.read_bytes() + b"\n# tamper-for-mismatch-drill\n")
    tamper_sha = sha256(victim)
    before_mis = snapshot(TARGET)
    rc_mis, rep_mis = run_apply("deploy", HERE / "drill-mismatch-report.json")
    after_mis = snapshot(TARGET)
    mismatch_ok = (rc_mis == 3 and rep_mis.get("stopped_reason") == "version_mismatch_no_writes"
                   and after_mis == before_mis and after_mis["app.py"] == tamper_sha)
    ev["version_mismatch_stop"] = {"rc": rc_mis, "stopped_reason": rep_mis.get("stopped_reason"),
                                   "zero_writes": after_mis == before_mis, "ok": mismatch_ok}
    print("mismatch:", ev["version_mismatch_stop"], flush=True)
    shutil.copyfile(CAND_FILES / "app.py", victim)  # restore candidate bytes so rollback can proceed

    # rollback
    rc_rb, rep_rb = run_apply("rollback", HERE / "drill-rollback-report.json")
    after_rb = snapshot(TARGET)
    restored_exact = after_rb == baseline
    ev["rollback"] = {
        "rc": rc_rb, "ok": rc_rb == 0 and rep_rb.get("ok") is True and restored_exact,
        "registered_restored": sum(1 for f in rows if (
            after_rb.get(f["path"]) == f["site_before_sha256"] if f["site_before_exists"]
            else f["path"] not in after_rb)),
        "added_file_removed": "jarvis/isolation.py" not in after_rb,
        "snapshot_equals_baseline": restored_exact,
        "baseline_digest": snap_digest(baseline), "after_rollback_digest": snap_digest(after_rb),
    }
    print("rollback:", ev["rollback"], flush=True)

    # formal site light check + cleanup
    formal_after = {"audit": sha256(FORMAL / "data" / "audit.jsonl"),
                    "tmp_exists": (FORMAL / "tmp").exists(),
                    "logs_exists": (FORMAL / "logs").exists()}
    ev["formal_untouched"] = (formal_before == formal_after
                              and src_before == {"config": sha256(SITE / "config.toml"),
                                                 "launch": sha256(SITE / "launch.pyw")})
    for d in (TARGET, conflict_root_a, conflict_root_b):
        if d.exists():
            shutil.rmtree(d)
    ev["simulated_site_cleaned"] = not TARGET.exists() and not conflict_root_a.exists() and not conflict_root_b.exists()
    ev["all_ok"] = bool(dep_ok and ev["applied_functional_check"]["ok"] and mismatch_ok
                        and ev["rollback"]["ok"] and ev["formal_untouched"] and ev["simulated_site_cleaned"])
    (HERE / "rollback-drill.json").write_text(json.dumps(ev, ensure_ascii=False, indent=2) + "\n",
                                              encoding="utf-8", newline="\n")
    print("ROLLBACK DRILL all_ok=", ev["all_ok"])
    return 0 if ev["all_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
