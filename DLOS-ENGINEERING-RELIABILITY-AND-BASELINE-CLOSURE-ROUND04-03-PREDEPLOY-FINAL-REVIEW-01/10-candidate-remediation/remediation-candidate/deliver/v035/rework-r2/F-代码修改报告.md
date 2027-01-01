# F · 代码修改报告（S1.5.1 整改 / 视觉第 2 轮 + 诊断增强）

改动文件仍只有 2 个：`jarvis/ui/shapes/abstract_humanoid.js`、`jarvis/ui/echo.js`。
本报告只列**相对第 1 轮（v0.35.3，commit 53e5432）**的增量；第 1 轮参数见 `deliver/v035/rework-r1/F-代码修改报告.md`。

---

## 1. `jarvis/ui/shapes/abstract_humanoid.js`

### 1.1 结构常量

| 常量 | 第 1 轮 | 本轮 | 目的 |
| --- | --- | --- | --- |
| `HEAD` | y 0.872, rx .136, ry .162, rz .134 | **y 0.866, rx .128, ry .152, rz .128** | 头略小、坐低，不再"悬浮球" |
| `NECK` | a y .578, ra .072, rb .055 | **a y .556, ra .086, rb .062** | 颈加粗（直径 .144→.172）、底端下探接斜方肌 |
| `CLAV` | b [.282,.452], ra .060, rb .064 | **b [.300,.446], ra .066, rb .070** | 斜方肌/锁骨延到肩峰 |
| `DELT`（新增） | — | **c [±.310,.448,.004], r [.070,.064,.062]** | 三角肌帽，连接肩峰与上臂 |
| `ARM.shoulder` | [.322,.434,.006] | [.320,.436,.006] | 对齐三角肌 |
| `ARM.palm` | [.376,−.176,.070] | [.376,−.174,.070] | — |
| `ARM.fingerRoot / fingerTip` | −.208 / −.300 | **−.204 / −.318** | 手指加长 |
| `ARM.thumbA / thumbB` | [.342,−.158,.068] / [.314,−.206,.080] | [.340,−.150,.066] / [.306,−.196,.078] | 拇指外展 |

### 1.2 暖金节点 `JOINTS`

| 节点 | 第 1 轮 r / w / halo | 本轮 r / w / halo |
| --- | --- | --- |
| 胸心 | .032 / .22 / .55 | **.024 / .13 / .62** |
| 头心 | .024 / .04 / .45 | **.022 / .02 / .40** |
| 双肩 | .024 / .14 / .58 @ (±.322,.434) | **.023 / .12 / .55 @ (±.310,.448)** |
| 双肘 | .021 / .11 / .60 | **.020 / .10 / .58** |
| 双腕 | .018 / .09 / .50 | **.017 / .08 / .48** |

`getMotionProfile().goldK` 0.48 → **0.40**（金粒压暗，配合引擎金增益下调，避免说话峰值白热）。

### 1.3 预算与分段权重

`FLOW_FRAC` 0.035 → **0.025**（星海 0.285 → 0.295，仍在测试约束 0.26–0.30 内）。

| 段 | 第 1 轮 | 本轮 | 说明 |
| --- | --- | --- | --- |
| 头 | .113 | **.106** | — |
| 颈 | .042 | **.050** | 加粗后同步加粒子 |
| 斜方肌/锁骨 + 三角肌 | .055 | **.070** | 55% 锁骨胶囊 + 45% 三角肌椭球（`pickTier(0.40,0.08)`，rim 0.40） |
| 躯干轮廓壳 | .207 | **.200** | — |
| 躯干内部体积 | .160 | **.155** | — |
| 手 | .110 | **.125** | 提高指形可辨度 |
| 胯/漏斗内部 | .030 | **.028** | — |
| 胸口细环 | .018 | .018 | 外环 42% R .058±.0035 **T_CONTOUR** warm .42；内环 58% R .040±.0025 **T_STRUCT** warm 0 |
| 脉络光珠 | .037 | **.020** | warm .30–.50，40% T_CONTOUR，减少黄斑感 |

### 1.4 手部（占主体 .125）

| 子部 | 比例 | 本轮参数 |
| --- | --- | --- |
| 掌壳 | 22% | `ellipsoidShell(palm, 0.034, 0.040, 0.018, rim 0.30)`，`pickTier(0.30,0.10)` |
| 掌内体积 | 10% | `ellipsoidVolume(0.034,0.040,0.018)`，90% T_INNER |
| 四指 | 50% | `x0 = palm.x + f·0.0290 → x1 = palm.x + f·0.0370`（f=(k%4)−1.5，扇形外张），`tipY = −0.318 + |f|·0.006`，`capsuleShell r 0.0088→0.0072 rim 0.52`，`pickTier(0.62,0.03)` |
| 指尖光簇 | 8% | 高斯 ±0.0045 / ±0.006 / ±0.0045 贴指尖，75% T_CONTOUR |
| 拇指 | 10% | `capsuleShell r 0.0110→0.0088 rim 0.45`，`pickTier(0.50,0.05)` |
| 手端短能量流 | `FLOW_FRAC=0.025` | `y = −0.322 − f·0.095`，`x = s·(0.376+0.008f) ± (0.022+0.034f)`，`z = 0.076+0.006f ± (0.012+0.036f)`（更短更窄，不遮指形） |

### 1.5 内部能量脉络（L2）

- 曲线：`armL/armR` 肩段控制点微调到三角肌中心（−0.292,0.450 / −0.358,0.382）；`neck` 改为带 ±0.016 侧向摆动的 S 曲线（终点随头下移到 0.866）；`spineL/spineR` 保持第 1 轮错相位不闭合两股。
- 每条线新增 `op`（逐线不透明度，见引擎 `aO`）与新的 `warm`：

| 线 | 点数 | warm | op | flow |
| --- | --- | --- | --- | --- |
| armL / armR | 37 / 37 | **0.08**（冷青） | **0.72** | 2.2 |
| spineL / spineR | 25 / 22 | **0.72**（暖金） | **0.80** | 1.9 |
| neck | 19 | **0.46** | **0.56** | 2.0 |

---

## 2. `jarvis/ui/echo.js`

### 2.1 线层逐线不透明度 `aO`（新增）

- 新增 `lineOm = new Float32Array(LINE_MAX*2)` + `lineGeo.setAttribute("aO", ...)`，VS `attribute float aO; varying float vO; vO = aO;`；
- FS `a = (0.22 + 0.30*pulse) * head * uLineOp * (0.90 + 0.35*vW) * vO;`
- `setLineLayer`：`lo = clamp(L.op ?? 1, 0, 1)` 写入；不传 `op` 的形态（hologram_array 等）默认 1，行为不变。
- 暖金线色改为**饱和金**：`warmC = mix(uGoldCol, vec3(1.0, 0.86, 0.60), 0.25)`（不引用粒子 uniform `uHot`，避免线材质缺 uniform 编译失败）。

### 2.2 金节点 / 节拍亮度（防说话峰值白热）

| 位置 | 第 1 轮 | 本轮 |
| --- | --- | --- |
| `vCol` 金增益 | `1 + aGold*0.42*uGoldMix*uGoldK` | **`1 + aGold*0.26*uGoldMix*uGoldK`** |
| `vCol` 节拍金增益 | `+ uBeat*aGold*0.5` | **`+ uBeat*aGold*0.28`** |
| `vA` 金增益 | `1 + aGold*0.62*uGoldMix*uGoldK` | **`1 + aGold*0.34*uGoldMix*uGoldK`** |
| 节点尺寸 `uLevel` 项 | `0.20*uLevel` | **`0.12*uLevel`** |
| 全局 `vA` 节拍项 | `1 + uBeat*0.45` | **`1 + uBeat*0.45*(1 − 0.8*uCalm)`**（稳态锁定的形态不吃节拍提亮） |
| Bloom 动态叠加 | `lv*0.12 + bt*0.28 + flash*0.80` | **`lv*0.10 + bt*0.18*(1 − 0.8*cur.calm) + flash*0.70`**（封顶常量仍为 1.60，测试断言不变） |

效果：人形说话包络（level≈0.45）时 bloom 峰值 1.20 → **0.99**，胸心保持暖金小核心 + 柔晕；其他形态（uCalm=0）公式退化为原行为。

### 2.3 诊断字段（只读，供 S1.5.1 审计）

- `ECHO.dbg()` 新增：`mem: { geo, tex, prog, passes }`（`renderer.info.memory` 与 `composer.passes.length`）、`frameMaxMs`（rAF 间隔 EMA，ms）、`frameN`、`hitch: [gt20, gt33, gt50]`（累计 >20/>33/>50ms 的帧数）；
- `ECHO._fx` 增加 `renderer, composer, scene, geo, lineGeo, lineMesh`（审计探针读取 WebGL 资源计数用）。
- 不改变任何渲染逻辑与对外契约。

---

## 3. 最终参数清单（r2 封版值，供视觉验收签字核对）

> 数据来源：`jarvis/ui/shapes/abstract_humanoid.js`、`jarvis/ui/echo.js`（本轮未再改动）；视角补充图见 `README.md`「补充视角说明」。

| 项 | 最终值 |
| --- | --- |
| 手部权重 / 掌壳 / 掌内体积 | `FLOW` 之外主体手占 0.125；掌壳 22% `ellipsoidShell(0.034, 0.040, 0.018, rim 0.30)`；掌内体积 10% `ellipsoidVolume(0.034, 0.040, 0.018)`（90% T_INNER） |
| 四指 | 50%；`x0 = palm.x + f·0.0290 → x1 = palm.x + f·0.0370`（`f = (k%4) − 1.5`，指尖间距 0.037）；`tipY = −0.318 + |f|·0.006`；`capsuleShell r 0.0072 rim 0.52`，`pickTier(0.62, 0.03)` |
| 指尖光簇 | 8%；高斯 σ (±0.0045, ±0.006, ±0.0045) 贴指尖，75% T_CONTOUR |
| 拇指 | 10%；`capsuleShell r 0.0088 rim 0.45`，`pickTier(0.50, 0.05)` |
| 手端短能量流 | `FLOW_FRAC = 0.025`；`y = −0.322 − f·0.095`，`x = s·(0.376 + 0.008f) ± (0.022 + 0.034f)`，`z = 0.076 + 0.006f ± (0.012 + 0.036f)` |
| 胸心节点 | `r 0.024 / w 0.13 / halo 0.62`；`goldK = 0.40`；金粒 `vCol` 增益 `1 + aGold·0.26·uGoldMix·uGoldK`，`vA` 增益 `1 + aGold·0.34·uGoldMix·uGoldK`；节点尺寸 `uLevel` 项 `0.12·uLevel` |
| 其他暖金节点 | 头心 .022/.02/.40；双肩 .023/.12/.55 @ (±.310,.448)；双肘 .020/.10/.58；双腕 .017/.08/.48 |
| 流丝颜色（L2） | 臂 `armL/armR` warm **0.08**（冷青）op **0.72**；脊柱 `spineL/spineR` warm **0.72**（暖金）op **0.80**；颈 `neck` warm **0.46** op **0.56**；暖金线色 `warmC = mix(uGoldCol, vec3(1.0, 0.86, 0.60), 0.25)`；FS `a = (0.22 + 0.30·pulse)·head·uLineOp·(0.90 + 0.35·vW)·vO` |
| Bloom | 封顶常量 **1.60**（`test_shapes.py` 断言值，未改）；稳态 **0.92**；说话包络（level≈0.45）峰值 **0.99**；动态叠加 `lv·0.10 + bt·0.18·(1 − 0.8·cur.calm) + flash·0.70` |
| 节拍项 | 全局 `vA`：`1 + uBeat·0.45·(1 − 0.8·uCalm)`（稳态锁定形态不吃节拍提亮） |
| 结构常量 | `HEAD` y 0.866 / rx .128 / ry .152 / rz .128；`NECK` y .556 / ra .086 / rb .062；`CLAV` b [.300,.446] ra .066 rb .070；`DELT` c [±.310,.448,.004] r [.070,.064,.062]；`ARM.fingerRoot/fingerTip` −.204 / −.318 |

## 4. 本轮（r2 补充）交付的视角证据

- `A-humanoid-front-1440.png`（正面）、`A-humanoid-threequarter-1440.png`（3/4，绕 Y 45°）、`A-humanoid-side-90-1440.png`（右侧 90°）、`A-humanoid-side-270-1440.png`（左侧 270°）。
- 采集口径：1440×900 dpr=1，GPU 无头 9334，服务 8843（隔离 data-dir），`ECHO.setState('SPEAKING', {form:'abstract_humanoid', autonomy:'DIRECT'})` 后 5.0 s；引擎相机固定正面，侧视通过将主粒子 Mesh 与 L2 流丝线层绕 Y 轴旋转获得（`modelViewMatrix` 生效），**不改引擎/不改相机**。
- 同帧诊断：`form=abstract_humanoid, morph=1, calm=1, count=46000, bloom=0.92, mem={geo:4,tex:15,prog:14,passes:3}, calls=19, renderMs=0.22, fps=60–61.3`。
- `P0-3-gate-off-badge.png`：与正面同帧，用于证明 `security.require_auth=false` 时顶部常驻橙色门禁关闭提示条。
- 视觉签字状态：**待 GPT 签字**（工程侧不代替）。
