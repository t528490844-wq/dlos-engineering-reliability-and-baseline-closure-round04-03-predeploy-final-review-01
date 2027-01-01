/* ============================================================================
 * Echo —— 数字生命粒子场（Three.js r160 + EffectComposer 后处理）
 *
 *   RenderPass → AfterimagePass（拖影） → UnrealBloomPass（辉光） → 屏幕
 *
 * v0.35 架构：形态插件化（shapes/*.js，6 个顶层 ID）+ 四维解耦 + 两槽 Morph
 *   核心只负责：粒子调度 / 资源分配 / 两槽 Morph / 渲染调度 / 事件；
 *   形态目标、运动语言、场参数、视觉层声明、过渡配方全部来自插件（R1/R7）。
 *
 * v0.34 架构：四维解耦 + 两槽 Morph
 *   State  （DORMANT/AWAKENING/LISTENING/THINKING/SPEAKING/PRESENTATION/MORPHING/ALERT）
 *   Form   （idle 星尘 / core 能量核 / humanoid 半身+瀑布 / nebula 星云 / ring 星环 / ribbon 光带）
 *   Theme  （deep_ocean 冷青 + 暖金点睛）
 *   Autonomy（AUTO 自主 / DIRECT 用户指定 / PRESENTATION 仪式）
 *
 *   State 决定"正在做什么"（动效/辉光/透明度/行波），Form 决定"以什么形态呈现"，
 *   Theme 决定"用什么材质颜色"，Autonomy 决定"谁选了形态"。四者互不焊死：
 *   SPEAKING 可以是人形，也可以是星云 —— 状态不再等于形态。
 *
 * 形态切换：两槽交叉（aA 当前 / aB 目标 / uMorph 进度）。切换时把当前插值位置
 * 固化进 aA，再把新形态写进 aB，进度归零收敛；中途打断就是从当前插值位置
 * 重新出发。GPU 只维护两套位置，形态数量不受槽数限制 —— 加星云/星环不再
 * 需要改着色器。过渡期用 sin(π·uMorph) 驱动弧线旋转 + 噪声湍流，不是直线平移。
 *
 * 金色：粒子身份里约 4% 是"暖金粒子"（aGold=1），各形态里集中到点睛位置
 * （人形：头心/胸心/肩肘腕关节簇；能量核：白热内核；星环：环上节点；
 * 星云：亮核）。冷青/电光蓝白做主体，暖金克制点睛。
 * ==========================================================================*/

import * as THREE from "three";
import { EffectComposer } from "./vendor/three/examples/jsm/postprocessing/EffectComposer.js";
import { RenderPass } from "./vendor/three/examples/jsm/postprocessing/RenderPass.js";
import { UnrealBloomPass } from "./vendor/three/examples/jsm/postprocessing/UnrealBloomPass.js";
import { AfterimagePass } from "./vendor/three/examples/jsm/postprocessing/AfterimagePass.js";
import * as baseHelpers from "./shapes/base.js";
import { SHAPES, resolveFormKey, splitFormKey } from "./shapes/index.js";

(function () {
  "use strict";

  const canvas = document.getElementById("orb");
  if (!canvas) return;

  /* 没有 WebGL2 就直接退出，并让 CSS 的 .no-gl 兜底。不要抛异常。 */
  const gl2 = (() => {
    try { return !!document.createElement("canvas").getContext("webgl2"); }
    catch (e) { return false; }
  })();
  if (!gl2) {
    const w = document.getElementById("orbWrap");
    if (w) w.classList.add("no-gl");
    console.warn("[Echo] 没有 WebGL2，退回 CSS 辉光");
    return;
  }

  const LOW = /[?&]eq=low/.test(location.search);

  /* ============================================================ 核心工具
     v0.35：噪声 / 采样 / 星海 / 金色分配 / 六个形态生成器已全部迁到 ./shapes/*。
     核心引擎只保留调度 / 资源 / 两槽 Morph / 渲染 / 事件；这里只取自己要用的纯函数。 */
  const { clamp, hash3, SEA_FRAC } = baseHelpers;

  /* ============================================================== 着色器 */
  const SNOISE = `
  vec3 mod289(vec3 x){return x-floor(x*(1.0/289.0))*289.0;}
  vec4 mod289(vec4 x){return x-floor(x*(1.0/289.0))*289.0;}
  vec4 permute(vec4 x){return mod289(((x*34.0)+1.0)*x);}
  vec4 taylorInvSqrt(vec4 r){return 1.79284291400159-0.85373472095314*r;}
  float snoise(vec3 v){
    const vec2 C=vec2(1.0/6.0,1.0/3.0);
    const vec4 D=vec4(0.0,0.5,1.0,2.0);
    vec3 i=floor(v+dot(v,C.yyy));
    vec3 x0=v-i+dot(i,C.xxx);
    vec3 g=step(x0.yzx,x0.xyz);
    vec3 l=1.0-g;
    vec3 i1=min(g.xyz,l.zxy);
    vec3 i2=max(g.xyz,l.zxy);
    vec3 x1=x0-i1+C.xxx;
    vec3 x2=x0-i2+C.yyy;
    vec3 x3=x0-D.yyy;
    i=mod289(i);
    vec4 p=permute(permute(permute(
        i.z+vec4(0.0,i1.z,i2.z,1.0))
      + i.y+vec4(0.0,i1.y,i2.y,1.0))
      + i.x+vec4(0.0,i1.x,i2.x,1.0));
    float n_=0.142857142857;
    vec3 ns=n_*D.wyz-D.xzx;
    vec4 j=p-49.0*floor(p*ns.z*ns.z);
    vec4 x_=floor(j*ns.z);
    vec4 y_=floor(j-7.0*x_);
    vec4 x=x_*ns.x+ns.yyyy;
    vec4 y=y_*ns.x+ns.yyyy;
    vec4 h=1.0-abs(x)-abs(y);
    vec4 b0=vec4(x.xy,y.xy);
    vec4 b1=vec4(x.zw,y.zw);
    vec4 s0=floor(b0)*2.0+1.0;
    vec4 s1=floor(b1)*2.0+1.0;
    vec4 sh=-step(h,vec4(0.0));
    vec4 a0=b0.xzyw+s0.xzyw*sh.xxyy;
    vec4 a1=b1.xzyw+s1.xzyw*sh.zzww;
    vec3 p0=vec3(a0.xy,h.x);
    vec3 p1=vec3(a0.zw,h.y);
    vec3 p2=vec3(a1.xy,h.z);
    vec3 p3=vec3(a1.zw,h.w);
    vec4 norm=taylorInvSqrt(vec4(dot(p0,p0),dot(p1,p1),dot(p2,p2),dot(p3,p3)));
    p0*=norm.x;p1*=norm.y;p2*=norm.z;p3*=norm.w;
    vec4 m=max(0.6-vec4(dot(x0,x0),dot(x1,x1),dot(x2,x2),dot(x3,x3)),0.0);
    m=m*m;
    return 42.0*dot(m*m,vec4(dot(p0,x0),dot(p1,x1),dot(p2,x2),dot(p3,x3)));
  }`;

  const VS = `
  precision highp float;

  attribute vec4 aSeed;        // xyz = 随机相位, w = 尺寸档位(0/1/2 + 小数)
  attribute vec3 aA;           // 槽 A：当前形态位置
  attribute vec3 aB;           // 槽 B：目标形态位置
  attribute float aRole;       // 0 = 主体, 1 = 远端/瀑布/飞散
  attribute float aGold;       // 1 = 暖金点睛粒子
  attribute float aWarm;       // 0..1 形态自带的暖色权重（星环主环/光带金股/全息节点）
  attribute vec4 aAnim;        // V3 形态专属运动参数（模式见 uAnimMode）
  attribute vec3 aAux;         // V3 辅助中心（星尘聚团中心）
  attribute float aTier;       // 形态档位（诊断隐藏用：1 轮廓 / 2 结构 / 3 内部 / 4 节点 / 5 流动 / 6 星海）

  uniform float uTime, uMorph, uBody, uCore, uDrift, uRipple;
  uniform float uLevel, uBeat, uFlash, uOpacity, uFlow, uGoldMix, uGain;
  uniform float uArcAmt, uSwirlAmt, uNoiseAmt, uYSpread;   // 过渡配方（插件给）
  uniform float uCalm, uFlowGate, uGoldK, uStagger;        // v0.35.1 稳态/局部流场/节点/错峰
  uniform float uAnimMode, uHideMask;                      // V3 形态运动模式 / 诊断隐藏档位掩码
  uniform vec3 uCool, uWarm, uGoldCol, uHot;

  varying vec2 vUv;
  varying vec3 vCol;
  varying float vA;

  ${SNOISE}

  void main(){
    vUv = uv;
    float t = uTime;

    /* --- 两槽插值：aA → aB，进度 uMorph（逐粒子错峰：身体逐步形成 / 溶解） --- */
    float stg = clamp(uStagger, 0.0, 0.90);
    float pm = clamp((uMorph - aSeed.z * stg) / max(0.05, 1.0 - stg), 0.0, 1.0);
    pm = pm * pm * (3.0 - 2.0 * pm);
    vec3 p = mix(aA, aB, pm);

    /* --- Transition Motion：只在过渡中出现（pm 两端为 0，稳态严格归零） --- */
    float arc = sin(3.14159265 * pm);
    if (arc > 0.001) {
      float ang = arc * uArcAmt * (0.35 + aSeed.x * 0.9);
      float ca = cos(ang), sa = sin(ang);
      p.xz = mat2(ca, -sa, sa, ca) * p.xz;
      vec3 q0 = p * 1.5 + vec3(0.0, t * 0.45, 0.0);
      vec3 nf = vec3(snoise(q0), snoise(q0 + vec3(13.7, 5.1, 2.3)),
                     snoise(q0 + vec3(27.3, 9.7, 17.1)));
      p += nf * arc * (uNoiseAmt + uSwirlAmt * aRole);
      p.y += arc * uYSpread * (aSeed.y - 0.5);
    }

    /* --- V3 形态专属运动（uAnimMode）：1 星尘 / 2 能量核 / 3 星云 / 4 星环 / 5 光带 / 6 全息阵列 / 7 人形瀑布 ---
       只作用于形态主体（星海 role<=0.06 不参与）；减少动效时 uAnimMode=0、uTime 固定。 */
    float am = uAnimMode;
    if (am > 0.5 && am < 1.5) {
      /* 星尘：聚团聚散（周期 8s）+ 整体呼吸 ±8%（7.5s）+ 缓慢漂移 */
      if (aRole > 0.06) {
        vec3 off = p - aAux;
        float gather = 1.0 + 0.14 * sin(t * 0.7853982 + aAnim.x * 2.199);
        p = aAux + off * gather;
      }
      p *= 1.0 + 0.08 * sin(t * 0.8377580);
      p += vec3(sin(t * 0.42 + aAnim.y * 6.283), sin(t * 0.33 + aAnim.z * 6.283), sin(t * 0.27 + aAnim.w * 6.283)) * 0.032;
    } else if (am > 1.5 && am < 2.5) {
      /* 能量核：向心流入（加速收缩）+ 高速旋转；无时间项进入 alpha/颜色 → 中心亮度不抖 */
      if (aRole > 0.06) {
        float cyc = fract(t * 0.85 + aAnim.x);
        float inAmt = 0.12 * smoothstep(0.072, 0.086, length(p));   /* 仅旋臂外段向心流入，内核/核壳/旋臂内端保持稳定 */
        p *= 1.0 - inAmt * cyc * cyc;
        float ang = t * 2.35;
        float ca = cos(ang), sa = sin(ang);
        p.xy = mat2(ca, -sa, sa, ca) * p.xy;
      }
    } else if (am > 2.5 && am < 3.5) {
      /* 星云：差速慢转（内快外慢）+ 缓慢扩散呼吸 */
      if (aRole > 0.06) {
        float rr = length(p) + 1e-3;
        float spd = 0.16 + 0.62 / (0.25 + rr);
        float ang = t * spd;
        float ca = cos(ang), sa = sin(ang);
        p.xy = mat2(ca, -sa, sa, ca) * p.xy;
        p *= 1.0 + 0.035 * sin(t * 0.45 + aAnim.x * 6.283);
      }
    } else if (am > 3.5 && am < 4.5) {
      /* 星环：3 条轨道各按自身角速度/方向绕倾斜轴稳定旋转（aAnim.w>0.5 为轨道粒子） */
      if (aAnim.w > 0.5) {
        float rid = floor(aAnim.y + 0.5);
        float spd = rid < 0.5 ? 0.62 : rid < 1.5 ? -0.44 : rid < 2.5 ? 0.30 : 0.20;
        float th = aAnim.x + t * spd;
        float rr = aAnim.z;
        float ly = (aSeed.x - 0.5) * 0.016;
        vec3 q = vec3(cos(th) * rr, ly, sin(th) * rr);
        float ct = 0.935897, st = 0.352274;
        p = vec3(q.x, q.y * ct - q.z * st + 0.02, q.y * st + q.z * ct);
      }
    } else if (am > 4.5 && am < 5.5) {
      /* 光带：沿闭合环路连续相位推进（aAnim.z > 0 为带粒子；aAnim.z < 0 为浮尘） */
      if (aAnim.z > 0.0) {
        float bid = aAnim.y;
        float spd = 0.50 * (1.0 + 0.18 * (bid - 1.0));
        float th = aAnim.x + t * spd;
        float rr = aAnim.z;
        float ph = bid * 1.7;
        vec3 c0 = vec3(cos(th) * rr, 0.26 * sin(2.0 * th + ph) + 0.05 * sin(3.0 * th), sin(th) * rr * 0.70);
        float tr = aAnim.w;
        vec3 off = vec3((aSeed.x - 0.5) * 2.0, (aSeed.y - 0.5) * 2.0, (aSeed.z - 0.5) * 1.8) * tr;
        p = c0 + off;
      }
    } else if (am > 5.5 && am < 6.5) {
      /* 全息阵列：卡片轻微悬浮/倾斜呼吸 */
      p.y += 0.014 * sin(t * 0.80 + aAnim.x * 6.283 + aAnim.y * 1.3);
      p.x += 0.006 * sin(t * 0.55 + aAnim.x * 4.0);
      p.z += 0.008 * sin(t * 0.62 + aAnim.y * 1.1);
    } else if (am > 6.5 && am < 7.5) {
      /* 人形瀑布 / 手端短流：沿 y 向下连续下落（0.96 u/s，循环无跳变） */
      if (aAnim.y > 0.0) {
        float span = aAnim.y;
        float f = pow(fract(aAnim.x + t * (0.96 / span)), 1.6);
        p.y = aAnim.z - span * f;
      }
    }

    /* --- 诊断：按档位隐藏（C4/C5 去壳内部；掩码位 = 2^tier） --- */
    float hideBit = mod(floor(uHideMask / pow(2.0, floor(aTier)) + 0.5), 2.0);
    if (hideBit > 0.5) {
      gl_Position = vec4(2.0, 2.0, 2.0, 1.0);
      vCol = vec3(0.0);
      vA = 0.0;
      return;
    }

    /* --- 稳态身体锁：人形（calm=1）role 0.10–0.30 的身体粒子不吃流场/起音 ---
       sea(role 0.05) 与 flow(role ≥ 0.55) 不锁；其他形态 calm=0，恒 0。 */
    float bodyGate = uCalm * smoothstep(0.075, 0.10, aRole) * (1.0 - smoothstep(0.35, 0.55, aRole));

    /* --- 音量 → 体积收缩（身体几乎不动，其余形态原样） --- */
    float shaped = clamp(uBody + uCore, 0.0, 1.0);
    float cs = 1.0 - uLevel * 0.10;
    float shp = shaped * (1.0 - 0.85 * bodyGate);
    p *= mix(vec3(1.0), vec3(cs * 1.05, 1.0 - uLevel * 0.03, cs * 1.05), shp);

    /* --- 聆听：球面行波 + 呼吸 + 旋流 + 向心脉动（人形身体锁掉） --- */
    float rp = length(p) + 1e-4;
    vec3 nd = p / rp;
    /* 能量核（uCore=1）：聆听波纹只作用于外层旋臂，内核/核壳保持稳定（中心亮度不抖） */
    float coreGate = mix(1.0, smoothstep(0.079, 0.092, rp), uCore);
    float rmask = (1.0 - 0.88 * bodyGate) * coreGate;
    float w1 = sin(nd.y * 5.2 - t * 2.4 + aSeed.x * 2.2);
    float w2 = sin(nd.x * 4.0 + nd.z * 3.2 + t * 1.8 + aSeed.y * 2.2);
    float wave = (w1 * 0.62 + w2 * 0.38) * 0.034 * uRipple * (0.55 + uLevel * 1.8) * rmask;
    float breath = sin(t * 1.05) * 0.012 * uRipple * rmask;
    p += nd * (wave + breath);
    /* 旋流：内快外慢，像被吸进核心的旋臂 */
    float spinA = t * (0.55 + uLevel * 0.8) * uRipple * (1.0 - smoothstep(0.25, 0.95, rp) * 0.72) * rmask;
    float cs2 = cos(spinA), sn2 = sin(spinA);
    p.xz = mat2(cs2, -sn2, sn2, cs2) * p.xz;
    /* 向心脉动 */
    p *= 1.0 - uRipple * 0.035 * (0.5 + 0.5 * sin(t * 1.3)) * rmask;

    /* --- 起音：径向爆发 + 刚体上抬（人形身体锁掉 88%） --- */
    vec3 dir = normalize(p + vec3(0.0001, 0.0001, 0.0001));
    float bmask = 1.0 - 0.88 * bodyGate;
    p += dir * uBeat * (0.04 + aSeed.x * 0.10) * bmask;
    p.y += uBeat * 0.18 * bmask;

    /* --- Local Flow Motion：噪声流场 ---
       人形（flowGate=1）只作用于瀑布/手端（role ≥ 0.55），身体与星海为 0。 */
    vec3 q = p * 1.25 + vec3(0.0, -t * 0.62, t * 0.10);
    vec3 flow = vec3(
      snoise(q),
      snoise(q + vec3(19.7, 3.1, 7.7)),
      snoise(q + vec3(41.3, 11.9, 23.4))
    );
    float turb = 0.010 + smoothstep(0.30, 0.85, aRole) * 0.15;
    /* 人形稳态：局部流场幅度压到 0.45（轻微扰动，不是卷曲触手） */
    float fgate = mix(1.0, smoothstep(0.50, 0.68, aRole) * 0.45, uFlowGate);
    fgate *= 1.0 - step(0.70, aAnim.y);   /* 瀑布（aAnim.y=0.815）不吃湍流，保持密度向下单调衰减 */
    p += flow * turb * (0.30 + uBody) * uFlow * fgate * (1.0 + uLevel * 0.60 * uFlowGate);

    /* --- Idle Life Motion：稳态人形的轻微呼吸 + 粒子微颤（相干、小幅度） --- */
    if (bodyGate > 0.001) {
      float br = sin(t * 1.05);
      p.xz *= 1.0 + bodyGate * 0.002 * br;
      p.y += bodyGate * 0.0035 * sin(t * 1.05 + 0.5);
      p += vec3(sin(t * 1.9 + aSeed.x * 6.283),
                sin(t * 1.5 + aSeed.y * 6.283),
                sin(t * 1.7 + aSeed.z * 6.283)) * 0.0018 * bodyGate;
    }

    /* --- 缓慢漂移（星尘 / 星云 / 星海）；人形身体减到 22% --- */
    p += vec3(
      sin(t * 0.31 + aSeed.x * 6.283),
      sin(t * 0.24 + aSeed.y * 6.283),
      sin(t * 0.19 + aSeed.z * 6.283)
    ) * 0.05 * uDrift * mix(1.0, 0.22, bodyGate);

    vec4 mv = modelViewMatrix * vec4(p, 1.0);

    /* --- 尺寸分档：0 标准锐点 / 1 柔光 / 2 大光晕 / 3 内部暗粒 / 4 轮廓锐粒 / 5 节点锐粒 --- */
    float cls = floor(aSeed.w);
    float fr  = fract(aSeed.w);
    float sz = cls < 0.5 ? mix(0.0046, 0.0112, fr)
             : cls < 1.5 ? mix(0.0120, 0.0240, fr)
             : cls < 2.5 ? mix(0.0340, 0.0860, fr)
             : cls < 3.5 ? mix(0.0028, 0.0058, fr)
             : cls < 4.5 ? mix(0.0076, 0.0110, fr)
             :             mix(0.0060, 0.0096, fr);
    if (uCore > 0.5 && cls > 1.5 && cls < 2.5) sz *= 0.40;   /* 能量核：大光晕缩小，避免把 0.2u 主体糊成光团 */
    sz *= 1.0 + uBeat * 0.30 + uLevel * 0.22;
    sz *= 1.0 + aRole * mix(0.45, 0.22, uCalm) * uBody * (1.0 - bodyGate * 0.55);
    sz *= 1.0 + aGold * 0.30 * uGoldMix * uGoldK;
    /* 节点脉动：稳态下金色节点轻微呼吸，说话时随音量放大 */
    sz *= 1.0 + aGold * uCalm * (0.10 * sin(t * 1.6 + aSeed.x * 6.283) + 0.12 * uLevel);
    mv.xy += position.xy * sz;
    gl_Position = projectionMatrix * mv;

    /* --- 颜色：冷青/电光蓝白主体 + 暖金点睛 --- */
    float heatIdle = clamp(1.0 - length(p) * 0.80, 0.0, 1.0);
    float heatBody = clamp(1.0 - length(p - vec3(0.0, 0.86, 0.0)) * mix(1.0, 1.12, uCalm), 0.0, 1.0);
    float heat = mix(heatIdle, heatBody, uBody);
    /* 能量核（uCore=1）：热区只保留在白热内核 r<0.07，外层旋臂保持冷青 → 三层可辨 */
    heat *= mix(1.0, 0.10 + 0.90 * (1.0 - smoothstep(0.025, 0.075, length(p))), uCore);
    vec3 col = mix(uCool, uWarm, heat * heat);
    /* 金色粒子：暖金（起音时再亮一点） */
    col = mix(col, uGoldCol, aGold * uGoldMix);
    /* 形态暖色权重（aWarm）：0 = 不变；高值偏向白热暖金（星环主环 / 光带金股） */
    vec3 warmCol = mix(uGoldCol, uHot, smoothstep(0.72, 0.98, aWarm));
    col = mix(col, warmCol, clamp(aWarm * 1.15, 0.0, 1.0));

    float headness = 1.0 - smoothstep(0.22, 1.05,
                                      length(p - vec3(0.0, 0.86, 0.0)));
    float hb = mix(1.0, mix(1.02, mix(1.12, 1.05, uCalm), headness), uBody);
    float lowFade = mix(1.0, mix(0.60, 0.42, uCalm), smoothstep(0.55, 1.0, aRole) * uBody);
    vCol = col * hb * lowFade * (1.0 + uFlash * 1.6) * uGain
         * (1.0 + aGold * 0.26 * uGoldMix * uGoldK + uBeat * aGold * 0.28)
         * (1.0 + aGold * uCalm * 0.22 * uLevel);

    /* --- 透明度 --- */
    float base = cls < 0.5 ? 0.80
               : cls < 1.5 ? 0.155
               : cls < 2.5 ? 0.022
               : cls < 3.5 ? 0.40
               : cls < 4.5 ? 0.74
               : 0.62;
    vA = base * uOpacity * (1.0 + uBeat * 0.45 * (1.0 - 0.8 * uCalm) + uLevel * 0.02)
       * (0.50 + 0.50 * smoothstep(-0.45, 0.45, p.z))
       * (1.0 + aGold * 0.34 * uGoldMix * uGoldK) * mix(1.0, uGain, 0.55);
    /* 人形稳态：金粒整体压一点 alpha，避免节点叠成白斑（其他形态 goldK=1 不变） */
    vA *= mix(1.0, uGoldK, aGold);
    /* 能量核：旋臂内端 alpha 渐入（r 0.064→0.084），降低内端叠加辉光对中心亮度的调制 */
    if (uCore > 0.5) {
      float armGate = smoothstep(0.15, 0.20, aRole);
      vA *= mix(1.0, 0.25 + 0.75 * smoothstep(0.068, 0.088, length(p)), armGate);
    }
    /* 全息阵列：扫描高亮在卡片间传递（alpha 轻微起伏，不改变位置） */
    if (am > 5.5 && am < 6.5) {
      float scan = 0.5 + 0.5 * sin(p.y * 5.0 - t * 2.2 + p.x * 1.5);
      vA *= 0.82 + 0.30 * scan;
    }
  }`;

  const FS = `
  precision highp float;

  varying vec2 vUv;
  varying vec3 vCol;
  varying float vA;
  uniform float uMaskOnly;

  void main(){
    vec2 d = vUv - 0.5;
    float r = length(d) * 2.0;
    if (r > 1.0) discard;

    /* 核心紧、晕小 —— 星点是"锐点 + 一点光晕" */
    float core = exp(-r * r * 11.0);
    float halo = pow(max(0.0, 1.0 - r), 3.0);
    float a = (core * 0.86 + halo * 0.40) * vA;
    if (a < 0.002) discard;

    /* 可见几何掩膜诊断（与主渲染同一 Fragment 逻辑）：单粒子 alpha ≥ 0.10 输出白色 */
    if (uMaskOnly > 0.5) {
      if (a < 0.10) discard;
      gl_FragColor = vec4(1.0, 1.0, 1.0, 1.0);
      return;
    }
    gl_FragColor = vec4(vCol, a);
  }`;

  /* ============================================================ 场景搭建 */
  const mqReduce = window.matchMedia
    ? window.matchMedia("(prefers-reduced-motion: reduce)") : null;
  let REDUCED = !!(mqReduce && mqReduce.matches);
  const COUNT = LOW ? 30000
              : REDUCED ? 12000
              : (window.devicePixelRatio > 2 ? 36000 : 46000);

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(45, 1, 0.1, 100);
  camera.up.set(0, 1, 0);
  camera.position.set(0, 0.05, 2.75);
  camera.lookAt(0, 0.05, 0);

  const renderer = new THREE.WebGLRenderer({
    canvas,
    antialias: false,
    powerPreference: "high-performance",
  });
  renderer.setClearColor(0x04070e, 1);
  renderer.autoClear = true;
  renderer.info.autoReset = false;      // 自己 reset，统计整帧（含后处理）draw call
  let lastCalls = 0;
  let gpuName = "";
  try {
    const gl = renderer.getContext();
    const ext = gl.getExtension("WEBGL_debug_renderer_info");
    if (ext) gpuName = String(gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) || "");
  } catch (e) { /* 无扩展时留空 */ }

  /* v0.36：2D 背景 Shader 升级为「世界方向场采样」——由屏幕像素反算世界射线，
     在固定天球方向场上采样（随真实相机 yaw 连续变化，不是把纹理旋转 90°）。
     诊断模式：uDiagBg=1 中灰 #808080 / =2 棋盘格 32px；uBgOff=1 关闭背景（掩膜诊断用）。 */
  const bgMat = new THREE.ShaderMaterial({
    uniforms: {
      uLevel: { value: 0 }, uDim: { value: 1 },
      uDiagBg: { value: 0 }, uBgOff: { value: 0 },
      uCamRight: { value: new THREE.Vector3(1, 0, 0) },
      uCamUp: { value: new THREE.Vector3(0, 1, 0) },
      uCamFwd: { value: new THREE.Vector3(0, 0, -1) },
      uTanHalf: { value: Math.tan(Math.PI / 8) },
      uAspect: { value: 1.6 },
    },
    vertexShader: `
      varying vec2 vUv;
      void main(){
        vUv = uv;
        gl_Position = vec4(position.xy * 2.0, 0.999, 1.0);
      }`,
    fragmentShader: `
      precision highp float;
      uniform float uLevel;
      uniform float uDim;
      uniform float uDiagBg;
      uniform float uBgOff;
      uniform vec3 uCamRight;
      uniform vec3 uCamUp;
      uniform vec3 uCamFwd;
      uniform float uTanHalf;
      uniform float uAspect;
      varying vec2 vUv;
      void main(){
        if (uBgOff > 0.5) discard;
        if (uDiagBg > 0.5) {
          if (uDiagBg < 1.5) {
            gl_FragColor = vec4(vec3(0.215), 1.0);      /* 线性 0.215 → sRGB ≈ 0.5 中灰 */
          } else {
            float ch = mod(floor(gl_FragCoord.x / 32.0) + floor(gl_FragCoord.y / 32.0), 2.0);
            gl_FragColor = vec4(vec3(mix(0.06, 0.42, ch)), 1.0);
          }
          return;
        }
        /* 屏幕像素 → 世界射线（真实相机基向量） */
        vec2 ndc = vUv * 2.0 - 1.0;
        vec3 dir = normalize(uCamFwd + uCamRight * (ndc.x * uTanHalf * uAspect) + uCamUp * (ndc.y * uTanHalf));
        /* 固定天球方向场：深空渐变 + 银河带 + 方向噪声（与相机 yaw 一致地转动） */
        float az = atan(dir.x, dir.z);
        float el = asin(clamp(dir.y, -1.0, 1.0));
        float mw = exp(-pow((el - 0.16 * sin(az * 1.0 + 0.6)) * 3.1, 2.0));
        float cloud = 0.55 + 0.45 * sin(az * 4.0 + 1.3) * sin(el * 6.0 + az * 2.0);
        vec3 inner = vec3(0.017, 0.034, 0.058);
        vec3 outer = vec3(0.004, 0.008, 0.016);
        vec3 c = outer + (inner - outer) * (0.30 + 0.48 * mw * cloud + 0.22 * (1.0 - abs(el)));
        c += vec3(0.012, 0.030, 0.058) * uLevel * (0.35 + 0.65 * mw);
        float n = fract(sin(dot(dir, vec3(12.9898, 78.233, 37.719))) * 43758.5453);
        gl_FragColor = vec4((c + (n - 0.5) * 0.004) * uDim, 1.0);
      }`,
    depthTest: false,
    depthWrite: false,
  });
  const bgMesh = new THREE.Mesh(new THREE.PlaneGeometry(1, 1), bgMat);
  bgMesh.frustumCulled = false;
  bgMesh.renderOrder = -1;
  scene.add(bgMesh);

  /* --- 几何：quad + 每实例属性 --- */
  const base = new THREE.PlaneGeometry(1, 1);
  const geo = new THREE.InstancedBufferGeometry();
  geo.index = base.index;
  geo.setAttribute("position", base.getAttribute("position"));
  geo.setAttribute("uv", base.getAttribute("uv"));
  geo.instanceCount = COUNT;

  /* --- 形态库：由插件注册表构建（v0.35）。核心不认识任何具体形态 ---
     遍历 SHAPES：无 variants 的插件一个键；有 variants 的（ring_ribbon）每个子形态
     一个键（"ring_ribbon:ring" / "ring_ribbon:ribbon"）。运动语言（FORM_META）
     来自插件 getMotionProfile()，核心不再写死形态参数。 */
  const SEA_START = COUNT - Math.round(COUNT * SEA_FRAC);
  const goldIdx = [];
  for (let i = 0; i < SEA_START; i++) {
    if (hash3(i, 91, 17) < 0.075) goldIdx.push(i);      // ≈ 4.2% of COUNT
  }
  const formCache = {};
  const FORM_META = {};
  const FORM_KEYS = [];
  for (const shape of SHAPES) {
    const vs = Array.isArray(shape.variants) && shape.variants.length ? shape.variants : [null];
    for (const v of vs) {
      const key = v ? shape.id + ":" + v : shape.id;
      const r = shape.generate(COUNT, 1, goldIdx, v);
      const mp = shape.getMotionProfile ? shape.getMotionProfile(v) : {};
      formCache[key] = { pos: r.pos, role: r.role, warm: r.warm || null,
                         tier: r.tier || null, anim: r.anim || null, aux: r.aux || null,
                         shape, variant: v };
      FORM_KEYS.push(key);
      FORM_META[key] = {
        body: mp.body || 0,
        core: mp.core || 0,
        drift: mp.drift == null ? 0.5 : mp.drift,
        flow: mp.flow == null ? 1.0 : mp.flow,
        gain: mp.gain == null ? 1.0 : mp.gain,
        /* v0.35.1：稳态锁 / 局部流场门 / 金粒缩放（不设 = 0 / 0 / 1，老形态行为不变） */
        calm: mp.calm || 0,
        flowGate: mp.flowGate || 0,
        goldK: mp.goldK == null ? 1.0 : mp.goldK,
        anim: mp.anim || 0,
      };
    }
  }

  /* 打乱顺序（自适应降级砍 instanceCount 时保证均匀）。
     注意：实例 k 对应的粒子是 i = perm[k]，所以每个形态还要按 perm 重排出一份
     实例序位置 inst —— 否则金色身份(aGold[k])与形态位置对不上号，
     金粒会散落在身体各处而不是聚到关节亮簇。 */
  const perm = new Uint32Array(COUNT);
  for (let i = 0; i < COUNT; i++) perm[i] = i;
  for (let i = COUNT - 1; i > 0; i--) {
    const j = (Math.random() * (i + 1)) | 0;
    const tmp = perm[i]; perm[i] = perm[j]; perm[j] = tmp;
  }
  for (const name in formCache) {
    const fc = formCache[name];
    const src = fc.pos;
    const inst = new Float32Array(COUNT * 3);
    for (let k = 0; k < COUNT; k++) {
      const i = perm[k];
      inst[k * 3] = src[i * 3]; inst[k * 3 + 1] = src[i * 3 + 1]; inst[k * 3 + 2] = src[i * 3 + 2];
    }
    fc.inst = inst;
    if (fc.warm) {
      const iw = new Float32Array(COUNT);
      for (let k = 0; k < COUNT; k++) iw[k] = fc.warm[perm[k]];
      fc.instWarm = iw;
    } else {
      fc.instWarm = null;
    }
    /* v0.35.1：档位（tier）随 perm 重排；没给 tier 的形态保持旧分档 */
    if (fc.tier) {
      const it = new Uint8Array(COUNT);
      for (let k = 0; k < COUNT; k++) it[k] = fc.tier[perm[k]];
      fc.instTier = it;
    } else {
      fc.instTier = null;
    }
    /* V3：形态运动参数 anim(vec4) / 辅助中心 aux(vec3) 随 perm 重排 */
    if (fc.anim) {
      const ia = new Float32Array(COUNT * 4);
      for (let k = 0; k < COUNT; k++) {
        const i = perm[k];
        ia[k * 4] = fc.anim[i * 4]; ia[k * 4 + 1] = fc.anim[i * 4 + 1];
        ia[k * 4 + 2] = fc.anim[i * 4 + 2]; ia[k * 4 + 3] = fc.anim[i * 4 + 3];
      }
      fc.instAnim = ia;
    } else {
      fc.instAnim = null;
    }
    if (fc.aux) {
      const ix = new Float32Array(COUNT * 3);
      for (let k = 0; k < COUNT; k++) {
        const i = perm[k];
        ix[k * 3] = fc.aux[i * 3]; ix[k * 3 + 1] = fc.aux[i * 3 + 1]; ix[k * 3 + 2] = fc.aux[i * 3 + 2];
      }
      fc.instAux = ix;
    } else {
      fc.instAux = null;
    }
  }

  const seed = new Float32Array(COUNT * 4);
  const aRole = new Float32Array(COUNT);
  const aGold = new Float32Array(COUNT);
  const aWarm = new Float32Array(COUNT);
  const aA = new Float32Array(COUNT * 3);
  const aB = new Float32Array(COUNT * 3);
  const aAnim = new Float32Array(COUNT * 4);
  const aAux = new Float32Array(COUNT * 3);
  const aTier = new Float32Array(COUNT);

  const goldSet = new Set(goldIdx);

  /* 初始化：槽 A = 槽 B = 起始形态 stardust（实例序） */
  const INIT_KEY = FORM_KEYS[0];
  aA.set(formCache[INIT_KEY].inst);
  aB.set(formCache[INIT_KEY].inst);
  if (formCache[INIT_KEY].instWarm) aWarm.set(formCache[INIT_KEY].instWarm);
  if (formCache[INIT_KEY].instAnim) aAnim.set(formCache[INIT_KEY].instAnim);
  if (formCache[INIT_KEY].instAux) aAux.set(formCache[INIT_KEY].instAux);
  if (formCache[INIT_KEY].instTier) {
    for (let k = 0; k < COUNT; k++) aTier[k] = formCache[INIT_KEY].instTier[k];
  }
  for (let k = 0; k < COUNT; k++) {
    const i = perm[k];
    aRole[k] = formCache[INIT_KEY].role[i];
    aGold[k] = goldSet.has(i) ? 1 : 0;
    seed[k * 4] = Math.random();
    seed[k * 4 + 1] = Math.random();
    seed[k * 4 + 2] = Math.random();
  }

  /* 默认尺寸档（老形态沿用 v0.35 逻辑，保证不回归） */
  const defaultSeedW = new Float32Array(COUNT);
  for (let k = 0; k < COUNT; k++) {
    const s = Math.random();
    let cls;
    if (aRole[k] <= 0.06) {
      cls = s < 0.84 ? 0 : s < 0.965 ? 1 : 2;          // 星海
    } else if (aGold[k] > 0.5) {
      cls = s < 0.72 ? 0 : 1;                          // 金色：多数给星芒档（alpha 0.80）
    } else {
      cls = s < 0.66 ? 0 : s < 0.94 ? 1 : 2;
      if (aRole[k] > 0.55 && Math.random() < 0.22) cls = 2;
    }
    defaultSeedW[k] = cls + Math.random();
  }
  /* 插件给了 tier 的形态：按档位映射尺寸（1 轮廓 / 2 结构 / 3 内部暗粒 /
     4 节点 / 5 流动 / 6 星海），切形态时整体写回 aSeed.w */
  function buildSeedW(fc) {
    if (!fc.instTier) return defaultSeedW;
    const sw = new Float32Array(COUNT);
    const it = fc.instTier;
    for (let k = 0; k < COUNT; k++) {
      const t = it[k];
      const s = Math.random();
      let cls, fr;
      if (t === 1) { cls = 4; fr = 0.35 + Math.random() * 0.65; }
      else if (t === 2) { cls = 0; fr = 0.12 + Math.random() * 0.52; }
      else if (t === 3) { cls = 3; fr = Math.random(); }
      else if (t === 4) { cls = 5; fr = 0.25 + Math.random() * 0.65; }
      else if (t === 5) { cls = s < 0.70 ? 0 : 1; fr = Math.random(); }
      else { cls = s < 0.80 ? 0 : s < 0.97 ? 1 : 2; fr = Math.random() * 0.7; }
      sw[k] = cls + fr;
    }
    return sw;
  }
  for (const name in formCache) {
    formCache[name].seedW = buildSeedW(formCache[name]);
  }
  for (let k = 0; k < COUNT; k++) seed[k * 4 + 3] = formCache[INIT_KEY].seedW[k];

  const mkAttr = (arr, size) => new THREE.InstancedBufferAttribute(arr, size);
  const attrA = mkAttr(aA, 3);
  const attrB = mkAttr(aB, 3);
  geo.setAttribute("aA", attrA);
  geo.setAttribute("aB", attrB);
  geo.setAttribute("aSeed", mkAttr(seed, 4));
  geo.setAttribute("aRole", mkAttr(aRole, 1));
  geo.setAttribute("aGold", mkAttr(aGold, 1));
  geo.setAttribute("aWarm", mkAttr(aWarm, 1));
  geo.setAttribute("aAnim", mkAttr(aAnim, 4));
  geo.setAttribute("aAux", mkAttr(aAux, 3));
  geo.setAttribute("aTier", mkAttr(aTier, 1));

  const uniforms = {
    uTime: { value: 0 },
    uMorph: { value: 1 },
    uBody: { value: 0 },
    uCore: { value: 0 },
    uDrift: { value: 1 },
    uRipple: { value: 0 },
    uLevel: { value: 0 },
    uBeat: { value: 0 },
    uFlash: { value: 0 },
    uOpacity: { value: 0.5 },
    uFlow: { value: 0.55 },
    uGoldMix: { value: 0.55 },
    uGain: { value: 1.0 },
    /* 过渡配方默认值 = v0.34 的常量；setForm 时由目标插件 getTransitionRecipe 覆盖 */
    uArcAmt: { value: 0.50 },
    uSwirlAmt: { value: 0.34 },
    uNoiseAmt: { value: 0.09 },
    uYSpread: { value: 0.10 },
    /* v0.35.1：稳态锁 / 局部流场门 / 金粒缩放 / 逐粒子错峰 */
    uCalm: { value: 0 },
    uFlowGate: { value: 0 },
    uGoldK: { value: 1.0 },
    uStagger: { value: 0 },
    /* v0.36：V3 形态运动模式 / 诊断隐藏档位掩码 / 可见几何掩膜诊断 */
    uAnimMode: { value: 0 },
    uHideMask: { value: 0 },
    uMaskOnly: { value: 0 },
    uHot: { value: new THREE.Vector3(1.00, 0.88, 0.62) },
    uCool: { value: new THREE.Vector3(0.06, 0.40, 0.88) },
    uWarm: { value: new THREE.Vector3(0.86, 0.98, 1.00) },
    uGoldCol: { value: new THREE.Vector3(1.00, 0.54, 0.11) },
  };

  const mat = new THREE.ShaderMaterial({
    uniforms,
    vertexShader: VS,
    fragmentShader: FS,
    transparent: true,
    blending: THREE.AdditiveBlending,
    depthTest: false,
    depthWrite: false,
  });

  const mesh = new THREE.Mesh(geo, mat);
  mesh.frustumCulled = false;
  scene.add(mesh);

  /* --- L2 辅助线层（形态声明的神经流丝 / 电路光线）：全引擎只有 1 个 LineSegments ---
     数据由插件 getVisualLayers 给（折线点数组），引擎只负责建线 / 播脉冲 / 淡入淡出。 */
  const LINE_MAX = 720;
  const linePos = new Float32Array(LINE_MAX * 2 * 3);
  const lineT = new Float32Array(LINE_MAX * 2);
  const linePh = new Float32Array(LINE_MAX * 2);
  const lineWm = new Float32Array(LINE_MAX * 2);
  const lineOm = new Float32Array(LINE_MAX * 2);
  const lineGeo = new THREE.BufferGeometry();
  lineGeo.setAttribute("position", new THREE.BufferAttribute(linePos, 3));
  lineGeo.setAttribute("aT", new THREE.BufferAttribute(lineT, 1));
  lineGeo.setAttribute("aPh", new THREE.BufferAttribute(linePh, 1));
  lineGeo.setAttribute("aW", new THREE.BufferAttribute(lineWm, 1));
  lineGeo.setAttribute("aO", new THREE.BufferAttribute(lineOm, 1));
  lineGeo.setDrawRange(0, 0);
  const lineUniforms = {
    uTime: uniforms.uTime,
    uLineOp: { value: 0 },
    uLineCol: { value: new THREE.Vector3(0.30, 0.74, 1.00) },
    uWarm: uniforms.uWarm,
    uGoldCol: uniforms.uGoldCol,
  };
  const lineMat = new THREE.ShaderMaterial({
    uniforms: lineUniforms,
    vertexShader: `
      attribute float aT;
      attribute float aPh;
      attribute float aW;
      attribute float aO;
      varying float vT;
      varying float vPh;
      varying float vW;
      varying float vO;
      void main(){
        vT = aT; vPh = aPh; vW = aW; vO = aO;
        gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
      }`,
    fragmentShader: `
      precision highp float;
      uniform float uTime, uLineOp;
      uniform vec3 uLineCol, uWarm, uGoldCol;
      varying float vT;
      varying float vPh;
      varying float vW;
      varying float vO;
      void main(){
        float pulse = 0.55 + 0.45 * sin(uTime * 2.2 - vT * 10.0 + vPh * 6.283);
        float head = smoothstep(0.0, 0.06, vT);
        /* 每条脉络自带暖色权重：冷青（臂）↔ 暖金（脊柱/颈），并随脉冲轻微流动 */
        vec3 warmC = mix(uGoldCol, vec3(1.0, 0.86, 0.60), 0.25);   // 暖金脉络用饱和金，不再混成灰白（不依赖粒子 uniform uHot）
        vec3 col = mix(uLineCol, warmC, clamp(vW + 0.12 * sin(vT * 6.0 + vPh * 4.0), 0.0, 1.0));
        float a = (0.22 + 0.30 * pulse) * head * uLineOp * (0.90 + 0.35 * vW) * vO;
        gl_FragColor = vec4(col, a);
      }`,
    transparent: true,
    blending: THREE.AdditiveBlending,
    depthTest: false,
    depthWrite: false,
  });
  const lineMesh = new THREE.LineSegments(lineGeo, lineMat);
  lineMesh.frustumCulled = false;
  scene.add(lineMesh);
  let lineSegs = 0;
  function setLineLayer(lines) {
    let seg = 0;
    if (Array.isArray(lines)) {
      for (let li = 0; li < lines.length && seg < LINE_MAX; li++) {
        const L = lines[li];
        const pts = L && L.pts;
        if (!Array.isArray(pts) || pts.length < 2) continue;
        const ph = (li * 0.37) % 1;
        const lw = Math.max(0, Math.min(1, typeof L.warm === "number" ? L.warm : 0.15));
        const lo = Math.max(0, Math.min(1, typeof L.op === "number" ? L.op : 1));
        for (let j = 0; j < pts.length - 1 && seg < LINE_MAX; j++) {
          const a = pts[j], b = pts[j + 1];
          const v = seg * 2;
          linePos[v * 3] = a[0]; linePos[v * 3 + 1] = a[1]; linePos[v * 3 + 2] = a[2];
          linePos[(v + 1) * 3] = b[0]; linePos[(v + 1) * 3 + 1] = b[1]; linePos[(v + 1) * 3 + 2] = b[2];
          lineT[v] = j / (pts.length - 1);
          lineT[v + 1] = (j + 1) / (pts.length - 1);
          linePh[v] = ph; linePh[v + 1] = ph;
          lineWm[v] = lw; lineWm[v + 1] = lw;
          lineOm[v] = lo; lineOm[v + 1] = lo;
          seg++;
        }
      }
    }
    lineSegs = seg;
    lineGeo.setDrawRange(0, seg * 2);
    lineGeo.attributes.position.needsUpdate = true;
    lineGeo.attributes.aT.needsUpdate = true;
    lineGeo.attributes.aPh.needsUpdate = true;
    lineGeo.attributes.aW.needsUpdate = true;
    lineGeo.attributes.aO.needsUpdate = true;
  }

  /* --- 后处理链 --- */
  const composer = new EffectComposer(
    renderer,
    new THREE.WebGLRenderTarget(1, 1, {
      type: THREE.HalfFloatType,
      minFilter: THREE.LinearFilter,
      magFilter: THREE.LinearFilter,
    })
  );
  composer.addPass(new RenderPass(scene, camera));

  const trail = new AfterimagePass(0.62);
  trail.enabled = !REDUCED;
  composer.addPass(trail);

  /* v0.35.1：Bloom 收敛 —— 阈值抬高到 0.62（只有核心/节点起晕），强度下调，
     避免多层发光叠加把核心和人形整体烧白（RX 9070 XT / WebGL2 实测见性能报告）。 */
  const bloom = new UnrealBloomPass(new THREE.Vector2(1, 1), 0.92, 0.50, 0.62);
  composer.addPass(bloom);

  /* ====================================================== v0.36 真实相机轨道 / 分层投影 / 诊断
     统一相机：target (0,0.05,0)、r 2.75、pitch 0、FOV 45、aspect 1440/900、up (0,1,0)。
     pos = target + (r·sin(yaw)·cos(pitch), r·sin(pitch), r·cos(yaw)·cos(pitch))。
     几何根 / 主粒子 / 流丝矩阵始终不旋转（旋转的是相机，不是 Mesh）。 */
  const CAM = { target: new THREE.Vector3(0, 0.05, 0), r: 2.75, yaw: 0, pitch: 0, yawDeg: 0, pitchDeg: 0, fov: 45, near: 0.1, far: 100 };
  const diag = { bg: 0, hideMask: 0, hide2d: false, trailOff: false, hideBg: false };
  const renderLog = [];
  let logSeq = 0;

  function hashArr(arr) {
    let h1 = 0x811c9dc5, h2 = 0x01000193;
    for (let i = 0; i < arr.length; i++) {
      const v = Math.round(arr[i] * 1e6) | 0;
      h1 = Math.imul(h1 ^ (v & 0xff), 16777619) >>> 0;
      h1 = Math.imul(h1 ^ ((v >> 8) & 0xff), 16777619) >>> 0;
      h2 = Math.imul(h2 ^ ((v >> 16) & 0xff), 16777619) >>> 0;
      h2 = Math.imul(h2 ^ (v & 0xffff), 16777619) >>> 0;
    }
    return ("00000000" + h1.toString(16)).slice(-8) + ("00000000" + h2.toString(16)).slice(-8);
  }

  function updateCamUniforms() {
    const yaw = CAM.yaw;
    const sy = Math.sin(yaw), cy = Math.cos(yaw);
    const pitch = CAM.pitch;
    const cp = Math.cos(pitch), sp = Math.sin(pitch);
    /* 相机基向量（世界坐标）：fwd 指向目标；right = fwd × up；up = right × fwd */
    const fwd = new THREE.Vector3(-sy * cp, -sp, -cy * cp).normalize();
    const right = new THREE.Vector3(cy, 0, -sy).normalize();
    const up = new THREE.Vector3().crossVectors(right, fwd).normalize();
    bgMat.uniforms.uCamRight.value.copy(right);
    bgMat.uniforms.uCamUp.value.copy(up);
    bgMat.uniforms.uCamFwd.value.copy(fwd);
    bgMat.uniforms.uTanHalf.value = Math.tan((camera.fov * Math.PI / 180) / 2);
    bgMat.uniforms.uAspect.value = camera.aspect;
  }

  function applyCamera(yawDeg, pitchDeg, tag) {
    const yawD = yawDeg == null ? 0 : Number(yawDeg);
    const pitchD = pitchDeg == null ? 0 : Number(pitchDeg);
    const before = {
      pos: camera.position.toArray().map((v) => +v.toFixed(6)),
      quat: camera.quaternion.toArray().map((v) => +v.toFixed(6)),
      yawDeg: CAM.yawDeg, pitchDeg: CAM.pitchDeg,
    };
    CAM.yawDeg = yawD; CAM.pitchDeg = pitchD;
    CAM.yaw = yawD * Math.PI / 180; CAM.pitch = pitchD * Math.PI / 180;
    const cp = Math.cos(CAM.pitch);
    camera.position.set(
      CAM.target.x + CAM.r * Math.sin(CAM.yaw) * cp,
      CAM.target.y + CAM.r * Math.sin(CAM.pitch),
      CAM.target.z + CAM.r * Math.cos(CAM.yaw) * cp
    );
    camera.up.set(0, 1, 0);
    camera.lookAt(CAM.target);
    camera.updateMatrixWorld(true);
    camera.updateProjectionMatrix();
    /* 几何根 / 主粒子 / 流丝：保持恒等变换（未旋转证据） */
    mesh.updateMatrixWorld(true);
    lineMesh.updateMatrixWorld(true);
    updateCamUniforms();
    const twoD = { bgShader: "world_direction", bgYawDeg: yawD, ringsHidden: Math.abs(yawD) > 0.5 || diag.hide2d };
    if (document.body) document.body.dataset.camYaw = String(yawD);
    const after = {
      pos: camera.position.toArray().map((v) => +v.toFixed(6)),
      matrixWorld: Array.from(camera.matrixWorld.elements).map((v) => +v.toFixed(6)),
      matrixWorldInverse: Array.from(camera.matrixWorldInverse.elements).map((v) => +v.toFixed(6)),
      projectionMatrix: Array.from(camera.projectionMatrix.elements).map((v) => +v.toFixed(6)),
    };
    renderLog.push({
      seq: ++logSeq, ts: new Date().toISOString(), op: tag || "setCamera",
      yaw_deg: yawD, pitch_deg: pitchD,
      before, after,
      call_order: ["camera.position.set", "camera.up.set", "camera.lookAt", "camera.updateMatrixWorld(true)", "camera.updateProjectionMatrix", "mesh.updateMatrixWorld(true)", "lineMesh.updateMatrixWorld(true)", "updateCamUniforms"],
      geometry: {
        meshMatrixWorld: Array.from(mesh.matrixWorld.elements).map((v) => +v.toFixed(6)),
        lineMatrixWorld: Array.from(lineMesh.matrixWorld.elements).map((v) => +v.toFixed(6)),
        geoMatrixWorld: Array.from(geo.matrixWorld ? geo.matrixWorld.elements : [1,0,0,0,0,1,0,0,0,0,1,0,0,0,0,1]).map((v) => +v.toFixed(6)),
        geometryRotated: false, linesRotated: false,
      },
      twoD,
    });
    if (renderLog.length > 200) renderLog.shift();
    return cameraInfo();
  }

  function cameraView() {
    const yaw = CAM.yaw, cy = Math.cos(yaw), sy = Math.sin(yaw);
    const cp = Math.cos(CAM.pitch), sp = Math.sin(CAM.pitch);
    const fwd = new THREE.Vector3(-sy * cp, -sp, -cy * cp).normalize();
    const right = new THREE.Vector3(cy, 0, -sy).normalize();
    const up = new THREE.Vector3().crossVectors(right, fwd).normalize();
    return {
      pos: camera.position.toArray(), right: right.toArray(), up: up.toArray(), fwd: fwd.toArray(),
      tanHalf: Math.tan((camera.fov * Math.PI / 180) / 2), aspect: camera.aspect,
      yawDeg: CAM.yawDeg, pitchDeg: CAM.pitchDeg, fov: camera.fov, radius: CAM.r,
      target: CAM.target.toArray(),
    };
  }

  function cameraInfo() {
    const mw = Array.from(camera.matrixWorld.elements).map((v) => +v.toFixed(6));
    const mwi = Array.from(camera.matrixWorldInverse.elements).map((v) => +v.toFixed(6));
    const pm = Array.from(camera.projectionMatrix.elements).map((v) => +v.toFixed(6));
    const mm = Array.from(mesh.matrixWorld.elements).map((v) => +v.toFixed(6));
    const lm = Array.from(lineMesh.matrixWorld.elements).map((v) => +v.toFixed(6));
    const gm = Array.from((geo.matrixWorld ? geo.matrixWorld.elements : mesh.matrixWorld.elements)).map((v) => +v.toFixed(6));
    return {
      view_id: "yaw" + Math.round(CAM.yawDeg) + "_pitch" + Math.round(CAM.pitchDeg),
      yaw_deg: CAM.yawDeg, pitch_deg: CAM.pitchDeg,
      position: camera.position.toArray().map((v) => +v.toFixed(6)),
      target: CAM.target.toArray(), up: camera.up.toArray(),
      fov_deg: camera.fov, aspect: +camera.aspect.toFixed(6), near: camera.near, far: camera.far,
      viewport: [W, H], dpr, camera_radius: CAM.r,
      timestamp_utc: new Date().toISOString(),
      matrixWorld: mw, matrixWorldInverse: mwi, projectionMatrix: pm,
      geometry: { meshMatrixWorld: mm, lineMatrixWorld: lm, geoMatrixWorld: gm, geometryRotated: false, linesRotated: false },
      hashes: { matrixWorld: hashArr(mw), matrixWorldInverse: hashArr(mwi), projectionMatrix: hashArr(pm), meshMatrixWorld: hashArr(mm), lineMatrixWorld: hashArr(lm) },
      twoD: {
        bgShader: "world_direction", bgShaderHash: hashArr([CAM.yawDeg, bgMat.uniforms.uTanHalf.value, bgMat.uniforms.uAspect.value]),
        rings: (Math.abs(CAM.yawDeg) > 0.5 || diag.hide2d) ? "hidden" : "screen_space_hud",
        starfield: "not_in_main_stage",
      },
      shaders: { particleVS: hashArr(strHashArr(VS)), particleFS: hashArr(strHashArr(FS)), bgFS: hashArr(strHashArr(bgMat.fragmentShader)) },
    };
  }

  function strHashArr(s) {
    const a = new Float64Array(s.length);
    for (let i = 0; i < s.length; i++) a[i] = s.charCodeAt(i);
    return a;
  }

  function diagState() {
    return {
      bg: diag.bg === 1 ? "gray" : diag.bg === 2 ? "checker" : "normal",
      hideTiers: [1,2,3,4,5,6].filter((t) => Math.floor(diag.hideMask / Math.pow(2, t)) % 2 === 1),
      hide2d: diag.hide2d, trailOff: diag.trailOff, hideBg: diag.hideBg,
      camYawDeg: CAM.yawDeg,
    };
  }

  function setDiag(o) {
    o = o || {};
    if (o.bg === "gray") diag.bg = 1;
    else if (o.bg === "checker") diag.bg = 2;
    else if (o.bg === "normal" || o.bg === null) diag.bg = 0;
    if (o.hideTiers != null) {
      let m = 0;
      for (const t of o.hideTiers) m += Math.pow(2, t);
      diag.hideMask = m;
    }
    if (o.hide2d != null) diag.hide2d = !!o.hide2d;
    if (o.hideBg != null) diag.hideBg = !!o.hideBg;
    if (o.trailOff != null) diag.trailOff = !!o.trailOff;
    uniforms.uHideMask.value = diag.hideMask;
    bgMat.uniforms.uDiagBg.value = diag.bg;
    bgMat.uniforms.uBgOff.value = diag.hideBg ? 1 : 0;
    trail.enabled = !diag.trailOff && !REDUCED;
    if (document.body) document.body.dataset.diag = diag.bg ? String(diag.bg) : "0";
    if (document.body) document.body.dataset.hide2d = (diag.hide2d || Math.abs(CAM.yawDeg) > 0.5) ? "1" : "0";
    return diagState();
  }

  /* 可见几何掩膜诊断（仅辅助，不作世界宽度验收）：用同一 Fragment 逻辑（单粒子 alpha≥0.10）
     关闭背景/流丝/后处理直接渲染到像素缓冲，返回屏幕掩膜统计。 */
  function rawMask() {
    const gl = renderer.getContext();
    const oldClear = new THREE.Color();
    renderer.getClearColor(oldClear);
    const oldAlpha = renderer.getClearAlpha();
    const oldMask = uniforms.uMaskOnly.value;
    const oldBgOff = bgMat.uniforms.uBgOff.value;
    const oldLine = lineUniforms.uLineOp.value;
    const oldTrail = trail.enabled;
    uniforms.uMaskOnly.value = 1;
    bgMat.uniforms.uBgOff.value = 1;
    lineUniforms.uLineOp.value = 0;
    trail.enabled = false;
    renderer.setRenderTarget(null);
    renderer.setClearColor(0x000000, 1);
    renderer.clear();
    renderer.render(scene, camera);
    const pw = Math.max(1, Math.floor(W * dpr)), ph = Math.max(1, Math.floor(H * dpr));
    const buf = new Uint8Array(pw * ph * 4);
    gl.readPixels(0, 0, pw, ph, gl.RGBA, gl.UNSIGNED_BYTE, buf);
    uniforms.uMaskOnly.value = oldMask;
    bgMat.uniforms.uBgOff.value = oldBgOff;
    lineUniforms.uLineOp.value = oldLine;
    trail.enabled = oldTrail;
    renderer.setClearColor(oldClear, oldAlpha);
    /* 转为自上而下掩膜 */
    const mask = new Uint8Array(pw * ph);
    let lit = 0;
    for (let y = 0; y < ph; y++) {
      const srcRow = ph - 1 - y;
      for (let x = 0; x < pw; x++) {
        const on = buf[(srcRow * pw + x) * 4] > 127 ? 1 : 0;
        mask[y * pw + x] = on;
        lit += on;
      }
    }
    window.__ECHO_MASK = { w: pw, h: ph, mask, lit, yawDeg: CAM.yawDeg, ts: Date.now() };
    return { w: pw, h: ph, lit, litFrac: +(lit / (pw * ph)).toFixed(5), yawDeg: CAM.yawDeg };
  }

  /* 世界可见几何测量数据源（当前稳态帧；实例序数组引用，供页内测量脚本读取） */
  function measureSource() {
    return {
      formKey: curForm, state: stateName, reduced: REDUCED, count: geo.instanceCount, total: COUNT,
      aA, aB, aRole, aGold, aWarm, aTier, aAnim, aAux, seed,
      uniforms: {
        uTime: uniforms.uTime.value, uMorph: uniforms.uMorph.value, uBody: uniforms.uBody.value,
        uCore: uniforms.uCore.value, uDrift: uniforms.uDrift.value, uRipple: uniforms.uRipple.value,
        uLevel: uniforms.uLevel.value, uBeat: uniforms.uBeat.value, uFlash: uniforms.uFlash.value,
        uOpacity: uniforms.uOpacity.value, uFlow: uniforms.uFlow.value, uGoldMix: uniforms.uGoldMix.value,
        uGain: uniforms.uGain.value, uCalm: uniforms.uCalm.value, uFlowGate: uniforms.uFlowGate.value,
        uGoldK: uniforms.uGoldK.value, uAnimMode: uniforms.uAnimMode.value,
        uArcAmt: uniforms.uArcAmt.value, uSwirlAmt: uniforms.uSwirlAmt.value,
        uNoiseAmt: uniforms.uNoiseAmt.value, uYSpread: uniforms.uYSpread.value, uStagger: uniforms.uStagger.value,
      },
      camera: cameraInfo(),
      w: W, h: H, dpr,
    };
  }

  function reducedInfo() {
    return {
      prefers_reduced_motion: REDUCED,
      media_query: "(prefers-reduced-motion: reduce)",
      branch: REDUCED ? "reduced_static" : "animated",
      count: geo.instanceCount, target_count: REDUCED ? 12000 : COUNT,
      trail_enabled: trail.enabled,
      time_frozen: REDUCED,
      auto_motion: {
        animMode: REDUCED ? 0 : (FORM_META[curForm] ? FORM_META[curForm].anim : 0),
        drift: REDUCED ? 0 : (FORM_META[curForm] ? FORM_META[curForm].drift : 0),
        spin: REDUCED ? 0 : 0, breath: REDUCED ? 0 : 0, flicker: 0,
        amplitude: REDUCED ? 0 : 1,
      },
      calm: +cur.calm.toFixed(2), state: stateName, form: curForm,
      dbg: { fps: +fps.toFixed(1), morph: +cur.morph.toFixed(3), bloom: +bloom.strength.toFixed(2) },
    };
  }

  /* ====================================================== 四维：状态/形态/主题/自主权
     State 只决定"正在做什么"（动效参数），Form 决定"以什么形态呈现"。
     状态策略表里的 form 只是 AUTO 模式下的默认选择；DIRECT 模式下用户
     指定的形态优先。状态不再等于形态。 */
  const STATES = {
    DORMANT:      { form: "stardust",          op: 0.50, bloom: 0.46, flow: 0.55, gold: 0.72, ripple: 0 },
    AWAKENING:    { form: "energy_core",       op: 1.00, bloom: 0.80, flow: 0.95, gold: 0.95, ripple: 1 },
    LISTENING:    { form: "energy_core",       op: 1.00, bloom: 0.72, flow: 0.85, gold: 0.90, ripple: 1 },
    THINKING:     { form: "abstract_humanoid", op: 1.00, bloom: 0.86, flow: 1.00, gold: 0.80, ripple: 0 },
    SPEAKING:     { form: "abstract_humanoid", op: 1.00, bloom: 0.92, flow: 1.15, gold: 0.85, ripple: 0 },
    /* PRESENTATION 只决定"在汇报"；形态不由状态焊死（决策 1）：
       AUTO 缺省外观是全息阵列 hologram_array（不是人形），DIRECT / S2 策略引擎可覆盖 */
    PRESENTATION: { form: "hologram_array",    op: 1.00, bloom: 0.88, flow: 0.85, gold: 1.00, ripple: 0 },
    MORPHING:     { form: null,                op: 1.00, bloom: 0.86, flow: 1.10, gold: 0.90, ripple: 0 },
    ALERT:        { form: "energy_core",       op: 1.00, bloom: 1.15, flow: 1.45, gold: 1.00, ripple: 0 },
  };

  /* 旧接口/主界面用的别名（小写 → 新状态名） */
  const ALIAS = {
    idle: "DORMANT", dormant: "DORMANT",
    awakening: "AWAKENING",
    listen: "LISTENING", listening: "LISTENING",
    think: "THINKING", thinking: "THINKING",
    talk: "SPEAKING", speaking: "SPEAKING",
    confirm: "PRESENTATION", presentation: "PRESENTATION",
    morph: "MORPHING", morphing: "MORPHING",
    alert: "ALERT",
  };
  /* 主界面 app.css 依赖 body[data-echo="idle|thinking|confirm"] —— 用兼容名 */
  const DS_ALIAS = {
    DORMANT: "idle", AWAKENING: "listening", LISTENING: "listening",
    THINKING: "thinking", SPEAKING: "speaking", PRESENTATION: "confirm",
    MORPHING: "speaking", ALERT: "speaking",
  };

  /* 意图 → 状态：AI 只发 intent（和置信度），由引擎查表决定状态/形态 */
  const INTENT_STATE = {
    quiet_presence: "DORMANT",
    voice_wakeup: "AWAKENING",
    casual_interaction: "SPEAKING",
    deep_thinking: "THINKING",
    task_execution: "THINKING",
    task_completed: "SPEAKING",
    formal_report: "PRESENTATION",
    important_alert: "ALERT",
    creative_exploration: "MORPHING",
    user_directed: "MORPHING",
  };

  const THEMES = {
    deep_ocean: {
      cool: [0.06, 0.40, 0.88],
      warm: [0.86, 0.98, 1.00],
      gold: [1.00, 0.60, 0.18],
    },
  };

  const EVT_VER = 1;
  let stateName = "DORMANT";
  let curForm = FORM_KEYS[0];          // 内部形态键（如 "stardust" / "ring_ribbon:ring"）
  let lastMotion = "";                 // 最近一次 visual.motion（用于 ring_ribbon 选子形态）
  let curLayers = [];                  // 当前形态声明的辅助视觉层（S3 消费）
  let themeName = "deep_ocean";
  let autonomy = "AUTO";
  let intentName = "";
  let lastEvent = null;

  const cur = {
    op: 0.50, bloom: 0.46, flow: 0.55, gold: 0.55, ripple: 0,
    body: 0, core: 0, drift: 1.0, gain: 1.0, morph: 1, morphTau: 0.42,
    calm: 0, flowGate: 0, goldK: 1.0,
    lineOp: 0, lineTarget: 0, lineWithMorph: false, hasLines: false,
  };
  let want = Object.assign({}, STATES.DORMANT);

  function emitStateChanged() {
    const detail = {
      v: EVT_VER,
      type: "lifeform.state_changed",
      ts: Date.now(),
      state: stateName,
      form: curForm,
      theme: themeName,
      autonomy: autonomy,
      intent: intentName,
    };
    lastEvent = detail;
    try {
      window.dispatchEvent(new CustomEvent("lifeform.state_changed", { detail }));
    } catch (e) { /* 老浏览器没有 CustomEvent 构造器 */ }
    return detail;
  }

  function applyTheme(name) {
    const th = THEMES[name] || THEMES.deep_ocean;
    themeName = THEMES[name] ? name : "deep_ocean";
    uniforms.uCool.value.set(th.cool[0], th.cool[1], th.cool[2]);
    uniforms.uWarm.value.set(th.warm[0], th.warm[1], th.warm[2]);
    uniforms.uGoldCol.value.set(th.gold[0], th.gold[1], th.gold[2]);
  }

  /* ====================================================== 两槽 Morph 引擎 */
  function setForm(name, instant) {
    const key = resolveFormKey(name, lastMotion);
    const fc = key ? formCache[key] : null;
    if (!fc) return false;
    const target = fc.inst;               // 实例序位置（与 aGold/aRole/aWarm 同一套下标）
    const instantNow = instant === true || REDUCED;
    const prevKey = curForm;
    const prevHasLines = cur.hasLines;

    if (instantNow) {
      aA.set(target);
      aB.set(target);
      cur.morph = 1;
      uniforms.uMorph.value = 1;
    } else {
      /* 固化：把当前插值位置写进槽 A（中途打断就是从这里重新出发）。
         逐粒子错峰进度必须与着色器同一公式，否则中途切形态会跳变。 */
      const m = cur.morph;
      if (m < 0.9985) {
        const stg = clamp(uniforms.uStagger.value, 0, 0.9);
        const inv = 1 / Math.max(0.05, 1 - stg);
        for (let k = 0; k < COUNT; k++) {
          let pm = (m - seed[k * 4 + 2] * stg) * inv;
          pm = pm < 0 ? 0 : pm > 1 ? 1 : pm;
          pm = pm * pm * (3 - 2 * pm);
          const b = k * 3;
          aA[b] += (aB[b] - aA[b]) * pm;
          aA[b + 1] += (aB[b + 1] - aA[b + 1]) * pm;
          aA[b + 2] += (aB[b + 2] - aA[b + 2]) * pm;
        }
      } else {
        aA.set(aB);
      }
      aB.set(target);
      cur.morph = 0;
      uniforms.uMorph.value = 0;
    }
    /* role / warm / 尺寸档 跟着目标形态走（用于流场/亮度/暖色/粒子尺度）；金色身份不变 */
    for (let k = 0; k < COUNT; k++) {
      aRole[k] = fc.role[perm[k]];
      seed[k * 4 + 3] = fc.seedW[k];
    }
    if (fc.instWarm) aWarm.set(fc.instWarm); else aWarm.fill(0);
    if (fc.instAnim) aAnim.set(fc.instAnim); else aAnim.fill(0);
    if (fc.instAux) aAux.set(fc.instAux); else aAux.fill(0);
    if (fc.instTier) {
      for (let k = 0; k < COUNT; k++) aTier[k] = fc.instTier[k];
    } else {
      aTier.fill(0);
    }
    attrA.needsUpdate = true;
    attrB.needsUpdate = true;
    geo.getAttribute("aRole").needsUpdate = true;
    geo.getAttribute("aWarm").needsUpdate = true;
    geo.getAttribute("aAnim").needsUpdate = true;
    geo.getAttribute("aAux").needsUpdate = true;
    geo.getAttribute("aTier").needsUpdate = true;
    geo.getAttribute("aSeed").needsUpdate = true;

    /* 过渡配方来自目标插件：弧线 / 漩涡 / 湍流 / 上下错落 / 时长 / 错峰（R2 连续双槽不变） */
    const recipe = (fc.shape.getTransitionRecipe &&
                    fc.shape.getTransitionRecipe(prevKey, key, fc.variant)) || null;
    if (recipe) {
      if (recipe.arc != null) uniforms.uArcAmt.value = recipe.arc;
      if (recipe.swirl != null) uniforms.uSwirlAmt.value = recipe.swirl;
      if (recipe.noise != null) uniforms.uNoiseAmt.value = recipe.noise;
      if (recipe.ySpread != null) uniforms.uYSpread.value = recipe.ySpread;
      if (recipe.duration != null) cur.morphTau = Math.max(0.08, recipe.duration);
      uniforms.uStagger.value = recipe.stagger != null ? clamp(recipe.stagger, 0, 0.9) : 0;
    } else {
      uniforms.uStagger.value = 0;
    }
    curForm = key;
    curLayers = (fc.shape.getVisualLayers && fc.shape.getVisualLayers(fc.variant)) || [];
    /* L2 线层：取声明里第一条带 lines 折线的层（神经流丝 / 电路光线），全引擎 1 个 draw call */
    let lineData = null;
    for (const L of curLayers) {
      if (L && L.params && Array.isArray(L.params.lines)) { lineData = L.params.lines; break; }
    }
    if (lineData) {
      setLineLayer(lineData);
      cur.hasLines = true;
      cur.lineTarget = 1;
      if (!prevHasLines || instantNow) cur.lineOp = 0;
      cur.lineWithMorph = !prevHasLines || instantNow;
    } else {
      cur.hasLines = false;
      cur.lineTarget = 0;
      cur.lineWithMorph = false;
    }
    return true;
  }

  function setState(stateRaw, opts) {
    opts = opts || {};
    let s = ALIAS[stateRaw] || ALIAS[String(stateRaw).toLowerCase()] || stateRaw;
    if (!STATES[s]) s = "DORMANT";
    stateName = s;
    if (opts.intent != null) intentName = String(opts.intent);
    if (opts.autonomy) autonomy = opts.autonomy;
    if (opts.theme) applyTheme(opts.theme);

    if (opts.motion != null) lastMotion = String(opts.motion);
    want = Object.assign({}, STATES[s]);
    /* 形态：DIRECT 模式且指定了 form → 用指定的；否则 AUTO 走策略表默认。
       form 可以是顶层插件 ID（"ring_ribbon" 由 motion 选子形态）或内部键。 */
    let targetForm = null;
    if (opts.form && resolveFormKey(opts.form, lastMotion) &&
        formCache[resolveFormKey(opts.form, lastMotion)]) {
      targetForm = opts.form;
      if (autonomy !== "DIRECT" && autonomy !== "PRESENTATION") autonomy = "DIRECT";
    } else if (s === "MORPHING") {
      targetForm = null;                      // 保留当前形态
    } else {
      targetForm = STATES[s].form;
      if (!opts.autonomy && autonomy === "DIRECT") autonomy = "AUTO";
    }
    const targetKey = targetForm ? resolveFormKey(targetForm, lastMotion) : null;
    if (targetKey && (targetKey !== curForm || cur.morph > 0.001)) {
      setForm(targetForm, opts.instant === true || REDUCED);
    }
    if (opts.autonomy) autonomy = opts.autonomy;
    document.body.dataset.echo = DS_ALIAS[s] || "idle";
    if (opts.silent !== true) emitStateChanged();
    return s;
  }

  /* 兼容旧接口：ECHO.set("speaking") / set("think") / set("confirm") */
  function set(name, opts) {
    return setState(name, opts);
  }

  /* 事件入口：AI / 后端只发意图，不直接操纵粒子 */
  function applyEvent(evt) {
    if (!evt || evt.v !== EVT_VER) return false;
    if (evt.type !== "lifeform.state_changed" && evt.type !== "lifeform.intent") return false;
    let st = evt.state || INTENT_STATE[evt.intent] || null;
    if (!st) return false;
    if (ALIAS[st]) st = ALIAS[st];
    if (!STATES[st]) return false;
    setState(st, {
      form: evt.form || null,
      autonomy: evt.autonomy || "AUTO",
      theme: evt.theme || null,
      intent: evt.intent || "",
    });
    return true;
  }

  /* ====================================================== 音频包络 / 钉住 */
  const PIN = { beat: null, level: null };

  let level = 0, smLevel = 0;
  let fastEnv = 0, slowEnv = 0, beat = 0;
  let flash = 0, boost = 0;

  /* ============================================================ 尺寸 */
  let W = 1, H = 1, dpr = 1, small = 1;

  function resize() {
    const r = canvas.getBoundingClientRect();
    W = Math.max(2, Math.round(r.width));
    H = Math.max(2, Math.round(r.height));
    dpr = Math.min(window.devicePixelRatio || 1, LOW ? 1 : 1.5);

    renderer.setPixelRatio(dpr);
    renderer.setSize(W, H, false);
    composer.setPixelRatio(dpr);
    composer.setSize(W, H);
    bloom.setSize(W * dpr * 0.8, H * dpr * 0.8);

    camera.aspect = W / H;
    camera.updateProjectionMatrix();
    updateCamUniforms();

    small = Math.min(1, W / 340);
    geo.instanceCount = Math.max(1200, Math.round(COUNT * Math.min(1, 0.18 + 0.82 * small)));
    syncCard();
  }

  const CARD = { cx: 0.52, cy: 0.02, cz: 0.32, w: 0.80, h: 0.50 };
  const _v = new THREE.Vector3();
  function syncCard() {
    const el = document.getElementById("echoCard");
    if (!el) return;
    const at = (x, y, z) => {
      _v.set(x, y, z).project(camera);
      return { x: (_v.x * 0.5 + 0.5) * 100, y: (-_v.y * 0.5 + 0.5) * 100 };
    };
    const a = at(CARD.cx - CARD.w / 2, CARD.cy + CARD.h / 2, CARD.cz);
    const b = at(CARD.cx + CARD.w / 2, CARD.cy - CARD.h / 2, CARD.cz);
    el.style.left = a.x.toFixed(2) + "%";
    el.style.top = a.y.toFixed(2) + "%";
    el.style.width = (b.x - a.x).toFixed(2) + "%";
    el.style.right = "auto";
  }

  /* ============================================================ 主循环 */
  let alive = true;
  let raf = 0;
  let last = 0;
  let t0 = performance.now();
  let frames = 0, fpsAcc = 0, fps = 0;
  let instances = COUNT;
  let degraded = 0;
  let renderMs = 0;
  let frameMaxMs = 0;
  let frameN = 0, hitch20 = 0, hitch33 = 0, hitch50 = 0;
  let freezeT = null;                    // 测量/诊断用固定时间（null = 正常推进）

  function loop(now) {
    if (!alive) return;
    raf = requestAnimationFrame(loop);

    const rawMs = last ? now - last : 16.7;
    const dt = Math.min(0.064, rawMs / 1000) || 0.016;
    last = now;
    frameMaxMs += (rawMs - frameMaxMs) * 0.05;
    if (last && frameN > 2) { if (rawMs > 20) hitch20++; if (rawMs > 33) hitch33++; if (rawMs > 50) hitch50++; }
    frameN++;
    const sec = (now - t0) / 1000;

    /* --- 权重插值：减动效时瞬时 --- */
    const k = REDUCED ? 1 : (1 - Math.pow(boost > 0 ? 0.0006 : 0.0035, dt));
    cur.op += (want.op - cur.op) * k;
    cur.bloom += (want.bloom - cur.bloom) * k;
    cur.flow += (want.flow - cur.flow) * k;
    cur.gold += (want.gold - cur.gold) * k;
    cur.ripple += (want.ripple - cur.ripple) * k;

    /* 形态感知量：body/core/drift 跟着当前形态走 */
    const fm = FORM_META[curForm] || FORM_META[FORM_KEYS[0]];
    uniforms.uAnimMode.value = REDUCED ? 0 : (fm.anim || 0);
    cur.body += (fm.body - cur.body) * k;
    cur.core += (fm.core - cur.core) * k;
    cur.drift += (fm.drift - cur.drift) * k;
    cur.gain += (fm.gain - cur.gain) * k;
    cur.calm += (fm.calm - cur.calm) * k;
    cur.flowGate += (fm.flowGate - cur.flowGate) * k;
    cur.goldK += (fm.goldK - cur.goldK) * k;

    /* 两槽过渡进度：指数收敛到 1（τ≈0.42s），减动效瞬时 */
    if (cur.morph < 1) {
      if (REDUCED) cur.morph = 1;
      else cur.morph = 1 - (1 - cur.morph) * Math.exp(-dt / cur.morphTau);
      if (cur.morph > 0.9985) cur.morph = 1;
    }
    /* L2 线层淡入淡出 */
    cur.lineOp += (cur.lineTarget - cur.lineOp) * k;
    if (cur.lineOp < 0.002 && cur.lineTarget === 0) cur.lineOp = 0;
    if (boost > 0) {
      boost -= dt;
      if (boost <= 0) boost = 0;
    }
    /* AWAKENING 的闪光结束后自动进入 LISTENING（Idle→Awakening→Listening） */
    if (stateName === "AWAKENING" && boost <= 0 && !REDUCED) {
      setState("LISTENING", { silent: true });
    }

    /* --- 音频包络（快−慢 = 起音） --- */
    fastEnv += (level - fastEnv) * (1 - Math.exp(-dt / 0.030));
    slowEnv += (level - slowEnv) * (1 - Math.exp(-dt / 0.700));
    const onset = Math.max(0, fastEnv - slowEnv);
    beat = Math.max(beat * Math.exp(-dt / 0.22), Math.min(1, onset * 7.0));
    smLevel += (level - smLevel) * (1 - Math.exp(-dt / 0.12));
    if (flash > 0) flash = Math.max(0, flash - dt * 1.9);

    uniforms.uTime.value = freezeT != null ? freezeT : (REDUCED ? 0.9 : sec);
    uniforms.uMorph.value = cur.morph;
    uniforms.uBody.value = cur.body;
    uniforms.uCore.value = cur.core;
    uniforms.uDrift.value = REDUCED ? 0 : cur.drift;
    uniforms.uOpacity.value = cur.op * (0.22 + 0.78 * small * small);
    uniforms.uFlow.value = REDUCED ? 0 : cur.flow;
    const lvOut = PIN.level != null ? PIN.level : smLevel;
    const btOut = PIN.beat != null ? PIN.beat : beat;
    uniforms.uLevel.value = REDUCED ? 0 : lvOut;
    uniforms.uBeat.value = REDUCED ? 0 : btOut;
    uniforms.uRipple.value = cur.ripple;
    uniforms.uFlash.value = flash;
    uniforms.uGoldMix.value = cur.gold;
    uniforms.uGain.value = cur.gain;
    uniforms.uCalm.value = cur.calm;
    uniforms.uFlowGate.value = cur.flowGate;
    uniforms.uGoldK.value = cur.goldK;
    lineUniforms.uLineOp.value = cur.lineOp *
      (cur.lineWithMorph ? Math.min(1, cur.morph * 1.25) : 1);
    bgMat.uniforms.uLevel.value = smLevel * 0.9 + beat * 0.5;
    bgMat.uniforms.uDim.value = 0.10 + 0.90 * small * small;

    /* v0.35.1：限制 Bloom 峰值（之前 beat/flash 叠加可把整体推到 3+ → 白团） */
    bloom.strength = Math.min(1.60, cur.bloom +
      (REDUCED ? 0 : lvOut * 0.10 + btOut * 0.18 * (1.0 - 0.8 * cur.calm) + flash * 0.70));
    /* v0.36：人形稳态（calm=1）Bloom 峰值封顶 ≤ 0.99（R2.1 §4.1） */
    if (cur.calm > 0.5) bloom.strength = Math.min(0.99, bloom.strength);
    /* v0.36：能量核（uCore>0.5）紧凑锐利，Bloom 封顶 0.55（减少外臂辉光对中心亮度的调制） */
    if (cur.core > 0.5) bloom.strength = Math.min(0.55, bloom.strength);
    bloom.radius = 0.62 + lvOut * 0.10;
    trail.uniforms["damp"].value = 0.62 + smLevel * 0.05;

    const _r0 = performance.now();
    renderer.info.reset();
    if (diag.bg > 0) bloom.strength = 0;   /* 诊断背景（中灰/棋盘）：关闭 Bloom，保证背景对比可测 */
    composer.render();
    lastCalls = renderer.info.render.calls;
    renderMs += (performance.now() - _r0 - renderMs) * 0.1;

    frames++;
    fpsAcc += dt;
    if (fpsAcc >= 0.5) {
      fps = frames / fpsAcc;
      frames = 0;
      fpsAcc = 0;
      /* 启动 2.5s 内不降级：首帧编译着色器会掉一帧 */
      if (!LOW && small > 0.6 && fps < 42 && (now - t0) > 2500 &&
          instances > COUNT * 0.4 && degraded < 6) {
        instances = Math.round(instances * 0.78);
        geo.instanceCount = instances;
        degraded++;
        bloom.setSize(W * dpr * 0.8, H * dpr * 0.8);
      }
    }
  }

  /* ============================================================ 对外接口 */
  window.ECHO = {
    set,
    setState,
    setForm(name, instant) {
      const ok = setForm(name, instant);
      if (ok) emitStateChanged();
      return ok;
    },
    applyEvent,
    emitStateChanged,
    getEvent() { return lastEvent; },

    level(v) { level = clamp(Number(v) || 0, 0, 1); },

    awaken() {
      flash = 1;
      boost = 0.55;
      setState("AWAKENING");
    },

    dbg() {
      const sp = splitFormKey(curForm);
      return {
        state: stateName,
        form: sp.shapeId,               // 顶层插件 ID（6 个之一）
        variant: sp.variant || "",      // ring_ribbon 的子形态（ring / ribbon）
        formKey: curForm,               // 内部形态键
        theme: themeName,
        autonomy: autonomy,
        intent: intentName,
        motion: lastMotion,
        layers: curLayers.length,
        fps: +fps.toFixed(1),
        count: geo.instanceCount,
        total: COUNT,
        renderMs: +renderMs.toFixed(2),
        level: +uniforms.uLevel.value.toFixed(2),
        beat: +uniforms.uBeat.value.toFixed(2),
        bloom: +bloom.strength.toFixed(2),
        morph: +cur.morph.toFixed(3),
        body: +cur.body.toFixed(2),
        core: +cur.core.toFixed(2),
        calm: +cur.calm.toFixed(2),
        lines: lineSegs,
        lineOp: +cur.lineOp.toFixed(2),
        calls: lastCalls,
        gpu: gpuName,
        w: W, h: H, dpr,
        /* v0.35.3 审计：WebGL 资源计数（只增不减 = 泄漏信号）与每帧 CPU 提交峰值 */
        mem: {
          geo: renderer.info.memory.geometries,
          tex: renderer.info.memory.textures,
          prog: renderer.info.programs ? renderer.info.programs.length : 0,
          passes: composer.passes.length,
        },
        frameMaxMs: +frameMaxMs.toFixed(1),
        frameN,
        hitch: [hitch20, hitch33, hitch50],
        /* v0.36：真实相机 / 减少动效 / 诊断 / 动画模式 */
        yawDeg: CAM.yawDeg, pitchDeg: CAM.pitchDeg,
        reduced: REDUCED, trailEnabled: trail.enabled,
        animMode: REDUCED ? 0 : (FORM_META[curForm] ? (FORM_META[curForm].anim || 0) : 0),
        diag: diagState(),
      };
    },

    /* 3D 世界坐标 → 屏幕百分比（L4 DOM 全息卡与粒子边框对齐用） */
    project(x, y, z) {
      _v.set(x, y, z).project(camera);
      return { x: (_v.x * 0.5 + 0.5) * 100, y: (-_v.y * 0.5 + 0.5) * 100 };
    },

    /* v0.36 真实相机轨道（旋转相机，不旋转几何/流丝） */
    setCamera(yawDeg, pitchDeg) { return applyCamera(yawDeg, pitchDeg, "ECHO.setCamera"); },
    cameraInfo,
    cameraView,
    camDbg() {
      return {
        yawDeg: CAM.yawDeg, pitchDeg: CAM.pitchDeg, hidden2d: Math.abs(CAM.yawDeg) > 0.5 || diag.hide2d,
        hide2d: diag.hide2d, bg: diag.bg,
      };
    },
    setDiag,
    diagState,
    renderLog() { return renderLog.slice(); },
    clearRenderLog() { renderLog.length = 0; logSeq = 0; return true; },
    rawMask,
    measureSource,
    measureProfile(name) {
      const key = name ? (resolveFormKey(name, lastMotion) || curForm) : curForm;
      const fc = formCache[key];
      if (!fc || !fc.shape || !fc.shape.getMeasureProfile) return null;
      const p = fc.shape.getMeasureProfile(fc.variant);
      const out = {};
      for (const k in p) { if (typeof p[k] !== "function") out[k] = p[k]; }
      return out;
    },
    reducedInfo,
    freezeTime(t) { freezeT = (t == null ? null : Number(t)); return freezeT; },

    /* 形态插件自检接口（供测试与验收探针用） */
    forms: SHAPES.map((x) => x.id),         // 六个顶层 ID
    formKeys: FORM_KEYS.slice(),            // 含子形态的内部键
    states: Object.keys(STATES),
    shapes() {
      return SHAPES.map((x) => ({
        id: x.id, name: x.name, variants: x.variants || null,
        has: ["generate", "generateTargets", "getMotionProfile", "getFieldProfile",
              "getVisualLayers", "getTransitionRecipe"].filter((k) => typeof x[k] === "function"),
      }));
    },
    layers() { return curLayers.slice(); },
    motionProfile(key) { return FORM_META[key || curForm] || null; },
    resolveForm(name, motion) { return resolveFormKey(name, motion); },
  };
  window.ORB = window.ECHO;
  window.ECHO._fx = { bloom, trail, uniforms, bgMat, pin: PIN, renderer, composer, scene, geo, lineGeo, lineMesh };

  /* ============================================================ 启动 */
  applyTheme("deep_ocean");
  resize();
  applyCamera(0, 0, "init");
  setState("DORMANT", { silent: true, instant: true });
  if (REDUCED) console.log("[Echo] 减少动效：开（静态）");

  if (mqReduce && mqReduce.addEventListener) {
    mqReduce.addEventListener("change", (e) => {
      REDUCED = e.matches;
      trail.enabled = !REDUCED;
      if (REDUCED) geo.instanceCount = Math.min(geo.instanceCount, 12000);
      else resize();
      console.log("[Echo] 减少动效：" + (REDUCED ? "开（静态）" : "关（动画）"));
    });
  }

  let rt = 0;
  window.addEventListener("resize", () => {
    clearTimeout(rt);
    rt = setTimeout(resize, 120);
  });
  if (window.ResizeObserver) {
    new ResizeObserver(() => {
      clearTimeout(rt);
      rt = setTimeout(resize, 120);
    }).observe(canvas.parentElement || canvas);
  }

  raf = requestAnimationFrame((t) => { last = t; t0 = t; loop(t); });

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      alive = false;
      cancelAnimationFrame(raf);
    } else if (!alive) {
      alive = true;
      last = performance.now();
      t0 = last;
      raf = requestAnimationFrame(loop);
    }
  });
})();
