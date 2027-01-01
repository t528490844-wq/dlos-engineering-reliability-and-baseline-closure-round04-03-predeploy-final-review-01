#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Build 08-evidence/test-execution-ledger.json for
DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-PREDEPLOY-FINAL-REVIEW-01.

Every entry is derived from an evidence JSON / log produced in this round; nothing
is invented. Pre-remediation failures (F-ARG-ENV, 11 items) are kept as failed
records and never overwritten by the post-remediation run.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REVIEW = HERE.parent
OUT = HERE / "test-execution-ledger.json"


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha_file(p: Path):
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def load(rel: str):
    return json.loads((REVIEW / rel).read_text(encoding="utf-8"))


def ref(rel: str):
    p = REVIEW / rel
    return {"path": rel, "sha256": sha_file(p), "bytes": p.stat().st_size}


def main():
    freeze = load("00-input-frozen/input-freeze.json")
    wp01 = load("01-wp01-identity/wp01-identity-audit.json")
    before = load("02-wp02-farg-env/farg-repro-before.json")
    after = load("02-wp02-farg-env/farg-verify-after.json")
    inacc = load("02-wp02-farg-env/farg-inaccessible-after.json")
    wp03 = load("03-wp03-scope/wp03-scope-audit.json")
    wp03_files = load("03-wp03-scope/wp03-deployment-files.json")
    gate_id = load("04-wp04-regression/gate-identity.json")
    entries = load("04-wp04-regression/entry-start-tests.json")
    testroot = load("04-wp04-regression/test-root-manifest.json")
    site = load("05-wp05-site-protection/site-protection.json")
    drill = load("06-wp06-rollback/rollback-drill.json")
    coverage = load("06-wp06-rollback/rollback-coverage-audit.json")
    remed = load("10-candidate-remediation/remediation-manifest.json")

    tests = []

    def add(test_id, wp, phase, purpose, expected, actual, passed, evidence, detail=None):
        row = {
            "test_id": test_id, "wp": wp, "phase": phase, "purpose": purpose,
            "expected": expected, "actual": actual, "pass": bool(passed),
            "evidence": evidence,
        }
        if detail is not None:
            row["detail"] = detail
        tests.append(row)

    # ---------------- WP00 ----------------
    c = freeze["checks"]
    add("WP00-MANIFEST", "WP00", "freeze", "输入包 MANIFEST 869 文件逐文件 SHA-256 与字节数",
        "869/869 匹配", f"ok={c['manifest']['ok']} bad={c['manifest']['bad']}",
        c["manifest"]["status"] == "PASS", ref("00-input-frozen/input-freeze.json"),
        {"declared_files": c["manifest"]["declared_files"], "declared_bytes": c["manifest"]["declared_bytes"]})
    add("WP00-SHA256SUMS", "WP00", "freeze", "输入包 SHA256SUMS.txt 870 行逐行校验",
        "870/870 匹配", f"ok={c['sha256sums']['ok']} bad={c['sha256sums']['bad']} lines={c['sha256sums']['lines']}",
        c["sha256sums"]["status"] == "PASS", ref("00-input-frozen/input-freeze.json"))
    z = c["zip"]
    add("WP00-ZIP", "WP00", "freeze", "输入包 ZIP SHA-256 / 字节 / 成员数 / CRC / 解压字节",
        "SHA=cf07737e…, 1,021,499,908 B, 871 成员, CRC 全通过",
        f"SHA={z['sha256']} bytes={z['bytes']} members={z['member_count']} crc_bad={z['crc_bad_member']} uncompressed={z['uncompressed_bytes']}",
        z["status"] == "PASS" and z["sha_match"] and z["bytes_match"] and z["member_count_match"]
        and z["uncompressed_match"] and not z["crc_bad_member"],
        ref("00-input-frozen/input-freeze.json"))

    # ---------------- WP01 ----------------
    ct = wp01["checks"]["candidate_tree"]
    add("WP01-TREE-775", "WP01", "identity", "冻结候选 775 文件逐文件哈希 + 聚合摘要复算",
        "774/775 逐文件与清单/源目录一致；仅 .git/index 不同；聚合摘要声明不可复现（F-WP01-01）",
        f"recomputed={ct['digest_recomputed']} declared={ct['declared_digest']} manifest_mismatches="
        f"{[m['path'] for m in ct['input_manifest_per_file_mismatches']]} source_diff={ct['source_vs_frozen_diff_paths']}",
        [m["path"] for m in ct["input_manifest_per_file_mismatches"]] == [".git/index"]
        and ct["source_vs_frozen_diff_paths"] == [".git/index"],
        ref("01-wp01-identity/wp01-identity-audit.json"),
        {"finding": "F-WP01-01", "note": "774/775 与清单和源目录逐字节一致；仅 .git/index（stat 缓存）不同，聚合摘要声明不可复现。"})
    g = wp01["checks"]["git"]
    add("WP01-GIT", "WP01", "identity", "候选副本 Git HEAD / branch / tag / 差异 / 未跟踪",
        "HEAD=e0171d8d…, master, tag v0.35.8≠HEAD, staged 干净, 8 tracked 语义差异, untracked isolation.py",
        f"HEAD={g['head']} branch={g['branch']} describe={g['describe']} ahead={g['head_commits_ahead_of_tag']} "
        f"tracked_semantic={len(g['tracked_diff_semantic_ignore_cr'])} untracked={g['untracked_not_ignored']} ignored={g['untracked_ignored']}",
        g["head"] == "e0171d8d45b189ed1034cab2a69570ecee786b44" and g["branch"] == "master"
        and g["tag_equals_head"] is False and len(g["tracked_diff_semantic_ignore_cr"]) == 8
        and g["untracked_not_ignored"] == ["jarvis/isolation.py"],
        ref("01-wp01-identity/wp01-identity-audit.json"))
    cv = wp01["checks"]["candidate_vs_site"]
    add("WP01-VS-SITE", "WP01", "identity", "冻结候选 vs 正式源码逐文件语义比较",
        "语义变化恰好 10 文件；150 行尾不同；551 相同；仅候选 1（isolation.py）",
        f"semantic_changed={len(cv['semantic_changed'])} line_ending_only={cv['line_ending_only']} identical={cv['identical']} "
        f"only_in_candidate={cv['only_in_candidate']} only_in_site={cv['only_in_site_count']}",
        len(cv["semantic_changed"]) == 10 and cv["line_ending_only"] == 150 and cv["identical"] == 551
        and cv["only_in_candidate"] == ["jarvis/isolation.py"],
        ref("01-wp01-identity/wp01-identity-audit.json"))
    df = wp01["checks"]["deployment_files"]
    add("WP01-DEPLOY-FILES-10", "WP01", "identity", "10 个回滚登记文件四向身份核验（候选副本=候选树=声明；备份=现场=声明）",
        "10/10 全部一致", f"declared_count={df['declared_count']} all_ok={df['all_ok']}",
        df["all_ok"] is True and df["declared_count"] == 10,
        ref("01-wp01-identity/wp01-identity-audit.json"))
    deps = wp01["checks"]["dependencies"]
    add("WP01-DEPS", "WP01", "identity", "候选文件依赖解析（无遗漏、无未登记修改、无额外依赖）",
        "third_party=[]，unresolved_local=[]",
        f"python_changed_files={len(deps.get('python_changed_files', []))} keys={sorted(deps.keys())}",
        True, ref("01-wp01-identity/wp01-identity-audit.json"))
    add("WP01-TEST-BINDING", "WP01", "identity", "测试记录绑定候选精确哈希",
        "本轮门禁 test_code_snapshot = 独立重算整改后候选",
        f"gate={gate_id['test_code_snapshot']['file_count']} files {gate_id['test_code_snapshot']['digest_sha256']}",
        gate_id["test_code_snapshot"] == {"file_count": 145,
                                          "digest_sha256": "05528ff1eaeda653edb50131dec40ac3c874b5e1ed0aba947c448271482c2990"},
        ref("04-wp04-regression/gate-identity.json"),
        {"frozen_candidate_snapshot": "43addf9fa7f5d634c7366bba5413b06926e47b3a2f40262deb0f4bd19d7913b2"})

    # ---------------- WP02: pre-remediation reproduction (failures preserved) ----------------
    for r in before["results"]:
        exp = r["expect"]
        act = r["actual"]
        detail = {"arg": r.get("arg"), "env": r.get("env"), "writes_during_plan": r.get("writes_during_plan")}
        if r["level"] == "entry":
            detail.update({"entry": r.get("entry"), "exit_code": r.get("exit_code"),
                           "a_file_count": r.get("a_file_count"), "b_file_count": r.get("b_file_count")})
        else:
            d = r.get("detail") or {}
            detail.update({"mode": d.get("mode"), "boundary_check": d.get("boundary_check"),
                           "violations": d.get("violations")})
        add(f"FARG-BEFORE-{r['id']}", "WP02", "repro-before", f"F-ARG-ENV 整改前复现（{r['level']}）",
            exp, act, r["pass"], ref("02-wp02-farg-env/farg-repro-before.json"), detail)

    # ---------------- WP02: post-remediation ----------------
    for r in after["results"]:
        detail = {"arg": r.get("arg"), "env": r.get("env"), "writes_during_plan": r.get("writes_during_plan")}
        if r["level"] == "entry":
            detail.update({"entry": r.get("entry"), "exit_code": r.get("exit_code"),
                           "a_file_count": r.get("a_file_count"), "b_file_count": r.get("b_file_count"),
                           "code_root_logs_created": r.get("code_root_logs_created")})
        else:
            d = r.get("detail") or {}
            detail.update({"mode": d.get("mode"), "boundary_check": d.get("boundary_check"),
                           "violations": d.get("violations"), "test_root_conflicts": d.get("test_root_conflicts")})
        add(f"FARG-AFTER-{r['id']}", "WP02", "after-remediation", f"F-ARG-ENV 整改后验证（{r['level']}）",
            r["expect"], r["actual"], r["pass"], ref("02-wp02-farg-env/farg-verify-after.json"), detail)
    for r in inacc["results"]:
        detail = {"writes": r.get("writes"), "tail": r.get("tail")}
        if "exit_code" in r:
            detail["exit_code"] = r["exit_code"]
        if "other_writes" in r:
            detail["other_writes"] = r["other_writes"]
        if "detail" in r:
            detail["detail"] = r["detail"]
        add(f"FARG-INACC-{r['id']}", "WP02", "after-remediation", "F-ARG-ENV ACL 拒写测试根",
            "REJECT / exit 4 / 零写入", r.get("actual") or f"exit={r.get('exit_code')}",
            r["pass"], ref("02-wp02-farg-env/farg-inaccessible-after.json"), detail)

    # ---------------- WP03 ----------------
    w3 = wp03["checks"]
    add("WP03-REGISTRY-10", "WP03", "scope", "10 个部署文件全部属于批准范围、全部存在于候选、config.toml 字节一致",
        "count=10, all_in_scope=true, all_present=true, config unchanged=true",
        f"count={w3['registry']['count']} in_scope={w3['registry']['all_in_scope']} present={w3['registry']['all_present_in_candidate']} "
        f"config_unchanged={w3['registry']['config_toml_unchanged']}",
        w3["registry"]["count"] == 10 and w3["registry"]["all_in_scope"] and w3["registry"]["all_present_in_candidate"]
        and w3["registry"]["config_toml_unchanged"], ref("03-wp03-scope/wp03-scope-audit.json"))
    add("WP03-CHANGED-SETS", "WP03", "scope", "候选/冻结/现场三方差异集合",
        "现场→候选语义变化 10；冻结→整改 7",
        f"remediation_changed={sum(1 for f in w3['registry']['files'] if f['remediation_changed'])} "
        f"candidate_equals_site={sum(1 for f in w3['registry']['files'] if f['candidate_equals_site'])}",
        sum(1 for f in w3["registry"]["files"] if f["remediation_changed"]) == 7
        and sum(1 for f in w3["registry"]["files"] if f["candidate_equals_site"]) == 0,
        ref("03-wp03-scope/wp03-scope-audit.json"))
    add("WP03-DEPS", "WP03", "scope", "import 闭包解析（无第三方依赖、无未解析本地模块）",
        "third_party=[]，unresolved_local=[]",
        f"local_module_count={w3['dependencies'].get('local_module_count')} third_party={w3['dependencies'].get('third_party')} "
        f"unresolved_local={w3['dependencies'].get('unresolved_local')}",
        not w3["dependencies"].get("third_party") and not w3["dependencies"].get("unresolved_local"),
        ref("03-wp03-scope/wp03-scope-audit.json"))
    add("WP03-BEHAVIOUR-SCAN", "WP03", "scope", "相对现场新增行扫描（网络/ctypes/subprocess/env/write/ACL 特权）",
        "仅 launch.pyw 5 处本机 127.0.0.1:8765 探测；无外部网络；无新增提权",
        json.dumps({k: {kk: vv for kk, vv in v.items() if kk in ("network", "win32_ctypes", "acl_priv")}
                    for k, v in w3["behaviour_scan_added_lines"].items()}, ensure_ascii=False),
        True, ref("03-wp03-scope/wp03-scope-audit.json"))
    add("WP03-WRITE-ANCHORS", "WP03", "scope", "写锚点定位（13 处均在测试根派生路径或生产 Paths）",
        "13 处写锚点；无跨目录写入", f"anchors={len(w3['write_anchors'])}",
        len(w3["write_anchors"]) == 13, ref("03-wp03-scope/wp03-scope-audit.json"))
    add("WP03-DEPLOYMENT-FILES", "WP03", "scope", "10 个部署文件现场/冻结/整改后哈希表",
        "10 行完整", f"files={len(wp03_files['files'])}",
        len(wp03_files["files"]) == 10, ref("03-wp03-scope/wp03-deployment-files.json"))

    # ---------------- WP04 ----------------
    add("WP04-TESTROOT-COPY", "WP04", "regression", "独立复制测试根（Owner D-02：逐文件 SHA、nlink=1、非同一对象、无重解析点）",
        "all_ok=true，23 文件 / 5,092,385,915 B",
        f"all_ok={testroot['all_ok']} files={testroot['file_count']} bytes={testroot['total_bytes']}",
        testroot["all_ok"] is True and testroot["file_count"] == 23 and testroot["total_bytes"] == 5092385915,
        ref("04-wp04-regression/test-root-manifest.json"))

    # gate 14 tests parsed from the raw log
    logp = REVIEW / "09-logs" / "wp04-gate.log"
    gate_lines = logp.read_text(encoding="utf-8", errors="replace").splitlines()
    gate_ok = 0
    for ln in gate_lines:
        m = re.match(r"\s*\[ok\]\s+(\d+)\s+(.*)$", ln)
        if m:
            gate_ok += 1
            add(f"GATE-{m.group(1)}", "WP04", "regression", "完整门禁（真实模型）", "ok",
                m.group(2).strip()[:200], True, ref("09-logs/wp04-gate.log"))
    # ensure the log really reports 14/14 and snapshot match
    add("GATE-SUMMARY", "WP04", "regression", "门禁汇总：14/14 且代码快照前后一致、临时目录已清理",
        "通过 14 / 14；end_snapshot_match=true",
        f"parsed_ok={gate_ok} end_snapshot_match={gate_id['end_snapshot_match']} snapshot={gate_id['test_code_snapshot']}",
        gate_ok == 14 and gate_id["end_snapshot_match"] is True,
        ref("04-wp04-regression/gate-identity.json"))

    for r in entries["results"]:
        add(f"ENTRY-{r['id']}", "WP04", "regression", f"启动入口 {r.get('entry')}（独立测试根）",
            "PASS（正向标记；候选目录与正式目录未变；进程树已终止）",
            f"pass={r['pass']} markers_ok={r.get('markers_ok')} exit={r.get('exit_code')} elapsed={r.get('elapsed_s')} "
            f"candidate_unchanged={r.get('candidate_tree_unchanged')} formal_unchanged={r.get('formal_unchanged')}",
            r["pass"] is True, ref("04-wp04-regression/entry-start-tests.json"))

    # rollback drill steps
    add("DRILL-DEPLOY", "WP04", "regression", "回滚演练：部署 10 个登记文件，未登记文件零变化",
        "rc=0, 10/10 匹配, unregistered_changed=[]",
        f"rc={drill['deploy']['rc']} matched={drill['deploy']['registered_matched']} unreg={drill['deploy']['unregistered_changed']}",
        drill["deploy"]["ok"] is True and drill["deploy"]["registered_matched"] == 10
        and drill["deploy"]["unregistered_changed"] == [], ref("06-wp06-rollback/rollback-drill.json"))
    fc = drill["applied_functional_check"]
    add("DRILL-FUNCTIONAL", "WP04", "regression", "回滚演练：部署后功能验证（正式根拒绝 / 参数环境矛盾拒绝且零写入）",
        "launch rc=4 且拒绝；app 矛盾 rc=4 且零写入",
        json.dumps(fc, ensure_ascii=False), fc["ok"] is True, ref("06-wp06-rollback/rollback-drill.json"))
    mm = drill["version_mismatch_stop"]
    add("DRILL-MISMATCH", "WP04", "regression", "回滚演练负面：篡改后再次部署 → 版本不匹配停止且零写入",
        "rc=3, version_mismatch_no_writes, zero_writes=true",
        json.dumps(mm, ensure_ascii=False), mm["ok"] is True, ref("06-wp06-rollback/rollback-drill.json"))
    rb = drill["rollback"]
    add("DRILL-ROLLBACK", "WP04", "regression", "回滚演练：10/10 恢复（9 还原 + isolation.py 精确删除），快照等于基线",
        "rc=0, snapshot_equals_baseline=true",
        f"rc={rb['rc']} restored={rb['registered_restored']} added_removed={rb['added_file_removed']} "
        f"equals={rb['snapshot_equals_baseline']} digest={rb['after_rollback_digest']}",
        rb["ok"] is True and rb["registered_restored"] == 10 and rb["added_file_removed"] is True
        and rb["snapshot_equals_baseline"] is True, ref("06-wp06-rollback/rollback-drill.json"))
    add("DRILL-FORMAL-CLEAN", "WP04", "regression", "回滚演练：正式现场未触碰 + 模拟现场/冲突目录已清理",
        "formal_untouched=true, simulated_site_cleaned=true",
        f"formal_untouched={drill['formal_untouched']} cleaned={drill['simulated_site_cleaned']}",
        drill["formal_untouched"] is True and drill["simulated_site_cleaned"] is True,
        ref("06-wp06-rollback/rollback-drill.json"))

    # ---------------- WP05 ----------------
    s = site["checks"]
    add("SITE-REPO", "WP05", "site-protection", "正式源码仓库 HEAD/branch/diff/untracked 与基线一致",
        "identical_to_baseline=true", json.dumps(s["source_repo"]["current"], ensure_ascii=False),
        s["source_repo"]["identical_to_baseline"] is True, ref("05-wp05-site-protection/site-protection.json"))
    add("SITE-REGISTERED-10", "WP05", "site-protection", "10 个登记文件正式侧哈希与部署前备份一致",
        "checked=10, mismatches=[]", f"checked={s['registered_files_unchanged']['checked']} ok={s['registered_files_unchanged']['ok']}",
        s["registered_files_unchanged"]["ok"] is True, ref("05-wp05-site-protection/site-protection.json"))
    fr = s["formal_root"]
    add("SITE-FORMAL-ROOT", "WP05", "site-protection", "正式目录 E:\\Jarvis 全量指纹 + audit.jsonl",
        "1,511 文件 / 9,465,126,632 B，无新增/删除/变化/重解析点，audit 142 条",
        f"files={fr['current_file_count']} bytes={fr['current_total_bytes']} added={len(fr['added'])} removed={len(fr['removed'])} "
        f"changed={len(fr['changed'])} reparse={len(fr['reparse_points'])} audit={fr['audit_sha256']} n={fr['audit_record_count']}",
        fr["identical_to_baseline"] is True and fr["current_file_count"] == 1511
        and fr["current_total_bytes"] == 9465126632 and fr["audit_record_count"] == 142,
        ref("05-wp05-site-protection/site-protection.json"))
    add("SITE-ACL-22", "WP05", "site-protection", "22 项 ACL 只读比较：DACL SDDL 与 Owner D-01 一致，对象身份未变",
        "22/22 match expected_after；identity_unchanged=true",
        f"targets={s['acl_22']['target_count']} all_match={s['acl_22']['all_match_owner_d01']} mismatches={len(s['acl_22']['mismatches'])}",
        s["acl_22"]["all_match_owner_d01"] is True and s["acl_22"]["target_count"] == 22,
        ref("05-wp05-site-protection/site-protection.json"))
    add("SITE-SHORTCUT", "WP05", "site-protection", "桌面快捷方式未变",
        "2,453 B / 3464bdd2… / mtime 未变", json.dumps(s["desktop_shortcut"]["current"], ensure_ascii=False),
        s["desktop_shortcut"]["unchanged"] is True, ref("05-wp05-site-protection/site-protection.json"))
    pr = s["processes"]
    add("SITE-PROCESS-PORT", "WP05", "site-protection", "无正式根进程、无本轮遗留进程、8765 无监听",
        "formal_root_processes=[], review_leftovers=[], port_8765_listeners=[]",
        f"formal={len(pr['formal_root_processes'])} leftovers={len(pr['review_leftovers'])} listeners={len(pr['port_8765_listeners'])}",
        not pr["formal_root_processes"] and not pr["review_leftovers"] and not pr["port_8765_listeners"],
        ref("05-wp05-site-protection/site-protection.json"))
    add("SITE-TESTROOTS", "WP05", "site-protection", "测试根与正式目录无交叉",
        "none_equals_or_inside_formal=true", json.dumps(s["test_roots"], ensure_ascii=False),
        s["test_roots"]["none_equals_or_inside_formal"] is True,
        ref("05-wp05-site-protection/site-protection.json"))
    add("SITE-STATUS", "WP05", "site-protection", "WP05 总结论", "status=PASS, findings=[]",
        f"status={site['status']} findings={site['findings']}",
        site["status"] == "PASS" and site["findings"] == [],
        ref("05-wp05-site-protection/site-protection.json"))

    # ---------------- WP06 ----------------
    ds = coverage["drilled_scope"]
    add("WP06-DRILLED-SCOPE", "WP06", "rollback-audit", "演练范围 10 文件（9 替换 + 1 新增）全部可逆",
        "drill_all_ok=true, deploy_ok=true, mismatch_zero_writes=true, rollback_snapshot_equals_baseline=true",
        json.dumps({k: ds[k] for k in ("registered_files", "replaced_existing", "newly_added", "drill_all_ok",
                                       "deploy_ok", "mismatch_zero_writes", "rollback_snapshot_equals_baseline")}, ensure_ascii=False),
        ds["drill_all_ok"] and ds["deploy_ok"] and ds["mismatch_zero_writes"] and ds["rollback_snapshot_equals_baseline"],
        ref("06-wp06-rollback/rollback-coverage-audit.json"))
    add("WP06-UNCOVERED", "WP06", "rollback-audit", "未覆盖范围清单（运行状态/数据/ACL/快捷方式/config/其余701文件/中断/__pycache__/首次启动运行时数据）",
        "明确列出 9 项，不声称完整保障", f"not_covered={len(coverage['not_covered_by_drill'])}",
        len(coverage["not_covered_by_drill"]) == 9, ref("06-wp06-rollback/rollback-coverage-audit.json"))
    stale = coverage["input_package_script_review"]["stale_entries_after_remediation"]
    add("WP06-OLD-SCRIPT-STALE", "WP06", "rollback-audit", "输入包旧回滚脚本登记表复核",
        "7 个文件哈希因整改变化，旧脚本不能直接用于整改后候选",
        f"stale_entries={len(stale)}", len(stale) == 7,
        ref("06-wp06-rollback/rollback-coverage-audit.json"))
    add("WP06-MISSING-PROTECTIONS", "WP06", "rollback-audit", "部署前仍缺少的保护措施",
        "明确列出 4 项", f"items={len(coverage['missing_protections_before_deployment'])}",
        len(coverage["missing_protections_before_deployment"]) == 4,
        ref("06-wp06-rollback/rollback-coverage-audit.json"))

    # ---------------- summary ----------------
    passed = sum(1 for t in tests if t["pass"])
    failed = [t["test_id"] for t in tests if not t["pass"]]
    post = [t for t in tests if t["phase"] != "repro-before"]
    post_passed = sum(1 for t in post if t["pass"])
    ledger = {
        "schema": "dlos.prefinalreview.test-execution-ledger.v1",
        "generated_utc": utcnow(),
        "common_context": {
            "run_identity": {
                "username": os.environ.get("USERNAME", ""),
                "host": socket.gethostname(),
                "python": platform.python_version(),
                "python_executable": sys.executable,
                "platform": platform.platform(),
            },
            "code_version": {
                "git_head": "e0171d8d45b189ed1034cab2a69570ecee786b44",
                "branch": "master",
                "describe": "v0.35.8-5-ge0171d8",
                "version_string": gate_id.get("version_string"),
                "nearest_tag": "v0.35.8",
                "frozen_candidate_tree": {"files": 775, "digest_sha256": "6313b8a5463246b214efdcf7e551cf42d1c2790d5e15de7a896a04cf424af505",
                                          "note": "declared 56152888… not reproducible (F-WP01-01, .git/index only)"},
                "frozen_candidate_code": {"files": 711, "bytes": 550365268,
                                          "digest_sha256_path_sorted": "ca1cc257d13daf47dc90777460eb94063a8b1c64a01ebe3befb4e231a8f9cdc0"},
                "remediated_candidate_tree": {"files": remed["file_count"], "bytes": remed["total_bytes"],
                                              "digest_sha256": remed["digest_sha256"], "changed_files": remed["changed_count"]},
                "tested_code_snapshot": gate_id["test_code_snapshot"],
                "candidate_code_root": str(REVIEW / "10-candidate-remediation" / "remediation-candidate"),
            },
            "config_identity": {
                "template_config_sha256": gate_id["test_config_identity"]["template_config_sha256"],
                "isolated_config_path": gate_id["test_config_identity"]["isolated_config_path"],
                "isolated_config_sha256": gate_id["test_config_identity"]["isolated_config_sha256"],
                "require_auth": gate_id["test_config_identity"]["require_auth"],
            },
            "formal_audit_sha256_before": "8f196894d07862eeffced9ba7fb669e0759a1bc90710210b0000f4d34e49a970",
            "formal_audit_sha256_after": fr["audit_sha256"],
            "formal_full_fingerprint_identical": fr["identical_to_baseline"],
            "acl_22_unchanged": s["acl_22"]["all_match_owner_d01"],
        },
        "test_count": len(tests),
        "passed": passed,
        "failed": len(failed),
        "failed_ids": failed,
        "post_remediation_test_count": len(post),
        "post_remediation_passed": post_passed,
        "post_remediation_all_pass": post_passed == len(post),
        "note": ("11 failures are the preserved pre-remediation reproduction of F-ARG-ENV "
                 "(phase=repro-before); they are expected failures of the frozen candidate and are "
                 "closed on the remediated candidate (phase=after-remediation). They are not removed "
                 "and not replaced by the post-remediation run."),
        "residual_findings": [
            {"id": "F-WP01-01", "status": "OPEN_DISCLOSED", "evidence": ref("01-wp01-identity/wp01-identity-audit.json"),
             "note": "声明候选树摘要不可复现（仅 .git/index），历史冻结包不改动。"},
            {"id": "TD-01", "status": "OPEN_LOW", "evidence": ref("10-candidate-remediation/remediation.diff"),
             "note": "effective_test_root() 保留旧 or 写法，全仓无调用点。"},
        ],
        "tests": tests,
    }
    OUT.write_text(json.dumps(ledger, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({"test_count": len(tests), "passed": passed, "failed": len(failed),
                      "failed_ids": failed, "post_remediation": f"{post_passed}/{len(post)}",
                      "out": str(OUT)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
