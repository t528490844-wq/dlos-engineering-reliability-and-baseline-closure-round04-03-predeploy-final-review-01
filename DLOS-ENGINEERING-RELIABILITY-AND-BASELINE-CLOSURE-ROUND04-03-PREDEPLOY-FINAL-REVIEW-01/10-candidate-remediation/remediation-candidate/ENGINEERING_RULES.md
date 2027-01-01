# ENGINEERING_RULES.md — Digital Life OS 工程红线（v0.35 起生效）

本文件是 Digital Life Engine 的硬约束。任何阶段（S1–S5 及以后）的改动都不得违反；
违反任一条即视为打回项，即使功能"看起来能用"。

最高愿景见 `docs/曙光计划-数字生命承载环境总纲.md`（2026-12-19 产品 Owner 确立）。本文件红线与各阶段冻结定义不得与之冲突：**愿景定方向，红线定边界，冻结定义定口径**。

配套回归：`tests/test_shapes.py`（R1 / R2 / R5 / R7 的自动化断言）、
`tests/test_static.py`（静态资源边界）、`tests/run_all.py`（全量）。

---

## R1 · 插件不得直接控制 Renderer / Geometry / Composer

形态插件（`jarvis/ui/shapes/*.js`）只允许：

- `import * as base from "./base.js"`（纯数学 / 采样工具）
- 返回数据：`generate()` → `{ pos, role, warm? }`、`generateTargets()` → `Float32Array`
- 返回配方：`getMotionProfile / getFieldProfile / getVisualLayers / getTransitionRecipe`
- `resolveVariant(motion)`

插件源码中不得出现 `THREE`、`renderer`、`composer`、`WebGLRenderer`、`EffectComposer`、
`BufferGeometry`、`gl.`、`ShaderMaterial`、`vertexShader / fragmentShader`、
`document.` / `window.` / `addEventListener` / `createElement` / `innerHTML`。
（自动化：`tests/test_shapes.py` 的 C 段，按文件扫描。）

## R2 · 所有形态转换必须连续双槽 Morph，禁止隐藏旧 / 显示新

- 唯一允许的切换路径是核心的两槽 `aA`（当前）→ `aB`（目标）+ `uMorph` 指数收敛。
- `setForm` 必须先固化 `aA += (aB - aA) * m` 再写入新 `aB`，中途打断从当前位置重新出发。
- 禁止通过 `visible` / `opacity` / 切换对象组来"换形态"；禁止瞬间替换（`instant` 只允许用于首帧初始化与减少动效 `REDUCED`）。
- 过渡配方（弧线 / 漩涡 / 湍流 / 上下错落 / 时长）由目标插件的 `getTransitionRecipe` 提供，核心只消费数值。

## R3 · AI 不得直接修改 Shader Uniform 或绕过策略引擎

- AI / 后端只输出 `intent / context / confidence`，不得直接写 `uniforms.*`、不得直接调用 `setForm`。
- 视觉参数（形态 / 主题 / 动效 / 强度）必须经 Form Strategy Engine（S2 起）校验后由 Digital Life Engine 广播。
- 引擎本地计数不得冒充权威 `seq`；`seq` 由 Python 服务端统一发号（S2）。

## R4 · L0–L3 权限确认不得被任何沉浸场景遮挡 / 隐藏 / 降 z-index / 自动确认

- 权限确认弹窗（L0–L3）永远位于最上层且可点击；`PRESENTATION`、全息阵列、任何场景切换都不得覆盖、隐藏、降低 `z-index` 或代为确认。
- S2 起自动化断言：`scene = "presentation"` 时确认弹窗仍可见、可点、可键盘操作。
- 形态自主权 ≠ 行动自主权：形态可以自主变化，工具 / 文件 / 终端仍走 L0–L3。

## R5 · 新形态不能破坏已有形态，必须有自动回归测试

- 新增形态 = 新增一个 `shapes/<id>.js` 模块 + 在 `shapes/index.js` 的 `SHAPES` 注册一行；
  不得修改 `echo.js` 的调度器 / 着色器 / 双槽 Morph 来适配某个具体形态。
- 每个插件必须实现：`id / name / variants / generate / generateTargets / resolveVariant /
  getMotionProfile / getFieldProfile / getVisualLayers / getTransitionRecipe`。
- `tests/test_shapes.py` 会真跑全部插件（node 动态 import）并断言数据合法、路由正确、旧名兼容；
  任何新形态合入前必须让该测试全绿，并补自己的断言。

## R6 · 减少动效 / GPU 降级 / 窗口失焦时不能退化成无辨识度噪点

- `prefers-reduced-motion`：`uTime` 固定、音频归零、`morph` 瞬时、拖尾关闭、实例数压缩到 12000 —— 但必须保留当前形态的**核心轮廓 / 形态识别 / 基本运动语言**（静态帧也要认得出是星环 / 人形 / 全息阵列）。
- GPU 降级（`fps < 42` 砍 `instanceCount`）：均匀降采样（`perm` 置换），不得只砍某个形态的骨架。
- 窗口失焦 / 后台：不得清空画面或输出随机噪点。

## R7 · 插件只返回数据与配方

粒子调度、资源分配、双槽 Morph、渲染调度全部归核心：

- 插件不得新增 draw call、不得自建几何体 / 材质 / 通道、不得写 uniform；
- `getVisualLayers()` 只做**声明**（layer / kind / params），由核心（及 S3 的 L4 层）决定怎么画；
- 暖色权重 `warm[]`、角色 `role[]` 都只是每个粒子的数值，颜色混合在核心 Shader 里完成。

---

## 一票否决项（与红线并列）

- T-pose（双臂平举的"机器人站姿"）
- 单色青（没有暖金 / 暖白点睛）
- 调试框冒充汇报卡
- 新增形态需要改核心死代码
- 状态焊死人形（`PRESENTATION` 等状态不得隐式等于"必须人形"）
- 拿静态图 / GIF / 预渲染冒充实时运行录屏
