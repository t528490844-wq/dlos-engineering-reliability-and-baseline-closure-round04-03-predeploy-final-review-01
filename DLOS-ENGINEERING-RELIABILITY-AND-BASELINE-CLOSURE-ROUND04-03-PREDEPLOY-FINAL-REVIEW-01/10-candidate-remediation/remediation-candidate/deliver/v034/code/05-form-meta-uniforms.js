/* ============================================================
 * E. 形态库装配 / FORM_META / uniforms / 后处理链
 * 摘自 jarvis/ui/echo.js 第 876–1010 行（共 1424 行）
 * perm 重排 inst、goldIdx、FORM_META、uniforms、AfterimagePass + UnrealBloomPass
 * ============================================================ */

  /* --- 形态库：6 个形态全部构建一次，切换只换 aB 指针 --- */
  const SEA_START = COUNT - Math.round(COUNT * SEA_FRAC);
  const goldIdx = [];
  for (let i = 0; i < SEA_START; i++) {
    if (hash3(i, 91, 17) < 0.075) goldIdx.push(i);      // ≈ 4.2% of COUNT
  }
  const formCache = {};
  formCache.idle = buildIdle(COUNT, goldIdx);
  formCache.core = buildCore(COUNT, goldIdx);
  formCache.humanoid = buildHumanoid(COUNT, goldIdx);
  formCache.nebula = buildNebula(COUNT, goldIdx);
  formCache.ring = buildRing(COUNT, goldIdx);
  formCache.ribbon = buildRibbon(COUNT, goldIdx);

  const FORM_META = {
    idle:     { body: 0, core: 0, drift: 1.00, flow: 0.55, gain: 1.00 },
    core:     { body: 0, core: 1, drift: 0.25, flow: 0.85, gain: 1.00 },
    humanoid: { body: 1, core: 0, drift: 0.10, flow: 1.10, gain: 1.00 },
    nebula:   { body: 0, core: 0, drift: 0.75, flow: 1.35, gain: 0.94 },
    ring:     { body: 0, core: 0, drift: 0.30, flow: 0.70, gain: 1.00 },
    /* ribbon 粒子最密，压低整体增益免得叠加过曝成白棒 */
    ribbon:   { body: 0, core: 0, drift: 0.45, flow: 1.05, gain: 0.56 },
  };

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
    const src = formCache[name].pos;
    const inst = new Float32Array(COUNT * 3);
    for (let k = 0; k < COUNT; k++) {
      const i = perm[k];
      inst[k * 3] = src[i * 3]; inst[k * 3 + 1] = src[i * 3 + 1]; inst[k * 3 + 2] = src[i * 3 + 2];
    }
    formCache[name].inst = inst;
  }

  const seed = new Float32Array(COUNT * 4);
  const aRole = new Float32Array(COUNT);
  const aGold = new Float32Array(COUNT);
  const aA = new Float32Array(COUNT * 3);
  const aB = new Float32Array(COUNT * 3);

  const goldSet = new Set(goldIdx);

  /* 初始化：槽 A = 槽 B = idle（实例序） */
  aA.set(formCache.idle.inst);
  aB.set(formCache.idle.inst);
  for (let k = 0; k < COUNT; k++) {
    const i = perm[k];
    aRole[k] = formCache.idle.role[i];
    aGold[k] = goldSet.has(i) ? 1 : 0;
    seed[k * 4] = Math.random();
    seed[k * 4 + 1] = Math.random();
    seed[k * 4 + 2] = Math.random();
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
    seed[k * 4 + 3] = cls + Math.random();
  }

  const mkAttr = (arr, size) => new THREE.InstancedBufferAttribute(arr, size);
  const attrA = mkAttr(aA, 3);
  const attrB = mkAttr(aB, 3);
  geo.setAttribute("aA", attrA);
  geo.setAttribute("aB", attrB);
  geo.setAttribute("aSeed", mkAttr(seed, 4));
  geo.setAttribute("aRole", mkAttr(aRole, 1));
  geo.setAttribute("aGold", mkAttr(aGold, 1));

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

  const bloom = new UnrealBloomPass(new THREE.Vector2(1, 1), 1.25, 0.55, 0.44);
  composer.addPass(bloom);

