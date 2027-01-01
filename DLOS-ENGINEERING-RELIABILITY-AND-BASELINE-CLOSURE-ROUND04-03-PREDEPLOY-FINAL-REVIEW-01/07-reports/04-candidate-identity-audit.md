# 03 · 候选代码独立身份审计（WP01）

生成时间（UTC）：2027-01-01T11:40Z ｜ 脚本：`01-wp01-identity/wp01_identity_audit.py`
证据：`01-wp01-identity/wp01-identity-audit.json`（`408b63b4…`）、`wp01-candidate-hash-inventory.txt`（`e9d00155…`，775 行全量哈希清单）

## 1. 冻结候选树（`…POST-CORRECTION-01-CLOSURE\03-remediation-validation\candidate-code`）

| 项 | 实测 |
|---|---|
| 文件总数（含 `.git`） | 775（代码/文档 711 + `.git` 64） |
| 总字节 | 1,035,605,989 B（非 `.git` 部分 550,365,268 B） |
| 树摘要（`path:sha256` 换行拼接后 SHA-256，Path 排序） | `6313b8a5463246b214efdcf7e551cf42d1c2790d5e15de7a896a04cf424af505` |
| 输入包声明的候选树摘要 | `561528886fbe7406f796731c74475a576fc2ffc0b26cacdf3802751fe22f89a7` |
| 声明摘要是否可复现 | **否**（发现 F-WP01-01） |
| 与源目录 `…IMPLEMENTATION-01-CORRECTION-01\01-remediation` 逐文件对比 | 774/775 一致；**仅 `.git/index` 不同** |
| 与 `input-manifest.json` 的 775 条逐文件条目对比 | 774/775 一致；仅 `.git/index` 不同 |
| 只读属性 | 774/775 个文件为只读（`.git/index` 例外） |

### 发现 F-WP01-01（LOW-MEDIUM）

- `.git/index`（77,261 B，Git 索引 stat 缓存，非源码）在输入包内为 `0ddcc350bb496936ffbe7571cb3b52b4724bdac9c43acc1450607bb171c732f8`，而 `input-manifest.json` 与源目录均为 `284f8be0c2d7cbcf4aa83b44dc8554de0f545c91f3925aa16e2824afce4dd538`。
- 该文件 mtime 为 2027-01-01 13:53:07 +0800，晚于冻结（13:50）而早于交付封包（14:22），判断为冻结后、封包前在候选副本内执行 git 读取命令触发索引缓存刷新所致。
- 影响：仅"树摘要"这一聚合声明不可复现；**全部 774 个源码/文档文件与清单、源目录逐字节一致**；`input-manifest.json` 的 `candidate_code_files` 中仅此一条与磁盘不符。
- 处置：不修改输入包（历史冻结包禁止改动）；以逐文件哈希清单 `wp01-candidate-hash-inventory.txt` 作为实际身份依据，并在结论中披露。

## 2. Git 身份（候选副本）

| 项 | 值 |
|---|---|
| HEAD | `e0171d8d45b189ed1034cab2a69570ecee786b44` |
| branch | `master` |
| describe | `v0.35.8-5-ge0171d8` |
| 最近 tag | `v0.35.8` → `6be35dc0552ed5daf01a59b7eec2023b00fc3d7f`，`tag_equals_head=false`，HEAD 领先 5 个提交 |
| 暂存区差异 | 无 |
| 语义差异（`--ignore-cr-at-eol`） | 8 个已跟踪文件：app.py(+3/-1)、core_main.py(+3/-1)、inference_main.py(+9/-4)、jarvis/cli.py(+20/-3)、jarvis/config.py(+106/-13)、jarvis/entry.py(+14/-7)、jarvis/supervisor.py(+38/-7)、launch.pyw(+128/-15) |
| 未跟踪（未忽略） | `jarvis/isolation.py`（新增） |
| 未跟踪（已忽略） | `.uishot/gate_on_verify.py`（被 .gitignore 忽略但现场存在） |

## 3. 候选 vs 正式现场（`C:\Users\SHAONVDEMENG\Desktop\Jarvis`）

- 语义不同：**恰好 10 个文件**（上述 8 个 + `jarvis/isolation.py` 新增 + `.uishot/gate_on_verify.py`）。
- 仅行尾不同（CRLF vs LF）：150 个；逐字节相同：551 个；仅候选存在：`jarvis/isolation.py`。
- 现场仅存文件（候选树不含）：6,735 个（`.shots/`、`data/`、`logs/`、`models/`、`runtime/`、`q12/` 及未纳入候选的 `.uishot/`、`deliver/`、`tests/` 开发产物），均不属于部署范围。

## 4. 10 个回滚登记文件身份核验

| 文件 | 候选副本=候选树 | 候选哈希=声明 | 备份=现场原文件 | 现场哈希=声明 |
|---|---|---|---|---|
| `.uishot/gate_on_verify.py` | 是 | 是 | 是 | 是 |
| `app.py` | 是 | 是 | 是 | 是 |
| `core_main.py` | 是 | 是 | 是 | 是 |
| `inference_main.py` | 是 | 是 | 是 | 是 |
| `jarvis/cli.py` | 是 | 是 | 是 | 是 |
| `jarvis/config.py` | 是 | 是 | 是 | 是 |
| `jarvis/entry.py` | 是 | 是 | 是 | 是 |
| `jarvis/isolation.py` | 是 | 是 | 不适用（新增，现场不存在） | 是 |
| `jarvis/supervisor.py` | 是 | 是 | 是 | 是 |
| `launch.pyw` | 是 | 是 | 是 | 是 |

结论：`deployment_files.all_ok = true`；候选文件无遗漏、无未登记修改、无额外第三方依赖（见 05 号报告）。

## 5. 测试记录与本轮候选的对应

- 上轮门禁 `gate-identity.json` 的 `test_code_snapshot` = 145 文件 / `43addf9f…`；本轮以同一算法对**冻结候选**重算得到 `43addf9f…`（一致），对**整改后候选**重算得到 `05528ff1…`（与本轮门禁 `gate-identity.json` 一致）。证明测试记录绑定的是精确的候选字节，而不是报告声明。
