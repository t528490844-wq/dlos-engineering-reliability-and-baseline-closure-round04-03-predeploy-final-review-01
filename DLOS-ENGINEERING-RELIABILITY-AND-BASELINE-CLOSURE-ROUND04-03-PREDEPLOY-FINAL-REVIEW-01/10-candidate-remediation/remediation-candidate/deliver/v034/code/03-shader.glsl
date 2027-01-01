/* ============================================================
 * C. 顶点 / 片元 Shader（含 3D snoise）
 * 摘自 jarvis/ui/echo.js 第 627–815 行（共 1424 行）
 * SNOISE + VS（两槽插值 / 过渡弧线 / 行波旋流 / 噪声流场 / 尺寸分档 / 青金着色）+ FS（星点核心 + 光晕）
 * ============================================================ */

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

  uniform float uTime, uMorph, uBody, uCore, uDrift, uRipple;
  uniform float uLevel, uBeat, uFlash, uOpacity, uFlow, uGoldMix, uGain;
  uniform vec3 uCool, uWarm, uGoldCol;

  varying vec2 vUv;
  varying vec3 vCol;
  varying float vA;

  ${SNOISE}

  void main(){
    vUv = uv;
    float t = uTime;

    /* --- 两槽插值：aA → aB，进度 uMorph --- */
    vec3 p = mix(aA, aB, uMorph);

    /* --- 过渡路径：sin(π·uMorph) 两端为 0、中间为 1。
           绕 y 轴旋转 + 噪声湍流 + 轻微上下错落，让粒子走弧线/漩涡，
           不是两点之间直线平移。 */
    float arc = sin(3.14159265 * uMorph);
    if (arc > 0.001) {
      float ang = arc * 0.50 * (0.35 + aSeed.x * 0.9);
      float ca = cos(ang), sa = sin(ang);
      p.xz = mat2(ca, -sa, sa, ca) * p.xz;
      vec3 q0 = p * 1.5 + vec3(0.0, t * 0.45, 0.0);
      vec3 nf = vec3(snoise(q0), snoise(q0 + vec3(13.7, 5.1, 2.3)),
                     snoise(q0 + vec3(27.3, 9.7, 17.1)));
      p += nf * arc * (0.09 + 0.34 * aRole);
      p.y += arc * 0.10 * (aSeed.y - 0.5);
    }

    /* --- 音量 → 体积收缩（横向多、纵向少，免得抵消起音上抬） --- */
    float shaped = clamp(uBody + uCore, 0.0, 1.0);
    float cs = 1.0 - uLevel * 0.10;
    p *= mix(vec3(1.0), vec3(cs * 1.05, 1.0 - uLevel * 0.03, cs * 1.05), shaped);

    /* --- 聆听：球面行波 + 呼吸 + 旋流 + 向心脉动 --- */
    float rp = length(p) + 1e-4;
    vec3 nd = p / rp;
    float w1 = sin(nd.y * 5.2 - t * 2.4 + aSeed.x * 2.2);
    float w2 = sin(nd.x * 4.0 + nd.z * 3.2 + t * 1.8 + aSeed.y * 2.2);
    float wave = (w1 * 0.62 + w2 * 0.38) * 0.034 * uRipple * (0.55 + uLevel * 1.8);
    float breath = sin(t * 1.05) * 0.012 * uRipple;
    p += nd * (wave + breath);
    /* 旋流：内快外慢，像被吸进核心的旋臂 */
    float spinA = t * (0.55 + uLevel * 0.8) * uRipple * (1.0 - smoothstep(0.25, 0.95, rp) * 0.72);
    float cs2 = cos(spinA), sn2 = sin(spinA);
    p.xz = mat2(cs2, -sn2, sn2, cs2) * p.xz;
    /* 向心脉动 */
    p *= 1.0 - uRipple * 0.035 * (0.5 + 0.5 * sin(t * 1.3));

    /* --- 起音：径向爆发 + 刚体上抬 --- */
    vec3 dir = normalize(p + vec3(0.0001, 0.0001, 0.0001));
    p += dir * uBeat * (0.04 + aSeed.x * 0.10);
    p.y += uBeat * 0.18;

    /* --- 噪声流场：上半身几乎不动，只有下半身/远端飘 --- */
    vec3 q = p * 1.25 + vec3(0.0, -t * 0.62, t * 0.10);
    vec3 flow = vec3(
      snoise(q),
      snoise(q + vec3(19.7, 3.1, 7.7)),
      snoise(q + vec3(41.3, 11.9, 23.4))
    );
    float turb = 0.010 + smoothstep(0.30, 0.85, aRole) * 0.15;
    p += flow * turb * (0.30 + uBody) * uFlow;

    /* --- 缓慢漂移（星尘 / 星云） --- */
    p += vec3(
      sin(t * 0.31 + aSeed.x * 6.283),
      sin(t * 0.24 + aSeed.y * 6.283),
      sin(t * 0.19 + aSeed.z * 6.283)
    ) * 0.05 * uDrift;

    vec4 mv = modelViewMatrix * vec4(p, 1.0);

    /* --- 尺寸分档：星芒 / 中间 / 光晕 --- */
    float cls = floor(aSeed.w);
    float fr  = fract(aSeed.w);
    float sz = cls < 0.5 ? mix(0.0046, 0.0112, fr)
             : cls < 1.5 ? mix(0.0120, 0.0240, fr)
             :             mix(0.0340, 0.0860, fr);
    sz *= 1.0 + uBeat * 0.30 + uLevel * 0.22;
    sz *= 1.0 + aRole * 0.45 * uBody;
    sz *= 1.0 + aGold * 0.36 * uGoldMix;
    mv.xy += position.xy * sz;
    gl_Position = projectionMatrix * mv;

    /* --- 颜色：冷青/电光蓝白主体 + 暖金点睛 --- */
    float heatIdle = clamp(1.0 - length(p) * 0.80, 0.0, 1.0);
    float heatBody = clamp(1.0 - length(p - vec3(0.0, 0.86, 0.0)) * 0.55, 0.0, 1.0);
    float heat = mix(heatIdle, heatBody, uBody);
    vec3 col = mix(uCool, uWarm, heat * heat);
    /* 金色粒子：暖金（起音时再亮一点） */
    col = mix(col, uGoldCol, aGold * uGoldMix);

    float headness = 1.0 - smoothstep(0.22, 1.05,
                                      length(p - vec3(0.0, 0.86, 0.0)));
    float hb = mix(1.0, mix(1.02, 1.12, headness), uBody);
    float lowFade = mix(1.0, 0.60, smoothstep(0.55, 1.0, aRole) * uBody);
    vCol = col * hb * lowFade * (1.0 + uFlash * 1.6) * uGain
         * (1.0 + aGold * 0.42 * uGoldMix + uBeat * aGold * 0.5);

    /* --- 透明度 --- */
    float base = cls < 0.5 ? 0.80 : cls < 1.5 ? 0.155 : 0.022;
    vA = base * uOpacity * (1.0 + uBeat * 0.45 + uLevel * 0.02)
       * (0.50 + 0.50 * smoothstep(-0.45, 0.45, p.z))
       * (1.0 + aGold * 0.62 * uGoldMix) * mix(1.0, uGain, 0.55);
  }`;

  const FS = `
  precision highp float;

  varying vec2 vUv;
  varying vec3 vCol;
  varying float vA;

  void main(){
    vec2 d = vUv - 0.5;
    float r = length(d) * 2.0;
    if (r > 1.0) discard;

    /* 核心紧、晕小 —— 星点是"锐点 + 一点光晕" */
    float core = exp(-r * r * 11.0);
    float halo = pow(max(0.0, 1.0 - r), 3.0);
    float a = (core * 0.86 + halo * 0.40) * vA;
    if (a < 0.002) discard;

    gl_FragColor = vec4(vCol, a);
  }`;

