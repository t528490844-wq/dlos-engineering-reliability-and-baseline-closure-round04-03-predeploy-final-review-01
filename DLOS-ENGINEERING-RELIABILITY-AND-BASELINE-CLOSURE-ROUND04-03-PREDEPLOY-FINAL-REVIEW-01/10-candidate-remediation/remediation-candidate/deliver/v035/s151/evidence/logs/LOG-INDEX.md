# 日志索引（logs/）

## 最终版本 v0.35.8（最终 commit = tag `v0.35.8` 指向的提交；`git rev-parse v0.35.8`）下重跑

| 文件 | 命令 | 结果 |
| --- | --- | --- |
| final-fast-20261219.log | `python tests/run_all.py` | FAST 28 文件全部通过，EXIT=0（含 test_reserve 37/37） |
| final-all-20261219.log | `python tests/run_all.py --all` | 29 文件全部通过，EXIT=0；E2E 19/19 |
| final-e2e-20261219.log | `python tests/test_e2e.py` | E2E 单跑 19/19，隔离配置/ready=True/已清理临时目录（存在=False） |
| final-reserve-20261219.log | `python tests/test_reserve.py` | 37 / 37 |
| final-l4probe-20261219.txt / .json | `python .uishot/l4_probe.py` | 16 / 16 |
| final-gate-on-20261219.log | `python .uishot/gate_on_verify.py` | require_auth=true 正式门禁 14/14（version=0.35.8） |
| final-run-meta.json / final-commit.txt | `python .uishot/run_final_suite.py` | 运行元数据：tag/commit/版本/起止时间/命令/退出码/日志摘要 |

> 每份最终日志头部含 `suite / tag / code_commit / head_at_run / jarvis_version / working_tree_code_diff_vs_tag / started_local / started_utc / command`，尾部含 `finished_local / finished_utc / exit_code / duration_s`。

## 历史日志（仅作过程记录）

| 文件 | 对应代码 | 说明 |
| --- | --- | --- |
| gate-on-20261219-1425.log | 修复前脚本（v0.35.8 工作树） | 门禁失败旧日志：12/14，用例 07/14 `KeyError: 'unlocked'`（脚本字段读取错误，非产品缺陷） |
| gate-on-20261219-1440.log | 修复后脚本、版本号 bump 前 | 门禁中间日志：14/14，`version=0.35.6`；仅作修复过程记录，不作最终证据 |
| run-all-fast-20261219-0548.log | 7a6cc5f / v0.35.7 | FAST 28 文件全过 |
| run-all-all-20261219-0543.log | 7a6cc5f / v0.35.7 | --all 29 文件全过，E2E 19/19 |
| e2e-20261219-0543.log | 7a6cc5f / v0.35.7 | E2E 单跑 19/19 |
| test-reserve-20261219.log | 7a6cc5f / v0.35.7 | test_reserve.py 37/37 |
| l4-probe-20261219.txt / -054203.json | 7a6cc5f / v0.35.7 | L4 探针 16/16 |
| run-all-all-20261219-0537.log | 7a6cc5f 前工作副本 | 首版加固中间日志（tmp 残留已修） |
| run-all-all-2205.log / e2e-2213.log / run-all-all-2215.log | 2a51113 之前 | 早期 E2E：陈旧 WS 断言 18/19 → 19/19 |
| run-all-2043.log | 更早基线 | 早期 FAST 日志 |

注：计数以实测为准（20 个计数文件合计 489 项 + 8 个只打印"全部通过"的文件）。
