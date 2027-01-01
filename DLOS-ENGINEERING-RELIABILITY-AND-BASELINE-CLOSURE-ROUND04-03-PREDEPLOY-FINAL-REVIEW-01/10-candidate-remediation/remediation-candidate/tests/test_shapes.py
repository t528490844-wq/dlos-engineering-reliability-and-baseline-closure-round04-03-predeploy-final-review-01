"""v0.35 S1：形态插件化回归测试（R1 / R2 / R5 / R7 + 六形态 / ring_ribbon 分支 / 六步序列）。

两部分：
  A. 真跑插件（node 动态 import ./shapes/index.js，纯数据生成器，不依赖浏览器）：
     6 个顶层插件 / 7 个内部形态键 / 生成器返回合法数据 / 配方与层声明齐全 /
     resolveVariant 与 resolveFormKey 的路由正确。
  B. 静态约束（源码扫描）：
     echo.js 里不再有任何形态生成器（形态不写死在引擎里）；
     插件源码不碰 renderer / geometry / composer / THREE / DOM（R1 / R7）；
     核心只通过 SHAPES 注册表装配（新增形态不需要改调度器）；
     life.html 的形态栏 / 六步演示序列符合冻结决策。
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHAPES_DIR = ROOT / "jarvis" / "ui" / "shapes"
ECHO = ROOT / "jarvis" / "ui" / "echo.js"
STAGE = ROOT / "jarvis" / "ui" / "stage.js"
INDEX = ROOT / "jarvis" / "ui" / "index.html"

ok_all = True


def check(name, cond, extra=""):
    global ok_all
    ok_all = ok_all and bool(cond)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('  ' + str(extra)) if extra else ''}")


# ============================================================ A. node 真跑插件
NODE_CHECK = r"""
import { SHAPES, resolveFormKey, splitFormKey, SHAPE_BY_ID } from './index.js';
const N = 4000;
const out = { shapes: [], errors: [] };
const GOLD = [3, 17, 99, 250, 1001, 2002, 3003];
for (const s of SHAPES) {
  const vs = Array.isArray(s.variants) && s.variants.length ? s.variants : [null];
  for (const v of vs) {
    const key = v ? s.id + ':' + v : s.id;
    try {
      const r = s.generate(N, 1, GOLD, v);
      const pos = r.pos, role = r.role, warm = r.warm || null;
      let bad = 0, roleBad = 0, warmBad = 0, zero = 0;
      for (let i = 0; i < N * 3; i++) if (!Number.isFinite(pos[i])) bad++;
      for (let i = 0; i < N; i++) {
        if (!Number.isFinite(role[i]) || role[i] < 0 || role[i] > 1) roleBad++;
        if (warm && !(warm[i] >= 0 && warm[i] <= 1)) warmBad++;
      }
      for (let i = 0; i < N; i++) {
        if (pos[i*3] === 0 && pos[i*3+1] === 0 && pos[i*3+2] === 0) zero++;
      }
      const t = s.generateTargets(N, 1, v);
      const mp = s.getMotionProfile(v) || {};
      const fp = s.getFieldProfile(v) || {};
      const vl = s.getVisualLayers(v) || [];
      const tr = s.getTransitionRecipe(null, key, v) || {};
      out.shapes.push({
        id: s.id, variant: v, key,
        posLen: pos.length, posIsF32: pos instanceof Float32Array, bad, roleBad, warmArr: !!warm, warmBad, zero,
        tIsF32: t instanceof Float32Array, tLen: t.length,
        mp: { body: mp.body, core: mp.core, drift: mp.drift, flow: mp.flow, gain: mp.gain },
        fp: { gravity: fp.gravity, swirl: fp.swirl, turbulence: fp.turbulence },
        layers: vl.map(x => ({ layer: x.layer, kind: x.kind })),
        tr: { arc: tr.arc, swirl: tr.swirl, noise: tr.noise, ySpread: tr.ySpread, duration: tr.duration },
        resolveRing: s.resolveVariant ? s.resolveVariant('spin_to_ring') : null,
        resolveSpeak: s.resolveVariant ? s.resolveVariant('speak_emphasize') : null,
      });
    } catch (e) {
      out.errors.push(key + ': ' + e.message);
    }
  }
}
out.ids = SHAPES.map(s => s.id);
out.byId = Object.keys(SHAPE_BY_ID).sort();
out.resolve = {
  ringMotion: resolveFormKey('ring_ribbon', 'spin_to_ring'),
  ribbonMotion: resolveFormKey('ring_ribbon', 'speak_emphasize'),
  presentMotion: resolveFormKey('ring_ribbon', 'present_expand'),
  ringLegacy: resolveFormKey('ring'),
  ribbonLegacy: resolveFormKey('ribbon'),
  idleLegacy: resolveFormKey('idle'),
  humanoidLegacy: resolveFormKey('humanoid'),
  key: resolveFormKey('ring_ribbon:ribbon'),
  unknown: resolveFormKey('nope_xyz'),
};
out.split = splitFormKey('ring_ribbon:ribbon');
out.split2 = splitFormKey('stardust');
/* v0.35.1 返工：人形确定性 / 档位预算 / 新字段 / 全息卡数据 */
const H = SHAPE_BY_ID['abstract_humanoid'];
const h1 = H.generate(N, 7, GOLD), h2 = H.generate(N, 7, GOLD), h3 = H.generate(N, 8, GOLD);
let same = true, diff = 0;
for (let i = 0; i < N * 3; i++) {
  if (h1.pos[i] !== h2.pos[i]) same = false;
  if (h1.pos[i] !== h3.pos[i]) diff++;
}
const tiers = [0, 0, 0, 0, 0, 0, 0];
let body = 0, sea = 0, nodeWarm = 0;
for (let i = 0; i < N; i++) {
  const t = Math.round(h1.tier ? h1.tier[i] : 0);
  if (t >= 0 && t <= 6) tiers[t]++;
  if (t === 6) sea++; else if (h1.role[i] <= 0.30) body++;
  if (GOLD.includes(i) && h1.tier[i] === 4) nodeWarm++;
}
const Hm = H.getMotionProfile();
const vlH = H.getVisualLayers();
const hol = SHAPE_BY_ID['hologram_array'];
const vlHol = hol.getVisualLayers();
const l4 = vlHol.find(x => x.layer === 'L4') || { params: { cards: [] } };
const l2h = vlHol.find(x => x.layer === 'L2') || { params: { lines: [] } };
const cards = l4.params.cards || [];
out.rework = {
  detSame: same, detDiff: diff,
  tierFrac: tiers.map(x => +(x / N).toFixed(3)),
  bodyFrac: +(body / N).toFixed(3), seaFrac: +(sea / N).toFixed(3), nodeGold: nodeWarm,
  calm: Hm.calm, flowGate: Hm.flowGate, goldK: Hm.goldK,
  fil: ((vlH.find(x => x.kind === 'neural_filaments') || { params: { lines: [] } }).params.lines || []).length,
  filLayers: vlH.map(x => x.layer + ':' + x.kind),
  cards: cards.length, cardIds: cards.map(c => c.id), cardZ: cards.map(c => c.z),
  cardAnchor: cards.length ? cards[0].anchor : null,
  holLines: (l2h.params.lines || []).length, holLayers: vlHol.map(x => x.layer + ':' + x.kind),
};
console.log(JSON.stringify(out));
"""


def run_node_check():
    tmp = Path(tempfile.mkdtemp(prefix="jarvis_shapes_"))
    try:
        for f in SHAPES_DIR.glob("*.js"):
            shutil.copy2(f, tmp / f.name)
        (tmp / "package.json").write_text('{"type":"module"}', encoding="utf-8")
        (tmp / "check.mjs").write_text(NODE_CHECK, encoding="utf-8")
        r = subprocess.run(["node", "check.mjs"], cwd=str(tmp), capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            print(r.stdout[-2000:])
            print(r.stderr[-2000:])
            return None
        return json.loads(r.stdout.strip().splitlines()[-1])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


print("=" * 66)
print("A. 插件真跑（node 动态 import shapes/index.js）")
print("=" * 66)
res = run_node_check()
check("node 能加载 shapes/index.js", res is not None)
if res is None:
    raise SystemExit(1)

EXPECT_IDS = ["stardust", "energy_core", "abstract_humanoid", "nebula", "ring_ribbon", "hologram_array"]
EXPECT_KEYS = ["stardust", "energy_core", "abstract_humanoid", "nebula", "ring_ribbon:ring",
               "ring_ribbon:ribbon", "hologram_array"]
check("六个顶层插件 ID 与顺序", res["ids"] == EXPECT_IDS, res["ids"])
check("插件注册表 SHAPE_BY_ID 一致", res["byId"] == sorted(EXPECT_IDS))
check("生成过程无异常", res["errors"] == [], res["errors"])
keys = [s["key"] for s in res["shapes"]]
check("内部形态键 7 个（ring_ribbon 拆 ring/ribbon）", keys == EXPECT_KEYS, keys)

for s in res["shapes"]:
    k = s["key"]
    check(f"{k} 生成器返回 Float32Array(N*3)", s["posIsF32"] and s["posLen"] == 12000, s["posLen"])
    check(f"{k} 位置全部有限且非退化零值", s["bad"] == 0 and s["zero"] < 40, f"bad={s['bad']} zero={s['zero']}")
    check(f"{k} role ∈ [0,1]", s["roleBad"] == 0, s["roleBad"])
    check(f"{k} warm 若存在则 ∈ [0,1]", s["warmBad"] == 0, f"warm={'yes' if s['warmArr'] else 'none'}")
    check(f"{k} generateTargets 返回 Float32Array(N*3)", s["tIsF32"] and s["tLen"] == 12000, s["tLen"])
    mp = s["mp"]
    check(f"{k} MotionProfile 数值合法",
          all(isinstance(mp[x], (int, float)) for x in ("body", "core", "drift", "flow", "gain"))
          and 0 <= mp["drift"] <= 1.5 and 0.3 <= mp["flow"] <= 2.0 and 0.4 <= mp["gain"] <= 1.2, mp)
    tr = s["tr"]
    check(f"{k} TransitionRecipe 字段齐全",
          all(isinstance(tr[x], (int, float)) for x in ("arc", "swirl", "noise", "ySpread", "duration"))
          and 0.1 <= tr["duration"] <= 1.5, tr)

by = {s["key"]: s for s in res["shapes"]}
check("ring_ribbon:ring 声明 L2 轨道层", any(x["layer"] == "L2" for x in by["ring_ribbon:ring"]["layers"]),
      by["ring_ribbon:ring"]["layers"])
check("ring_ribbon:ribbon 声明 L2 轨道层", any(x["layer"] == "L2" for x in by["ring_ribbon:ribbon"]["layers"]),
      by["ring_ribbon:ribbon"]["layers"])
check("hologram_array 声明 L4 holo_card（L3/L4 联动）",
      any(x["layer"] == "L4" and x["kind"] == "holo_card" for x in by["hologram_array"]["layers"]),
      by["hologram_array"]["layers"])
check("ring 的暖色权重覆盖主环（warm 非空）", by["ring_ribbon:ring"]["warmArr"])
check("ribbon 的暖色权重覆盖金股/节点（warm 非空）", by["ring_ribbon:ribbon"]["warmArr"])

print()
print("=" * 66)
print("B. 变体路由 / 旧名兼容")
print("=" * 66)
R = res["resolve"]
check("ring_ribbon + spin_to_ring → ring_ribbon:ring", R["ringMotion"] == "ring_ribbon:ring", R["ringMotion"])
check("ring_ribbon + speak_emphasize → ring_ribbon:ribbon", R["ribbonMotion"] == "ring_ribbon:ribbon", R["ribbonMotion"])
check("ring_ribbon + present_expand → ring_ribbon:ribbon", R["presentMotion"] == "ring_ribbon:ribbon", R["presentMotion"])
check("旧名 ring → ring_ribbon:ring", R["ringLegacy"] == "ring_ribbon:ring", R["ringLegacy"])
check("旧名 ribbon → ring_ribbon:ribbon", R["ribbonLegacy"] == "ring_ribbon:ribbon", R["ribbonLegacy"])
check("旧名 idle → stardust", R["idleLegacy"] == "stardust", R["idleLegacy"])
check("旧名 humanoid → abstract_humanoid", R["humanoidLegacy"] == "abstract_humanoid", R["humanoidLegacy"])
check("内部键原样通过", R["key"] == "ring_ribbon:ribbon", R["key"])
check("未知形态 → null", R["unknown"] is None, R["unknown"])
check("splitFormKey('ring_ribbon:ribbon')",
      res["split"] == {"shapeId": "ring_ribbon", "variant": "ribbon"}, res["split"])
check("splitFormKey('stardust')", res["split2"] == {"shapeId": "stardust", "variant": None}, res["split2"])
check("ring_ribbon.resolveVariant(spin_to_ring)=ring", by["ring_ribbon:ring"]["resolveRing"] == "ring")
check("ring_ribbon.resolveVariant(speak_emphasize)=ribbon", by["ring_ribbon:ring"]["resolveSpeak"] == "ribbon")

print()
print("=" * 66)
print("C. 形态不写死在引擎里（静态约束）")
print("=" * 66)
echo_src = ECHO.read_text(encoding="utf-8")
check("echo.js 不含任何 build* 形态生成器",
      re.search(r"function\s+build(Idle|Core|Humanoid|Nebula|Ring|Ribbon|Hologram)", echo_src) is None)
check("echo.js 不按名字硬编码形态表（无 formCache.idle 等）",
      re.search(r"formCache\.(idle|core|humanoid|nebula|ring|ribbon|hologram|stardust|energy_core|abstract_humanoid|ring_ribbon|hologram_array)\b", echo_src) is None)
check("echo.js 通过 SHAPES 注册表循环装配", "for (const shape of SHAPES)" in echo_src)
check("echo.js 读取插件配方 getTransitionRecipe", "getTransitionRecipe(" in echo_src)
check("echo.js 读取插件层声明 getVisualLayers", "getVisualLayers(" in echo_src)
check("echo.js 读取插件运动画像 getMotionProfile", "getMotionProfile(" in echo_src)
check("echo.js 用 resolveFormKey 解析顶层 ID/子形态", "resolveFormKey(" in echo_src)
check("echo.js 不含隐藏/显示切换（R2：无双槽之外的开关）",
      re.search(r"\.visible\s*=", echo_src) is None and "opacity = 0" not in echo_src)
check("echo.js 保留两槽 Morph 写入 aA/aB", "aA.set(" in echo_src and "aB.set(" in echo_src)
check("PRESENTATION 缺省形态不是人形（决策 1）",
      re.search(r"PRESENTATION:\s*\{\s*form:\s*\"hologram_array\"", echo_src) is not None)

def strip_comments(src: str) -> str:
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return re.sub(r"(?m)^\s*//.*$", "", src)


PLUGIN_FILES = ["stardust.js", "energy_core.js", "abstract_humanoid.js", "nebula.js",
                "ring_ribbon.js", "hologram_array.js"]
BANNED = r"\b(THREE|renderer|composer|WebGLRenderer|EffectComposer|BufferGeometry|InstancedBufferGeometry|document\.|window\.|addEventListener|createElement|innerHTML)\b"
for name in PLUGIN_FILES:
    src = strip_comments((SHAPES_DIR / name).read_text(encoding="utf-8"))
    check(f"{name} 不触碰渲染器/几何体/合成器/DOM（R1/R7）", re.search(BANNED, src) is None)
    check(f"{name} 只 import base.js", re.findall(r'from\s+"([^"]+)"', src) == ["./base.js"])
    check(f"{name} 不新增 draw call / 着色器",
          re.search(r"drawArrays|drawElements|gl\.|ShaderMaterial|fragmentShader|vertexShader", src) is None)

base_src = strip_comments((SHAPES_DIR / "base.js").read_text(encoding="utf-8"))
check("base.js 不含渲染/DOM 依赖", re.search(BANNED, base_src) is None)
idx_src = (SHAPES_DIR / "index.js").read_text(encoding="utf-8")
check("index.js 导出 SHAPES / SHAPE_BY_ID / LEGACY / resolveFormKey / splitFormKey",
      all(k in idx_src for k in ("export const SHAPES", "export const SHAPE_BY_ID", "export const LEGACY",
                                 "export function resolveFormKey", "export function splitFormKey")))
check("index.js 的 LEGACY 覆盖 ring / ribbon / idle / humanoid",
      all(k in idx_src for k in ("ring:", "ribbon:", "idle:", "humanoid:")))

print()
print("=" * 66)
print("D. 主舞台（index.html / stage.js）：形态栏 + 六步演示 + 空间切换")
print("=" * 66)
stage_src = STAGE.read_text(encoding="utf-8")
idx_src2 = INDEX.read_text(encoding="utf-8")
btns = re.findall(r'data-form="([^"]+)"', idx_src2)
check("主舞台形态栏 7 个按钮 = 7 个内部形态键", btns == EXPECT_KEYS, btns)
m = re.search(r"var DEMO = \[(.*?)\];", stage_src, re.S)
demo = re.findall(r'state:\s*"([A-Z]+)",\s*form:\s*"([^"]+)"', m.group(1)) if m else []
expect_demo = [("DORMANT", "stardust"), ("LISTENING", "energy_core"), ("SPEAKING", "abstract_humanoid"),
               ("MORPHING", "nebula"), ("MORPHING", "ring_ribbon:ring"), ("SPEAKING", "abstract_humanoid"),
               ("DORMANT", "stardust")]
check("六步主演示 7 节点序列与冻结决策一致", demo == expect_demo, demo)
check("主演示不含 ribbon（ribbon 单独调用）", all(f != "ring_ribbon:ribbon" for _, f in demo))
check("stage.js 监听 lifeform.state_changed 同步 HUD", "lifeform.state_changed" in stage_src)
check("stage.js 的 LIFE 接口暴露 form()（ribbon 分支可独立调用）", "form: setForm" in stage_src)
check("主舞台默认空间为 life（body[data-space=\"life\"]）", 'data-space="life"' in idx_src2)
check("主舞台含三空间切换按钮", all(f'data-space-btn="{x}"' in idx_src2 for x in ("life", "presence", "steward")))
check("主舞台含汇报全息卡 #report（非调试框）", 'id="report"' in idx_src2 and "rpTitle" in idx_src2)
check("主舞台复用旧工作台页面（管家空间）", all(f'id="page-{x}"' in idx_src2 for x in ("chat", "logs", "memory", "security", "settings")))
check("确认弹窗 #confirmLayer 仍在主舞台页内", 'id="confirmLayer"' in idx_src2 and 'id="cfYes"' in idx_src2 and 'id="cfNo"' in idx_src2)
check("主舞台不再加载旧的独立页脚本（无 life.html）", "life.html" not in idx_src2)
# 层级：舞台元素 <= 40，确认弹窗 700（R4）。先剥掉注释再扫，避免注释里的层级表误命中。
stage_css = strip_comments((ROOT / "jarvis" / "ui" / "stage.css").read_text(encoding="utf-8"))
check("stage.css 把确认弹窗 z-index 抬到 700（高于舞台全部元素）",
      re.search(r"#confirmLayer[^{]*\{[^}]*z-index:\s*700", stage_css, re.S) is not None)
zs = [int(x) for x in re.findall(r"z-index:\s*(\d+)", stage_css)]
check("stage.css 无任何舞台元素 z-index ≥ 600", all(z < 600 for z in zs if z != 700), sorted(set(zs)))

print()
print("=" * 66)
print("E. v0.35.1 返工：人形确定性 / 档位预算 / 线层 / 全息卡 / 亮度封顶")
print("=" * 66)
RW = res["rework"]
check("abstract_humanoid 同 seed 生成完全一致（稳态确定性）", RW["detSame"])
check("abstract_humanoid 不同 seed 生成不同（seed 生效）", RW["detDiff"] > 1000, RW["detDiff"])
tf = RW["tierFrac"]
check("人形粒子预算：主体 52–60% / 星海 26–30%",
      0.52 <= RW["bodyFrac"] <= 0.60 and 0.26 <= RW["seaFrac"] <= 0.30,
      f"body={RW['bodyFrac']} sea={RW['seaFrac']}")
check("人形档位齐全（轮廓/结构/内部/节点/流动/星海均有粒子）",
      tf[1] > 0.05 and tf[2] > 0.2 and tf[3] > 0.01 and tf[4] > 0 and tf[5] > 0.05 and tf[6] > 0.2, tf)
check("金色粒子全部落在能量节点档（tier=4）", RW["nodeGold"] == len([3, 17, 99, 250, 1001, 2002, 3003]), RW["nodeGold"])
check("abstract_humanoid 声明 calm=1 / flowGate=1 / goldK<0.6（稳态锁 + 金粒压暗）",
      RW["calm"] == 1 and RW["flowGate"] == 1 and 0.3 <= RW["goldK"] < 0.6,
      f"calm={RW['calm']} flowGate={RW['flowGate']} goldK={RW['goldK']}")
check("abstract_humanoid 声明 L2 neural_filaments（3–5 条内部流丝）",
      RW["filLayers"] == ["L2:neural_filaments"] and 3 <= RW["fil"] <= 5, f"{RW['filLayers']} n={RW['fil']}")
check("hologram_array 声明 L4 holo_card + L2 circuit_lines",
      "L4:holo_card" in RW["holLayers"] and "L2:circuit_lines" in RW["holLayers"], RW["holLayers"])
check("hologram_array 7 张卡片、id 齐全、有前后景深（z 不全相同）",
      RW["cards"] == 7 and sorted(RW["cardIds"]) == sorted(["report", "memory", "tasks", "system", "model", "voice", "security"])
      and len(set(round(z, 2) for z in RW["cardZ"])) >= 5, RW["cardIds"])
check("hologram_array 卡片带锚点（光线连接点）", isinstance(RW["cardAnchor"], list) and len(RW["cardAnchor"]) == 3)
check("hologram_array 电路光线 14 条（7 卡 × 2 锚点）", RW["holLines"] == 14, RW["holLines"])

# 引擎侧：线层只 1 个 LineSegments / 稳态 uniforms / Bloom 封顶 / 全息卡 DOM 层
check("echo.js 只有 1 个 LineSegments（L2 线层，draw call 最多 +1）", echo_src.count("new THREE.LineSegments(") == 1)
check("echo.js 保留 renderer.info 统计 draw call", "renderer.info.reset()" in echo_src and "renderer.info.autoReset = false" in echo_src)
check("echo.js 稳态 uniforms：uCalm / uFlowGate / uGoldK / uStagger",
      all(k in echo_src for k in ("uCalm:", "uFlowGate:", "uGoldK:", "uStagger:")))
check("echo.js 稳态锁 bodyGate 与逐粒子错峰 pm 存在", "bodyGate" in echo_src and "uStagger" in echo_src)
check("echo.js Bloom 阈值 0.62 / 强度 0.92 / 动态强度封顶 1.60",
      "0.92, 0.50, 0.62)" in echo_src and "Math.min(1.60, cur.bloom" in echo_src)
check("echo.js 提供 ECHO.project（L4 卡片投影对齐）", "project(x, y, z)" in echo_src)
holo_js = (ROOT / "jarvis" / "ui" / "holo.js").read_text(encoding="utf-8")
holo_css = strip_comments((ROOT / "jarvis" / "ui" / "holo.css").read_text(encoding="utf-8"))
check("index.html 加载 holo.css / holo.js 并含 #holoCards 容器",
      "/ui/holo.css" in idx_src2 and "/ui/holo.js" in idx_src2 and 'id="holoCards"' in idx_src2)
check("holo.js 读 ECHO.layers() 的 L4 holo_card 并用 ECHO.project 定位",
      "holo_card" in holo_js and "ECHO.project" in holo_js and "ECHO.layers()" in holo_js)
check("holo.css 全息卡层 z-index 24（< 600，低于汇报卡/确认层）",
      re.search(r"#holoCards[^{]*\{[^}]*z-index:\s*24", holo_css, re.S) is not None)
check("holo.css 管家空间隐藏全息卡", 'data-space="steward"' in holo_css and "display: none" in holo_css.replace("display:none", "display: none"))
demo_ts = [int(t) for t in re.findall(r"\{\s*t:\s*(\d+),", m.group(1))] if m else []
check("stage.js 六步演示：人形稳态保持 ≥ 4s（禁止频繁横跳）",
      len(demo_ts) == 7 and demo_ts[3] - demo_ts[2] >= 4000 and demo_ts[6] - demo_ts[5] >= 3500, demo_ts)

print()
if ok_all:
    print("  test_shapes: 全部通过")
    sys.exit(0)
print("  test_shapes: 有失败项")
sys.exit(1)
