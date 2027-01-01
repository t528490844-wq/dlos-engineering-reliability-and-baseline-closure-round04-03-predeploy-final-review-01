# S1.5.1 证据包（evidence/）

- **当前版本：tag `v0.35.8`**（最终代码 + 文档 commit = `6be35dc0552ed5daf01a59b7eec2023b00fc3d7f`；本证据包为其派生产物，`MANIFEST.json` 的 `commit`/`tag` 与之一致）。
- 历史产出提交：8h 数据与视觉 r2 由 `73079fe`（历史 tag `v0.35.6`）产出，在 `v0.35.8` 中原样包含（字节未变）；`7a6cc5f`（历史 tag `v0.35.7`）为第一轮整改。旧 commit/tag 仅作历史来源；版本关系见 `reports/V1-版本关系表.md`。
- 逐文件清单：`MANIFEST.json`（`path` / `sha256` / `size` / `utc` / `commit` / `tag` / `capture_script` / `capture_script_sha256` / `scene`）。
- 压缩包：`../S1.5.1-evidence-pack.zip`（SHA-256 见 `../S1.5.1-evidence-pack.sha256`）。

| 目录 | 内容 |
| --- | --- |
| `reports/` | 最终交付报告全文、整改总结、P1-1 排查与测试报告、P0-2、P0-3、P1-2、P2、L4-S1.6 报告、V1 版本关系表、V2 目标形体定义（预审稿）、V3 其他形态优化目标、V4 正式门禁验证、V6 Renderer 缓升口径与阈值、视觉 r2 README / F 报告 / MANIFEST |
| `data/8h/` | 修复后 8h（app8h2 / blank8h2）与修复前（app8h / blank8h）JSONL、日志、analyze_leak 输出；fix1 / fix2；区域探针 / 64KB 区段监控 / 消融 / 修复验证 / rings 前后图；vis30 / visblank；trans1；audit-ui；r2clean-perf；`scripts/` 全部采集/分析/渲染脚本 + gate_on_verify.py |
| `charts/` | 4 张 PNG（8h 趋势、分段斜率、GC 堆与资源计数、hitch 分布）+ chart-data.json（含 R²）+ make_charts.py |
| `logs/` | 最终版本 v0.35.8 下：FAST 28、--all 29（E2E 19/19）、E2E 单跑 19/19、test_reserve 37/37、L4 探针 16/16、gate-on 14/14；历史日志；LOG-INDEX.md |
| `code/` | rings.js diff、test_e2e.py diff、run_all / sovereign / grace / test_reserve diff、73079fe→最终 代码差异、字形图集实现说明、8h 修复前后性能对比、COMMIT-INFO.txt |
| `l4/` | L4 报告 + 探针脚本/输出 + test_reserve 日志 + gate-on 日志 |
| `visual/` | rework-r2 全部 27 个实际文件（25 产物 + README + MANIFEST.json；评审不通过，仅历史记录） |

证据性质与边界（详见 `reports/visual-README.md` 与最终报告 §5/§11.4）：侧视 / 3/4 视图为旋转主粒子 Mesh + 流丝层所得，仅形体辅助，不是真实相机侧视；`P0-3-gate-off-badge.png` 与 `A-humanoid-front-1440.png` 同帧同 SHA；`B-demo-10s.mp4` 媒体轨 10.835 s（超 10 s，评审要求重录 ≤10 s）、无音频、无剪辑；减少动效仅 humanoid；`E-perf.json` 为宿主受扰窗口，干净宿主复测见 `E-perf-clean.json` / `r2clean-perf.json`。**视觉 r2 已被判不通过；V2/V3 尚未实现；S1.5.1 暂不封板。**
