# 11 · 最终部署决策证据（WP07）

生成时间（UTC）：2027-01-01T11:42Z ｜ 执行方：开发 ｜ 独立审查：GPT ｜ 最终裁定：Owner

## 0. 五态结论

**READY_WITH_LIMITATIONS**

- 该结论为**报告级技术结论**：整改后候选在独立回归、负面测试、回滚演练范围内通过，但存在第 9、10 节列明的未解决风险与需 Owner 明确接受的事项；整改后 7 文件增量尚待 GPT 代码级独立复审。
- 本结论**不是** `READY_FOR_OWNER_DEPLOYMENT_REVIEW`，**更不是部署授权**。任务书明确"本任务不授予任何正式部署权限"；本报告不构成部署批准。
- 本轮未部署、未覆盖正式源码、未替换快捷方式、未改 ACL、未重启/切换正式服务、未合并主分支、未打正式 tag、未启动 8 小时稳定性/L4/ComfyUI/自学习、未修改 AUTH-03～08 其他范围、未访问 GLM 工作区。

## 1. 是否发现真实代码缺陷

**是。** 发现 1 个真实代码缺陷 **F-ARG-ENV**（HIGH，测试隔离边界歧义），已在冻结候选上以独立进程复现（35 项矩阵 11 项失败，见 08 号报告）；另发现输入包聚合身份声明不可复现 **F-WP01-01**（LOW-MEDIUM，仅 `.git/index`，不影响任何源码字节）；另有 1 项不参与启动路径的技术债 TD-01。

## 2. F-ARG-ENV 最终结论

**成立，且已在新的独立候选目录完成有限整改并验证关闭（待 GPT 复审确认）。**

- 缺陷：显式 `--test-root` 与 `JARVIS_TEST_ROOT`（及 `config.toml [isolation].test_root`）矛盾时，旧实现以"显式优先"静默启动；显式空值 `""` 被 `or` 当作未给出，可回退 env 甚至进入生产模式；非法环境变量（如指向正式根）被合法参数掩盖。
- 整改原则：**矛盾默认拒绝启动并给出明确错误**，不引入其他优先级策略，不重构启动器。
- 整改后：同一矩阵 **35/35**；ACL 拒写测试根 **4/4**；拒绝类用例退出码 4（gate 为 2）、目标根与候选目录零写入、预检前不创建日志/缓存/临时文件。

## 3. 是否整改、具体修改了哪些文件

**已整改，仅发生在新的独立候选目录** `10-candidate-remediation/remediation-candidate/`（从冻结候选复制的 711 个非 `.git` 文件，复制时逐文件 SHA 断言）。共修改 **7 个文件**（`remediation.diff`，`60dfdc35…`，265 行）：

| 文件 | 修改要点 | 整改后 SHA-256 |
|---|---|---|
| `jarvis/isolation.py` | 新增纯函数 `test_root_conflicts(explicit, env, config)`；`pure_preflight()` 先算冲突，冲突时 `mode=test`、`boundary_check=REJECTED`、`violations` 含冲突详情，报告新增 `test_root_conflicts` 字段；不再用 `or` 掩盖显式空值 | `5f33ef4bfb85586b26901e7c2ce46f6b46e6b88251c4bfb126f51ba398f31958` |
| `jarvis/config.py` | `plan_config()` 读取 env 与 `[isolation].test_root`，调用 `test_root_conflicts`，向 `pure_preflight` 传 `config_test_root`；冲突时强制 `mode=test`、`boundary_check=REJECTED` 并把冲突并入 `violations` | `93980592c0f7b41756b843d86e808e4681a24e78f0a1fe9e6c5bb31bd6e4353d` |
| `jarvis/entry.py` | 导入 `IsolationError, active_guard`；`run(..., test_root: str | None = None)`；`load_config` 捕获 `IsolationError` → 打印 `[错误]` 并返回 4 | `26c569c4e1434495a7446ed7a0de841783316fffd00f3626fd0f3a823c232d4a` |
| `app.py` | `--test-root` 默认值 `""` → `None`（区分"未给出"与"显式空值"） | `1a70e919e905f901043664c0385106702150e0d04f24450721206e1c90fa6659` |
| `core_main.py` | `--test-root` 默认值 `""` → `None` | `c760ff4d023fe6ad46f54027101bdea1d868d90ac524d0afb92bd85f73c9a60b` |
| `inference_main.py` | 导入 `IsolationError`；`--test-root` 默认 `None`；`load_config` 捕获 `IsolationError` → 打印并返回 4；`test_root_active` 兼容 `None` | `7b8fa616024110bb95f664c97a0fc429efd6deba804266c32f2effdd212191b7` |
| `jarvis/supervisor.py` | `--test-root` 默认 `None`；不再自算 `tr = args or env`，改用 `plan_config(root, test_root=args.test_root, ...)`；预检拒绝即返回 4；`tr` 取 `report["test_root"]` 并透传给子进程 | `eeb9c4a36196c4e9c673bae7cf792e46a9cc1db393cc32f7f7736f415be872fc` |

未改：`launch.pyw`、`jarvis/cli.py`、`.uishot/gate_on_verify.py`（只有单一来源，不存在可矛盾的输入）；未触碰生产模式路径、`jarvis/server/`、`jarvis/security/`、`jarvis/ui/`、`jarvis/net.py`、`jarvis/contracts.py`、`config.toml`、`data/`、`models/`、`runtime/`。

## 4. 独立回归结果

| 项 | 结果 | 证据 |
|---|---|---|
| 测试根独立复制（Owner D-02） | 23 文件 / 5,092,385,915 B，逐文件 SHA 一致、`nlink=1`、非同一对象、无重解析点（`all_ok=true`） | `04-wp04-regression/test-root-manifest.json`（`c5e7b37b…`） |
| 完整门禁（真实模型） | **14/14**，`end_snapshot_match=true`，临时目录已清理 | `09-logs/wp04-gate.log`、`gate-identity.json`（`d090a592…`） |
| 全部启动入口 | **6/6**（app、core_main、inference_main、supervisor、launch.pyw、cli）；候选目录与正式目录均未变 | `entry-start-tests.json`（`aad47809…`） |
| F-ARG-ENV 矩阵（整改后） | **35/35** | `farg-verify-after.json`（`048baca5…`） |
| ACL 不可访问测试根 | **4/4** | `farg-inaccessible-after.json`（`457d0ac6…`） |
| 回滚演练 | **all_ok=True**（部署 10/10、版本不匹配 rc=3 零写入、回滚快照等于基线） | `rollback-drill.json`（`2f0e44a3…`） |
| 测试绑定候选精确哈希 | 门禁 `test_code_snapshot` 145 文件 `05528ff1eaeda653edb50131dec40ac3c874b5e1ed0aba947c448271482c2990` = 独立重算整改后候选同值（冻结候选为 `43addf9f…`） | `gate-identity.json`、WP01 重算 |

测试记录均为**本轮复测**，未使用历史结果替代；整改前 11 项失败原样保留（见 08 号报告）。

## 5. 候选代码精确身份

| 对象 | 身份 |
|---|---|
| 输入基线包 | `…POST-CORRECTION-01-CLOSURE`；MANIFEST 869/869、SHA256SUMS 870/870、ZIP `cf07737e6f95a70ec60bc13fa8a5fd332524bdb2dbdc844785c5d40bfa25e6d0`（1,021,499,908 B，871 成员，CRC 全通过） |
| 冻结候选树（775 文件含 `.git`） | 实测树摘要 `6313b8a5463246b214efdcf7e551cf42d1c2790d5e15de7a896a04cf424af505`；声明 `56152888…` 不可复现（仅 `.git/index`，F-WP01-01）；非 `.git` 711 文件 / 550,365,268 B，`ca1cc257…`（Path 排序） |
| Git 身份（冻结候选） | HEAD `e0171d8d45b189ed1034cab2a69570ecee786b44`；branch `master`；describe `v0.35.8-5-ge0171d8`；tag `v0.35.8`≠HEAD；staged 干净；8 个 tracked 语义差异；untracked `jarvis/isolation.py`；ignored `.uishot/gate_on_verify.py` |
| **整改后候选（推荐审查对象）** | `10-candidate-remediation/remediation-candidate`；**711 文件 / 550,368,544 B**；树摘要 **`69c9ce5aa3a978877e682f49008569a0739ae702c9e2c48b27701cdcf8dd8d7d`**（路径字符串升序 `path:sha256` 换行拼接）；`remediation-manifest.json`（`8cbaf73b…`）711/711；冻结对应摘要 `1c743c37…`（同算法） |
| 整改增量 | `remediation.diff`（`60dfdc35…`，265 行，7 文件） |
| 逐文件依据 | `wp01-candidate-hash-inventory.txt`（冻结候选 775 行 `e9d00155…`）、`remediation-manifest.json`（整改后 711 行） |

## 6. 部署文件范围和依赖

**范围恰好 10 个文件**（语义差异；其余 150 个仅 CRLF/LF 行尾不同、551 个逐字节相同不计）：

`.uishot/gate_on_verify.py`、`app.py`、`core_main.py`、`inference_main.py`、`jarvis/cli.py`、`jarvis/config.py`、`jarvis/entry.py`、`jarvis/isolation.py`（新增）、`jarvis/supervisor.py`、`launch.pyw`。

逐文件现场/候选 SHA-256 见 05 号报告第 1 节与 `03-wp03-scope/wp03-deployment-files.json`（`44f1e3db…`）。

- 依赖：import 闭包全部解析到标准库或候选树内 `jarvis` 模块；`third_party=[]`、`unresolved_local=[]`（`wp03-scope-audit.json`，`e3defb2a…`，`status=PASS`）。
- 配置：`config.toml` 现场与候选字节一致（`b1cddce6…`），**不部署、不覆盖**。
- 入口：10 文件中的 6 个入口（app/core_main/inference_main/supervisor/launch/cli）已在独立测试根全部启动通过；`.uishot/gate_on_verify.py` 已由门禁 14/14 验证。
- 隐式依赖/跨目录写入：写锚点 13 处全部落在测试根派生路径或生产 `Paths`（`data/logs/browser-profile/cache/outputs`）；无新增第三方依赖、无外部网络（`launch.pyw` 的 5 处 `urllib` 仅探测 `127.0.0.1:8765` 本机身份）；Win32/ctypes 集中在 `isolation.py` 且测试模式剥离 `SeBackup/SeRestore/SeTakeOwnership` 特权，不新增提权路径。
- 未混入不必要文件：10 个登记文件全部属于批准候选范围、全部存在于候选树。

## 7. 回滚覆盖范围

- **已演练**：10 个登记文件（9 还原 + 1 精确删除），模拟现场基线摘要 `2bf4864f…`，部署 10/10，版本不匹配 rc=3 零写入，回滚后快照 = 基线，模拟现场已清理。
- **不覆盖**（明确列出）：运行中进程状态、正式数据目录 `E:\Jarvis`、22 项 ACL、桌面快捷方式、`config.toml`、其余 701 个候选树文件、磁盘写失败/断电中断恢复、`__pycache__`、首次启动后的运行时数据。
- **部署前仍缺少的保护**：停止正式服务并确认 8765 空闲；为最终候选重建登记表与备份（旧 POST 脚本登记表已过期：7 文件哈希变化）；部署前正式源码只读全量指纹归档；部署后 smoke 与回滚触发条件。
- 结论：仅 10 文件演练范围具备可逆性，不声称完整回滚保障（详见 10 号报告）。

## 8. 正式现场保护证据

`05-wp05-site-protection/site-protection.json`（`51740dc2…`，`status=PASS`，`findings=[]`）：

- 源码仓库 `C:\Users\SHAONVDEMENG\Desktop\Jarvis`：HEAD `e0171d8d…`、branch `master`、tracked/staged diff 0 B、untracked 5,172 且清单 SHA `9d06319e…`，与基线一致。
- 10 个登记文件正式侧哈希与部署前备份一致（checked=10，mismatches=[]）。
- `E:\Jarvis`：1,511 文件 / 9,465,126,632 B，新增/删除/变化 0/0/0，重解析点 0；`data\audit.jsonl` `8f196894…`，142 条未变。
- 22 项 ACL：22/22 DACL SDDL 与 Owner D-01 `expected_after_sddl` 一致，`st_dev/st_ino` 未变；未修改、未恢复、未扩大。
- 桌面快捷方式：2,453 B、`3464bdd2…`、mtime 未变。
- 进程/端口：无引用正式根的进程、无本轮遗留进程、8765 无监听；本轮未重启/切换服务。
- 测试根 `E:\DLOS-PREDEPLOY-REVIEW-TEST`、`E:\DLOS-PREDEPLOY-FARG`、`E:\DLOS-PREDEPLOY-FARG-NOPERM` 均不等于且不在正式目录内/外（`none_equals_or_inside_formal=true`）。

## 9. 未解决风险

1. 整改后 7 文件增量尚未经 GPT 独立代码级复审（当前结论为 `READY_WITH_LIMITATIONS` 的首要原因）。
2. F-WP01-01：输入包聚合树摘要不可复现（仅 `.git/index`）；以逐文件哈希清单为实际身份依据。
3. 单来源测试模式激活为既有设计；生产模式下出现任一测试根来源是否应拒绝，属策略问题未裁定。
4. 目录固定存在理论 TOCTOU 残余窗口；未做形式化证明。
5. 22 项 ACL 为 D-01 临时状态（所有者/管理员可改 DACL；特权剥离不改变 ACL 语义）。
6. 回滚仅 10 文件演练范围；真实切换、运行中进程、中断恢复未演练。
7. 未做跨机器复现、未做 8 小时稳定性、未在正式现场验证整改后候选（现场仍运行旧 `launch.pyw`，AUTH-07 现场未关闭）。
8. 部署后首次启动的运行时数据（数据库/审计/日志）不在回滚范围。
9. 旧回滚脚本登记表过期，部署前必须重建。
10. 技术债 TD-01：`effective_test_root()` 旧写法无调用点。

## 10. 仍需 Owner 明确接受的风险

1. 接受以 `READY_WITH_LIMITATIONS` 进入"GPT 复审 → Owner 裁定"流程，而非直接进入部署。
2. 接受 F-WP01-01 的披露处置（不改历史冻结包，以逐文件清单为身份依据）。
3. 接受 22 项 ACL 继续按 D-01 临时保留（不恢复、不永久化、不扩大）。
4. 接受"单来源测试模式"既有设计与"多来源矛盾拒绝"新行为并存。
5. 接受回滚保障仅限 10 文件演练范围，真实部署切换/中断恢复须在部署方案中另行设计演练。
6. 接受未做跨机器复现、8 小时稳定性、L4/ComfyUI/自学习、正式现场整改后验证。
7. 接受部署后首次启动运行时数据不在回滚范围。
8. 接受临时测试根 `E:\DLOS-PREDEPLOY-REVIEW-TEST`（约 4.8 GB）暂留至复审结束。

## 11. 若允许部署：建议部署顺序、验证点、停止条件和回滚触发条件

> 以下仅为**建议**，须在 GPT 复审通过 + Owner 另行书面授权后由部署执行方按授权范围执行；本轮未执行任何一步。

### 11.1 建议部署顺序

1. **前置冻结**：确认 Owner 书面授权；停止正式服务并确认 8765 无监听、无 `llama-server` 残留；确认无本轮测试遗留进程。
2. **只读归档**：对正式源码目录（`C:\Users\SHAONVDEMENG\Desktop\Jarvis`）与 `E:\Jarvis` 做只读全量指纹归档，保存为部署前基线。
3. **重建登记表**：基于整改后最终候选（`69c9ce5a…`）重建 10 文件登记表与部署前备份（9 个现有文件 + `jarvis/isolation.py` 新增标记），复核 10 个候选哈希与本报告第 3 节一致；登记表必须与部署前现场哈希逐一匹配。
4. **逐文件部署**：按登记表逐文件替换 10 个文件（先写临时文件再原子替换或写后逐字节校验），每文件写后复核 SHA-256；不得触碰登记表之外的任何文件（含 `config.toml`、数据目录、快捷方式、ACL）。
5. **冒烟验证**（见 11.2）。
6. **启动正式服务**（按既有方式，不替换快捷方式），观察 8765 就绪与首启日志。
7. **收尾**：记录部署后指纹与审计；如任一验证点失败，按 11.4 回滚。

### 11.2 验证点（每步必须通过才继续）

- 部署前：10 个登记文件现场哈希 = 登记表 `site_before_sha256`（9 个存在，`isolation.py` 不存在）；`config.toml` SHA = `b1cddce6…`；8765 无监听。
- 部署后（未启动前）：10 个文件哈希 = 最终候选哈希；登记表外文件零变化；无新增未登记文件；无 `__pycache__` 之外的意外写入。
- 启动前隔离拒绝：在正式源码目录用 `launch.pyw` + `JARVIS_TEST_ROOT=E:\Jarvis` 必须被拒绝（rc=4，提示隔离预检失败，零写入）。
- 参数/环境矛盾拒绝：`app.py --test-root <安全目录> --no-browser --no-model --port 0` + `JARVIS_TEST_ROOT=<另一目录>` 必须 rc=4、输出 `test_root_conflict`、两目录零写入（用后清理安全目录）。
- 正常生产启动：无 `JARVIS_TEST_ROOT`、无 `--test-root`、无 `[isolation].test_root` → `mode=production`、`boundary_check=NOT_APPLICABLE_PRODUCTION_MODE`；8765 就绪；`/api/auth/status` 返回符合预期（`require_auth` 按正式配置）；无跨目录写入（正式数据目录仅出现预期运行时写入）。
- 运行观察：首启日志无 traceback；`data\audit.jsonl` 正常追加；`E:\Jarvis` 无异常新增/删除。

### 11.3 停止条件（出现任一立即停止，不继续下一步）

1. 任一登记文件现场哈希与登记表不符（版本不匹配）→ 部署脚本必须返回 3 且零写入；人工复核原因前不得继续。
2. 候选文件哈希与最终候选（第 3 节）不一致，或登记表外文件出现任何变化。
3. `config.toml`、数据目录、快捷方式、ACL 被意外触碰或出现非预期写入。
4. 冒烟验证任一失败：隔离预检未拒绝正式根、参数/环境矛盾未拒绝、出现跨目录写入、正常生产启动失败、8765 未就绪、首启日志出现 traceback。
5. 出现任何未预期网络行为、提权行为或权限变化。

### 11.4 回滚触发条件

1. 冒烟验证失败且不能在授权范围内定位/修复。
2. 启动后 8765 未在约定时间内就绪，或服务异常退出/循环重启。
3. 出现未预期写入正式数据目录、审计异常、或安全边界（隔离/鉴权）行为异常。
4. 部署过程中断（断电/写失败）：先按登记表校验已写入文件，再以回滚模式恢复全部 10 个登记文件（9 还原 + `isolation.py` 精确删除），确认快照等于部署前基线。
5. 回滚后必须复核：10 文件哈希 = 部署前备份、登记表外零变化、正式数据目录无异常变化、8765 状态符合预期。

---

**本报告不授予任何正式部署权限。** 交付后停止，等待 GPT 独立复审和 Owner 最终部署裁定。
