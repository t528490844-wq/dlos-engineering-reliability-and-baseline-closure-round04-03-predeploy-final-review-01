#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""F-ARG-ENV matrix runner (pure observation harness, no product code).

Runs a fixed scenario matrix against a given candidate code root and records,
for every scenario, what the product actually did:

  * plan level : jarvis.config.plan_config(ROOT, test_root=<arg>) under a
                 controlled environment -> mode / boundary_check / violations
  * entry level: real entry scripts started as subprocesses -> exit code,
                 whether the process was rejected before doing anything, and
                 whether any directory/file was created under the target
                 test roots.

The same harness is run twice: once against the pre-remediation candidate
(reproduction of F-ARG-ENV) and once against the remediated candidate
(verification). It never writes into the code root.

Usage:
    python -B farg_matrix.py --code-root <dir> --out <json> [--label before|after]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(r"E:\DLOS-PREDEPLOY-FARG")
PY = sys.executable

PROD = r"E:\Jarvis"


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def tree_files(root: Path) -> list[str]:
    """All files and directories under root (directories marked with '/')."""
    if not root.exists():
        return []
    out = []
    for p in root.rglob("*"):
        rel = p.relative_to(root).as_posix()
        out.append(rel + "/" if p.is_dir() else rel)
    return sorted(out)


def fresh_dir(p: Path) -> None:
    if p.exists():
        shutil.rmtree(p)
    p.mkdir(parents=True, exist_ok=True)


def clean_env(extra: dict | None = None) -> dict:
    env = dict(os.environ)
    env.pop("JARVIS_TEST_ROOT", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["JARVIS_HEADLESS"] = "1"
    if extra:
        env.update(extra)
    return env


def kill_tree(pid: int) -> None:
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)


def run_plan(code_root: Path, arg, env_tr, cwd=None):
    """Run plan_config in a subprocess; returns dict or {'error': ...}."""
    snippet = (
        "import json,sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from jarvis.config import plan_config\n"
        "arg = sys.argv[2]\n"
        "arg = None if arg == '__NONE__' else arg\n"
        "try:\n"
        "    raw, paths, report, p = plan_config(Path(sys.argv[1]), test_root=arg)\n"
        "    print(json.dumps({'ok': True, 'mode': report.get('mode'),\n"
        "        'boundary_check': report.get('boundary_check'),\n"
        "        'violations': report.get('violations'), 'test_root': report.get('test_root'),\n"
        "        'root': str(paths.root), 'data': str(paths.data)}, ensure_ascii=False))\n"
        "except Exception as e:\n"
        "    print(json.dumps({'ok': False, 'error': f'{type(e).__name__}: {e}'}, ensure_ascii=False))\n"
    )
    env = clean_env({"JARVIS_TEST_ROOT": env_tr} if env_tr is not None else {})
    r = subprocess.run([PY, "-B", "-c", snippet, str(code_root), "__NONE__" if arg is None else arg],
                       capture_output=True, env=env, timeout=60,
                       cwd=str(cwd) if cwd else None)
    stdout = (r.stdout or b"").decode("utf-8", "replace")
    stderr = (r.stderr or b"").decode("utf-8", "replace")
    line = stdout.strip().splitlines()
    try:
        return json.loads(line[-1]) if line else {"ok": False, "error": stderr[-300:]}
    except Exception:
        return {"ok": False, "error": (stdout + stderr)[-400:]}


ENTRY_CMDS = {
    "app.py": lambda a: [PY, "-B", "app.py", "--port", "0", "--no-browser", "--no-model"] + (["--test-root", a] if a is not None else []),
    "core_main.py": lambda a: [PY, "-B", "core_main.py", "--port", "0", "--no-browser", "--inference", "http://127.0.0.1:1"] + (["--test-root", a] if a is not None else []),
    "inference_main.py": lambda a: [PY, "-B", "inference_main.py", "--port", "0", "--no-model"] + (["--test-root", a] if a is not None else []),
    "supervisor": lambda a: [PY, "-B", "-m", "jarvis.supervisor", "--core-port", "0", "--no-browser", "--no-model"] + (["--test-root", a] if a is not None else []),
    "jarvis.cli": lambda a: [PY, "-B", "-m", "jarvis.cli"],
    "launch.pyw": lambda a: [PY, "-B", "launch.pyw"],
    "gate_on_verify.py": lambda a: [PY, "-B", ".uishot/gate_on_verify.py"],
}

REJECT_MARKERS = ("拒绝启动", "隔离预检失败", "隔离边界检查失败", "test_root_conflict",
                  "隔离初始化失败", "拒绝执行", "启动前预检", "隔离预检")


def run_entry(code_root: Path, entry: str, arg, env_tr, wait_started: float):
    cmd = ENTRY_CMDS[entry](arg)
    env = clean_env({"JARVIS_TEST_ROOT": env_tr} if env_tr is not None else {})
    t0 = time.time()
    p = subprocess.Popen(cmd, cwd=str(code_root), env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    timed_out = False
    try:
        out_b, err_b = p.communicate(timeout=wait_started)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_tree(p.pid)
        try:
            out_b, err_b = p.communicate(timeout=15)
        except Exception:
            out_b, err_b = b"", b""
    out = (out_b or b"").decode("utf-8", "replace")
    err = (err_b or b"").decode("utf-8", "replace")
    rc = p.returncode
    text = out + "\n" + err
    started = timed_out and not any(m in text for m in REJECT_MARKERS)
    rejected = (not timed_out) and rc != 0 and any(m in text for m in REJECT_MARKERS)
    if not timed_out and rc == 0:
        # 正常退出（例如 cli 读到 EOF）
        started = True
    return {
        "entry": entry,
        "exit_code": rc,
        "timed_out": timed_out,
        "started": started,
        "rejected": rejected,
        "elapsed_s": round(time.time() - t0, 2),
        "tail": text.strip()[-600:],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--code-root", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--label", default="run")
    ap.add_argument("--start-timeout", type=float, default=14.0)
    args = ap.parse_args()
    code_root = Path(args.code_root).resolve()

    fresh_dir(BASE)
    A = BASE / "rootA"
    B = BASE / "rootB"
    J = BASE / "rootJ"          # junction -> rootA
    fresh_dir(A)
    fresh_dir(B)
    # junction to rootA (symlink-style bypass without admin)
    subprocess.run(["cmd", "/c", "mklink", "/J", str(J), str(A)], capture_output=True)

    results = []

    # ---------------- plan-level matrix ----------------
    plan_cases = [
        # id, arg, env, expectation
        ("P01_same", str(A), str(A), "PASS_TEST_A"),
        ("P02_only_arg", str(A), None, "PASS_TEST_A"),
        ("P03_only_env", None, str(A), "PASS_TEST_A"),
        ("P04_neither", None, None, "PRODUCTION"),
        ("P05_differ", str(A), str(B), "REJECT"),
        ("P06_arg_empty_env_set", "", str(A), "REJECT"),
        ("P07_arg_empty_no_env", "", None, "REJECT"),
        ("P08_arg_illegal_prod", PROD, None, "REJECT"),
        ("P09_arg_illegal_trailing_space", str(A) + " ", None, "REJECT"),
        ("P10_env_empty_arg_set", str(A), "", "PASS_TEST_A"),
        ("P11_env_illegal_no_arg", None, PROD, "REJECT"),
        ("P12_env_illegal_arg_ok", str(A), PROD, "REJECT"),
        ("P13_arg_illegal_env_ok", PROD, str(A), "REJECT"),
        ("P14_rel_vs_abs_same", "rootA", str(A), "PASS_TEST_A"),
        ("P15_dotdot_same", str(A), str(B) + r"\..\rootA", "PASS_TEST_A"),
        ("P16_prod_data_dir", PROD + r"\data", None, "REJECT"),
        ("P17_junction_vs_real", str(J), str(A), "REJECT"),
        ("P18_arg_junction_only", str(J), None, "REJECT"),
        ("P19_case_variant_same", str(A), str(A).lower(), "PASS_TEST_A"),
        ("P20_config_only_vs_env", None, None, "CONFIG_ONLY"),  # filled below
    ]

    # P20: config.toml [isolation].test_root only -> test mode at that root
    cfg_root = BASE / "cfgroot"
    fresh_dir(cfg_root)
    (cfg_root / "config.toml").write_text('[isolation]\ntest_root = "%s"\n' % str(A).replace("\\", "\\\\"),
                                          encoding="utf-8")

    for cid, arg, env_tr, expect in plan_cases:
        if cid == "P20_config_only_vs_env":
            continue
        before_a, before_b = tree_files(A), tree_files(B)
        res = run_plan(code_root, arg, env_tr, cwd=BASE if cid == "P14_rel_vs_abs_same" else None)
        after_a, after_b = tree_files(A), tree_files(B)
        writes = (after_a != before_a) or (after_b != before_b)
        ok = True
        actual = "ERROR"
        if res.get("ok"):
            if res.get("mode") == "production":
                actual = "PRODUCTION"
            elif res.get("boundary_check") == "PASS":
                actual = "PASS_TEST_A" if res.get("test_root", "").lower() == str(A).lower() else "PASS_OTHER"
            elif res.get("boundary_check") == "REJECTED":
                actual = "REJECT"
            if expect == "PASS_TEST_A" and actual != "PASS_TEST_A":
                ok = False
            if expect == "REJECT" and actual != "REJECT":
                ok = False
            if expect == "PRODUCTION" and actual != "PRODUCTION":
                ok = False
        else:
            ok = False
        if writes:
            ok = False
        results.append({"id": cid, "level": "plan", "arg": arg, "env": env_tr, "expect": expect,
                        "actual": actual, "pass": ok, "writes_during_plan": writes,
                        "detail": res})

    # config-only source
    r20 = subprocess.run(
        [PY, "-B", "-c",
         "import json,sys; sys.path.insert(0, sys.argv[1]);"
         "from pathlib import Path; from jarvis.config import plan_config;"
         "raw, paths, rep, p = plan_config(Path(sys.argv[2]));"
         "print(json.dumps({'mode':rep.get('mode'),'boundary_check':rep.get('boundary_check'),"
         "'test_root':rep.get('test_root'),'violations':rep.get('violations')}, ensure_ascii=False))",
         str(code_root), str(cfg_root)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=clean_env(), timeout=60)
    try:
        d20 = json.loads((r20.stdout or "").strip().splitlines()[-1])
    except Exception:
        d20 = {"error": (r20.stdout + r20.stderr)[-300:]}
    ok20 = d20.get("mode") == "test" and d20.get("boundary_check") == "PASS" and \
        str(d20.get("test_root", "")).lower() == str(A).lower()
    results.append({"id": "P20_config_only", "level": "plan", "arg": None, "env": None,
                    "expect": "PASS_TEST_A", "actual": "PASS_TEST_A" if ok20 else "OTHER",
                    "pass": ok20, "detail": d20})

    # ---------------- entry-level matrix ----------------
    entry_scenarios = [
        ("E01_app_differ", "app.py", str(A), str(B), "REJECT"),
        ("E02_core_differ", "core_main.py", str(A), str(B), "REJECT"),
        ("E03_inference_differ", "inference_main.py", str(A), str(B), "REJECT"),
        ("E04_supervisor_differ", "supervisor", str(A), str(B), "REJECT"),
        ("E05_cli_env_illegal", "jarvis.cli", None, PROD, "REJECT"),
        ("E06_launch_env_illegal", "launch.pyw", None, PROD, "REJECT"),
        ("E07_gate_env_illegal", "gate_on_verify.py", None, PROD, "REJECT"),
        ("E08_app_arg_empty_env_set", "app.py", "", str(A), "REJECT"),
        ("E09_inference_arg_empty_env_set", "inference_main.py", "", str(A), "REJECT"),
        ("E10_supervisor_arg_empty_env_set", "supervisor", "", str(A), "REJECT"),
        ("E11_app_prod_data_dir", "app.py", PROD + r"\data", None, "REJECT"),
        ("E12_app_only_arg", "app.py", str(A), None, "START"),
        ("E13_app_only_env", "app.py", None, str(A), "START"),
        ("E14_inference_only_env", "inference_main.py", None, str(A), "START"),
        ("E15_core_only_arg", "core_main.py", str(A), None, "START"),
    ]
    for sid, entry, arg, env_tr, expect in entry_scenarios:
        fresh_dir(A)
        fresh_dir(B)
        # recreate junction (fresh_dir removes rootA which the junction points to)
        if J.exists():
            subprocess.run(["cmd", "/c", "rmdir", str(J)], capture_output=True)
        subprocess.run(["cmd", "/c", "mklink", "/J", str(J), str(A)], capture_output=True)
        logs_before = tree_files(code_root / "logs")
        res = run_entry(code_root, entry, arg, env_tr, args.start_timeout)
        a_files, b_files = tree_files(A), tree_files(B)
        logs_after = tree_files(code_root / "logs")
        code_root_logs_created = logs_after != logs_before
        if expect == "REJECT":
            ok = res["rejected"] and not res["started"] and not a_files and not b_files and not code_root_logs_created
            actual = "REJECT" if res["rejected"] else ("SILENT_START" if res["started"] else "OTHER")
        else:  # START
            ok = res["started"] and bool(a_files) and not b_files and not code_root_logs_created
            actual = "START" if res["started"] else ("REJECT" if res["rejected"] else "OTHER")
        results.append({"id": sid, "level": "entry", "entry": entry, "arg": arg, "env": env_tr,
                        "expect": expect, "actual": actual, "pass": ok,
                        "a_files_created": a_files[:12], "a_file_count": len(a_files),
                        "b_files_created": b_files[:12], "b_file_count": len(b_files),
                        "code_root_logs_created": code_root_logs_created,
                        "exit_code": res["exit_code"], "timed_out": res["timed_out"],
                        "elapsed_s": res["elapsed_s"], "tail": res["tail"]})

    # cleanup junction then roots
    if J.exists():
        subprocess.run(["cmd", "/c", "rmdir", str(J)], capture_output=True)

    passed = sum(1 for r in results if r["pass"])
    out = {
        "schema": "dlos.prefinalreview.farg-matrix.v1",
        "label": args.label,
        "generated_utc": utcnow(),
        "code_root": str(code_root),
        "python": sys.version.split()[0],
        "total": len(results), "passed": passed,
        "failed_ids": [r["id"] for r in results if not r["pass"]],
        "results": results,
    }
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n",
                              encoding="utf-8", newline="\n")
    print(json.dumps({"label": args.label, "total": len(results), "passed": passed,
                      "failed": [{"id": r["id"], "expect": r["expect"], "actual": r["actual"]}
                                 for r in results if not r["pass"]]}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
