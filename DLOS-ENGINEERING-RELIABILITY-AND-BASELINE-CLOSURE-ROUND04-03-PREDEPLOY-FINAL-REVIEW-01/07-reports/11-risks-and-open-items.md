# 10 · 风险与未决事项

生成时间（UTC）：2027-01-01T11:42Z ｜ 范围：本轮复审 + 有限整改后的候选（`69c9ce5a…`，711 文件）
说明：本节区分"已由本轮证据关闭"与"仍需 GPT 复审 / Owner 裁定 / 后续授权处理"的事项；未关闭事项不得在后续报告中写成 PASS。

## 1. 发现与缺陷台账

| ID | 严重度 | 状态 | 说明 | 证据 |
|---|---|---|---|---|
| F-ARG-ENV | HIGH（安全边界歧义） | **整改后已关闭于新候选**（待 GPT 代码级复审确认） | 显式 `--test-root` 与 `JARVIS_TEST_ROOT`（及 config `[isolation].test_root`）矛盾时旧实现按"显式优先"静默启动；显式空值 `""` 被 `or` 当作未给出，可回退 env 甚至落入生产模式；非法 env 被合法参数掩盖。整改后矛盾/空值/非法一律拒绝并给出明确错误。 | 整改前 24/35（11 失败）`farg-repro-before.json`；整改后 35/35 `farg-verify-after.json`；不可访问 4/4 `farg-inaccessible-after.json`；diff `remediation.diff` |
| F-WP01-01 | LOW-MEDIUM | **未修复（历史冻结包禁止改动）**；已披露 | 输入包声明的候选树摘要 `56152888…` 不可从冻结副本复现，实测 `6313b8a5…`；差异仅 `.git/index`（77,261 B，Git 索引 stat 缓存），774/775 个文件（含全部源码）与 `input-manifest.json` 及源目录逐字节一致。 | `01-wp01-identity/wp01-identity-audit.json`、`wp01-candidate-hash-inventory.txt` |
| TD-01 | LOW（技术债） | 未改（最小整改） | `jarvis/isolation.py::effective_test_root()` 仍保留旧 `or` 短路写法，但全仓无调用点（仅定义），不参与任何启动路径。 | `remediation.diff`、WP03 依赖图 |
| OBS-01 | INFO | 已披露 | 本轮测试工具自身首次搭建时的失败（门禁缓冲、入口测试参数/端口占用、WP03 首跑 CRLF/import 比较口径、WP01 首跑树摘要不一致）已在重跑前修正；其失败输出未单独另存（被同路径重跑覆盖）。不属候选缺陷，不计入通过率。 | 07、08 号报告 |

## 2. 候选代码层面的残余风险

1. **整改增量未经独立代码复审**：7 个文件的 265 行 diff 目前只经开发自测 + 独立回归脚本验证；尚未经 GPT 独立代码级复审。这是当前结论为 `READY_WITH_LIMITATIONS` 而非 `READY_FOR_OWNER_DEPLOYMENT_REVIEW` 的首要原因。
2. **单来源测试模式是既有设计**：只存在 `JARVIS_TEST_ROOT` 或只存在 `[isolation].test_root`（或只给 `--test-root`）时激活测试模式并**不**报错；只有两个及以上来源同时存在且规范化后不同才拒绝。若 Owner 希望"生产模式下出现任一测试根来源即拒绝"，属于策略变更，需另行裁定与授权。
3. **规范化比较的边界**：冲突比较基于 `normalize()`（`Path.resolve(strict=False)`）。两个写法不同但指向同一目录（相对/绝对、大小写、`..`）视为相同、允许；junction/symlink 写法会先被判为同一目标，再由重解析点检查拒绝（P17/P18 已验证）。
4. **目录固定的理论 TOCTOU 窗口**：`DirectoryGuard` 在进程生命周期内以无 `FILE_SHARE_DELETE` 句柄固定目录并按 `(st_dev, st_ino)` 复核，但目录链上段与预检/首次写入之间仍存在理论竞态窗口（未发现可利用路径，也未做形式化证明）。
5. **ACL 语义**：22 项 Deny ACL 仍为 Owner D-01 临时状态；所有者/管理员可修改 DACL，特权剥离（`SeBackup/SeRestore/SeTakeOwnership`）不改变 ACL 语义，只降低本进程令牌能力。
6. **`launch.pyw` 的本机探测**：新增 5 处 `urllib` 调用均指向 `http://127.0.0.1:8765/api/auth/status`（PORT 固定 8765），无外部网络；但仍属新增网络行为，需复审确认可接受。
7. **未做跨机器复现**：所有测试在同一台 Windows 主机（`DESKTOP-CU7QI36`，Python 3.13.14）完成；未验证其他 Windows 版本/文件系统/权限配置。
8. **未做 8 小时稳定性与 L4/ComfyUI/自学习**：按任务书禁止，未启动。

## 3. 现场与部署层面的未决事项

1. **正式现场仍运行旧版本**：`C:\Users\SHAONVDEMENG\Desktop\Jarvis` 仍是未修复版本（`launch.pyw` 等 9 个既有文件为旧哈希，`jarvis/isolation.py` 不存在）；现场 **AUTH-07 未关闭**。本轮未部署。
2. **未在正式现场验证整改后候选**：所有启动/门禁/回滚验证都在独立复制测试根或模拟现场完成；真实部署切换、首个启动 smoke、运行中进程切换与中断恢复均未演练。
3. **回滚覆盖有限**：仅 10 文件演练范围可逆；运行状态、数据目录、ACL、快捷方式、`config.toml`、其余 701 文件、中断恢复、首次启动运行时数据不在覆盖范围（详见 10 号报告）。
4. **旧回滚脚本已过期**：输入包 `07-rollback/apply_registered.py` 登记表硬编码 POST 候选哈希，整改后 7 文件哈希变化，不能直接使用；正式部署前必须基于最终候选重建登记表与备份。
5. **部署前置步骤未执行**：停止正式服务并确认 8765 空闲、部署前正式源码只读全量指纹归档、部署后 smoke 验证与回滚触发条件，均须在 Owner 授权后由部署执行方完成。
6. **`CORRECTION-01` 整体状态**：按 Owner D-03 保持 `PARTIAL`，不因本任务自动改写。

## 4. 仍需 Owner 明确接受的风险

1. 接受"整改后 7 文件增量先由 GPT 复审、再决定是否进入部署审查"的流程（本轮不授予部署权限）。
2. 接受 F-WP01-01：输入包聚合树摘要不可复现（仅 `.git/index`），以逐文件哈希清单 `wp01-candidate-hash-inventory.txt` 为实际身份依据。
3. 接受 22 项 ACL 继续按 D-01 临时保留，不在本轮恢复、不永久化、不扩大。
4. 接受"单来源测试模式激活"的既有设计与"多来源矛盾拒绝"的新行为并存。
5. 接受回滚保障仅限 10 文件演练范围，真实切换与中断恢复需在部署方案中另行设计演练。
6. 接受未做跨机器复现、8 小时稳定性、L4/ComfyUI/自学习、正式现场整改后验证。
7. 接受部署后首次启动的运行时数据变化（数据库/审计/日志）不在回滚范围。

## 5. 临时目录与清理状态

| 路径 | 状态 | 说明 |
|---|---|---|
| `E:\DLOS-PREDEPLOY-REVIEW-TEST` | 保留（约 4.8 GB，23 文件） | 独立复制测试根，非正式目录；保留供 GPT 复审复测，Owner 确认后可删除 |
| `E:\DLOS-PREDEPLOY-FARG` | 保留（约 263 KB） | F-ARG-ENV 矩阵根（rootA/rootB/rootJ） |
| `E:\DLOS-PREDEPLOY-FARG-NOPERM` | 已清理 | ACL 拒绝测试目录（icacls 恢复后 rmtree） |
| `E:\DLOS-PREDEPLOY-REVIEW-ROLLBACK-SITE` 及冲突目录 A/B | 已清理 | 回滚演练模拟现场 |
| `E:\DLOS-POSTCORR01-TEST` | 保留（上一轮遗留） | 上一轮独立测试根，非本轮创建，未动 |

未清理任何正式目录；未删除任何输入包/历史冻结包/开发活跃工作区文件。

## 6. 未决问题（需 GPT 复审或 Owner 裁定）

- **OD-01**：是否接受整改方案（新增 `test_root_conflicts()` + `--test-root` 默认 `None` + 冲突时强制 `mode=test/boundary_check=REJECTED`），或要求其他明确策略（如只允许单一来源）。
- **OD-02**：是否要求同步清理技术债 TD-01（`effective_test_root()`），以及是否将"单来源测试模式"改为生产模式拒绝。
- **OD-03**：F-WP01-01 的处置（接受披露 / 要求重新封包输入基线——但不得由本轮回改历史包）。
- **OD-04**：是否授权按 12 号报告建议顺序进行正式部署（另行书面授权；本任务书不授予）。
- **OD-05**：临时测试根（约 4.8 GB）何时清理。
