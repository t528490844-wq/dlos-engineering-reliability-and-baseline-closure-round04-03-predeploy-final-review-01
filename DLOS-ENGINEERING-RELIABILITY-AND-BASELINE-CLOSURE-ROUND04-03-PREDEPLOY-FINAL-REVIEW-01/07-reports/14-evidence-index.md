# 13 · 证据索引

生成时间（UTC）：2027-01-01T11:43Z

完整文件清单与 SHA-256 见：
- `08-evidence/INDEX.json`：本轮全部交付文件（不含 `11-archive/` 与归档校验产物）的路径、字节、SHA-256；`08-evidence/test-execution-ledger.json` 为逐项测试台账。
- `11-archive/MANIFEST.json`：归档清单（`schema=dlos.prefinalreview.manifest.v1`，含 `counts`、`exclusions`、`files`）。
- `11-archive/SHA256SUMS.txt`：MANIFEST 自身 + 全部归档文件逐行哈希（`sha256sum -c` 兼容格式）。
- `11-archive/DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-PREDEPLOY-FINAL-REVIEW-01.zip`：完整 ZIP；其 SHA-256/字节/成员数见同名 `.zip.sha256.json`（外部 sidecar）。
- `08-evidence/archive-verification.json`：ZIP 解压复验（CRC、成员数、解压字节、逐文件 SHA、SHA256SUMS、关键文件逐字节、临时目录清理）。

## 1. 按工作包索引

| WP | 机器证据 | 脚本 | 日志 | 报告 |
|---|---|---|---|---|
| WP00 输入冻结 | `00-input-frozen/input-freeze.json`（`cf957f1c…`，200,430 B） | `00-input-frozen/freeze_and_verify_input.py`（`3760b5e0…`） | `09-logs/wp00-freeze.out/.err` | 03 号 |
| WP01 身份审计 | `01-wp01-identity/wp01-identity-audit.json`（`408b63b4…`）、`wp01-candidate-hash-inventory.txt`（`e9d00155…`，775 行） | `01-wp01-identity/wp01_identity_audit.py` | `09-logs/wp01-identity.out/.err` | 04 号 |
| WP02 F-ARG-ENV | `02-wp02-farg-env/farg-repro-before.json`（`ea911c6b…`）、`farg-verify-after.json`（`048baca5…`）、`farg-inaccessible-after.json`（`457d0ac6…`） | `farg_matrix.py`（`e74b7a6b…`）、`farg_inaccessible_test.py`（`4c4f800f…`） | `09-logs/wp02-farg-repro.out/.err`、`wp02-farg-verify.out/.err`、`wp02-farg-inaccessible.out/.err` | 05、08 号 |
| WP02 整改 | `10-candidate-remediation/remediation-candidate/`（711 文件 / `69c9ce5a…`）、`remediation-manifest.json`（`8cbaf73b…`）、`remediation.diff`（`60dfdc35…`，265 行）、`pre-remediation-manifest.json` | `10-candidate-remediation/build_remediation_manifest.py` | `09-logs/wp02-remediation-manifest.out/.err` | 05 号 |
| WP03 范围与依赖 | `03-wp03-scope/wp03-scope-audit.json`（`e3defb2a…`）、`wp03-deployment-files.json`（`44f1e3db…`）、`wp03-dependency-graph.md`（`d8a69b28…`） | `03-wp03-scope/wp03_scope_audit.py` | `09-logs/wp03-scope.out/.err` | 05 号 |
| WP04 回归 | `04-wp04-regression/test-root-manifest.json`（`c5e7b37b…`）、`gate-identity.json`（`d090a592…`）、`entry-start-tests.json`（`aad47809…`） | `make_test_root.py`、`entry_start_tests.py`；门禁 `.uishot/gate_on_verify.py`（在候选副本运行） | `09-logs/wp04-testroot.out/.err`、`wp04-gate.log`、`wp04-entry-start.out/.err` | 07、08 号 |
| WP04/WP06 回滚演练 | `06-wp06-rollback/rollback-drill.json`（`2f0e44a3…`）、`drill-deploy-report.json`、`drill-mismatch-report.json`、`drill-rollback-report.json`、`backup-manifest.json`（`e99347b9…`） | `build_rollback_package.py`（`10bfa8ed…`）、`apply_registered.py`（`9149be93…`）、`drill_rollback.py`（`cc33e816…`） | `09-logs/wp06-build.out`、`wp06-drill.out/.err` | 07、08、10 号 |
| WP05 现场保护 | `05-wp05-site-protection/site-protection.json`（`51740dc2…`，`PASS`） | `verify_site_protection.py` | `09-logs/wp05-site-protection.out/.err` | 09 号 |
| WP06 回滚覆盖 | `06-wp06-rollback/rollback-coverage-audit.json`（`eaeff48e…`） | `wp06_rollback_audit.py` | `09-logs/wp06-audit.out` | 10 号 |
| WP07 证据/归档 | `08-evidence/test-execution-ledger.json`（128 项：117 通过，11 项整改前失败保留；整改后 93/93）、`progress-log.json`、`INDEX.json`、`archive-verification.json`；`11-archive/MANIFEST.json`、`SHA256SUMS.txt`、ZIP、`.zip.sha256.json` | `08-evidence/build_test_ledger.py`、`build_evidence_index.py`、`tools/build_archive.py` | `09-logs/build-test-ledger.out/.err`、`build-evidence-index.out`、`build-archive.out` | 01、02、11、12、13 号 |

## 2. 逐项测试台账结构（`test-execution-ledger.json`）

| 字段 | 含义 |
|---|---|
| `common_context.run_identity` | 用户名/主机/Python/平台 |
| `common_context.code_version` | Git HEAD/branch/describe/tag、冻结候选树与代码摘要、整改后候选 711 文件 `69c9ce5a…`、门禁 `test_code_snapshot` 145 文件 `05528ff1…` |
| `common_context.config_identity` | 模板/隔离配置 SHA、`require_auth` |
| `common_context.formal_*` | 正式 audit 前后 SHA、全量指纹一致、22 ACL 未变 |
| `tests[]` | 每项：`test_id`、`wp`、`phase`（freeze / identity / repro-before / after-remediation / scope / regression / site-protection / rollback-audit）、`purpose`、`expected`、`actual`、`pass`、`evidence{path,sha256,bytes}`、`detail` |
| `failed_ids` | 11 项 `FARG-BEFORE-*`（整改前真实失败，保留不删） |
| `post_remediation_*` | 整改后阶段测试数/通过数（93/93） |
| `residual_findings` | F-WP01-01（OPEN_DISCLOSED）、TD-01（OPEN_LOW） |

分布：WP00 3 项；WP01 6 项；WP02 整改前 35（24 过 / 11 失败）+ 整改后 35 + 不可访问 4 = 74 项；WP03 6 项；WP04 27 项（测试根 1 + 门禁 14 + 门禁汇总 1 + 入口 6 + 回滚演练 5）；WP05 8 项；WP06 4 项；合计 **128** 项。

## 3. 报告清单（`07-reports/`）

`01-README.md`、`02-executive-summary.md`、`03-input-freeze-and-identity.md`、`04-candidate-identity-audit.md`、`05-candidate-diff.md`、`06-farg-env-repro-and-remediation.md`、`07-independent-regression.md`、`08-negative-test-report.md`、`09-site-protection-report.md`、`10-rollback-coverage-audit.md`、`11-risks-and-open-items.md`、`12-final-deployment-decision-evidence.md`、`13-reproduction-guide.md`、`14-evidence-index.md`（本文件）。

## 4. 快速核验命令

```bash
# 在复审根目录执行（SHA256SUMS.txt 内路径相对复审根目录）
sha256sum -c 11-archive/SHA256SUMS.txt
# 校验 ZIP
sha256sum 11-archive/DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-PREDEPLOY-FINAL-REVIEW-01.zip
python -m zipfile -t 11-archive/DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-PREDEPLOY-FINAL-REVIEW-01.zip
```
