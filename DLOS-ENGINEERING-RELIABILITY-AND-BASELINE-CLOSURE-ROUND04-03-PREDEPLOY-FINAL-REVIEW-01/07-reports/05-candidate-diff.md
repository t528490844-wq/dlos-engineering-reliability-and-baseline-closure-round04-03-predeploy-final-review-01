# 04 · 候选代码差异（WP03 + WP02 整改增量）

生成时间（UTC）：2027-01-01T11:40Z ｜ 证据：`10-candidate-remediation/remediation.diff`（`60dfdc35…`）、`remediation-manifest.json`（`8cbaf73b…`）、`03-wp03-scope/wp03-scope-audit.json`（`e3defb2a…`）

## 1. 与正式现场相比的 10 个部署候选文件（整改后最终候选）

| 文件 | 现场存在 | 现场 SHA-256（部署前） | 候选 SHA-256（整改后） | 候选字节 | 本轮整改改动 |
|---|---|---|---|---|---|
| `.uishot/gate_on_verify.py` | 是 | `6330fcec66ab02c7c0b598de1d6fbfd017d5a5e1e08e8c592d5df5f08434f56a` | `85713b835953a340966ee28512fcfcfb6f401dd67c89622caaa5f379a4517138` | 23,736 | 否 |
| `app.py` | 是 | `a3f40a2bce6a1b9c37939e5ccbdec7f2bc604ecd475a59924d34d8393afc3b26` | `1a70e919e905f901043664c0385106702150e0d04f24450721206e1c90fa6659` | 2,303 | **是** |
| `core_main.py` | 是 | `4645a7d4205614f14d66433cbde1a77096d72a0d48834a9c7961b7af1c385d96` | `c760ff4d023fe6ad46f54027101bdea1d868d90ac524d0afb92bd85f73c9a60b` | 2,292 | **是** |
| `inference_main.py` | 是 | `2b34334550429811a97492ac98c810753fbd805ccaf22dfdbd9ceb8e322137a3` | `7b8fa616024110bb95f664c97a0fc429efd6deba804266c32f2effdd212191b7` | 5,326 | **是** |
| `jarvis/cli.py` | 是 | `dd6113e4af2e6375beb70847073e69dd97ac1f2eba50b758e65ed89741e4a08b` | `3fce2b68c248d9ea69a6ab80995da00b230eaa3f075aba804f6a5bb95a785727` | 12,544 | 否 |
| `jarvis/config.py` | 是 | `6da0e27d65b7abe2c991ce4a9954ad8cb311051b6039fb804e612f4d1e5404f9` | `93980592c0f7b41756b843d86e808e4681a24e78f0a1fe9e6c5bb31bd6e4353d` | 12,562 | **是** |
| `jarvis/entry.py` | 是 | `4d237e5256312b6337f94557128a838cbb845fa052807f8ce89e014d67d64bfb` | `26c569c4e1434495a7446ed7a0de841783316fffd00f3626fd0f3a823c232d4a` | 12,094 | **是** |
| `jarvis/isolation.py` | 否（新增） | — | `5f33ef4bfb85586b26901e7c2ce46f6b46e6b88251c4bfb126f51ba398f31958` | 27,808 | **是** |
| `jarvis/supervisor.py` | 是 | `4c1fcdc8cba93bd550931074b75e2ebec408508405b00533dca55eb6c6fdf07f` | `eeb9c4a36196c4e9c673bae7cf792e46a9cc1db393cc32f7f7736f415be872fc` | 17,638 | **是** |
| `launch.pyw` | 是 | `13802eba9f6fd3e47b212af3e12c9e2ffa01218146c83dc9f23ded524f693307` | `ca3718022c696937ccf354a8bd9ac49d357d70960f1443b9a4cabe6638da8e2d` | 8,419 | 否 |

- 候选树（711 文件，550,368,544 B）摘要：`69c9ce5aa3a978877e682f49008569a0739ae702c9e2c48b27701cdcf8dd8d7d`（排序：路径字符串升序，`path:sha256` 换行拼接）。
- 与冻结候选相比本轮只改 7 个文件（上表"是"）；`launch.pyw`、`jarvis/cli.py`、`.uishot/gate_on_verify.py` 与冻结候选字节一致。
- 与现场相比语义变化恰好 10 个文件（150 个 CRLF 仅行尾不同不计语义变化；`config.toml` 字节一致）。
- 未触碰禁止范围：`jarvis/server/`、`jarvis/security/`、`jarvis/ui/`、`jarvis/net.py`、`jarvis/contracts.py`、`data/`、`models/`、`runtime/`、`config.toml` 均无变化。

## 2. 整改增量（冻结候选 → 整改后候选，7 文件，共 265 行 diff）

1. **`jarvis/isolation.py`**
   - 新增纯函数 `test_root_conflicts(explicit, env, config)`：显式空值判非法；任意两个非空来源规范化后指向不同目录 → 返回 `test_root_conflict`。
   - `pure_preflight()`：先算冲突；`mode` 在存在冲突时为 `test`，`boundary_check="REJECTED"`，`violations` 含冲突信息，报告新增 `test_root_conflicts` 字段；`raw_tr` 选择不再用 `or` 短路掩盖空值。
2. **`jarvis/config.py`**
   - `plan_config()`：读取 env 与 `[isolation].test_root`，调用 `test_root_conflicts`；把 `config_test_root` 传入 `pure_preflight`；有冲突时强制 `mode="test"`、`boundary_check="REJECTED"` 并把冲突并入 `violations`（去重）。
3. **`jarvis/entry.py`**
   - 顶部导入 `IsolationError, active_guard`；`run(..., test_root: str | None = None)`；`load_config` 抛 `IsolationError` 时打印 `[错误]` 并返回 4（此前为未捕获 traceback）。
4. **`app.py` / `core_main.py`**
   - `--test-root` 默认值 `""` → `None`（区分"未给出"与"显式空值"）。
5. **`inference_main.py`**
   - 导入 `IsolationError`；`--test-root` 默认 `None`；`load_config` 捕获 `IsolationError` → 打印并返回 4；`test_root_active` 兼容 `None`。
6. **`jarvis/supervisor.py`**
   - `--test-root` 默认 `None`；不再自算 `tr = args or env`，改为 `plan_config(root, test_root=args.test_root, ...)`，预检拒绝即返回 4；`tr` 取 `report["test_root"]`（已规范化）；子进程 `--test-root` 透传同一规范化值。

未改动 `launch.pyw`、`jarvis/cli.py`、`.uishot/gate_on_verify.py`：它们只有单一来源（launch/cli/gate 仅读环境变量；launch 给 app.py 透传的 `--test-root` 与 env 同值），不存在来源矛盾路径。

## 3. 依赖与行为审计（WP03）

- 10 个部署文件的 import 闭包：全部解析到标准库或候选树内 `jarvis` 模块；**无新增第三方依赖**（`third_party=[]`、`unresolved_local=[]`）。外部依赖不变：`E:\Jarvis\models\Qwen3-8B-Q4_K_M.gguf`、`E:\Jarvis\runtime\*`、`E:\0\pydeps`（`JARVIS_DEPS`）。
- 新增行为扫描（相对现场的 added lines）：
  - 网络：仅 `launch.pyw` 出现 5 处，均为对 `http://127.0.0.1:8765/api/auth/status` 的本机身份探测（PORT 固定 8765 未变），无外部网络调用。
  - Win32/ctypes：集中在 `jarvis/isolation.py`（目录句柄固定、只读权限探测、`DeleteFileW/RemoveDirectoryW` 精确清理、特权剥离）与 `gate_on_verify.py` 的 1 处；不新增提权路径，反而在测试模式剥离 `SeBackup/SeRestore/SeTakeOwnership`。
  - 写锚点 13 处：全部落在测试根内派生路径或生产 `Paths`（`data/logs/browser-profile/cache/outputs`），生产行为未变。
- 详见 `03-wp03-scope/wp03-dependency-graph.md`（`d8a69b28…`）与 `wp03-deployment-files.json`（`44f1e3db…`）。
