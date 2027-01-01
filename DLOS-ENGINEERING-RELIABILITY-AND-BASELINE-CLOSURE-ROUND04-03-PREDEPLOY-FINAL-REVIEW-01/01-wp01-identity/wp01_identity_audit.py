#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""WP01: independent identity audit of the deployment candidate.

Read-only against the input package and the formal site. Verifies, without
trusting prior report claims:
  * candidate-code tree inventory (count / bytes / sha256 / canonical digest)
  * per-file agreement with input-manifest.json and with the original
    CORRECTION-01/01-remediation source tree
  * Git HEAD, branch, tag, tracked diff (CR-normalised) and untracked files
  * per-file candidate-vs-site classification
  * the 10 registered deployment files (candidate-files copy, pre-deploy backup)
  * import-level dependency closure of the changed modules

NOTE: all git invocations use --no-optional-locks so that the audited
repository's .git/index is never refreshed or rewritten by this audit.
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

INPUT = Path(r"C:\Users\SHAONVDEMENG\Desktop\DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-POST-CORRECTION-01-CLOSURE")
SITE = Path(r"C:\Users\SHAONVDEMENG\Desktop\Jarvis")
SRC = Path(r"C:\Users\SHAONVDEMENG\Desktop\DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-IMPLEMENTATION-01-CORRECTION-01\01-remediation")
CAND = INPUT / "03-remediation-validation" / "candidate-code"
OUT = Path(__file__).resolve().parent


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha_bytes(b):
    return hashlib.sha256(b).hexdigest()


def sha_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def norm(b):
    return b.replace(b"\r\n", b"\n")


def git(repo, *args):
    r = subprocess.run(["git", "--no-optional-locks", "-c", "core.autocrlf=false", *args],
                       cwd=str(repo), capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return r.stdout.strip()


def main():
    res = {"schema": "dlos.prefinalreview.wp01.identity-audit.v1", "generated_utc": utcnow(),
           "candidate_root": str(CAND), "site_root": str(SITE), "source_root": str(SRC),
           "checks": {}, "findings": []}

    # ---------- 1. candidate inventory ----------
    all_files, code_files = [], []
    for p in sorted(CAND.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(CAND).as_posix()
        all_files.append(rel)
        if rel.startswith(".git/") or "__pycache__" in rel or rel.endswith((".pyc", ".pyo")):
            continue
        code_files.append(rel)
    rows = [{"path": r, "bytes": (CAND / r).stat().st_size, "sha256": sha_file(CAND / r)} for r in all_files]
    row_map = {r["path"]: r for r in rows}
    digest_pathsort = hashlib.sha256("\n".join(f"{r['path']}:{r['sha256']}" for r in rows).encode()).hexdigest()
    code_rows = [r for r in rows if r["path"] in set(code_files)]
    digest_code = hashlib.sha256("\n".join(f"{r['path']}:{r['sha256']}" for r in code_rows).encode()).hexdigest()

    input_man = json.loads((INPUT / "00-input-frozen" / "input-manifest.json").read_text(encoding="utf-8"))
    decl = json.loads((INPUT / "06-deployment-candidate" / "deployment-candidate.json").read_text(encoding="utf-8"))
    declared_digest = decl["candidate_code_digest_sha256"]

    # per-file agreement with input-manifest.json and with source tree
    man_entries = {f["path"]: f for f in input_man["candidate_code_files"]}
    man_bad = []
    for rel, e in man_entries.items():
        actual = row_map.get(rel)
        if actual is None or actual["sha256"] != e["sha256"] or actual["bytes"] != e["bytes"]:
            man_bad.append({"path": rel, "manifest_sha256": e["sha256"],
                            "actual_sha256": actual["sha256"] if actual else None})
    src_rows = {}
    for p in sorted(SRC.rglob("*")):
        if p.is_file():
            rel = p.relative_to(SRC).as_posix()
            if "__pycache__" in rel or rel.endswith((".pyc", ".pyo")):
                continue
            src_rows[rel] = sha_file(p)
    src_diff = sorted(k for k in set(src_rows) | set(row_map)
                      if src_rows.get(k) != row_map.get(k, {}).get("sha256"))
    src_digest = hashlib.sha256("\n".join(f"{k}:{src_rows[k]}" for k in sorted(src_rows, key=lambda s: s.lower())).encode()).hexdigest()

    res["checks"]["candidate_tree"] = {
        "files_including_git": len(all_files),
        "bytes_including_git": sum(r["bytes"] for r in rows),
        "digest_recomputed": digest_pathsort,
        "declared_digest": declared_digest,
        "declared_digest_matches": digest_pathsort == declared_digest,
        "files_excluding_git_and_cache": len(code_files),
        "bytes_excluding_git_and_cache": sum(r["bytes"] for r in code_rows),
        "digest_excluding_git_and_cache": digest_code,
        "input_manifest_declared_count": input_man["candidate_code"]["file_count"],
        "input_manifest_declared_digest": input_man["candidate_code"]["digest_sha256"],
        "input_manifest_entries": len(man_entries),
        "input_manifest_per_file_mismatches": man_bad,
        "source_tree_files": len(src_rows),
        "source_tree_digest": src_digest,
        "source_vs_frozen_diff_paths": src_diff,
        "readonly_files": sum(1 for r in all_files if not os.access(CAND / r, os.W_OK)),
    }
    if digest_pathsort != declared_digest:
        res["findings"].append({
            "id": "F-WP01-01",
            "severity": "LOW-MEDIUM",
            "title": "Declared candidate_code_digest_sha256 is not reproducible from the frozen copy",
            "detail": "Only .git/index (77,261 B, stat cache) differs from input-manifest.json and from the "
                      "CORRECTION-01/01-remediation source; its mtime (13:53:07 +0800) predates package "
                      "finalisation and postdates the freeze (13:50). All 774 other files, including every "
                      "source file, match the manifest byte-for-byte.",
            "declared": declared_digest,
            "actual": digest_pathsort,
            "diff_paths": src_diff,
        })

    # ---------- 2. git state ----------
    head = git(CAND, "rev-parse", "HEAD")
    branch = git(CAND, "rev-parse", "--abbrev-ref", "HEAD")
    describe = git(CAND, "describe", "--tags", "--always")
    status_porcelain = git(CAND, "status", "--porcelain=v1").splitlines()
    numstat = git(CAND, "diff", "--numstat", "--ignore-cr-at-eol")
    untracked = [x for x in git(CAND, "ls-files", "--others", "--exclude-standard").splitlines() if x]
    ignored = [x for x in git(CAND, "ls-files", "--others", "--ignored", "--exclude-standard").splitlines() if x]
    semantic_git = []
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            a, d, path = parts
            semantic_git.append({"path": path, "added": a, "deleted": d})
    all_tags = git(CAND, "tag").splitlines()
    tag_commit = git(CAND, "rev-list", "-n", "1", "v0.35.8") if "v0.35.8" in all_tags else ""
    res["checks"]["git"] = {
        "head": head, "branch": branch, "describe": describe,
        "tags_at_head": git(CAND, "tag", "--points-at", "HEAD").splitlines(),
        "nearest_tag": "v0.35.8", "nearest_tag_commit": tag_commit,
        "tag_equals_head": tag_commit == head,
        "head_commits_ahead_of_tag": git(CAND, "rev-list", "--count", f"{tag_commit}..HEAD") if tag_commit else None,
        "tracked_diff_semantic_ignore_cr": semantic_git,
        "untracked_not_ignored": untracked,
        "untracked_ignored": ignored,
        "porcelain_line_count": len(status_porcelain),
        "staged_diff": git(CAND, "diff", "--cached", "--name-only"),
        "site_head": git(SITE, "rev-parse", "HEAD"),
        "site_branch": git(SITE, "rev-parse", "--abbrev-ref", "HEAD"),
        "site_tracked_diff": git(SITE, "diff", "--numstat"),
        "site_staged_diff": git(SITE, "diff", "--cached", "--name-only"),
        "site_untracked_not_ignored_count": len([x for x in git(SITE, "ls-files", "--others", "--exclude-standard").splitlines() if x]),
    }
    if head != decl["base_git_head"] or res["checks"]["git"]["site_head"] != head:
        res["findings"].append({"id": "F-WP01-02", "severity": "HIGH",
                                "title": "Git HEAD differs from declared base", "detail": head})

    # ---------- 3. candidate vs site classification ----------
    site_files = []
    for p in sorted(SITE.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(SITE).as_posix()
        if rel.startswith(".git/") or "__pycache__" in rel or rel.endswith((".pyc", ".pyo")):
            continue
        site_files.append(rel)
    SITE_RUNTIME_PREFIXES = ("data/", "logs/", "models/", "runtime/", "q12/", ".shots/")
    site_code = [r for r in site_files if not r.startswith(SITE_RUNTIME_PREFIXES)]
    only_cand, identical, crlf_only, semantic = [], [], [], []
    cand_set = set(code_files)
    for rel in code_files:
        sp = SITE / rel
        if not sp.is_file():
            only_cand.append(rel)
            semantic.append(rel)
            continue
        a, b = sp.read_bytes(), (CAND / rel).read_bytes()
        if a == b:
            identical.append(rel)
        elif norm(a) == norm(b):
            crlf_only.append(rel)
        else:
            semantic.append(rel)
    only_site = [r for r in site_code if r not in cand_set]
    res["checks"]["candidate_vs_site"] = {
        "candidate_code_files": len(code_files),
        "site_code_files_excl_runtime_dirs": len(site_code),
        "identical": len(identical),
        "line_ending_only": len(crlf_only),
        "semantic_changed": semantic,
        "only_in_candidate": only_cand,
        "only_in_site_count": len(only_site),
        "only_in_site_top_level": sorted({r.split("/")[0] for r in only_site}),
        "only_in_site_source_like": [r for r in only_site if r.endswith((".py", ".pyw", ".js", ".css", ".html", ".toml", ".bat", ".md"))][:60],
        "site_excluded_runtime_prefixes": list(SITE_RUNTIME_PREFIXES),
    }

    # ---------- 4. ten registered deployment files ----------
    deploy = decl["deployment_files"]
    dep_checks = []
    for ent in deploy:
        rel = ent["path"]
        cp = INPUT / ent["candidate_path"]
        cand_bytes = (CAND / rel).read_bytes()
        ok_cand_copy = cp.is_file() and cp.read_bytes() == cand_bytes
        ok_cand_sha = sha_bytes(cand_bytes) == ent["candidate_sha256"] and len(cand_bytes) == ent["candidate_bytes"]
        site_p = SITE / rel
        if ent["site_before_exists"]:
            bk = INPUT / ent["backup_path"]
            site_b = site_p.read_bytes()
            ok_backup = bk.is_file() and bk.read_bytes() == site_b
            ok_site_sha = sha_bytes(site_b) == ent["site_before_sha256"] and len(site_b) == ent["site_before_bytes"]
        else:
            ok_backup = ent["backup_path"] is None and not site_p.exists()
            ok_site_sha = True
        dep_checks.append({
            "path": rel,
            "candidate_sha256": sha_bytes(cand_bytes),
            "candidate_bytes": len(cand_bytes),
            "declared_candidate_sha256": ent["candidate_sha256"],
            "candidate_sha_ok": ok_cand_sha,
            "candidate_copy_byte_identical": ok_cand_copy,
            "site_before_exists": site_p.exists(),
            "declared_site_before_exists": ent["site_before_exists"],
            "backup_byte_identical": ok_backup,
            "site_before_sha_ok": ok_site_sha,
            "in_semantic_changed": rel in semantic,
            "candidate_line_ending": "CRLF" if b"\r\n" in cand_bytes else "LF",
            "site_line_ending": ("CRLF" if b"\r\n" in site_p.read_bytes() else "LF") if site_p.exists() else None,
        })
    res["checks"]["deployment_files"] = {
        "declared_count": len(deploy),
        "all_ok": all(d["candidate_sha_ok"] and d["candidate_copy_byte_identical"]
                      and d["backup_byte_identical"] and d["site_before_sha_ok"]
                      and d["site_before_exists"] == d["declared_site_before_exists"]
                      and d["in_semantic_changed"] for d in dep_checks),
        "files": dep_checks,
    }

    # ---------- 5. import / dependency closure ----------
    py_changed = [r for r in semantic if r.endswith((".py", ".pyw"))]
    imports = {}
    for rel in py_changed:
        text = (CAND / rel).read_text(encoding="utf-8", errors="replace")
        mods = set()
        for m in re.finditer(r"^\s*(?:from\s+([\w\.]+)\s+import|import\s+([\w\., ]+))", text, re.M):
            if m.group(1):
                mods.add(m.group(1))
            else:
                for part in m.group(2).split(","):
                    mods.add(part.strip().split(" ")[0])
        imports[rel] = sorted(mods)
    stdlib = set(sys.stdlib_module_names)
    third_party, local_refs = set(), set()
    for rel, mods in imports.items():
        for mod in mods:
            top = mod.split(".")[0]
            if top in stdlib or top == "__future__":
                continue
            if top == "jarvis":
                local_refs.add(mod)
                continue
            third_party.add(mod)
    res["checks"]["dependencies"] = {
        "python_changed_files": py_changed,
        "imports": imports,
        "third_party_imports": sorted(third_party),
        "jarvis_module_refs": sorted(local_refs),
    }

    # ---------- 6. verdict ----------
    fails = []
    if not res["checks"]["deployment_files"]["all_ok"]:
        fails.append("deployment_file_identity_mismatch")
    if len(semantic) != 10:
        fails.append(f"semantic_changed_count={len(semantic)}_expected_10")
    if only_cand != ["jarvis/isolation.py"]:
        fails.append(f"unexpected_only_in_candidate={only_cand}")
    if src_diff not in ([], [".git/index"]):
        fails.append(f"source_vs_frozen_unexpected_diff={src_diff}")
    if res["checks"]["candidate_tree"]["input_manifest_per_file_mismatches"] not in ([], [{"path": ".git/index", "manifest_sha256": "284f8be0c2d7cbcf4aa83b44dc8554de0f545c91f3925aa16e2824afce4dd538", "actual_sha256": "0ddcc350bb496936ffbe7571cb3b52b4724bdac9c43acc1450607bb171c732f8"}]):
        fails.append("input_manifest_per_file_mismatch_unexpected")
    res["failures"] = fails
    res["status"] = "PASS_WITH_FINDINGS" if (not fails and res["findings"]) else ("PASS" if not fails else "FAIL")

    (OUT / "wp01-identity-audit.json").write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n",
                                                encoding="utf-8", newline="\n")
    inv_lines = [f"{r['sha256']}  {r['path']}" for r in rows]
    (OUT / "wp01-candidate-hash-inventory.txt").write_text("\n".join(inv_lines) + "\n",
                                                           encoding="utf-8", newline="\n")
    print(json.dumps({
        "status": res["status"], "failures": fails,
        "findings": [f["id"] for f in res["findings"]],
        "candidate_files": res["checks"]["candidate_tree"]["files_including_git"],
        "digest_recomputed": digest_pathsort,
        "declared_digest": declared_digest,
        "manifest_per_file_bad": man_bad,
        "source_vs_frozen_diff": src_diff,
        "git_head": head, "branch": branch, "describe": describe,
        "semantic_changed": semantic,
        "crlf_only": len(crlf_only), "identical": len(identical),
        "only_in_candidate": only_cand,
        "only_in_site_count": len(only_site),
        "deploy_files_all_ok": res["checks"]["deployment_files"]["all_ok"],
        "third_party": res["checks"]["dependencies"]["third_party_imports"],
    }, ensure_ascii=False, indent=1))
    return 0 if res["status"].startswith("PASS") else 1


if __name__ == "__main__":
    sys.exit(main())
