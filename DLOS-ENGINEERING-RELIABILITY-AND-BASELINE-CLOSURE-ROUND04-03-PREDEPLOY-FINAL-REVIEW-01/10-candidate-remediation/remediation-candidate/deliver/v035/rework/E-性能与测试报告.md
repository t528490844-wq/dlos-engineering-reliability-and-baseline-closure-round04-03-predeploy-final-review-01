# v0.35.2 · S1.5 专项返工：性能与测试报告（E）

数据来源：`.uishot/rw-perf.json`、`.uishot/rw-steady.json`、`.uishot/rw8h-soak.jsonl`、`E-tests-27.txt`。
所有数字为实测；口径与工具逐项标注，**未编造任何 1% Low / 显存数字**。

## 1. 测试环境与口径

| 项 | 值 / 说明 |
|---|---|
| GPU | `ANGLE (AMD, AMD Radeon RX 9070 XT (0x00007550) Direct3D11 vs_5_0 ps_5_0, D3D11)` —— 来自 `WEBGL_debug_renderer_info` 的 `UNMASKED_RENDERER_WEBGL`（`ECHO.dbg().gpu`） |
| 渲染进程 | GPU 无头 Edge（`--headless=new --enable-gpu --use-angle=d3d11 --ignore-gpu-blocklist`，profile `jarvis-bench-gpu`，CDP 9334），**真实 GPU 渲染**（非 SwiftShader） |
| 分辨率 / DPR | 1440 × 900，deviceScaleFactor = 1（CDP `Emulation.setDeviceMetricsOverride`） |
| 粒子数 | 46,000（实例化 1 个 `InstancedBufferGeometry`） |
| 服务 | `python app.py --no-browser --port 8843 --no-model`（v0.35.2，无模型；静态页改动无需重启） |
| FPS 平均 | 页面内 `requestAnimationFrame` 相邻帧间隔 dt 序列：帧数 / 总时长 |
| 1% Low FPS | 最慢 1% 帧的帧间隔平均值 → `1000 / mean(最慢 1% dt)`（同时给出 `1000/P99` 口径） |
| 卡顿计数 | dt > 20ms（掉 1 帧）/ dt > 33ms（掉 ≥2 帧）的帧数 |
| renderMs | **CPU 提交耗时**：`renderer.info.reset(); composer.render(); performance.now()` 差值 EMA（引擎内 `ECHO.dbg().renderMs`），每 0.5s 采样取平均/最大。**不是 GPU 帧时间** |
| GPU 帧时间 | WebGL2 无 GPU 计时查询（无 `EXT_disjoint_timer_query_webgl2` 可用）→ **未直接测量**；以 rAF 帧间隔 P50/P95/P99/max 作为帧节奏代理 |
| draw calls | `renderer.info.render.calls`（每帧统计，`autoReset=false`） |
| GPU 显存 | WebGL2 无显存查询 API → 用 Windows 性能计数器 `\GPU Process Memory(pid_*)\Dedicated Usage`（Edge GPU 进程专用显存，PowerShell `Get-Counter` 读取，按 profile 精确定位进程树） |
| 进程内存 | `Get-Process WorkingSet64` 求和（Edge 浏览器 + GPU + 渲染进程） |
| 系统内存 | `/api/state` → `snap.system.ram`（服务端 psutil 口径：已用/总量） |
| JS 堆 | `performance.memory.usedJSHeapSize` |

## 2. 人形稳态 60s 连续采样（正常模式）

| 指标 | 数值 |
|---|---|
| 采样时长 / 帧数 | 59.96 s / 3,598 帧 |
| FPS 平均 | **60.01** |
| 1% Low FPS | **59.43**（`1000/P99 dt` 口径 59.52） |
| 1 秒窗口最低 FPS | **59.99** |
| 帧间隔 平均 / P50 / P95 / P99 / max | 16.67 / 16.70 / 16.80 / 16.80 / 17.00 ms（rAF 采样分辨率 0.1ms） |
| 卡顿帧（>20ms / >33ms） | **0 / 0** |
| renderMs（CPU 提交）平均 / 最大 | **0.177 ms / 0.23 ms** |
| draw calls | **19**（主粒子 1 + 线层 1 + 背景 1 + 后处理链 16） |
| JS 堆 起 / 止 | 51.0 MB → 24.2 MB（无增长） |
| GPU 进程专用显存 起 / 止 | 491.2 MB → 384.4 MB（采样前后无增长；绝对值含该 Edge 实例的浏览器界面与其它标签页） |
| Edge 进程工作集 起 / 止 | 744.0 MB → 742.4 MB |
| 系统内存（采样前后） | 13.8 / 14.9 GB（92%）→ 13.8 / 14.9 GB（92%） |

## 3. 各形态 8s 采样（正常模式，同一实例连续切换）

| 形态 | FPS 平均 | 1% Low | 1s 窗口最低 | 卡顿 >20ms / >33ms | renderMs 平均/最大 | draw calls |
|---|---|---|---|---|---|---|
| stardust | 60.01 | 59.52 | 60.0 | 0 / 0 | 0.187 / 0.21 ms | 19 |
| energy_core | 59.88 | 49.60 | 59.02 | 1 / 1 | 0.182 / 0.22 ms | 19 |
| nebula | 60.01 | 59.45 | 60.0 | 0 / 0 | 0.181 / 0.21 ms | 19 |
| ring_ribbon:ring | 60.01 | 59.45 | 60.0 | 0 / 0 | 0.177 / 0.23 ms | 19 |
| ring_ribbon:ribbon | 60.01 | 59.52 | 60.0 | 0 / 0 | 0.185 / 0.21 ms | 19 |
| hologram_array | 60.01 | 59.52 | 60.0 | 0 / 0 | 0.197 / 0.25 ms | 19 |
| abstract_humanoid（60s） | 60.01 | 59.43 | 59.99 | 0 / 0 | 0.177 / 0.23 ms | 19 |

> energy_core 8s 窗口内出现 1 帧 >33ms（形态刚切换后的首帧，1% Low 因此为 49.6）；切换完成后稳态 60.0 FPS。
> 加入 L2 线层（LineSegments，最多 720 段）与 L4 全息卡（DOM，独立合成层）后 draw calls 仍为 19，与 S1.5 基线一致。

## 4. 减少动效模式（`prefers-reduced-motion: reduce`）

通过 CDP `Emulation.setEmulatedMedia` 注入 `prefers-reduced-motion: reduce` 后重载页面；引擎 `REDUCED=true`：粒子数封顶 12,000、`uTime` 冻结 0.9、`uDrift/uFlow/uLevel/uBeat = 0`、trail 关闭、bloom 不叠加、形态切换瞬时。

| 指标 | 数值 |
|---|---|
| 实例粒子数 | 12,000 |
| FPS 平均 / 1% Low | 60.01 / 59.46 |
| renderMs 平均 | 0.162 ms |
| draw calls | 17（trail 关闭 → 少 2 个） |
| 人形可辨认性 | `D-reduced-motion-humanoid.png`：头/颈/肩/双臂/双手/躯干/腰线/瀑布/金色节点/流丝均清晰，未退化为噪点 |

## 5. 稳态量化（客观判定，连续 2.55s / 22 帧）

脚本 `.uishot/rework_steady.py`（数据 `E-steady-quant.json`）。口径：1440×900 dpr=1，z=0 平面 1 世界单位 = 395.1 px；ROI 内亮度 `L=0.114B+0.587G+0.299R > 55` 的粒子像素，权重 `L²`；质心 = 加权均值；轮廓半径 = 加权均方根半径；漂移 = 相对时间均值的最大位移。

| ROI（世界坐标范围） | 质心最大漂移 | 轮廓半径 σ | 面积 σ | 判定 |
|---|---|---|---|---|
| 头 (−0.15..0.15, 0.70..1.03) | **0.56 px（0.0014 u）** | 0.11% | 1.14% | PASS（阈值 4px / 4% / 6%） |
| 肩 (−0.42..0.42, 0.33..0.55) | **0.62 px（0.0016 u）** | 0.46% | 1.19% | PASS |
| 腰 (−0.20..0.20, −0.09..0.14) | **0.46 px（0.0012 u）** | 0.31% | 1.42% | PASS |
| 手 L/R（局部流场区） | 6.64 / 3.84 px | 3.57% / 3.59% | 6.78% / 5.98% | PASS（流场区阈值 9px / 8% / 8%） |
| 瀑布（局部流场区） | 5.66 px | 2.26% | 3.62% | PASS |
| 结论 | **pass = true** | | | 帧率 60 FPS 全程 |

> 手端短拖尾与腰下瀑布按设计保留轻微局部流场，因此单独列为流场区并给放宽阈值；头/肩/腰三个结构关键区漂移 < 1px、轮廓方差 < 0.5%。

## 6. 自动化测试

`python tests/run_all.py` → **27 个测试文件全部通过**（完整输出见 `E-tests-27.txt`）。
其中 `tests/test_shapes.py` 新增 E 段 21 条断言（人形同 seed 逐字节一致、预算 55%/27%、6 档位齐全、金粒全落 tier4、`calm/flowGate/goldK`、L2 流丝 5 条、L4 卡片 7 张 + 14 条光线、单 `LineSegments`、uniforms、Bloom 封顶、`ECHO.project`、`holo.css` z-index 24、管家空间隐藏、DEMO 人形保持 ≥4s 等），A–D 段原有断言全部保留。

## 7. 连续录屏（B）

`.uishot/rework_record.py`（9335 GPU 无头实例，tab 捕获 `MediaRecorder` MP4 H.264，30fps，1440×900，**不剪辑、不预渲染**）：`B-demo-10s.mp4`（10.90s，327 帧，10.2 MB）。
时间线（实测 `ECHO.dbg()`）：0.0s 星尘 → 0.6s 聆听能量核 → 2.6s 显形人形（约 3.3s 完成，`morph=1, calm=1`）→ 3.3–8.3s 稳态保持 5.0s（其中 5.5–7.9s 通过 `ECHO.level()` 喂入说话包络，bloom 峰值 1.20–1.22，结构清晰）→ 8.3s `STAGE.onReport()` 触发汇报（`PRESENTATION/hologram_array`，L4 全息卡 + 执行汇报卡）→ 10.4s 结束。全程 0 控制台错误 / 0 异常。

## 8. 8 小时长稳测试（进行中）

脚本 `.uishot/rework_soak.py`（独立 9335 实例，每 30s 切换一次形态并故意在中途打断过渡：stardust → energy_core → abstract_humanoid → nebula → ring → ribbon → hologram_array 循环；每 2s 采样、每 5 分钟读 GPU 显存/进程内存/系统内存；落盘 `.uishot/rw8h-soak.jsonl`）。
**状态：已启动后台运行（2026-12-17 15:44 起，计划 8 小时）。**

早期数据（运行 473.5s，16 次形态切换，234 条采样）：

| 指标 | 数值 |
|---|---|
| FPS 取值 | 58 或 60（58 出现在形态切换瞬间） |
| draw calls | 全程 19 |
| renderMs 最大 | 0.32 ms |
| JS 堆 | 19.24 – 32.97 MB（无上升趋势） |
| GPU 专用显存 | 428.2 MB（t=2s）→ 421.5 MB（t=303s） |
| Edge 进程工作集 | 697.2 MB → 679.4 MB |
| 系统内存 | 93% 不变 |
| 页面异常 / console.error | 0 |

收尾汇总命令（8 小时结束后）：

```bash
python .uishot/soak_summary.py .uishot/rw8h-soak.jsonl
```

输出：总时长、形态切换次数、FPS 分布、renderMs 分布、JS 堆/GPU 显存/工作集/系统内存的 起→止 与线性趋势、异常计数。若显存或堆出现持续单调上升（>10% 且趋势显著）则判为不稳定，需要进一步排查。
