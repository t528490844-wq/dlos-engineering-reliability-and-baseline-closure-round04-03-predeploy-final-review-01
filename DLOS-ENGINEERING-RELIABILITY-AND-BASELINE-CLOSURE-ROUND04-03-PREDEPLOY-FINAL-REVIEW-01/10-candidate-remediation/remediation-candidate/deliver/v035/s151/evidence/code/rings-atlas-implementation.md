# 字形图集实现说明（摘自 P1-1-工作集增长排查.md §7.6.3，最终版）

#### 7.6.3 字形图集实现核查（回答"是否按字号/颜色/DPR 反复重建、离屏 canvas 是否释放、有无缓存上限"）

代码：`jarvis/ui/rings.js`（245 行，修复提交 `73079fe`；diff 见证据包 `code/rings-45a69d7-to-73079fe.diff`）。

- **预渲染对象**：`buildAtlas()` 对 `RINGS` 中实际出现的字号（8、9 两种）各建 1 张离屏 `<canvas>`，每张 `29 列（GLYPHS）× 3 行（颜色）` 字形格；`cellCss = ceil(size*1.7)`、`cellDev = ceil(cellCss * atlasDpr())`，`atlasDpr() = min(devicePixelRatio, 1.5)`。
- **重建触发条件**：`draw()` 中仅 `if (!ATLAS || ATLAS.dpr !== atlasDpr()) buildAtlas();` —— 只有 **DPR 变化**（或首次）才重建；**不按帧、不按字号、不按颜色**反复重建。`resize()` 只改 `cv.width/height`（会清空画布）并**不清 `ATLAS`**；`ATLAS` 是模块级单份对象（无多字号/多 DPR 缓存数组，无缓存上限问题——只存当前 DPR 一份，旧对象在替换时失去引用）。
- **离屏 canvas / 纹理释放**：使用 2D canvas（`document.createElement("canvas")` + `getContext("2d")`），**不创建 WebGL 纹理**；DPR 变化时 `ATLAS` 被整体替换，旧离屏 canvas 仅由旧 `ATLAS` 引用，替换后成为垃圾回收对象（无显式 `width=0` 释放代码，依赖 GC；8h 内 DPR 恒 1，实际未发生重建）。`renderer.info.memory` 恒 `{geo:4, tex:15, prog:14}`、`passes 3`、`calls 19`、`canvas 4` 全程不变，无纹理/几何/程序累积。
- **与泄漏的关系**：修复前每帧 322 次 `ctx.fillText`（`strokeText` 为 0）触发 Chromium 文本光栅/字形缓存持续新建 64 KB 匿名共享映射；修复后改为 `drawImage(ATLAS, ...)`，`fix2` 中 64 KB 区段恒 6 / 9、committed `mapped:RW` 恒定，8h 内 64 KB 区段无累积。
