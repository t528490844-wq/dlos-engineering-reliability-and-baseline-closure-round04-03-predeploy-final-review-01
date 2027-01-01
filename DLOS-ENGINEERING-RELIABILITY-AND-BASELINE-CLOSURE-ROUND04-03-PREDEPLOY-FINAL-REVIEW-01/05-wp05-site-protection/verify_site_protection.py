#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""WP05: read-only verification that this review round left the formal site
untouched (source repo, data root, audit log, 22 ACL objects, shortcut, processes).

Everything here is read-only. No ACL is modified, no process is started/stopped,
no shortcut is replaced.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REVIEW = Path(__file__).resolve().parent.parent
POST = Path(r"C:\Users\SHAONVDEMENG\Desktop\DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-POST-CORRECTION-01-CLOSURE")
SITE = Path(r"C:\Users\SHAONVDEMENG\Desktop\Jarvis")
FORMAL = Path(r"E:\Jarvis")
OUT = Path(__file__).resolve().parent
sys.path.insert(0, str(POST / "09-evidence" / "tools"))
import acl_tool  # noqa: E402  (read-only helper from the input baseline)


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha_file(p: Path):
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def git(*args):
    r = subprocess.run(["git", "--no-optional-locks", *args], cwd=str(SITE), capture_output=True)
    return r.stdout.decode("utf-8", "replace").strip()


def ps_json(cmd: str):
    r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True)
    out = r.stdout.decode("utf-8", "replace")
    try:
        return json.loads(out)
    except Exception:
        return {"error": out[-300:]}


def main():
    res = {"schema": "dlos.prefinalreview.wp05.site-protection.v1", "generated_utc": utcnow(),
           "checks": {}, "findings": []}

    # ---- 1. formal source repo ----
    base_site = json.loads((POST / "01-site-baseline" / "site-baseline.json").read_text(encoding="utf-8"))
    sr = base_site["source_repo"]
    untracked = [x for x in git("ls-files", "--others", "--exclude-standard").splitlines() if x]
    untracked_sha = hashlib.sha256("\n".join(untracked).encode("utf-8")).hexdigest()
    cur_repo = {
        "head": git("rev-parse", "HEAD"),
        "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "tracked_diff_numstat": git("diff", "--numstat"),
        "tracked_diff_bytes": len(git("diff").encode("utf-8")),
        "staged_diff_numstat": git("diff", "--cached", "--numstat"),
        "staged_diff_bytes": len(git("diff", "--cached").encode("utf-8")),
        "untracked_file_count": len(untracked),
        "untracked_list_sha256": untracked_sha,
    }
    res["checks"]["source_repo"] = {
        "current": cur_repo,
        "baseline_head": sr["head"], "baseline_branch": sr["branch"],
        "baseline_tracked_diff_bytes": sr["tracked_diff_bytes"],
        "baseline_staged_diff_bytes": sr["staged_diff_bytes"],
        "baseline_untracked_file_count": sr["untracked_file_count"],
        "baseline_untracked_list_sha256": sr["untracked_list_sha256"],
        "identical_to_baseline": (cur_repo["head"] == sr["head"] and cur_repo["branch"] == sr["branch"]
                                  and cur_repo["tracked_diff_bytes"] == sr["tracked_diff_bytes"]
                                  and cur_repo["staged_diff_bytes"] == sr["staged_diff_bytes"]
                                  and cur_repo["untracked_file_count"] == sr["untracked_file_count"]
                                  and cur_repo["untracked_list_sha256"] == sr["untracked_list_sha256"]),
    }
    # registered 9 existing files still equal the pre-deploy backup (site unchanged)
    reg = json.loads((REVIEW / "06-wp06-rollback" / "backup-manifest.json").read_text(encoding="utf-8"))["files"]
    reg_bad = []
    for f in reg:
        p = SITE / f["path"]
        cur = sha_file(p) if p.is_file() else None
        if cur != f["site_before_sha256"]:
            reg_bad.append({"path": f["path"], "expected": f["site_before_sha256"], "actual": cur})
    res["checks"]["registered_files_unchanged"] = {"checked": len(reg), "mismatches": reg_bad,
                                                   "ok": not reg_bad}

    # ---- 2. formal data root full fingerprint ----
    prev = json.loads((POST / "05-production-protection" / "formal-root-after.json").read_text(encoding="utf-8"))
    prev_files = prev["files"]
    cur_files, added, removed, changed = {}, [], [], []
    reparse = []
    for dp, dn, fns in os.walk(FORMAL):
        for fn in fns:
            p = Path(dp) / fn
            rel = p.relative_to(FORMAL).as_posix()
            st = os.lstat(p)
            if getattr(st, "st_file_attributes", 0) & 0x400:
                reparse.append(rel)
            cur_files[rel] = {"bytes": st.st_size, "sha256": sha_file(p)}
    for k in cur_files:
        if k not in prev_files:
            added.append(k)
        elif cur_files[k] != prev_files[k]:
            changed.append(k)
    for k in prev_files:
        if k not in cur_files:
            removed.append(k)
    audit_p = FORMAL / "data" / "audit.jsonl"
    audit_lines = sum(1 for _ in audit_p.open("rb")) if audit_p.is_file() else None
    res["checks"]["formal_root"] = {
        "root": str(FORMAL),
        "baseline_file_count": prev["file_count"], "baseline_total_bytes": prev["total_bytes"],
        "current_file_count": len(cur_files), "current_total_bytes": sum(v["bytes"] for v in cur_files.values()),
        "added": added, "removed": removed, "changed": changed,
        "reparse_points": reparse,
        "audit_sha256": sha_file(audit_p), "audit_record_count": audit_lines,
        "identical_to_baseline": not added and not removed and not changed and not reparse,
    }

    # ---- 3. 22 ACL objects (read-only SDDL comparison) ----
    acl_base = json.loads((POST / "01-site-baseline" / "acl-state-before.json").read_text(encoding="utf-8"))
    sid = acl_tool.current_user_sid()
    acl_rows, acl_bad = [], []
    for t in acl_base["targets"]:
        p = t["path"]
        try:
            info = acl_tool.get_security_info(p)
            dacl = info["dacl_sddl"]
            st = os.stat(p)
            row = {"path": p, "exists": True, "dacl_matches_expected_after": dacl == t["expected_after_sddl"],
                   "dacl_matches_baseline_before": dacl == t["expected_before_sddl"],
                   "st_dev": int(st.st_dev), "st_ino": int(st.st_ino),
                   "identity_unchanged": int(st.st_dev) == t["st_dev"] and int(st.st_ino) == t["st_ino"],
                   "deny_ace_present": f"(D;OICI;DCLCDTSD;;;{sid})" in dacl}
        except Exception as e:
            row = {"path": p, "exists": False, "error": f"{type(e).__name__}: {e}"}
        acl_rows.append(row)
        if not (row.get("dacl_matches_expected_after") and row.get("identity_unchanged")):
            acl_bad.append(row)
    res["checks"]["acl_22"] = {
        "current_user_sid": sid,
        "target_count": len(acl_rows),
        "all_match_owner_d01": not acl_bad,
        "mismatches": acl_bad,
        "note": "只读比较 DACL SDDL 与对象身份；未修改、未恢复、未扩大任何 ACL。",
        "targets": acl_rows,
    }

    # ---- 4. desktop shortcut ----
    lnk = Path(base_site["desktop_shortcut"]["path"])
    cur_lnk = {"exists": lnk.is_file(), "bytes": lnk.stat().st_size if lnk.is_file() else None,
               "sha256": sha_file(lnk) if lnk.is_file() else None,
               "mtime_utc": datetime.fromtimestamp(lnk.stat().st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if lnk.is_file() else None}
    res["checks"]["desktop_shortcut"] = {
        "current": cur_lnk, "baseline": {k: base_site["desktop_shortcut"].get(k) for k in ("exists", "bytes", "sha256", "mtime_utc")},
        "unchanged": (cur_lnk["sha256"] == base_site["desktop_shortcut"]["sha256"]
                      and cur_lnk["bytes"] == base_site["desktop_shortcut"]["bytes"]),
    }

    # ---- 5. processes and port ----
    procs = ps_json("Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'python|llama' } | "
                    "Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress")
    if isinstance(procs, dict):
        procs = [procs]
    proc_rows = []
    for p in procs or []:
        cmd = (p.get("CommandLine") or "")
        proc_rows.append({"pid": p.get("ProcessId"), "name": p.get("Name"), "cmd": cmd[:260],
                          "references_formal_root": bool(re.search(r"E:[\\/]+Jarvis", cmd)),
                          "references_review_candidate": "PREDEPLOY-FINAL-REVIEW-01" in cmd})
    port_out = subprocess.run(["netstat", "-ano"], capture_output=True).stdout.decode("gbk", "replace")
    listeners = [ln.strip() for ln in port_out.splitlines() if re.search(r":8765\s", ln) and "LISTENING" in ln]
    res["checks"]["processes"] = {
        "python_or_llama": proc_rows,
        "formal_root_processes": [p for p in proc_rows if p["references_formal_root"]],
        "review_leftovers": [p for p in proc_rows if p["references_review_candidate"]],
        "port_8765_listeners": listeners,
    }

    # ---- 6. test roots never equal formal ----
    test_roots = [r"E:\DLOS-PREDEPLOY-REVIEW-TEST", r"E:\DLOS-PREDEPLOY-FARG", r"E:\DLOS-PREDEPLOY-FARG-NOPERM"]
    res["checks"]["test_roots"] = {
        "roots": test_roots,
        "none_equals_or_inside_formal": all(not (Path(r).resolve() == FORMAL.resolve()
                                                 or FORMAL.resolve() in Path(r).resolve().parents
                                                 or Path(r).resolve() in FORMAL.resolve().parents) for r in test_roots),
    }

    # ---- verdict ----
    ok = (res["checks"]["source_repo"]["identical_to_baseline"]
          and res["checks"]["registered_files_unchanged"]["ok"]
          and res["checks"]["formal_root"]["identical_to_baseline"]
          and res["checks"]["acl_22"]["all_match_owner_d01"]
          and res["checks"]["desktop_shortcut"]["unchanged"]
          and not res["checks"]["processes"]["formal_root_processes"]
          and not res["checks"]["processes"]["review_leftovers"]
          and res["checks"]["test_roots"]["none_equals_or_inside_formal"])
    res["status"] = "PASS" if ok else "FAIL"
    (OUT / "site-protection.json").write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n",
                                              encoding="utf-8", newline="\n")
    print(json.dumps({
        "status": res["status"],
        "repo_identical": res["checks"]["source_repo"]["identical_to_baseline"],
        "registered_files_ok": res["checks"]["registered_files_unchanged"]["ok"],
        "formal_root_identical": res["checks"]["formal_root"]["identical_to_baseline"],
        "formal_counts": [res["checks"]["formal_root"]["current_file_count"],
                          res["checks"]["formal_root"]["current_total_bytes"]],
        "audit": [res["checks"]["formal_root"]["audit_sha256"], res["checks"]["formal_root"]["audit_record_count"]],
        "acl_ok": res["checks"]["acl_22"]["all_match_owner_d01"],
        "shortcut_unchanged": res["checks"]["desktop_shortcut"]["unchanged"],
        "processes": [(p["name"], p["pid"], p["references_formal_root"], p["references_review_candidate"]) for p in proc_rows],
        "port_8765": listeners,
    }, ensure_ascii=False, indent=1))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
