# V2/V3 第一版实现 · 证据包（`deliver/v035/v2v3-r1/`）

> 轮次：V2/V3 第一版实现（人形 + 能量核 / 星云 / 星环 / 光带 / 全息阵列 / 星尘 + 真实相机 + 证据矩阵 + 性能 / 减少动效 / 录屏）。
> 基线：`deliver/v035/s151/V2V3-视觉目标定义最终预审稿.md`（R2.1 唯一基线，含冻结 1 §1.2 最终可见几何并集、冻结 2 §1.5 `chest_half_depth` / `chest_full_depth`）。
> 被测工作树：`f4953cf`（`v0.35.8`）+ 11 个 `jarvis/ui/**` 修改（本目录采集时尚未提交；实现提交在其后单独提交）。环境：GPU 无头 Edge（9334/9335）、1440×900、dpr=1、服务 8843。
> **本 README 不做视觉通过声明**：视觉是否通过由 GPT 目视签字决定；参数/测量/性能/哈希均不能替代视觉签字。**S1.5.1 暂不封板**。旧 R2 证据（`deliver/v035/rework-r2/`）已被否决，仅供历史追溯，不计入本轮数量。

## 1. 证据矩阵对照（预审稿 §9）

| 证据类别 | 要求 | 交付 | 状态 |
| --- | --- | --- | --- |
| 减少动效截图 | 7 张（七形态各 1，`prefers-reduced-motion: reduce`） | `screens/D-reduced-motion-{stardust,energy_core,abstract_humanoid,nebula,ring,ribbon,hologram_array}.png` | ✅ 7/7（`animMode=0`、`trailEnabled=false`、`time_frozen=true`、`auto_motion` 全 0、`count=12000`） |
| 非人形形态动态证据 | 6 套（各 6–10s 无剪辑实时录屏，MP4） | `video/F-{stardust,energy_core,nebula,ring,ribbon,hologram_array}-*.mp4`（7.099–8.287s） | ✅ 6/6（无音轨，已书面标注；源与副本同 SHA） |
| 人形 V2 完整动态证据 | 1 套（8–10s 且 ≤10.0s 无剪辑录屏） | `video/B-humanoid-full-9s.mp4`（9.214s / 276 帧） | ✅ 1/1（星尘 → 能量核 → 稳定显形 → 说话波动 → 汇报；无音轨，已标注） |
| 非人形回归静态截图 | 6 张（正常动效稳态） | `screens/S-{stardust,energy_core,nebula,ring,ribbon,hologram_array}.png` | ✅ 6/6 |
| 人形 V2 静帧 | 正面 / 3/4 / 真实相机 90° 侧视 各 1；头肩、胸腹、手部局部特写 各 1；胸腹诊断图 5 张；辅助视角标 `mesh_rotation_aux` | `screens/A-humanoid-{front,threequarter,side90,side270}-1440.png`；`screens/A-humanoid-zoom-{head_shoulder,chest_abdomen,hand}-2.5x.png`；`screens/C1–C5*.png`（+ 无粒子背景原图 2 张）；`screens/A-humanoid-50pct-zoom.png` | ✅（本轮视角均为**真实相机** yaw=0/40/90/270，无 `mesh_rotation_aux`；`side270` 为辅助视角） |
| 对照拼图 | —（补充） | `screens/CMP-energy_core-vs-nebula.png`、`screens/CMP-ring-vs-ribbon.png` | ✅ 2 张（`analyze_static.py` 由 S-* 拼接，非独立证据） |
| 真实相机 | 相机参数 JSON、矩阵记录、渲染路径记录、2D 层投影说明 | `camera/camera_*.json`（10）、`camera/matrices_*.json`（4）、`render_path/render_path_*.json`（4）、`twoD/2d_layer_*.json`（4）、`twoD/bg-yaw*.png`（6，诊断） | ✅ |
| 测量 / 分析数据 | 世界可见几何测量报告 + 分析 JSON | `measure/world_measure_report.md`、`measure/humanoid_measure.json`、`measure/extra_forms.json`、`measure/static_analysis.json`、`measure/holo_metrics.json`、`measure/reduced_motion.json`、`measure/diag_state.json`、`measure/zoom_*.json`、`measure/energy_jitter_frames.json` | ✅ |
| 性能采样 | 人形单列 + 六形态各自独立 | `perf/perf.json` | ✅（见 §3） |
| MANIFEST | 每文件 SHA-256/字节/UTC/commit-tag/viewport/dpr/GPU/脚本及哈希/场景；视频关键帧与起止日志；`view_kind`；同帧 `independent_evidence` | `MANIFEST.json` | ✅（104 条文件 + 自身 = 105） |
| 缺口清单 | 每轮交付附缺口清单 | 本 README §5 | ✅ |

## 2. 测量摘要（详见 `measure/world_measure_report.md`）

- **人形世界可见几何（最终可见几何并集，单粒子最终输出 alpha ≥ 0.10，3 稳态帧中位数）**：`W_head = 0.2472u`（极差 0.0005）、`W_shoulder = 0.5378u`（极差 0.0034）、`R = W_shoulder/W_head = 2.1756`、`shoulder_maxAbsX = 0.2699u`（设计上限 0.275）。
- **胸腹局部厚度（§1.5）**：`chest_front_w = 0.4044u`、`chest_full_depth = 0.2873u`（z∈[-0.1389,0.1513]）；侧视验收式 `max(0.12, 0.28×0.4044) = 0.12u` → 通过；内部体积粒子 CV = **0.84**（0.04u 网格，240 格，零粒子格 21 已纳入均值/方差，网格 x[-0.24,0.24] y[-0.3,0.5]，诊断数据）。
- **透射/负空间**：胸腹内部透射率（tol 12）**0.9623**；棋盘局部对比度比值 **1.0644**。
- **流丝**：5 条中 **5 条 ≥30%** 长度在 `|z − z_center(y)| ≤ 0.5 × chest_half_depth(y)` 内（要求 ≥4 条）→ 通过；最高 1。
- **非人形尺度**：`energy_core` 外径 0.1946u vs `nebula` 1.9853u（比 10.202）；`stardust` 1.9823u；`ring` 中心空半径 0.5134u、轨道峰 [0.545, 0.775, 0.955]、节点(≥40) 8；`ribbon` 三条带 [5944, 6873, 5928]、节点 12；`hologram` 7 卡 / 前后层间隙 0.6009u / 尺寸比 1.25 / 连线 14 / 最小可见字号 13.44px / 对比度 {"title": 16.95, "big": 17.3, "warm_big": 14.44, "line": 13.64, "dim": 9.66, "tag": 10.96}。
- **能量核中心抖动**：10 帧 × 0.30s，中心圆盘（r≤0.04u）平均亮度 CV = **0.0122**（≤0.05 通过）；分层 R−B：内核 29.9 / 核壳 -20.9 / 旋臂 -67.5。
- **星云中心/旋臂**：center_mean_lum 44.86、arm_peak 64.32、ratio_raw 0.6974 / sub_bg 0.3919（中心暗、旋臂亮）。
- **2D 层 / 真实相机**：背景天球方向采样（`celestial_projection`，926 星固定单位向量）；星环字符为屏幕空间 HUD（|yaw|>0.5° 隐藏）；全息卡 DOM 仅 hologram_array 显示；yaw 20° 相邻帧差 [(0, 20, 4.962), (20, 40, 5.057), (40, 60, 5.367), (60, 80, 4.941), (80, 90, 4.256)]（平滑）。
- **减少动效**：7 形态全部 `animMode=0`、拖尾关闭、时间冻结、自动运动全 0、`count=12000`，静态轮廓仍可区分（见 `screens/D-reduced-motion-*.png` 与 `measure/reduced_motion.json`）。

## 3. 性能（`perf/perf.json`；1440×900 dpr1；GPU 无头 Edge；判定：1% Low ≥ 58 且 jank>20ms == 0）

| 场景 | 帧数 | 时长(s) | FPS 均值 | 1% Low | 最小 1s 窗 | jank>20ms | jank>33ms | renderMs avg/max | draw calls |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| humanoid（30s，SPEAKING/DIRECT） | 1798 | 29.96 | 60.01 | 59.5 | 60.0 | 0 | 0 | 0.265/0.33 | [19] |
| stardust（10s） | 599 | 9.98 | 60.01 | 59.46 | 60.0 | 0 | 0 | 0.251/0.31 | [19] |
| energy_core（10s） | 598 | 9.97 | 60.01 | 59.46 | 59.99 | 0 | 0 | 0.245/0.28 | [19] |
| nebula（10s） | 598 | 9.97 | 60.01 | 59.41 | 60.0 | 0 | 0 | 0.256/0.28 | [19] |
| ring（10s） | 598 | 9.97 | 60.01 | 59.41 | 60.0 | 0 | 0 | 0.249/0.3 | [19] |
| ribbon（10s） | 598 | 9.97 | 60.01 | 59.52 | 60.0 | 0 | 0 | 0.25/0.32 | [19] |
| hologram_array（10s） | 598 | 9.97 | 60.01 | 59.46 | 60.0 | 0 | 0 | 0.255/0.29 | [19] |

- 汇总：`humanoid_pass = True`；非人形六形态 `{"stardust": true, "energy_core": true, "nebula": true, "ring": true, "ribbon": true, "hologram_array": true}`。全部通过。
- 环境：ANGLE (AMD, AMD Radeon RX 9070 XT (0x00007550) Direct3D11 vs_5_0 ps_5_0, D3D11)；16 核；JS heap 53.4 → 48.3 MB（人形 30s）。
- 口径说明：FPS 为 rAF 帧间隔口径；1% Low 为最慢 1% 帧间隔均值换算；受扰窗口（若有 dt>20ms）不剔除并保留完整事件（本轮 jank>20ms 全 0）。性能数据不替代视觉验收。

## 4. 录屏（7 段；无音轨/静音；无剪辑；1440×900 dpr1；详细起止日志见 `video/*.log.json` 与 `video/video_index.json`）

| 文件 | 时长(s) | 帧数 | 形态 / 状态 | SHA-256（前 12） | 关键帧时间(s) |
| --- | --- | --- | --- | --- | --- |
| `F-stardust-7s.mp4` | 7.126 | 214 | stardust / DORMANT | `2f94f0411688` | {"start": 0.0, "steady_1": 0.5, "mid": 3.5, "end": 7.126} |
| `F-energy_core-7s.mp4` | 7.099 | 213 | energy_core / LISTENING | `6a6164d90f8d` | {"start": 0.0, "steady_1": 0.5, "mid": 3.5, "end": 7.099} |
| `F-nebula-7s.mp4` | 7.698 | 230 | nebula / MORPHING | `a2daf2cecf27` | {"start": 0.0, "steady_1": 0.5, "mid": 3.75, "end": 7.698} |
| `F-ring-7s.mp4` | 7.698 | 231 | ring / MORPHING | `369fd91cf753` | {"start": 0.0, "steady_1": 0.5, "mid": 3.75, "end": 7.698} |
| `F-ribbon-8s.mp4` | 8.287 | 248 | ribbon / MORPHING | `456fae4fae1f` | {"start": 0.0, "steady_1": 0.5, "mid": 4.0, "end": 8.287} |
| `F-hologram_array-7s.mp4` | 7.704 | 231 | hologram_array / PRESENTATION | `31a824458275` | {"start": 0.0, "steady_1": 0.5, "mid": 3.75, "end": 7.704} |
| `B-humanoid-full-9s.mp4` | 9.214 | 276 | abstract_humanoid / DORMANT→LISTENING→SPEAKING→PRESENTATION | `d4bffd11fa51` | {"stardust-start": 0.4, "energy_core": 0.85, "humanoid-morph-start": 1.65, "humanoid-stable": 2.75, "speaking-wave": 3.7, "speaking-wave-2": 5.4, "report-in": 6.65, "report-hold": 8.0, "start": 0.0, "end": 9.214} |

- 人形序列：`["stardust", "energy_core", "abstract_humanoid(morph→steady)", "speaking-level-wave", "report→hologram_array"]`（`B-humanoid-full-9s.log.json`：`seq_events` 帧号 9→energy_core、1204→humanoid、6214→report）。
- 录制方式：CDP 页面 MediaRecorder（MIME `video/mp4;codecs=avc1.42002a`，30fps 目标，surface browser）；`uncut=true`、`prerendered=false`、`source_equals_copy=true`。

## 5. 缺口清单（如实列出）

1. **视觉通过未定**：本目录只交实际文件与数据；人形与六形态视觉是否通过需 GPT 目视签字（预审稿 §10）。本轮不宣称任何"视觉通过"。
2. **录屏静音**：7 段均无音轨（录制 `audio:false`），已在日志与 MANIFEST 书面标注；不代表语音输出验收。人形录屏 9.214s 在 8–10s 且 ≤10.0s 内，但仅 1 套完整序列（星尘→能量核→显形→说话波动→汇报），未额外录制多套。
3. **减少动效命名**：文件名为 `D-reduced-motion-abstract_humanoid.png`（预审稿示例为 `...-humanoid.png`，同一形态）；七形态全交（7/7）。
4. **侧视辅助视角**：`A-humanoid-side270-1440.png` 为 yaw=270 辅助；主侧视为 yaw=90。人形 3/4 为 yaw=40。未使用旋转 Mesh 的 `mesh_rotation_aux` 视角。
5. **诊断图**：C1–C5 按 §4.4 交 5 张（正面/侧视灰底、棋盘底、内部剖面）；无 3/4 诊断图；另附无粒子背景原图 2 张与对照拼图 2 张（非独立证据）。
6. **性能范围**：仅本机 GPU（RX 9070 XT / D3D11）无头 Edge、1440×900 dpr1、单次采样（人形 30s、非人形各 10s）；未做低端机/其他分辨率/8h 长稳（不属本轮范围）。`draw calls = 19`（含 L2 线层 +1）为本轮实测值，列在 `perf.json`。
7. **测量边界**：`internalCV` 为内部体积粒子口径（诊断数据），主视觉体积验收以最终可见几何并集为准；`rawMask` 仅辅助诊断；胸腹透射率基于灰底/棋盘底诊断图（tol 12/255，区域 x∈[-0.13,0.13] y∈[0.04,0.44]）。
8. **证据时间**：静态与录屏采集于 17:16–17:22、性能 17:35–17:37（本地），当时 11 个 UI 修改未提交；MANIFEST 以工作树 UI 文件 SHA-256 为锚点。本目录未包含任何后端/安全/开关改动。
9. **未运行项**：未跑 `--all`（真实模型 E2E）；本轮只跑 FAST 28 文件（全部通过）与 `tests/test_shapes.py`（全部通过），见下。
10. **旧 R2 证据**：`deliver/v035/rework-r2/` 已被否决（旧 `B-demo-10s.mp4` 10.835s 超限、旧 reduced-motion 仅 humanoid 1 张），仅供历史追溯，不计入本轮数量。

## 6. 回归测试

- `python tests/run_all.py`（FAST 28 文件）：**28 个测试文件全部通过**（RC=0）。
- `python tests/test_shapes.py`：**全部通过**（RC=0，含六形态插件、7 内部形态键、energy_core 重写后生成器校验）。
- 未运行 `tests/run_all.py --all`（E2E 真实模型）。

## 7. 复现与校验

- 采集：`python -X utf8 .uishot/collect_static.py` → `analyze_static.py` → `collect_video.py` → `collect_perf.py` → `gen_v2v3_r1.py`。
- 校验：按 `MANIFEST.json` `files[].sha256` / `size` 逐文件复核（104 条）。
- 脚本哈希见 `MANIFEST.json` → `capture_scripts`（含 `measure_v2.js`、`collect_*.py`、`gen_v2v3_r1.py`）。
