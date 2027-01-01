# -*- coding: utf-8 -*-
"""在最终版本（tag v0.35.8）上按顺序重跑 S1.5.1 最终测试集，并给每份日志写入运行元数据。

用法（仓库根）：
    python -X utf8 .uishot/run_final_suite.py

输出：
    .uishot/final-fast-20261219.log       tests/run_all.py（FAST 28）
    .uishot/final-reserve-20261219.log    tests/test_reserve.py（37）
    .uishot/final-l4probe-20261219.txt/.json  .uishot/l4_probe.py（16）
    .uishot/final-all-20261219.log        tests/run_all.py --all（29，含 E2E 19/19）
    .uishot/final-e2e-20261219.log        tests/test_e2e.py（19/19）
    .uishot/final-gate-on-20261219.log    .uishot/gate_on_verify.py（require_auth=true 14/14）
    .uishot/final-commit.txt / final-run-meta.json
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
U = ROOT / ".uishot"
FINAL_TAG = "v0.35.8"

sys.path.insert(0, str(ROOT))
import jarvis  # noqa: E402


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=True).stdout.strip()


def local_iso() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


def utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def main() -> int:
    tag = FINAL_TAG
    code_commit = git("rev-parse", f"{tag}^{{commit}}")
    head = git("rev-parse", "HEAD")
    version = jarvis.__version__
    code_diff = git("diff", tag, "--", "jarvis", "tests", "config.toml")
    env = dict(os.environ)
    env.setdefault("PYTHONPATH", "E:/0/pydeps")
    env["PYTHONUTF8"] = "1"

    suites = [
        ("FAST", [sys.executable, "-X", "utf8", "tests/run_all.py"], "final-fast-20261219.log"),
        ("RESERVE", [sys.executable, "-X", "utf8", "tests/test_reserve.py"], "final-reserve-20261219.log"),
        ("PROBE", [sys.executable, "-X", "utf8", ".uishot/l4_probe.py"], "final-l4probe-20261219.txt"),
        ("ALL", [sys.executable, "-X", "utf8", "tests/run_all.py", "--all"], "final-all-20261219.log"),
        ("E2E", [sys.executable, "-X", "utf8", "tests/test_e2e.py"], "final-e2e-20261219.log"),
        ("GATE", [sys.executable, "-X", "utf8", ".uishot/gate_on_verify.py"], "final-gate-on-20261219.log"),
    ]

    meta = {
        "schema": "jarvis.final-run-meta.v1",
        "tag": tag,
        "code_commit": code_commit,
        "head_at_run": head,
        "jarvis_version": version,
        "working_tree_code_diff_vs_tag": code_diff,
        "started_local": local_iso(),
        "started_utc": utc_iso(),
        "runs": [],
    }
    rc_lines = [code_commit]
    failed = 0

    for name, cmd, logname in suites:
        log_path = U / logname
        t0 = time.time()
        started_local, started_utc = local_iso(), utc_iso()
        probe_start = t0
        proc = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, timeout=1200)
        out = (proc.stdout or b"").decode("utf-8", "replace")
        err = (proc.stderr or b"").decode("utf-8", "replace")
        duration = round(time.time() - t0, 1)
        finished_local, finished_utc = local_iso(), utc_iso()
        rel_cmd = " ".join(
            (c if i == 0 else ("python" if c == sys.executable else c)) for i, c in enumerate(cmd)
        ).replace(sys.executable, "python")
        header = (
            "# ===== Jarvis S1.5.1 final-commit run =====\n"
            f"# suite: {name}\n"
            f"# tag: {tag}\n"
            f"# code_commit: {code_commit}\n"
            f"# head_at_run: {head}\n"
            f"# jarvis_version: {version}\n"
            f"# working_tree_code_diff_vs_tag: {'none' if code_diff == '' else 'DIFF'}\n"
            f"# started_local: {started_local}\n"
            f"# started_utc: {started_utc}\n"
            f"# command: {rel_cmd}\n"
            "# ==========================================\n"
        )
        footer = (
            "\n# ===== run footer =====\n"
            f"# finished_local: {finished_local}\n"
            f"# finished_utc: {finished_utc}\n"
            f"# exit_code: {proc.returncode}\n"
            f"# duration_s: {duration}\n"
            "# ======================\n"
        )
        log_path.write_text(header + out + ("\n[stderr]\n" + err if err.strip() else "") + footer,
                            encoding="utf-8", newline="\n")
        summary = next((ln.strip() for ln in reversed(out.splitlines()) if ln.strip()), "")
        meta["runs"].append({
            "name": name,
            "command": rel_cmd,
            "log": "logs/" + logname,
            "exit_code": proc.returncode,
            "duration_s": duration,
            "started_local": started_local,
            "started_utc": started_utc,
            "finished_local": finished_local,
            "finished_utc": finished_utc,
            "result_summary": summary,
        })
        rc_lines.append(f"{name}_RC={proc.returncode}")
        if proc.returncode != 0:
            failed += 1
        print(f"{name}: exit={proc.returncode} {duration}s  {summary}")
        if name == "PROBE":
            cands = sorted(
                (p for p in U.glob("l4-probe-*.json") if p.stat().st_mtime >= probe_start - 1),
                key=lambda p: p.stat().st_mtime,
            )
            if cands:
                shutil.copy2(cands[-1], U / "final-l4probe-20261219.json")
                print("  copied probe json:", cands[-1].name)

    meta["finished_local"] = local_iso()
    meta["finished_utc"] = utc_iso()
    meta["failed_suites"] = failed
    (U / "final-commit.txt").write_text("\n".join(rc_lines) + "\n", encoding="utf-8", newline="\n")
    (U / "final-run-meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
                                           encoding="utf-8", newline="\n")
    print("failed:", failed)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
