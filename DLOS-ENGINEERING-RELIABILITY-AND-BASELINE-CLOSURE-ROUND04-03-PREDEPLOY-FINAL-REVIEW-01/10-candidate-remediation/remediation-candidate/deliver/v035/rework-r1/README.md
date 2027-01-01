# v0.35.3 返工第 1 轮交付 · abstract_humanoid 形体与稳态显形

> 范围边界：只改 `jarvis/ui/shapes/abstract_humanoid.js` 与 `jarvis/ui/echo.js` 两处；
> 不新增功能、不动后端 / 权限 / 审计 / WebSocket、不加依赖、draw call 仍为 19。

## 目录

| 文件 | 内容 |
| --- | --- |
| `A-humanoid-steady.png` | 稳态人形高清截图（1440×900 dpr=1，46,000 粒子，SPEAKING / abstract_humanoid / calm=1） |
| `A-humanoid-zoom-torso-hands.png` | 同一帧 2× 局部放大：胸口细环 + 暖金核心、5 条脉络、腰胯漏斗、掌形/四指/指尖光簇/短能量流 |
| `A-humanoid-steady-4s-sheet.jpg` | 稳态 0 / 1.1 / 2.2 / 3.3s 四帧拼图（4.3s 窗口内肉眼无位移） |
| `B-demo-10s.mp4` | 10.87s 无剪辑实时录屏（1440×900，MediaRecorder H.264，同一页面真实引擎渲染） |
| `B-demo-10s-sheet.jpg` | 录屏每 0.8s 抽帧拼图（星尘 → 聆听核心 → 显形 → 稳态 → 说话波动 → 汇报） |
| `B-demo-4.6s-steady.png` / `B-demo-6.6s-speaking.png` / `B-demo-9.2s-report.png` | 录屏关键帧原图 |
| `D-stardust.png` / `D-energy_core.png` / `D-nebula.png` / `D-ring.png` / `D-ribbon.png` / `D-hologram.png` | 其他 5 种形态（含星环/光带双变体）回归截图 |
| `D-reduced-motion-humanoid.png` | 减少动效模式人形（12,000 粒子，无拖尾）仍可辨 |
| `E-性能与测试报告.md` / `E-perf.json` / `E-steady-quant.json` / `E-tests-27.txt` / `E-soak-3h.jsonl` / `E-soak-3h-summary.json` | 性能、稳态量化、27 个测试文件结果、3.0h 长稳（计划 8h，按要求提前停止） |
| `F-代码修改报告.md` | 修改文件、参数表、与 v0.35.2 的差异说明 |

## 录屏时间线（`B-demo-10s.mp4`，共 10.87s）

| 时间 | 状态 | 画面 |
| --- | --- | --- |
| 0.0s | DORMANT / stardust | 首屏星尘螺旋光带 |
| 0.6s | LISTENING / energy_core | 聆听能量核（白热内核 + 暖金芯） |
| 2.6s | SPEAKING / abstract_humanoid | 星尘/能量核连续收敛成人形（逐粒子错峰，约 2.8s 完成） |
| 4.6s | 同上（稳态） | 身体锁定，仅 0.6% 呼吸 + 流丝脉冲 + 瀑布/手端短流 |
| 5.5–7.9s | 同上（说话包络） | `ECHO.level()` 喂入：关节节点局部脉动/微亮（bloom 峰值 1.20），形体不动 |
| 8.3s | PRESENTATION / hologram_array | 切全息阵列 + 执行汇报卡，保持到 10.4s |

## 与上一轮（v0.35.2，`deliver/v035/rework/`）的差异

- 结构可辨 → **体量可辨**：新增躯干/上臂/前臂/掌/胯内部体积层（占主体约 30%）、腰胯收束漏斗、
  胸口冷青内环 + 暖金外环、5 条 Catmull-Rom 有机脉络（带逐线暖色 `aW`）、脉络光珠、指尖光簇；
- 手部从"两个光球"改为 掌壳 + 掌内体积 + 四指 + 拇指 + 指尖光簇 + 手端短能量流；
- 线层从"统一淡暖"改为**逐线暖色权重**（臂 0.26 冷青 / 脊柱 0.46 / 颈 0.40 暖金），
  脊柱两股改为**错相位不闭合**的 S 股，不再围成"线框椭圆"；
- 引擎只动 2 处：线层 `aW` 属性（24 行内）+ 档位 cls3/cls4 尺寸与 alpha 微调。

## 已知限制（如实标注）

- 长稳计划 8h，实际运行 3.0h 后按用户指示提前停止（5360 行样本、0 异常、FPS mean 59.97、19 calls 恒定、
  JS 堆/GPU 显存有界；详见 E 报告第 6 节），不是完整 8 小时；
  60s 人形性能、6 形态 8s 回归、4.4s 稳态量化、10.87s 录屏均为本轮新测。
- 手指宽度约 0.008 世界单位（≈3px），在 46k 粒子下指缝可辨但不锐利；主要靠掌形轮廓 +
  指尖光簇 + 向下短流读出"手"，而不是单根手指。
