#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""WP03: deployment candidate scope, dependency and behaviour audit.

Inputs (all read-only):
  * formal site          C:\\Users\\SHAONVDEMENG\\Desktop\\Jarvis
  * frozen candidate     ...\\03-remediation-validation\\candidate-code
  * remediated candidate <review>\\10-candidate-remediation\\remediation-candidate
Outputs: wp03-scope-audit.json, wp03-deployment-files.json, wp03-dependency-graph.md
"""
from __future__ import annotations

import ast
import difflib
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

REVIEW = Path(__file__).resolve().parent.parent
FROZEN = Path(r"C:\Users\SHAONVDEMENG\Desktop\DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-POST-CORRECTION-01-CLOSURE\03-remediation-validation\candidate-code")
REM = REVIEW / "10-candidate-remediation" / "remediation-candidate"
SITE = Path(r"C:\Users\SHAONVDEMENG\Desktop\Jarvis")
OUT = Path(__file__).resolve().parent

DEPLOY_FILES = [".uishot/gate_on_verify.py", "app.py", "core_main.py", "inference_main.py",
                "jarvis/cli.py", "jarvis/config.py", "jarvis/entry.py", "jarvis/isolation.py",
                "jarvis/supervisor.py", "launch.pyw"]
FORBIDDEN_PREFIXES = ("jarvis/server/", "jarvis/security/", "jarvis/ui/", "jarvis/net.py",
                      "jarvis/contracts.py", "data/", "models/", "runtime/", "config.toml")
ENTRY_FILES = ["launch.pyw", "app.py", "core_main.py", "inference_main.py",
               "jarvis/supervisor.py", "jarvis/cli.py", ".uishot/gate_on_verify.py"]


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha_file(p: Path):
    if not p.is_file():
        return None
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def norm_text(b: bytes) -> str:
    return b.replace(b"\r\n", b"\n").decode("utf-8", "replace")


def main():
    res = {"schema": "dlos.prefinalreview.wp03.scope-audit.v1", "generated_utc": utcnow(),
           "roots": {"site": str(SITE), "frozen": str(FROZEN), "remediated": str(REM)},
           "checks": {}}

    # ---- 1. deployment registry ----
    reg = []
    for rel in DEPLOY_FILES:
        sp, fp, rp = SITE / rel, FROZEN / rel, REM / rel
        r = {"path": rel,
             "site_exists": sp.is_file(), "site_sha256": sha_file(sp),
             "frozen_sha256": sha_file(fp), "remediated_sha256": sha_file(rp),
             "remediated_bytes": rp.stat().st_size if rp.is_file() else None,
             "in_approved_scope": not rel.startswith(FORBIDDEN_PREFIXES),
             "is_entry": rel in ENTRY_FILES,
             "remediation_changed": sha_file(fp) != sha_file(rp),
             "candidate_equals_site": sha_file(rp) == sha_file(sp)}
        reg.append(r)
    res["checks"]["registry"] = {
        "count": len(reg),
        "all_in_scope": all(x["in_approved_scope"] for x in reg),
        "all_present_in_candidate": all(x["remediated_sha256"] for x in reg),
        "config_toml_site_sha256": sha_file(SITE / "config.toml"),
        "config_toml_candidate_sha256": sha_file(REM / "config.toml"),
        "config_toml_unchanged": sha_file(SITE / "config.toml") == sha_file(REM / "config.toml"),
        "files": reg,
    }
    (OUT / "wp03-deployment-files.json").write_text(json.dumps({
        "schema": "dlos.prefinalreview.wp03.deployment-files.v1", "generated_utc": utcnow(),
        "note": "candidate_sha256 为整改后候选（remediation-candidate）的字节身份；site_before_sha256 为只读读取的正式现场当前字节身份。",
        "files": [{"path": x["path"], "site_before_exists": x["site_exists"],
                   "site_before_sha256": x["site_sha256"],
                   "candidate_sha256": x["remediated_sha256"],
                   "candidate_bytes": x["remediated_bytes"],
                   "changed_by_remediation": x["remediation_changed"]} for x in reg],
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

    # ---- 2. changed-set completeness vs frozen candidate ----
    changed_vs_site, changed_vs_frozen = [], []
    for p in sorted(REM.rglob("*")):
        if not p.is_file() or "__pycache__" in p.parts or p.name.endswith((".pyc", ".pyo")):
            continue
        rel = p.relative_to(REM).as_posix()
        sp = SITE / rel
        if not sp.is_file() or norm_text(sp.read_bytes()) != norm_text(p.read_bytes()):
            changed_vs_site.append(rel)
        if sha_file(p) != sha_file(FROZEN / rel):
            changed_vs_frozen.append(rel)
    res["checks"]["changed_sets"] = {
        "candidate_vs_site_changed": changed_vs_site,
        "candidate_vs_site_changed_count": len(changed_vs_site),
        "equals_deploy_registry": sorted(changed_vs_site) == sorted(DEPLOY_FILES),
        "comparison": "LF-normalised semantic comparison (candidate CRLF vs site LF is not a change)",
        "candidate_vs_frozen_changed": changed_vs_frozen,
        "candidate_vs_frozen_changed_count": len(changed_vs_frozen),
        "only_remediation_files": sorted(set(changed_vs_frozen) - set(DEPLOY_FILES)) == [],
    }

    # ---- 3. import closure of the 10 deploy files ----
    local_modules = set()
    for p in REM.rglob("*.py"):
        rel = p.relative_to(REM).as_posix()
        if rel.startswith(("jarvis/", "tests/", ".uishot/")):
            local_modules.add(rel[:-3].replace("/", "."))
    local_modules.add("app")
    stdlib = set(sys.stdlib_module_names)
    graph = {}
    third_party_all, missing_local = set(), set()
    for rel in DEPLOY_FILES:
        if not rel.endswith((".py", ".pyw")):
            continue
        src = norm_text((REM / rel).read_bytes())
        tree = ast.parse(src)
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    mods.add(a.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    base = rel[:-3].replace("/", ".").split(".")
                    if rel.endswith(".pyw"):
                        continue
                    prefix = ".".join(base[:-node.level]) if node.level < len(base) else ""
                    mods.add((prefix + "." if prefix else "") + (node.module or ""))
                elif node.module:
                    mods.add(node.module)
        resolved, unresolved = [], []
        for m in sorted(mods):
            top = m.split(".")[0]
            if m in local_modules or top == "jarvis":
                resolved.append(m)
            elif top in stdlib or top == "__future__":
                resolved.append(m + " (stdlib)")
            else:
                resolved.append(m + " (third-party)")
                third_party_all.add(m)
        graph[rel] = {"imports": sorted(mods), "jarvis_refs": [m for m in sorted(mods) if m.startswith("jarvis")],
                      "unresolved_local": unresolved}
        missing_local.update(unresolved)
    res["checks"]["dependencies"] = {
        "local_module_count": len(local_modules),
        "graph": graph,
        "third_party_imports": sorted(third_party_all),
        "unresolved_local": sorted(missing_local),
        "new_module_jarvis_isolation_present": (REM / "jarvis/isolation.py").is_file(),
        "site_lacks_jarvis_isolation": not (SITE / "jarvis/isolation.py").is_file(),
    }

    # ---- 4. behaviour scan: added lines (site -> remediated) for security-relevant primitives ----
    PATTERNS = {
        "network": r"\b(socket|urllib|http\.client|requests|websocket)\b",
        "win32_ctypes": r"\b(ctypes|WinDLL|windll|CreateFileW|DeleteFileW|RemoveDirectoryW|AdjustTokenPrivileges)\b",
        "subprocess": r"\b(subprocess|Popen|runpy|os\.system|os\.exec)\b",
        "env_read": r"os\.environ",
        "write_api": r"\b(mkdir|write_text|write_bytes|open\([^)]*['\"][wax]|\breplace\(|unlink\(|rmtree)\b",
        "acl_priv": r"\b(SeBackupPrivilege|SeRestorePrivilege|SeTakeOwnershipPrivilege|icacls|SetNamedSecurityInfo)\b",
    }
    scan = {}
    for rel in DEPLOY_FILES:
        a = norm_text((SITE / rel).read_bytes()).splitlines() if (SITE / rel).is_file() else []
        b = norm_text((REM / rel).read_bytes()).splitlines()
        added = [ln for ln in difflib.unified_diff(a, b, n=0, lineterm="") if ln.startswith("+") and not ln.startswith("+++")]
        added_text = "\n".join(added)
        scan[rel] = {k: len(re.findall(v, added_text)) for k, v in PATTERNS.items()}
        scan[rel]["added_lines"] = len(added)
    res["checks"]["behaviour_scan_added_lines"] = scan

    # ---- 5. write anchors in the remediated isolation/config/entry modules ----
    anchors = []
    for rel in ("jarvis/isolation.py", "jarvis/config.py", "launch.pyw", "jarvis/supervisor.py", "jarvis/entry.py"):
        src = norm_text((REM / rel).read_bytes()).splitlines()
        for i, ln in enumerate(src, 1):
            if re.search(r"\.mkdir\(|open\([^)]*['\"][wa]|\.write_text\(|\.write_bytes\(|os\.replace\(|DeleteFileW\(|RemoveDirectoryW\(", ln):
                anchors.append({"file": rel, "line": i, "code": ln.strip()[:160]})
    res["checks"]["write_anchors"] = anchors

    # ---- 6. verdict ----
    fails = []
    if not res["checks"]["registry"]["all_in_scope"]:
        fails.append("out_of_scope_file")
    if not res["checks"]["registry"]["all_present_in_candidate"]:
        fails.append("missing_candidate_file")
    if not res["checks"]["registry"]["config_toml_unchanged"]:
        fails.append("config_toml_changed")
    if not res["checks"]["changed_sets"]["equals_deploy_registry"]:
        fails.append("changed_set_differs_from_registry")
    if res["checks"]["dependencies"]["unresolved_local"]:
        fails.append("unresolved_local_import")
    res["failures"] = fails
    res["status"] = "PASS" if not fails else "FAIL"
    (OUT / "wp03-scope-audit.json").write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n",
                                               encoding="utf-8", newline="\n")

    # dependency graph markdown
    lines = ["# WP03 部署候选依赖关系（整改后候选）", "",
             f"生成时间（UTC）：{utcnow()}", "",
             "| 文件 | 直接 import（jarvis 内部） | 第三方 | 未解析本地模块 |", "|---|---|---|---|"]
    for rel, g in graph.items():
        jr = ", ".join(g["jarvis_refs"]) or "-"
        tp = ", ".join(sorted({m for m in g["imports"] if m.split(".")[0] not in stdlib and m.split(".")[0] not in ("jarvis", "__future__") and m not in local_modules})) or "-"
        lines.append(f"| `{rel}` | {jr} | {tp} | {', '.join(g['unresolved_local']) or '-'} |")
    (OUT / "wp03-dependency-graph.md").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    print(json.dumps({"status": res["status"], "failures": fails,
                      "changed_vs_site": changed_vs_site,
                      "changed_vs_frozen": changed_vs_frozen,
                      "third_party": res["checks"]["dependencies"]["third_party_imports"],
                      "unresolved_local": sorted(missing_local),
                      "config_unchanged": res["checks"]["registry"]["config_toml_unchanged"]},
                     ensure_ascii=False, indent=1))
    return 0 if res["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
