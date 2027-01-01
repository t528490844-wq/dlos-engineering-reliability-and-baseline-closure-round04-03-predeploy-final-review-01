# 05 · F-ARG-ENV 缺陷复现与有限整改报告（WP02）

生成时间（UTC）：2027-01-01T11:40Z ｜ 脚本：`02-wp02-farg-env/farg_matrix.py`（`e74b7a6b…`）、`farg_inaccessible_test.py`（`4c4f800f…`）
证据：`farg-repro-before.json`（`ea911c6b…`）、`farg-verify-after.json`（`048baca5…`）、`farg-inaccessible-after.json`（`457d0ac6…`）

## 1. 缺陷结论（整改前，冻结候选）

**成立。** 测试根有三个来源：`--test-root`（命令行）、`JARVIS_TEST_ROOT`（环境变量）、`config.toml [isolation].test_root`（配置）。旧实现用 `or` 短路决定唯一值：

- `jarvis/config.py::plan_config`：`raw_tr = test_root or os.environ.get(ENV_TEST_ROOT) or iso.get("test_root") or ""`
- `jarvis/isolation.py::pure_preflight`：`raw_tr = test_root or os.environ.get(ENV_TEST_ROOT) or config_test_root`
- `jarvis/supervisor.py::main`：`tr = args.test_root or os.environ.get("JARVIS_TEST_ROOT", "")`
- `jarvis/inference_main.py::main`：`test_root_active = args.test_root or os.environ.get("JARVIS_TEST_ROOT", "")`

后果（均已在独立进程上复现）：

1. **矛盾被静默掩盖**：`--test-root A` 与 `JARVIS_TEST_ROOT=B` 同时给出且不同 → 以 A 启动、无任何告警（P05、E01–E04）。
2. **显式空值语义错误**：`--test-root ""` 被 `or` 当作"未给出"→ 回退到 env（P06/E08–E10）；若 env 也未设置则**落入生产模式**（P07），与"显式给出空值应拒绝"的安全预期相反。
3. **非法环境变量被合法参数掩盖**：`JARVIS_TEST_ROOT=E:\Jarvis`（正式根）+ `--test-root A` → 以 A 启动、不报告非法 env（P12）；反向 `JARVIS_TEST_ROOT=A` + `--test-root E:\Jarvis` 虽被拒绝，但原因只是 A 的路径本身非法而非矛盾。

复现矩阵（整改前）：**35 项中 24 项通过、11 项失败**（P05、P06、P07、P12、E01、E02、E03、E04、E08、E09、E10）。失败项全部是"应当拒绝却静默启动/回退"。

## 2. 完整调用链核查（不只看参数解析）

| 入口 | 参数来源 | 预检前是否有写入 | 矛盾处理（整改前） | 首个写入点（预检 PASS 之后） |
|---|---|---|---|---|
| `launch.pyw` | 仅 env（无 CLI 参数） | 否：`plan_config` 纯函数 → PASS 才 `initialize_test_paths` / `_log_stream` | 无矛盾路径（给 app.py 透传同值 `--test-root`） | `initialize_test_paths` → `logs/app.log` |
| `app.py` | `--test-root` + env + config | 否 | 显式 > env > config 静默 | `entry.run` → `load_config` → `initialize_test_paths` |
| `core_main.py` | 同上 | 否 | 同上 | 同上 |
| `inference_main.py` | 同上 | 否 | 同上（且 `test_root_active` 另算一次） | `load_config` 内 `initialize_test_paths`；随后 `_write_endpoint` |
| `jarvis/supervisor.py` | `--test-root` + env | 否（`plan_config` 在 `Supervisor()` 之前，`__init__` 才开日志） | `args or env` 静默；子进程收到规范化 `--test-root` 同时继承原 env | `Supervisor._open_log` / 子进程 |
| `jarvis/cli.py` | 仅 env | 否 | 无矛盾路径 | `initialize_test_paths` → `AuditLog/Memory` |
| `.uishot/gate_on_verify.py` | 仅 env（必须设置） | 否：预检 PASS 后才 `create_isolated_dir` 与写临时 config | 无矛盾路径 | `tmp_parent/tmp` 创建 |

结论：**所有入口在预检前均无日志/缓存/临时文件写入**（整改前已满足 P0-A 顺序），但矛盾处理一致缺失。

## 3. 整改（仅 7 个文件，见 04 号报告第 2 节）

原则：**矛盾默认拒绝启动并给出明确错误**，不引入其他优先级策略。

- 新增 `jarvis/isolation.py::test_root_conflicts()`：纯函数；显式空值 → 非法；`env`/`config` 空白视为未设置；任意两个非空来源 `normalize()` 后不同 → `test_root_conflict: multiple sources disagree (...)`。
- `plan_config` 与 `pure_preflight` 都在最前面计算冲突；有冲突 → `mode="test"`、`boundary_check="REJECTED"`、`violations` 含冲突详情（`test_root_conflicts` 字段可机读），调用方沿用既有拒绝路径（返回码 4 / 抛 `IsolationError`）。
- `--test-root` 的 argparse 默认值改为 `None`：`None`=未给出，`""`=显式空值（拒绝）。
- `entry.run` / `inference_main` / `supervisor` 对 `IsolationError` 给出明确错误并返回 4；`supervisor` 不再自行拼接 `tr`，直接用 `plan_config` 的结果。

未改 `launch.pyw`、`cli.py`、`gate_on_verify.py`：它们只有单一来源，不存在可矛盾的输入。未触碰生产模式路径（`mode=production` 时行为与原来一致：无 env、无参数、无配置测试根 → 生产）。

## 4. 整改后验证（同一矩阵、同一测试根、独立进程）

- **35/35 通过**（`farg-verify-after.json`）：覆盖两者相同、仅显式、仅环境变量、两者均无（plan 层：production/NOT_APPLICABLE 且零写入，入口层不执行生产启动以免触碰正式目录）、不同（拒绝）、显式空值（拒绝，含 env 设置与未设置两种）、显式非法（正式根/尾随空格/正式数据目录，拒绝）、env 空值（视为未设置）、env 非法（拒绝，且不被合法参数掩盖）、相对/绝对/`..`/大小写等价（同一目标 → 允许）、junction 指向同一目录（重解析点 → 拒绝）、config-only（test 模式）。
- 入口级拒绝用例（app/core_main/inference_main/supervisor 的矛盾；cli/launch/gate 的非法 env；app/inference/supervisor 的显式空值）全部返回码 4（gate 为 2）、**目标根零文件零目录、候选目录无 `logs/` 生成**。
- 不可访问场景（`farg-inaccessible-after.json`，**4/4**）：ACL 拒绝写权限的测试根，在 plan 层与 `app.py`（参数/环境/矛盾三种）均为 `REJECTED`、返回 4、零写入，错误信息含 `no write permission on existing ancestor ... (winerror=5)`。
- 整改后回归：完整门禁 14/14、全部入口正常启动 6/6（见 06、07 号报告）。

## 5. 残余说明

- `jarvis/isolation.py::effective_test_root()` 仍保留旧的 `or` 短路写法，但全仓无调用点（仅定义），不参与任何启动路径；本轮按"最小整改"未改动，列为技术债。
- 生产模式不检查 `JARVIS_TEST_ROOT` 与 `[isolation].test_root` 的"单边存在"：只存在一个来源时激活测试模式是既有设计；只有**同时存在且不同**才拒绝。
- 冲突比较基于 `normalize()`（`Path.resolve(strict=False)`）：两个指向同一目录的不同写法（相对/绝对、大小写、`..`）视为相同、不拒绝；junction/symlink 写法会先被判为"同一目标"再由重解析点检查拒绝。
