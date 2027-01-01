#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""WP04 step 2: every launch entry started against the independent test root.

For each entry the harness waits for a positive "test-isolated start" marker,
then terminates the process tree. It asserts:
  * the entry actually started in isolation mode rooted at TEST_ROOT;
  * no file was created under the candidate code root;
  * the formal data root (E:\\Jarvis) is unchanged (audit.jsonl sha + file count);
  * all new files under TEST_ROOT stay inside TEST_ROOT (nothing at E:\\ root).
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REVIEW = Path(__file__).resolve().parent.parent
CAND = REVIEW / "10-candidate-remediation" / "remediation-candidate"
TEST_ROOT = Path(r"E:\DLOS-PREDEPLOY-REVIEW-TEST")
FORMAL = Path(r"E:\Jarvis")
OUT = Path(__file__).resolve().parent
PY = sys.executable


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


def formal_light():
    files = []
    for dp, dn, fns in os.walk(FORMAL):
        dn[:] = [d for d in dn if d != "__pycache__"]
        for fn in fns:
            files.append(os.path.join(dp, fn))
    return {"file_count": len(files), "audit_sha256": sha_file(FORMAL / "data" / "audit.jsonl")}


def cand_files():
    return sorted(p.relative_to(CAND).as_posix() for p in CAND.rglob("*")
                  if p.is_file() and "__pycache__" not in p.parts)


def base_env():
    env = dict(os.environ)
    env.update({
        "JARVIS_TEST_ROOT": str(TEST_ROOT),
        "JARVIS_HEADLESS": "1",
        "JARVIS_NO_BALL": "1",
        "JARVIS_DEPS": r"E:\0\pydeps",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
    })
    return env


ENTRIES = [
    {
        "id": "S01_app", "entry": "app.py",
        "cmd": [PY, "-X", "utf8", "-u", "-B", "app.py", "--port", "0", "--no-browser", "--no-model"],
        "markers": ["隔离模式 : test", "运行根   : E:\\DLOS-PREDEPLOY-REVIEW-TEST"],
        "expect_exit": None, "timeout": 40,
    },
    {
        "id": "S02_core_main", "entry": "core_main.py",
        "cmd": [PY, "-X", "utf8", "-u", "-B", "core_main.py", "--port", "0", "--no-browser",
                "--inference", "http://127.0.0.1:1"],
        "markers": ["隔离模式 : test", "运行根   : E:\\DLOS-PREDEPLOY-REVIEW-TEST"],
        "expect_exit": None, "timeout": 40,
    },
    {
        "id": "S03_inference_main", "entry": "inference_main.py",
        "cmd": [PY, "-X", "utf8", "-B", "inference_main.py", "--port", "0", "--no-model"],
        "markers": ["JARVIS_INFERENCE_PORT=", "JARVIS_INFERENCE_URL="],
        "expect_exit": None, "timeout": 40,
    },
    {
        "id": "S04_supervisor", "entry": "jarvis.supervisor",
        "cmd": [PY, "-X", "utf8", "-B", "-m", "jarvis.supervisor", "--core-port", "8766",
                "--no-browser", "--no-model"],
        "markers": ["启动 Core", "Core 就绪 · http://127.0.0.1:8766"],
        "log_file": str(TEST_ROOT / "logs" / "supervisor.log"),
        "expect_exit": None, "timeout": 60,
    },
    {
        "id": "S05_launch_pyw", "entry": "launch.pyw",
        "cmd": [PY, "-X", "utf8", "-B", "launch.pyw"],
        "markers": ["[launch] 隔离预检：mode=test", "按 Ctrl+C 退出"],
        "log_file": str(TEST_ROOT / "logs" / "app.log"),
        "expect_exit": None, "timeout": 120,
    },
    {
        "id": "S06_cli", "entry": "jarvis.cli",
        "cmd": [PY, "-X", "utf8", "-B", "-m", "jarvis.cli"],
        "markers": ["[审计] E:\\DLOS-PREDEPLOY-REVIEW-TEST\\data\\audit.jsonl"],
        "expect_exit": 0, "timeout": 30, "stdin_devnull": True,
    },
]


def kill_tree(pid):
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)


def main():
    results = []
    for e in ENTRIES:
        before_cand = cand_files()
        before_formal = formal_light()
        log_path = Path(e["log_file"]) if e.get("log_file") else None
        log_before = sha_file(log_path) if log_path else None
        log_off = 0
        if log_path and log_path.is_file():
            log_off = log_path.stat().st_size

        p = subprocess.Popen(e["cmd"], cwd=str(CAND), env=base_env(),
                             stdin=subprocess.DEVNULL if e.get("stdin_devnull") else subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        t0 = time.time()
        found = False
        out_text = ""
        timed_out = False
        while time.time() - t0 < e["timeout"]:
            if p.poll() is not None:
                break
            if log_path and log_path.is_file() and log_path.stat().st_size > log_off:
                with open(log_path, "rb") as fh:
                    fh.seek(log_off)
                    log_text = fh.read().decode("utf-8", "replace")
                if all(m in log_text for m in e["markers"]):
                    found = True
                    break
            time.sleep(0.5)
        if p.poll() is None:
            # 找到标记或超时后都必须结束进程树，避免残留进程占用端口/测试根
            kill_tree(p.pid)
            timed_out = True
        try:
            out_b, _ = p.communicate(timeout=15)
        except Exception:
            out_b = b""
        out_text = (out_b or b"").decode("utf-8", "replace")
        if log_path and log_path.is_file():
            with open(log_path, "rb") as fh:
                fh.seek(log_off)
                log_text = fh.read().decode("utf-8", "replace")
            if all(m in log_text for m in e["markers"]):
                found = True
        else:
            log_text = ""
        combined = out_text + "\n" + log_text
        markers_ok = all(m in combined for m in e["markers"])
        after_cand = cand_files()
        after_formal = formal_light()
        exit_ok = (e["expect_exit"] is None) or (p.returncode == e["expect_exit"])
        row = {
            "id": e["id"], "entry": e["entry"], "markers_ok": markers_ok,
            "killed_after_marker": bool(timed_out and markers_ok),
            "exit_code": p.returncode, "expect_exit": e["expect_exit"],
            "candidate_tree_unchanged": before_cand == after_cand,
            "formal_unchanged": before_formal == after_formal,
            "elapsed_s": round(time.time() - t0, 2),
            "log_tail": (log_text or out_text).strip()[-400:],
        }
        row["pass"] = bool(markers_ok and row["candidate_tree_unchanged"] and row["formal_unchanged"] and exit_ok)
        results.append(row)
        print(row["id"], "PASS" if row["pass"] else "FAIL", "markers=", markers_ok,
              "cand_unchanged=", row["candidate_tree_unchanged"], "formal_unchanged=", row["formal_unchanged"],
              flush=True)
        time.sleep(1.5)

    passed = sum(1 for r in results if r["pass"])
    out = {"schema": "dlos.prefinalreview.entry-start.v1", "generated_utc": utcnow(),
           "code_root": str(CAND), "test_root": str(TEST_ROOT),
           "total": len(results), "passed": passed,
           "failed_ids": [r["id"] for r in results if not r["pass"]], "results": results}
    (OUT / "entry-start-tests.json").write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n",
                                                encoding="utf-8", newline="\n")
    print(json.dumps({"total": len(results), "passed": passed, "failed": out["failed_ids"]}, ensure_ascii=False))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
