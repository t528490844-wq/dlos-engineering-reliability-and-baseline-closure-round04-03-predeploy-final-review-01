# 08 · 正式现场保护报告（WP05）

生成时间（UTC）：2027-01-01T11:42Z ｜ 脚本：`05-wp05-site-protection/verify_site_protection.py`（`11402 B`）
证据：`05-wp05-site-protection/site-protection.json`（`51740dc2…`，`status=PASS`，`findings=[]`）
对照基线：输入包 `01-site-baseline/site-baseline.json`、`acl-state-before.json`、`05-production-protection/formal-root-after.json`（全部只读）

**方式声明**：本节全部为只读检查（`os.walk` + 读文件 SHA-256、`git --no-optional-locks`、`Get-CimInstance Win32_Process`、`netstat`、读取 DACL SDDL）。未修改、未恢复、未扩大任何 ACL；未启动/停止/重启任何服务；未替换快捷方式；未向正式目录写入任何字节。

## 1. 正式源码仓库（`C:\Users\SHAONVDEMENG\Desktop\Jarvis`）

| 检查项 | 基线（POST-CORRECTION-01） | 本轮实测 | 结果 |
|---|---|---|---|
| HEAD | `e0171d8d45b189ed1034cab2a69570ecee786b44` | 同 | 一致 |
| branch | `master` | 同 | 一致 |
| tracked diff 字节 | 0 | 0（numstat 空） | 一致 |
| staged diff 字节 | 0 | 0（numstat 空） | 一致 |
| 未跟踪文件数 | 5,172 | 5,172 | 一致 |
| 未跟踪清单 SHA-256 | `9d06319eecc96c88e0cfa3fc3e992765e44cf475676f6a2a4da1e0c2cf295938` | 同 | 一致 |

`identical_to_baseline=true`：本轮任务未对正式源码仓库做任何写操作（含提交、暂存、新建文件）。

## 2. 10 个部署登记文件（正式源码侧）

- 逐文件读取 SHA-256 与 `06-wp06-rollback/backup-manifest.json` 的 `site_before_sha256` 比较：**checked=10，mismatches=[]，ok=true**。
- 即正式现场仍是部署前旧版本（`jarvis/isolation.py` 仍不存在，9 个既有文件哈希未变）；本轮未部署、未覆盖。
- 关键值：`app.py`=`a3f40a2b…`、`core_main.py`=`4645a7d4…`、`inference_main.py`=`2b343345…`、`jarvis/config.py`=`6da0e27d…`、`jarvis/entry.py`=`4d237e52…`、`jarvis/supervisor.py`=`4c1fcdc8…`、`jarvis/cli.py`=`dd6113e4…`、`launch.pyw`=`13802eba…`、`.uishot/gate_on_verify.py`=`6330fcec…`。

## 3. 正式数据/运行目录（`E:\Jarvis`）全量指纹

| 项 | 基线（上一轮终态） | 本轮实测 | 结果 |
|---|---|---|---|
| 文件数 | 1,511 | 1,511 | 一致 |
| 总字节 | 9,465,126,632 | 9,465,126,632 | 一致 |
| 新增 / 删除 / 变化 | — | 0 / 0 / 0 | 一致 |
| 重解析点 | — | 0 | 一致 |
| `data\audit.jsonl` SHA-256 | `8f196894d07862eeffced9ba7fb669e0759a1bc90710210b0000f4d34e49a970` | 同 | 一致 |
| 审计记录数 | 142 | 142 | 一致 |

`identical_to_baseline=true`。全量遍历未跳过任何文件（含 `models/`、`runtime/`、`data/`、`logs/`、`browser-profile/` 等）。

## 4. 22 项 ACL（Owner D-01）

- 当前用户 SID：`S-1-5-21-110481005-1684135374-2650112510-1001`（`SHAONVDEMENG`）。
- 对象数 22：`E:\Jarvis\models` + `E:\Jarvis\runtime` 目录 + `runtime\` 下 20 个文件（`backend-manifest.json`、`display-data.json`、`engine-protocol-server-artifacts.json`、`ggml-base.dll`、`ggml-cpu.dll`、`ggml-vulkan.dll`、`ggml_llamacpp.dll`、`liblmstudio_bindings_vulkan.node`、`llama-common.dll`、`llama-server-impl.dll`、`llama-server.exe`、`llama.dll`、`llm_engine.dll`、`llm_engine_vulkan.node`、`lmstudiocore.dll`、`MSVCP140.dll`、`mtmd.dll`、`VCOMP140.dll`、`VCRUNTIME140.dll`、`VCRUNTIME140_1.dll`）。
- 只读比较 DACL SDDL：**22/22 与 D-01 `expected_after_sddl` 完全一致**（`all_match_owner_d01=true`、`mismatches=[]`）；对象 `st_dev/st_ino` 全部未变（`identity_unchanged=true` 22/22）。
- `dacl_matches_baseline_before=false` 22/22：与 D-01 之前的 `expected_before_sddl` 不同，属预期（D-01 引入了当前用户前置 Deny ACE，掩码形式 `0x10046/0x10006/0x10040` 等；`deny_ace_present` 字段仅按固定字符串 `(D;OICI;DCLCDTSD;;;SID)` 匹配，只有 `models` 命中，其余 21 项以其他掩码/形式存在，整串 SDDL 比较已证明一致）。
- **未修改、未恢复、未扩大任何 ACL**；D-01"临时保留、不永久化、不扩大、不擅自恢复"继续有效。

## 5. 桌面快捷方式

| 项 | 基线 | 本轮实测 | 结果 |
|---|---|---|---|
| 存在 | true | true | 一致 |
| 字节 | 2,453 | 2,453 | 一致 |
| SHA-256 | `3464bdd2b0978dc156ed39ea2472c78fab0dd34269f231f86aa34e986bbddae3` | 同 | 一致 |
| mtime（UTC） | 2026-12-05T04:35:25Z | 同 | 一致 |

`unchanged=true`：未替换、未修改。

## 6. 进程与端口

- `python|llama` 进程枚举（`Win32_Process`）：
  - PID 37828：`E:\9\Python3.12\python.exe code/c06_sim.py configs/wp02_stress_matrix.json …`（其他项目/会话的仿真脚本，不引用 `E:\Jarvis`，不引用本轮候选）；
  - PID 36988：本核验脚本自身（`python.exe -B verify_site_protection.py`）；
  - `formal_root_processes=[]`、`review_leftovers=[]`：无引用正式根的进程，无本轮遗留进程。
- `netstat -ano` 中 `:8765 LISTENING`：**无**（`port_8765_listeners=[]`）。
- 本轮未启动、未重启、未切换任何正式服务。

## 7. 测试根隔离

| 测试根 | 用途 | 与 `E:\Jarvis` 关系 |
|---|---|---|
| `E:\DLOS-PREDEPLOY-REVIEW-TEST` | 独立复制测试根（门禁/入口启动） | 不相等、非父子 |
| `E:\DLOS-PREDEPLOY-FARG` | F-ARG-ENV 矩阵 rootA/rootB/rootJ | 不相等、非父子 |
| `E:\DLOS-PREDEPLOY-FARG-NOPERM` | ACL 不可访问场景（已清理） | 不相等、非父子 |

`none_equals_or_inside_formal=true`。全流程未使用 `E:\Jarvis` 或 `C:\Users\SHAONVDEMENG\Desktop\Jarvis` 作为测试根；正式根只作为"被拒绝的输入"出现在负面用例中（且均在预检阶段被拒绝、零写入）。

## 8. 结论

`status=PASS`，`findings=[]`。正式源码仓库、正式数据/运行目录、审计记录、22 项 ACL、桌面快捷方式、运行进程/端口均与基线一致；本轮测试未使用正式目录作为测试根。未发现正式目录变化，无需触发"立即停止并报告"条件。
