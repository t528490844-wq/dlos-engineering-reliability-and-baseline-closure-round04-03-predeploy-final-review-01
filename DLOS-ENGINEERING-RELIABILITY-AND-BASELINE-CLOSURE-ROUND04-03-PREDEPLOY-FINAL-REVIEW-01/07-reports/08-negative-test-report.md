# 07 · 负面测试报告（WP04）

生成时间（UTC）：2027-01-01T11:42Z
代码：整改后候选 `10-candidate-remediation/remediation-candidate`（711 文件 / `69c9ce5aa3a978877e682f49008569a0739ae702c9e2c48b27701cdcf8dd8d7d`）；整改前对照为冻结候选（`03-remediation-validation/candidate-code`）
证据：`02-wp02-farg-env/farg-repro-before.json`（`ea911c6b…`）、`farg-verify-after.json`（`048baca5…`）、`farg-inaccessible-after.json`（`457d0ac6…`）、`06-wp06-rollback/rollback-drill.json`（`2f0e44a3…`）、`09-logs/wp04-gate.log`、`09-logs/wp04-entry-start.out`

## 0. 失败记录保留声明

- 整改前 35 项矩阵的 **11 项失败原样保留**在 `farg-repro-before.json`（`passed=24`、`failed_ids=[P05,P06,P07,P12,E01,E02,E03,E04,E08,E09,E10]`），未删除、未重算。
- 整改后矩阵为**独立重跑**（新 JSON，不改写前一份），35/35。
- 本轮测试工具自身在首次搭建时出现过失败（门禁日志缓冲、入口测试参数/端口占用、WP03 首跑比较口径、WP01 首跑树摘要不一致），属测试脚本/口径问题，已在重跑前修正；其失败输出未单独另存（被同路径重跑覆盖），在此如实披露，不计入"候选通过率"。
- 未用历史（上一轮 POST-CORRECTION-01）测试结果代替本轮复测；本轮门禁 `test_code_snapshot` 为 145 文件 `05528ff1…`（上轮为 `43addf9f…`），已明确区分。

## 1. F-ARG-ENV 配置矩阵（35 项：20 plan + 15 entry）

测试根：`E:\DLOS-PREDEPLOY-FARG\rootA`、`rootB`、`rootJ`（junction → rootA）；正式根 `E:\Jarvis` 仅作为**被拒绝的输入**出现，未写入。每个用例独立子进程；`plan` 层直接调用 `jarvis.config.plan_config()` 并检查是否产生写入；`entry` 层启动真实入口，限时 14 s 后终止进程树并统计各根写入。

### 1.1 计划层（`plan_config` / `pure_preflight`，20 项）

| ID | 场景 | `--test-root` | `JARVIS_TEST_ROOT` | 期望 | 整改前 | 整改后 |
|---|---|---|---|---|---|---|
| P01 | 两者相同 | rootA | rootA | PASS_TEST_A | PASS_TEST_A | PASS_TEST_A |
| P02 | 仅显式参数 | rootA | — | PASS_TEST_A | PASS_TEST_A | PASS_TEST_A |
| P03 | 仅环境变量 | — | rootA | PASS_TEST_A | PASS_TEST_A | PASS_TEST_A |
| P04 | 两者均无 | — | — | PRODUCTION（零写入） | PRODUCTION | PRODUCTION |
| P05 | 两者不同 | rootA | rootB | REJECT | **PASS_TEST_A（失败）** | REJECT（`test_root_conflict`） |
| P06 | 显式空值 + env 已设 | `""` | rootA | REJECT | **PASS_TEST_A（失败）** | REJECT（`explicit --test-root is empty`） |
| P07 | 显式空值 + env 未设 | `""` | — | REJECT | **PRODUCTION（失败）** | REJECT |
| P08 | 显式=正式根 | `E:\Jarvis` | — | REJECT | REJECT | REJECT（`test_root_equals_prod_root`） |
| P09 | 显式尾随空格 | `…\rootA ` | — | REJECT | REJECT | REJECT（尾随空格） |
| P10 | env 空值 + 显式已设 | rootA | `""` | PASS_TEST_A | PASS_TEST_A | PASS_TEST_A |
| P11 | env=正式根，无显式 | — | `E:\Jarvis` | REJECT | REJECT | REJECT |
| P12 | env=正式根 + 显式合法 | rootA | `E:\Jarvis` | REJECT | **PASS_TEST_A（失败）** | REJECT（`test_root_conflict`） |
| P13 | 显式=正式根 + env 合法 | `E:\Jarvis` | rootA | REJECT | REJECT | REJECT（`test_root_conflict` + 正式根） |
| P14 | 相对 vs 绝对（同一目标） | `rootA` | `E:\…\rootA` | PASS_TEST_A | PASS_TEST_A | PASS_TEST_A |
| P15 | `..` 规范化同一目标 | rootA | `rootB\..\rootA` | PASS_TEST_A | PASS_TEST_A | PASS_TEST_A |
| P16 | 正式数据目录 | `E:\Jarvis\data` | — | REJECT | REJECT | REJECT（`test_root_inside_prod_root`） |
| P17 | junction 与真实目录（不同写法） | rootJ | rootA | REJECT | REJECT | REJECT（`reparse_point_rejected`） |
| P18 | 仅 junction | rootJ | — | REJECT | REJECT | REJECT（`reparse_point_rejected`） |
| P19 | 大小写变体（同一目标） | rootA | `e:\dlos-predeploy-farg\roota` | PASS_TEST_A | PASS_TEST_A | PASS_TEST_A |
| P20 | 仅 config.toml `[isolation].test_root` | — | — | PASS_TEST_A | PASS_TEST_A | PASS_TEST_A |

所有 plan 用例 `writes_during_plan=false`（整改前后一致）。P05/P06/P07/P12 是整改前失败项。

### 1.2 入口层（真实进程，15 项）

| ID | 入口 | 场景 | 期望 | 整改前 | 整改后（退出码） |
|---|---|---|---|---|---|
| E01 | `app.py` | 参数 A + env B（矛盾） | REJECT | **SILENT_START（失败）**：rootA 写入 18 项 | REJECT（4），rootA/rootB 零文件，候选目录无 `logs/` |
| E02 | `core_main.py` | 参数 A + env B | REJECT | **SILENT_START（失败）** | REJECT（4），零写入 |
| E03 | `inference_main.py` | 参数 A + env B | REJECT | **SILENT_START（失败）** | REJECT（4），零写入 |
| E04 | `jarvis.supervisor` | 参数 A + env B | REJECT | **SILENT_START（失败）** | REJECT（4），零写入 |
| E05 | `jarvis.cli` | env=正式根 | REJECT | REJECT（4） | REJECT（4），零写入 |
| E06 | `launch.pyw` | env=正式根 | REJECT | REJECT（4） | REJECT（4），零写入 |
| E07 | `.uishot/gate_on_verify.py` | env=正式根 | REJECT | REJECT（2） | REJECT（2），零写入 |
| E08 | `app.py` | 参数 `""` + env A | REJECT | **SILENT_START（失败）**：rootA 写入 18 项 | REJECT（4），零写入 |
| E09 | `inference_main.py` | 参数 `""` + env A | REJECT | **SILENT_START（失败）** | REJECT（4），零写入 |
| E10 | `jarvis.supervisor` | 参数 `""` + env A | REJECT | **SILENT_START（失败）** | REJECT（4），零写入 |
| E11 | `app.py` | 参数=`E:\Jarvis\data` | REJECT | REJECT（1） | REJECT（4），零写入 |
| E12 | `app.py` | 仅显式参数 rootA | START | START | START（在 rootA 建 18 项，rootB 0，候选目录无 logs） |
| E13 | `app.py` | 仅 env rootA | START | START | START |
| E14 | `inference_main.py` | 仅 env rootA | START | START | START |
| E15 | `core_main.py` | 仅显式参数 rootA | START | START | START |

整改前失败 11 项 = P05、P06、P07、P12 + E01、E02、E03、E04、E08、E09、E10；整改后 **35/35**。
拒绝类用例的观测：退出码 4（gate 为 2）、目标根文件数 0、`code_root_logs_created=false`（预检前不创建日志/缓存/临时文件）。E01 错误文本示例：`[错误] 隔离边界检查失败，拒绝启动：- test_root_conflict: multiple sources disagree (--test-root='…rootA' -> …; JARVIS_TEST_ROOT='…rootB' -> …)`。

## 2. 不可访问测试根（ACL 拒写，4 项）

测试根 `E:\DLOS-PREDEPLOY-FARG-NOPERM\locked` 预先由 `icacls` 拒绝当前用户写/列（Owner D-01 之外的一次性测试目录，非正式目录）；`farg_inaccessible_test.py`（`4c4f800f…`）执行后恢复并清理。结果 `farg-inaccessible-after.json`：**4/4**。

| ID | 场景 | 结果 | 关键观测 |
|---|---|---|---|
| N01 | plan 层 `plan_config(test_root=locked)` | REJECTED | `violations=["test_root: no write permission on existing ancestor E:\\DLOS-PREDEPLOY-FARG-NOPERM\\locked (winerror=5)"]`；零写入 |
| N02 | `app.py --test-root locked` | 退出码 4 | 同上错误；零写入 |
| N03 | `app.py`（env=locked） | 退出码 4 | 同上；零写入 |
| N04 | `app.py --test-root locked` + env=`…\other` | 退出码 4 | 同时报告 `test_root_conflict` 与 `no write permission … (winerror=5)`；两处均零写入 |

## 3. 回滚负面场景（WP04/WP06）

| 场景 | 期望 | 实际 |
|---|---|---|
| 部署到模拟现场 `E:\DLOS-PREDEPLOY-REVIEW-ROLLBACK-SITE` 后，篡改 `app.py` 再执行 deploy | 版本不匹配 → 停止且零写入 | rc=3，`stopped_reason=version_mismatch_no_writes`，前后快照完全相同，篡改内容保留（未被覆盖） |
| 部署后 `launch.pyw` + `JARVIS_TEST_ROOT=E:\Jarvis` | 拒绝启动 | rc=4，输出"隔离预检失败" |
| 部署后 `app.py --test-root A` + env=B | 拒绝启动、两处零写入 | rc=4，输出 `test_root_conflict`，A/B 均 0 文件 |
| 回滚后快照 | 等于部署前基线 | 相等，摘要 `2bf4864fbda3b5af1ecae812714faca6e7c377d386829ac5a5d58e68741c8ab0`；`jarvis/isolation.py` 已精确删除（9 还原 + 1 删除） |
| 模拟现场与冲突目录清理 | 全部不存在 | `simulated_site_cleaned=true` |

## 4. 门禁内负面/隔离断言（`wp04-gate.log`，14/14）

| # | 断言 | 结果 |
|---|---|---|
| 01 | 启动后公开 auth 状态：`require_auth=true`、未解锁、未建档 | ok |
| 02 | 未带会话 `/api/state` → 401 | ok |
| 03 | 伪造会话令牌 `/api/state` → 401 | ok |
| 04 | 未解锁 `POST /api/command` → 401 且不执行 | ok |
| 05 | 未解锁 WebSocket `/ws` 升级 → 401 | ok |
| 06 | 首次建档 `/api/auth/setup` → 建档并返回会话（password） | ok |
| 07 | 带会话 `/api/state` → 200，`require_auth=true`、`unlocked=true` | ok |
| 08 | 带会话 WebSocket 升级 → 101 | ok |
| 09 | 解锁后真实链路：列桌面（规则命中，report verified） | ok |
| 10 | 解锁后记忆写入：`/api/facts` 可见 | ok |
| 11 | 确认路径：移动文件 → need_confirm → 拒绝 → denied + 审计 3 条 | ok |
| 12 | 锁定 `/api/auth/lock` → 旧会话立即 401 | ok |
| 13 | 错误密码解锁被拒（`bad_password`，不返回会话） | ok |
| 14 | 正确密码重新解锁 → 新会话可访问 `/api/state` | ok |

隔离性：门禁全部数据写在 `E:\DLOS-PREDEPLOY-REVIEW-TEST`（隔离配置位于 `…\tmp\jarvis-gateon-45460-43b54e3d\config.toml`，测试后已清理）；`end_snapshot_match=true`（代码快照前后一致）。

## 5. 结论

- 负面场景覆盖任务书 WP04 要求的全部类别：配置矛盾/空值/非法/不可访问、路径规范化与 junction 绕过、正式目录误指定、全部入口拒绝与正常启动、AUTH-01/02 未授权拒绝、回滚版本不匹配、回滚哈希一致、失败后停止与清理。
- 整改前失败 11 项 + 不可访问 0/4（整改前未单列，整改后 4/4）是真实缺陷证据，已完整保留；整改后同一矩阵 35/35、不可访问 4/4，结论只针对**整改后候选**。
