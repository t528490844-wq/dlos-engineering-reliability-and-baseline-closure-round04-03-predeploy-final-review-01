# 09 · 回滚覆盖审计（WP06）

生成时间（UTC）：2027-01-01T11:42Z
证据：`06-wp06-rollback/rollback-coverage-audit.json`（`eaeff48e…`）、`rollback-drill.json`（`2f0e44a3…`）、`backup-manifest.json`（`e99347b9…`）、`drill-deploy-report.json`、`drill-mismatch-report.json`、`drill-rollback-report.json`
脚本：`build_rollback_package.py`（`10bfa8ed…`）、`apply_registered.py`（`9149be93…`，目标前缀限制 `DLOS-PREDEPLOY-REVIEW-`）、`drill_rollback.py`（`cc33e816…`）、`wp06_rollback_audit.py`

## 1. 本轮已实际演练的范围：10 个文件

| 文件 | 现场部署前 | 候选（整改后） | 回滚动作 |
|---|---|---|---|
| `.uishot/gate_on_verify.py` | 存在 `6330fcec…` | `85713b83…` | 还原备份 |
| `app.py` | 存在 `a3f40a2b…` | `1a70e919…` | 还原备份 |
| `core_main.py` | 存在 `4645a7d4…` | `c760ff4d…` | 还原备份 |
| `inference_main.py` | 存在 `2b343345…` | `7b8fa616…` | 还原备份 |
| `jarvis/cli.py` | 存在 `dd6113e4…` | `3fce2b68…` | 还原备份 |
| `jarvis/config.py` | 存在 `6da0e27d…` | `93980592…` | 还原备份 |
| `jarvis/entry.py` | 存在 `4d237e52…` | `26c569c4…` | 还原备份 |
| `jarvis/isolation.py` | **不存在（新增）** | `5f33ef4b…` | 精确删除（`DeleteFileW`） |
| `jarvis/supervisor.py` | 存在 `4c1fcdc8…` | `eeb9c4a3…` | 还原备份 |
| `launch.pyw` | 存在 `13802eba…` | `ca371802…` | 还原备份 |

演练（模拟现场 `E:\DLOS-PREDEPLOY-REVIEW-ROLLBACK-SITE`，无运行进程；正式现场仅只读轻量复核）：

| 步骤 | 结果 |
|---|---|
| 基线快照（82 文件，正式现场只读复制的最小可运行骨架 + 9 个备份原件） | 摘要 `2bf4864fbda3b5af1ecae812714faca6e7c377d386829ac5a5d58e68741c8ab0` |
| 部署 10 个登记文件 | rc=0，10/10 哈希匹配，未登记文件零变化（`unregistered_changed=[]`） |
| 部署后功能验证 | `launch.pyw` + env=正式根 → rc=4 且提示隔离预检失败；`app.py` 参数/环境矛盾 → rc=4、输出 `test_root_conflict`、A/B 零写入；`isolation_module_from_target=true` |
| 版本不匹配（篡改 `app.py` 后再部署） | rc=3，`version_mismatch_no_writes`，快照与篡改前完全相同（零写入） |
| 回滚 | rc=0，10/10 恢复（9 还原 + 新增文件精确删除），回滚后摘要 = 基线摘要 |
| 清理 | 模拟现场与冲突目录全部删除（`simulated_site_cleaned=true`），正式现场 `formal_untouched=true` |

**结论**：10 文件演练范围内回滚精确可逆；版本识别、失败停止、零写入保护均有效。

## 2. 本轮候选代码涉及的其他文件（不在部署范围，也不在回滚范围）

- 整改后候选树 711 文件（550,368,544 B）。除上述 10 个部署登记文件外，其余 **701 个文件**（`deliver/`、`docs/`、`tests/`、`tools/`、`jarvis/` 其余模块、`q12/` 等）不部署、不备份、不回滚。
- 候选与现场语义差异恰好 10 个文件；`config.toml` 字节一致（`b1cddce6…`），不部署、不回滚。
- 未触碰的禁止范围：`jarvis/server/`、`jarvis/security/`、`jarvis/ui/`、`jarvis/net.py`、`jarvis/contracts.py`、`data/`、`models/`、`runtime/`。

## 3. 未被回滚演练覆盖的运行状态、配置和数据（明确列出，不声称有保障）

1. **运行中进程状态**：部署/回滚均在无进程的模拟现场进行；真实切换需先停止 8765 上的服务并确认无 `llama-server` 残留，中断后的进程恢复未演练。
2. **正式数据目录 `E:\Jarvis`**（`data/`、`models/`、`runtime/`、`browser-profile/` 等 1,511 文件 / 9,465,126,632 B）：不随候选部署，也不在回滚范围。
3. **22 项 ACL Deny（Owner D-01 临时保留）**：不随部署/回滚变更，回滚脚本不触碰 ACL。
4. **桌面快捷方式 `Jarvis.lnk`**：不替换、不备份、不回滚。
5. **`config.toml`**：字节一致，不部署、不回滚。
6. **其余 701 个候选树文件**：不部署。
7. **磁盘写失败 / 断电等中断场景**：脚本逐文件写入并校验、失败即停，但**不是事务性的**——已写入的前序文件需重新执行对应模式恢复。
8. **Python 字节码缓存（`__pycache__`）**：部署后首次导入可能生成；回滚不清理（Python 按 mtime/size 自动失效，不影响正确性）。
9. **正式环境首次启动后的运行时数据**（数据库迁移、审计新增、日志等）不在回滚范围。

## 4. 输入包回滚脚本复核（旧脚本不能直接用于整改后候选）

- 输入包 `07-rollback/apply_registered.py`（`2759a3bb…`）：
  - 目标路径强制前缀 `DLOS-POSTCORR01-`，显式禁止 `C:\Users\SHAONVDEMENG\Desktop\Jarvis` 与 `E:\Jarvis`；
  - 写入前预检全部文件、版本不匹配返回 3 且零写入、写后校验；
  - **限制**：登记表硬编码 POST 包的 10 个候选哈希。整改后 7 个文件哈希已变化（`app.py`、`core_main.py`、`inference_main.py`、`jarvis/config.py`、`jarvis/entry.py`、`jarvis/isolation.py`、`jarvis/supervisor.py`），旧脚本无法用于整改后候选的部署/回滚，**必须重建登记表**。
- 本轮复审侧 `06-wp06-rollback/apply_registered.py`（`9149be93…`）是演练工具（目标前缀 `DLOS-PREDEPLOY-REVIEW-`），**不是正式部署工具**；正式部署脚本须由 Owner 授权后基于最终候选重建登记表与备份。

## 5. 部署前仍缺少的保护措施

1. 停止正式服务并确认 8765 无监听、无 `llama-server` 残留（部署前置步骤，本轮未执行）。
2. 为最终候选重建 10 文件登记表与备份（本轮已产出可审查版本，需 Owner 授权后使用）。
3. 部署前对正式源码目录做一次只读全量指纹并归档（部署时执行）。
4. 部署后首个启动的 smoke 验证（隔离预检拒绝正式根 / 正常生产启动）与明确的回滚触发条件（见 12 号报告）。

## 6. 结论

**10 文件演练范围内回滚可逆且精确；范围之外（运行状态、数据目录、ACL、快捷方式、配置、中断恢复、首次启动运行时数据）未演练、不声称具备完整回滚保障。** 不得将本轮 10 文件回滚演练扩大解释为全产品部署已获得证明。
