#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""WP06: rollback capability audit — what the 10-file registry covers and what
it does not. Read-only; also inspects the input package's rollback script."""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

REVIEW = Path(__file__).resolve().parent.parent
POST = Path(r"C:\Users\SHAONVDEMENG\Desktop\DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-POST-CORRECTION-01-CLOSURE")
HERE = Path(__file__).resolve().parent
SITE = Path(r"C:\Users\SHAONVDEMENG\Desktop\Jarvis")


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha(p: Path):
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None


def main():
    drill = json.loads((HERE / "rollback-drill.json").read_text(encoding="utf-8"))
    man = json.loads((HERE / "backup-manifest.json").read_text(encoding="utf-8"))
    post_man = json.loads((POST / "07-rollback" / "backup-manifest.json").read_text(encoding="utf-8"))
    post_apply = POST / "07-rollback" / "apply_registered.py"

    rows = man["files"]
    reg = [r["path"] for r in rows]
    old_by_path = {r["path"]: r for r in post_man["files"]}
    stale = []
    for r in rows:
        old = old_by_path.get(r["path"])
        if old and old["candidate_sha256"] != r["candidate_sha256"]:
            stale.append({"path": r["path"], "post_candidate_sha256": old["candidate_sha256"],
                          "remediated_candidate_sha256": r["candidate_sha256"]})

    src = post_apply.read_text(encoding="utf-8")
    audit = {
        "schema": "dlos.prefinalreview.wp06.rollback-audit.v1",
        "generated_utc": utcnow(),
        "drilled_scope": {
            "registered_files": len(reg),
            "replaced_existing": sum(1 for r in rows if r["site_before_exists"]),
            "newly_added": [r["path"] for r in rows if not r["site_before_exists"]],
            "files": reg,
            "drill_all_ok": drill.get("all_ok"),
            "deploy_ok": drill["deploy"]["ok"],
            "mismatch_zero_writes": drill["version_mismatch_stop"]["ok"],
            "rollback_snapshot_equals_baseline": drill["rollback"]["snapshot_equals_baseline"],
        },
        "not_covered_by_drill": [
            "运行中进程状态（未演练：部署/回滚均在无进程运行的模拟现场进行；真实切换需先停止 8765 上的服务）",
            "正式数据目录 E:\\Jarvis（data/models/runtime/browser-profile）：不随候选部署，也不在回滚范围内",
            "22 项 ACL Deny（Owner D-01 临时保留）：不随部署/回滚变更，回滚脚本不触碰 ACL",
            "桌面快捷方式 Jarvis.lnk：不替换、不备份、不回滚",
            "config.toml：字节一致，不部署、不回滚",
            "其余 701 个候选树文件（deliver/docs/tests/tools 等）：不部署",
            "部署/回滚过程中的磁盘写失败、断电等中断场景（脚本逐文件写后校验，失败即停，但不是事务性的：已写入的前序文件需要重新执行对应模式恢复）",
            "Python 字节码缓存（__pycache__）：候选目录部署后首次导入可能生成；回滚不清理（Python 按 mtime/size 自动失效，不影响正确性）",
            "正式环境首次启动后的运行时数据（数据库迁移/审计新增）不在回滚范围",
        ],
        "input_package_script_review": {
            "path": str(post_apply), "sha256": sha(post_apply),
            "target_prefix_required": "DLOS-POSTCORR01-",
            "forbidden_targets": [r"C:\Users\SHAONVDEMENG\Desktop\Jarvis", r"E:\Jarvis"],
            "precheck_all_files_before_write": True,
            "stops_on_version_mismatch": "return 3 before any write",
            "post_write_verification": True,
            "limitation": "登记表硬编码为 POST 包的 10 个候选哈希；整改后 7 个文件哈希变化，旧脚本无法用于整改后候选的部署/回滚，必须重建登记表。",
            "stale_entries_after_remediation": stale,
        },
        "review_side_script": {
            "path": str(HERE / "apply_registered.py"), "sha256": sha(HERE / "apply_registered.py"),
            "target_prefix_required": "DLOS-PREDEPLOY-REVIEW-",
            "note": "仅为本轮演练工具，不是正式部署工具；正式部署脚本须由 Owner 授权后基于最终候选重建登记表。",
        },
        "missing_protections_before_deployment": [
            "停止正式服务并确认 8765 无监听、无 llama-server 残留（部署前置步骤，未执行）",
            "为最终候选重建 10 文件登记表与备份（本轮已产出可审查版本，需 Owner 授权后使用）",
            "部署前对正式源码目录做一次只读全量指纹并归档（部署时执行）",
            "部署后首个启动的 smoke 验证（隔离预检拒绝正式根 / 正常生产启动）与回滚触发条件（见报告）",
        ],
        "conclusion": "10 文件演练范围回滚可逆且精确；范围之外（运行状态、数据目录、ACL、快捷方式、配置）未演练、不声称具备完整回滚保障。",
    }
    (HERE / "rollback-coverage-audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n",
                                                        encoding="utf-8", newline="\n")
    print(json.dumps({"drilled_files": len(reg), "stale_entries": [s["path"] for s in stale],
                      "drill_all_ok": drill.get("all_ok")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
