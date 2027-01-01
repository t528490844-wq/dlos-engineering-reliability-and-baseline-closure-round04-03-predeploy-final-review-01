# 12 · 复现运行指南

生成时间（UTC）：2027-01-01T11:42Z

本指南说明如何在本机重新执行本轮复审的每一步。所有脚本都硬编码了本机路径（`C:\Users\SHAONVDEMENG\Desktop\...`、`E:\Jarvis`、`E:\DLOS-PREDEPLOY-*`），换机器需先改路径常量。

## 0. 环境前提

- Windows 11（`DESKTOP-CU7QI36`），Python 3.13.14（`python -X utf8 -B`），`E:\0\pydeps`（`JARVIS_DEPS`）。
- 输入包（只读）：`C:\Users\SHAONVDEMENG\Desktop\DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-POST-CORRECTION-01-CLOSURE`
- 复审目录：`C:\Users\SHAONVDEMENG\Desktop\DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-PREDEPLOY-FINAL-REVIEW-01`（下文 `REVIEW`）
- 正式现场（只读）：`C:\Users\SHAONVDEMENG\Desktop\Jarvis`（源码仓库）、`E:\Jarvis`（数据/运行根）
- 只读测试根（约 4.8 GB）：`E:\DLOS-PREDEPLOY-REVIEW-TEST`；F-ARG-ENV 根：`E:\DLOS-PREDEPLOY-FARG`
- 若重跑：测试根脚本会先精确清理并重建 `E:\DLOS-PREDEPLOY-REVIEW-TEST`；F-ARG-ENV 矩阵会重建 `E:\DLOS-PREDEPLOY-FARG`。**不要**在正式目录运行任何脚本。

以下命令均在 `REVIEW` 目录下、Git Bash 中执行，输出重定向到 `09-logs/`（日志名与现有文件一致）。

## 1. WP00 输入冻结与一致性核验

```bash
python -X utf8 -B 00-input-frozen/freeze_and_verify_input.py > 09-logs/wp00-freeze.out 2> 09-logs/wp00-freeze.err
```

- 只读扫描输入包：校验 `11-archive/MANIFEST.json`（869 文件）、`SHA256SUMS.txt`（870 行）、ZIP SHA/字节/成员/CRC。
- 输出：`00-input-frozen/input-freeze.json`。期望 `status=PASS`、`findings=[]`。

## 2. WP01 候选代码独立身份审计

```bash
python -X utf8 -B 01-wp01-identity/wp01_identity_audit.py > 09-logs/wp01-identity.out 2> 09-logs/wp01-identity.err
```

- 对冻结候选（775 文件）逐文件哈希、与 `input-manifest.json` 和源目录对账、`git --no-optional-locks` 读取 HEAD/branch/tag/diff、与正式现场逐文件语义比较、核验 10 个登记文件。
- 输出：`wp01-identity-audit.json`（期望 `PASS_WITH_FINDINGS`、`findings=[F-WP01-01]`）、`wp01-candidate-hash-inventory.txt`（775 行）。
- 注意：必须使用 `--no-optional-locks`，否则 git 会刷新被审计仓库的 `.git/index`。

## 3. WP02 整改（新独立候选目录）

1. 复制冻结候选（去掉 `.git`）到 `10-candidate-remediation/remediation-candidate/`，逐文件 SHA 断言；生成 `pre-remediation-manifest.json`。
2. 在 `remediation-candidate/` 内对 7 个文件应用整改（`remediation.diff`）：`jarvis/isolation.py`、`jarvis/config.py`、`jarvis/entry.py`、`app.py`、`core_main.py`、`inference_main.py`、`jarvis/supervisor.py`。
3. 重建整改清单：

```bash
python -X utf8 -B 10-candidate-remediation/build_remediation_manifest.py > 09-logs/wp02-remediation-manifest.out 2> 09-logs/wp02-remediation-manifest.err
```

- 输出：`remediation-manifest.json`（期望 711 文件 / 550,368,544 B / `69c9ce5a…` / `changed_count=7`）。

## 4. WP02 F-ARG-ENV 复现与验证

整改前（冻结候选对照）：

```bash
python -X utf8 -B 02-wp02-farg-env/farg_matrix.py \
  --code-root "C:/Users/SHAONVDEMENG/Desktop/DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-POST-CORRECTION-01-CLOSURE/03-remediation-validation/candidate-code" \
  --out 02-wp02-farg-env/farg-repro-before.json --label before-remediation \
  > 09-logs/wp02-farg-repro.out 2> 09-logs/wp02-farg-repro.err
```

期望 `passed=24/35`、`failed_ids=[P05,P06,P07,P12,E01,E02,E03,E04,E08,E09,E10]`（失败记录保留，不覆盖）。

整改后（整改候选）：

```bash
python -X utf8 -B 02-wp02-farg-env/farg_matrix.py \
  --code-root 10-candidate-remediation/remediation-candidate \
  --out 02-wp02-farg-env/farg-verify-after.json --label after-remediation \
  > 09-logs/wp02-farg-verify.out 2> 09-logs/wp02-farg-verify.err
```

期望 `passed=35/35`。

ACL 不可访问测试根（脚本自建 `E:\DLOS-PREDEPLOY-FARG-NOPERM\locked` 并 `icacls /deny`，结束后恢复并删除）：

```bash
python -X utf8 -B 02-wp02-farg-env/farg_inaccessible_test.py \
  10-candidate-remediation/remediation-candidate \
  02-wp02-farg-env/farg-inaccessible-after.json \
  > 09-logs/wp02-farg-inaccessible.out 2> 09-logs/wp02-farg-inaccessible.err
```

期望 `total=4, passed=4`。

## 5. WP03 部署候选范围与依赖审计

```bash
python -X utf8 -B 03-wp03-scope/wp03_scope_audit.py > 09-logs/wp03-scope.out 2> 09-logs/wp03-scope.err
```

- 输出：`wp03-scope-audit.json`（`status=PASS`）、`wp03-deployment-files.json`、`wp03-dependency-graph.md`。
- 比较口径：候选/现场用 LF 归一化语义比较；`jarvis` 顶层裸 import 视为本地模块；`third_party=[]`。

## 6. WP04 独立测试根与回归

```bash
python -X utf8 -B 04-wp04-regression/make_test_root.py > 09-logs/wp04-testroot.out 2> 09-logs/wp04-testroot.err
```

期望：`test-root-manifest.json` 23 文件 / 5,092,385,915 B / `all_ok=true`。

完整门禁（真实模型；环境：`JARVIS_TEST_ROOT=E:\DLOS-PREDEPLOY-REVIEW-TEST`、`JARVIS_HEADLESS=1`、`JARVIS_NO_BALL=1`、`PYTHONDONTWRITEBYTECODE=1`、`JARVIS_DEPS=E:\0\pydeps`；工作目录为整改候选）：

```bash
JARVIS_TEST_ROOT="E:/DLOS-PREDEPLOY-REVIEW-TEST" JARVIS_HEADLESS=1 JARVIS_NO_BALL=1 \
PYTHONDONTWRITEBYTECODE=1 JARVIS_DEPS="E:/0/pydeps" \
JARVIS_GATE_IDENTITY_OUT="C:/Users/SHAONVDEMENG/Desktop/DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-PREDEPLOY-FINAL-REVIEW-01/04-wp04-regression/gate-identity.json" \
python -X utf8 -B .uishot/gate_on_verify.py > 09-logs/wp04-gate.log 2>&1
```

（在 `10-candidate-remediation/remediation-candidate` 下运行；门禁通过环境变量 `JARVIS_GATE_IDENTITY_OUT` 把工程身份写出到 `04-wp04-regression/gate-identity.json`，不改候选树；候选树保持 711 文件 / `69c9ce5a…`。）期望 `通过 14 / 14`、`end_snapshot_match=true`、`test_code_snapshot` = 145 文件 `05528ff1…`。

全部启动入口：

```bash
python -X utf8 -B 04-wp04-regression/entry_start_tests.py > 09-logs/wp04-entry-start.out 2> 09-logs/wp04-entry-start.err
```

期望 `total=6, passed=6`；每个入口等待正向标记后由 harness 用 `taskkill /F /T` 终止进程树，并断言候选目录与正式目录未变、8765/8766 无残留。

## 7. WP06 回滚包、演练与覆盖审计

```bash
python -X utf8 -B 06-wp06-rollback/build_rollback_package.py > 09-logs/wp06-build.out 2>&1
python -X utf8 -B 06-wp06-rollback/drill_rollback.py > 09-logs/wp06-drill.out 2> 09-logs/wp06-drill.err
python -X utf8 -B 06-wp06-rollback/wp06_rollback_audit.py > 09-logs/wp06-audit.out 2>&1
```

- `build_rollback_package.py`：生成 `candidate-files/`（10 个整改后文件）、`pre-deploy-backup/`（9 个现场原件）、`backup-manifest.json`。
- `drill_rollback.py`：在 `E:\DLOS-PREDEPLOY-REVIEW-ROLLBACK-SITE` 构建 82 文件模拟现场 → 基线 → 部署 → 功能验证 → 篡改/版本不匹配 → 恢复 → 回滚 → 基线比对 → 清理；期望 `all_ok=True`。
- `wp06_rollback_audit.py`：复核旧 POST 脚本登记表过期（7 文件哈希变化）、输出未覆盖清单与 `rollback-coverage-audit.json`。

## 8. WP05 正式现场保护核验（只读，最后执行）

```bash
python -X utf8 -B 05-wp05-site-protection/verify_site_protection.py > 09-logs/wp05-site-protection.out 2> 09-logs/wp05-site-protection.err
```

期望 `status=PASS`、`findings=[]`。该脚本全程只读（不写 ACL、不动进程/快捷方式/正式目录）。

## 9. WP07 证据与归档

```bash
python -X utf8 -B 08-evidence/build_test_ledger.py > 09-logs/build-test-ledger.out 2>&1
python -X utf8 -B 08-evidence/build_evidence_index.py > 09-logs/build-evidence-index.out 2>&1
python -X utf8 -B 08-evidence/tools/build_archive.py > 09-logs/build-archive.out 2>&1
```

- `build_test_ledger.py` → `08-evidence/test-execution-ledger.json`
- `build_evidence_index.py` → `08-evidence/INDEX.json`
- `build_archive.py` → `11-archive/MANIFEST.json`、`SHA256SUMS.txt`、完整 ZIP、`.zip.sha256.json`，解压复验 → `08-evidence/archive-verification.json`

## 10. 复现时的注意事项

1. **不得**在 `C:\Users\SHAONVDEMENG\Desktop\Jarvis` 或 `E:\Jarvis` 内运行候选代码/测试脚本；正式根只作为被拒绝的输入或只读来源。
2. 脚本运行前先确认无残留 `python`/`llama-server` 进程占用 8765/8766（`netstat -ano | findstr :8765`）。
3. 门禁/入口测试耗时有真实模型加载（约 40 s/入口），超时与端口已在脚本内处理；不要并发启动多个入口测试。
4. 任何正式目录变化都应立即停止并报告，不得自行恢复。
5. 若仅复核证据而不重跑：直接校验 `11-archive/SHA256SUMS.txt` 与 `11-archive/MANIFEST.json`，再对照 `08-evidence/INDEX.json` 与 `test-execution-ledger.json`。
