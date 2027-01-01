# v0.35.2 · S1.5 专项返工交付物（`deliver/v035/rework/`）

| 编号 | 文件 | 说明 |
|---|---|---|
| A | `A-humanoid-steady.png` | 稳态人形截图（1440×900，SPEAKING / abstract_humanoid，对应原演示 16.5–18s 的形态）：头、颈、斜方肌肩线、双臂、肘腕、双手手指、胸廓、腰线、髋、垂直瀑布、8 处暖金节点、5 条内部神经流丝、星海背景 |
| A | `A-humanoid-steady-2s-sheet.jpg` | 稳态连续 2.5s 抽 4 帧（肉眼稳定性对照；量化见 `E-steady-quant.json`） |
| B | `B-demo-10s.mp4` | 10.90s 连续录屏（1440×900，30fps，H.264，不剪辑/不预渲染/不隐藏切换）：星尘 → 聆听核心 → 显形人形（稳态保持 5.0s，其中 5.5–7.9s 说话包络响应）→ 汇报（hologram_array + L4 全息卡 + 执行汇报） |
| B | `B-demo-10s-sheet.jpg` | 录屏 0.45s 间隔抽帧拼图（全时间线目检） |
| B | `B-demo-7.2s-speaking.png` / `B-demo-10.4s-report.png` | 说话波动关键帧 / 汇报全息卡关键帧（原分辨率） |
| C | `C-hologram-array.png` / `C-hologram-array-crop.png` | 全息阵列截图与裁剪：7 张 3D 弧形悬浮卡（前后景深）、L4 DOM 业务文字（今日汇报/记忆/任务/系统/模型/语音/安全，真实数据）、粒子边框 + 金角点、连接核心的细光线（L2 线层 + 粒子光线） |
| D | `D-stardust.png` `D-energy_core.png` `D-nebula.png` `D-ring.png` `D-ribbon.png` | 其他形态回归截图（同一实例同一会话连续切换拍摄） |
| D | `D-reduced-motion-humanoid.png` | `prefers-reduced-motion: reduce` 模式下的人形（12,000 粒子、无拖尾、静态；仍清晰可辨） |
| E | `E-性能与测试报告.md` | RX 9070 XT 实测（1440×900：60s 人形 60.01 FPS / 1% Low 59.43 / 0 卡顿 / renderMs 0.177ms / 19 calls / 显存与内存口径）、各形态 8s、减少动效、稳态量化、8h 长稳（进行中 + 汇总命令） |
| E | `E-perf.json` `E-steady-quant.json` `E-tests-27.txt` | 性能原始 JSON、稳态量化 JSON、27 项测试完整输出（全部通过） |
| F | `F-代码修改报告.md` | 修改文件/原因、粒子分布参数、Shader 参数、稳态不扭曲的保证、其他形态不回退的保证、红线自查 |

## 复现命令

```bash
# 形态截图（GPU 无头 9334，服务 8843）
python .uishot/rework_shot.py final 8843
# 稳态量化（连续 ≥2.5s 采帧 → 头/肩/腰/手/瀑布 质心漂移与轮廓方差）
python .uishot/rework_steady.py rw 8843 2.6
# 性能（人形 60s + 各形态 8s + 减少动效 10s）
python .uishot/rework_perf.py rw 8843 60
# 连续录屏（独立 9335 实例，tab 捕获 MP4）
python .uishot/rework_record.py rw-demo 8843
python .uishot/rec_frames.py .uishot/rw-demo.mp4 rw-demo 0.45 6
# 8 小时长稳（独立 9335 实例；结束后汇总）
python .uishot/rework_soak.py rw8h 8 8843
python .uishot/soak_summary.py .uishot/rw8h-soak.jsonl
# 全量测试
python tests/run_all.py
```

## 口径与限制（务实标注）

- WebGL2 拿不到 GPU 帧时间与显存查询：GPU 帧时间**未直接测量**，以 rAF 帧间隔 P50/P95/P99/max 作为帧节奏代理；`renderMs` 是 **CPU 提交耗时**；GPU 显存来自 Windows 性能计数器 `\GPU Process Memory(pid_*)\Dedicated Usage`（Edge GPU 进程专用显存）；GPU 型号来自 `WEBGL_debug_renderer_info`。
- 录屏中的"说话波动"通过真实 `ECHO.level()` 接口喂入说话包络（`stage.js` 平时由麦克风音量驱动同一接口），其余状态/形态切换、汇报卡、全息卡数据均走真实路径。
- 8 小时长稳测试在交付时仍在后台运行，`.uishot/rw8h-soak.jsonl` 持续写入；结束后运行 `soak_summary.py` 得到完整趋势。
