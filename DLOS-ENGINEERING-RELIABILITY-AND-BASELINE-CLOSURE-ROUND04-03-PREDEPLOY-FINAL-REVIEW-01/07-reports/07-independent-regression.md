# 06 · 独立回归报告（WP04）

生成时间（UTC）：2027-01-01T11:40Z ｜ 代码：整改后候选（`remediation-candidate`，711 文件 / `69c9ce5a…`）
测试根：`E:\DLOS-PREDEPLOY-REVIEW-TEST`（独立复制，非正式目录）
证据：`04-wp04-regression/test-root-manifest.json`（`c5e7b37b…`）、`gate-identity.json`（`d090a592…`）、`entry-start-tests.json`（`aad47809…`）、`09-logs/wp04-gate.log`、`06-wp06-rollback/rollback-drill.json`（`2f0e44a3…`）

## 1. 测试环境（Owner D-02：独立复制、逐文件 SHA、禁止硬链接回退）

| 项 | 值 |
|---|---|
| 测试根 | `E:\DLOS-PREDEPLOY-REVIEW-TEST`（新建，非正式目录，非 `E:\Jarvis` 子/父目录） |
| 文件数 / 字节 | 23（模型 1、runtime 21、config.toml 1）/ 5,092,385,915 B |
| 逐文件校验 | 源 → 目标 SHA-256 全一致；`nlink=1`；非同一文件对象；无重解析点（`all_ok=true`） |
| config.toml | 来自整改后候选，`b1cddce6ee07cc8285b3d6910ad95b65800025b437cc3dc560022f94c9761a2f` |
| 外部依赖 | `JARVIS_DEPS=E:\0\pydeps`；Python 3.13.14 |

## 2. 完整门禁（`.uishot/gate_on_verify.py`，真实模型）

- 运行环境：`JARVIS_TEST_ROOT=E:\DLOS-PREDEPLOY-REVIEW-TEST`、`JARVIS_HEADLESS=1`、`JARVIS_NO_BALL=1`、`PYTHONDONTWRITEBYTECODE=1`。
- 结果：**14 / 14 通过**；`end_snapshot_match=true`；临时目录 `…\tmp\jarvis-gateon-45460-43b54e3d` 已清理（存在=False）。
- 代码绑定：门禁 `test_code_snapshot` = 145 文件 / `05528ff1eaeda653edb50131dec40ac3c874b5e1ed0aba947c448271482c2990`；独立重算整改后候选 = 同值（冻结候选 = `43addf9f…`，与上轮记录一致）。
- 覆盖：AUTH-02 首次建档/解锁/错误密码/重解锁、AUTH-01 单实例相关状态（未解锁 401、伪造会话 401、WebSocket 401/101、锁定后旧会话 401）、正常启动、`/api/state`、`/api/command`（规则命中 verified）、记忆写入、确认路径 denied + 审计。
- 说明：门禁在无 `.git` 的候选副本中运行，身份快照的 git 字段为 `UNAVAILABLE(...)`（已如实记录，不冒充）；git 身份由 WP01 独立审计提供。

## 3. 全部启动入口（6/6，真实测试根）

| 用例 | 入口 | 结果 | 观察到的标记 | 候选目录未变 | 正式目录未变 |
|---|---|---|---|---|---|
| S01 | `app.py --port 0 --no-browser --no-model` | PASS | `隔离模式 : test`、`运行根 : E:\DLOS-PREDEPLOY-REVIEW-TEST`、`按 Ctrl+C 退出` | 是 | 是 |
| S02 | `core_main.py --port 0 --no-browser --inference http://127.0.0.1:1` | PASS | 同上（推理离线不致命） | 是 | 是 |
| S03 | `inference_main.py --port 0 --no-model` | PASS | `JARVIS_INFERENCE_PORT/URL/TOKEN` 输出 | 是 | 是 |
| S04 | `python -m jarvis.supervisor --core-port 8766 --no-browser --no-model` | PASS | `启动推理进程`→`推理服务就绪`→`启动 Core`→`Core 就绪 · http://127.0.0.1:8766` | 是 | 是 |
| S05 | `launch.pyw`（env 测试根，headless） | PASS | `[launch] 隔离预检：mode=test boundary=PASS test_root=E:\DLOS-PREDEPLOY-REVIEW-TEST` → 启动 app → 模型加载 → `按 Ctrl+C 退出` | 是 | 是 |
| S06 | `python -m jarvis.cli`（stdin EOF） | PASS | 横幅 + `[审计] E:\DLOS-PREDEPLOY-REVIEW-TEST\data\audit.jsonl`，退出码 0 | 是 | 是 |

每个入口结束都由 harness 终止进程树（`taskkill /F /T`），测试后确认 8765/8766 无监听、无残留 python 进程（`E:\Jarvis` 侧 audit SHA 与文件数前后一致）。

## 4. 回滚演练（整改后 10 文件候选，模拟现场 `E:\DLOS-PREDEPLOY-REVIEW-ROLLBACK-SITE`）

| 步骤 | 结果 |
|---|---|
| 基线构建（正式现场只读复制的最小可运行骨架 82 文件 + 9 个备份原件） | 基线摘要 `2bf4864fbda3b5af1ecae812714faca6e7c377d386829ac5a5d58e68741c8ab0` |
| 部署 10 个登记文件 | rc=0，10/10 哈希匹配，未登记文件零变化 |
| 部署后功能验证（模拟现场内） | `launch.pyw` + `JARVIS_TEST_ROOT=E:\Jarvis` → rc=4 且提示隔离预检失败；`app.py --test-root A` + env=B → rc=4 且输出 `test_root_conflict`、A/B 均零写入 |
| 版本不匹配（篡改 `app.py` 后再次部署） | rc=3，`version_mismatch_no_writes`，快照与篡改前完全相同（零写入） |
| 回滚 | rc=0，10/10 恢复（9 还原 + `jarvis/isolation.py` 精确删除），快照摘要等于基线 |
| 正式现场轻量复核 / 模拟现场清理 | 未变 / 已清理（all_ok=True） |

## 5. 结论

整改后候选在独立复制测试根上：完整门禁 14/14、全部入口 6/6、回滚演练全绿。测试记录与本轮候选精确哈希绑定（`05528ff1…`）。
