/* ============================================================
 * Digital Life Engine v0.35 · 形态插件注册表（shapes/index.js）
 * 六个顶层形态 ID（顺序即展示顺序）：
 *   01 stardust / 02 energy_core / 03 abstract_humanoid /
 *   04 nebula / 05 ring_ribbon（内部 ring | ribbon）/ 06 hologram_array
 * 新增形态 = 新增一个模块 + 在这里注册一行；核心调度器不改（R5 回归见 tests/test_shapes.py）。
 * ============================================================ */
import { stardust } from "./stardust.js";
import { energy_core } from "./energy_core.js";
import { abstract_humanoid } from "./abstract_humanoid.js";
import { nebula } from "./nebula.js";
import { ring_ribbon } from "./ring_ribbon.js";
import { hologram_array } from "./hologram_array.js";

export const SHAPES = [
  stardust,
  energy_core,
  abstract_humanoid,
  nebula,
  ring_ribbon,
  hologram_array,
];

export const SHAPE_BY_ID = {};
for (const s of SHAPES) SHAPE_BY_ID[s.id] = s;

/* 旧名 / 别名 → 内部形态键（formCache 的 key）。
   ring_ribbon 的键形如 "ring_ribbon:ring" / "ring_ribbon:ribbon"。 */
export const LEGACY = {
  idle: "stardust",
  core: "energy_core",
  humanoid: "abstract_humanoid",
  nebula: "nebula",
  ring: "ring_ribbon:ring",
  ribbon: "ring_ribbon:ribbon",
  hologram: "hologram_array",
  stardust: "stardust",
  energy_core: "energy_core",
  abstract_humanoid: "abstract_humanoid",
  hologram_array: "hologram_array",
  ring_ribbon: "ring_ribbon",
};

/* 把任意形态名（顶层 ID / 旧名 / 带冒号的键）+ motion 解析成内部键。
   未知形态 / 未知子形态一律返回 null（调用方据此忽略非法输入）。 */
export function resolveFormKey(name, motion) {
  if (!name) return null;
  let n = LEGACY[name] || name;
  if (n === "ring_ribbon") {
    const shape = SHAPE_BY_ID.ring_ribbon;
    const v = shape && shape.resolveVariant ? shape.resolveVariant(motion || "") : "ring";
    n = "ring_ribbon:" + v;
  }
  const sp = splitFormKey(n);
  const shape = SHAPE_BY_ID[sp.shapeId];
  if (!shape) return null;
  if (sp.variant != null) {
    if (!Array.isArray(shape.variants) || shape.variants.indexOf(sp.variant) < 0) return null;
  }
  return n;
}

/* 内部键 → { shape, variant } */
export function splitFormKey(key) {
  const i = String(key || "").indexOf(":");
  if (i < 0) return { shapeId: key, variant: null };
  return { shapeId: key.slice(0, i), variant: key.slice(i + 1) };
}

export function topLevelFormId(key) {
  return splitFormKey(key).shapeId;
}
