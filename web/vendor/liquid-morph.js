/*!
 * liquid-morph.js v18 — Unified Luminous Liquid Water Engine (Full-Site Coverage)
 * --------------------------------------------------------------------------------
 * 1) NavDropletGL (全站所有分段选项/导航栏统一接入):
 *    覆盖 .topbar-nav / .wtabs-inline / .el-radio-group / .model-switch /
 *         .auth-tabs / .chat-filter-row / .cf-pills。
 *    - 彻底移除嵌套 SVG 滤镜（永不出现黑块）与僵硬的「里面蓝框/内圈线」；
 *    - 单一连续 smin 液态水外形（选中项自然上下突起），内部渲染由水珠核心向四周
 *      极柔和扩散的「发光白水光（Gaussian caustic glow）」，自然融入清透玻璃边；
 *    - 使用 data-lg-nav="1" 免疫 Vue class 覆写；按可见性按需挂载并自动回收离屏上下文。
 * 2) DocListDropletGL (.doc-list):
 *    .lg-doc-lens 真实 SVG 背景折射 + WebGL2 内部柔和发光白水光向外扩散至蓝青折射水缘。
 * 3) LiquidSwitchGL (.el-switch) + ZoomSliderGL (#lgZoomSlider):
 *    纯液态水玻璃质感（无实心蓝底/无蓝进度条），541 页 PDF GPU 满帧预览。
 * 4) PopoverMorphGL + Center/Right QA Fluid Choreography + FabSplitterGL。
 */
(function () {
  "use strict";

  const CFG = {
    smoothK: 68,
    disp: 4.5,
    openDur: 430,
    closeDur: 250,
    panelOpenDur: 500,
    panelCloseDur: 460,
  };

  const TRACK_SEL = ".topbar-nav, .wtabs-inline, .el-radio-group, .model-switch, .auth-tabs, .chat-filter-row, .cf-pills, .viz-fmts, .whist-filters, .ann-vis-tabs, .ann-scope-tabs";
  const ITEM_SEL = ".tnav-btn, .wtab, .el-radio-button, .ms-btn, .auth-tab, .cf-tab, .cf-pill, .viz-fmt, .whist-fbtn, .ann-vis-btn, .ann-scope-btn";

  const vsSrc = `#version 300 es
in vec2 aPos;
void main() { gl_Position = vec4(aPos, 0.0, 1.0); }`;

  function compileProgram(gl, fsSrc, uniformNames) {
    const cmp = (t, s) => {
      const sh = gl.createShader(t);
      gl.shaderSource(sh, s);
      gl.compileShader(sh);
      if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
        throw new Error(gl.getShaderInfoLog(sh) || "shader compile error");
      }
      return sh;
    };
    const prog = gl.createProgram();
    gl.attachShader(prog, cmp(gl.VERTEX_SHADER, vsSrc));
    gl.attachShader(prog, cmp(gl.FRAGMENT_SHADER, fsSrc));
    gl.linkProgram(prog);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
      throw new Error(gl.getProgramInfoLog(prog) || "program link error");
    }
    gl.useProgram(prog);
    const buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, -1, 1, 1, -1, 1, 1]), gl.STATIC_DRAW);
    const loc = gl.getAttribLocation(prog, "aPos");
    gl.enableVertexAttribArray(loc);
    gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
    const U = {};
    uniformNames.forEach((k) => { U[k] = gl.getUniformLocation(prog, k); });
    gl.enable(gl.BLEND);
    gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
    return { prog, U };
  }

  function springEase(t) {
    if (t <= 0) return 0;
    if (t >= 1) return 1;
    const z = 0.66, wn = 10.6;
    const wd = wn * Math.sqrt(1 - z * z);
    return 1 - Math.exp(-z * wn * t) * (Math.cos(wd * t) + (z / Math.sqrt(1 - z * z)) * Math.sin(wd * t));
  }

  function clamp01(v) { return v < 0 ? 0 : (v > 1 ? 1 : v); }
  function smoothstep(e0, e1, x) {
    const t = clamp01((x - e0) / (e1 - e0));
    return t * t * (3 - 2 * t);
  }
  function isDark() { return document.documentElement.getAttribute("data-theme") === "dark" ? 1.0 : 0.0; }

  /* =========================================================================
   * 模块 A：统一液态水滴选项栏着色器（无内框、无蓝框、无黑块，纯水珠内部柔和白光向外扩散！）
   * ========================================================================= */
  const navFsSrc = `#version 300 es
precision highp float;
out vec4 outColor;

uniform vec2 uRes;
uniform float uDpr;
uniform float uSmoothK;
uniform float uDisp;
uniform float uDark;
uniform float uPress;
uniform float uMotion;
uniform float uBulge;
uniform vec4 uBar;   // cx, cy, hw, hh (CSS px)
uniform vec4 uDrop;  // cx, cy, hw, hh (CSS px)

float sdRoundBox(vec2 p, vec2 b, float r) {
  vec2 q = abs(p) - b + vec2(r);
  return min(max(q.x, q.y), 0.0) + length(max(q, 0.0)) - r;
}
float smin(float a, float b, float k) {
  float h = clamp(0.5 + 0.5 * (b - a) / max(k, 0.001), 0.0, 1.0);
  return mix(b, a, h) - k * h * (1.0 - h);
}

// 单一完整液态水体：轨道与突起选中水滴通过 smin 自然融为一体，没有任何第二层硬框！
float outerField(vec2 px) {
  float dBar = sdRoundBox(px - uBar.xy, uBar.zw, min(uBar.z, uBar.w));
  float bulgeY = uBulge + uMotion * 2.6 + uPress * 3.6;
  float bulgeX = 3.0 + uPress * 2.4;
  vec2 db = uDrop.zw + vec2(bulgeX, bulgeY);
  float dDrop = sdRoundBox(px - uDrop.xy, db, min(db.x, db.y));
  float k = uSmoothK * (0.44 + uMotion * 0.22 + uPress * 0.14);
  return smin(dBar, dDrop, k);
}

vec2 gradOuter(vec2 px) {
  float e = 1.0;
  return normalize(vec2(
    outerField(px + vec2(e, 0.0)) - outerField(px - vec2(e, 0.0)),
    outerField(px + vec2(0.0, e)) - outerField(px - vec2(0.0, e))
  ) + 1e-5);
}

void main() {
  vec2 px = vec2(gl_FragCoord.x, uRes.y - gl_FragCoord.y) / uDpr;
  float dOut = outerField(px);

  // 1) 轻盈通透水滴外软影（smoothstep 严格归零，确保弹簧过冲时也绝不触及画布边缘产生竖线分割）
  if (dOut >= 0.0) {
    float sh = exp(-dOut * 0.28) * smoothstep(26.0, 0.0, dOut) * (uDark > 0.5 ? 0.34 : 0.13);
    outColor = sh > 0.002 ? vec4((uDark > 0.5 ? vec3(0.01, 0.03, 0.10) : vec3(0.08, 0.18, 0.38)) * sh, sh) : vec4(0.0);
    return;
  }

  // 2) 外壁曲面光学：纯透明水膜 + 细腻曲面高光弧 + 克制棱镜微色散（零实心白底、零蓝框）
  float inOut = -dOut;
  float bevel = min(13.5, uBar.w * 0.72);
  float slope = (inOut < bevel) ? pow(1.0 - clamp(inOut / bevel, 0.0, 1.0), 1.55) : 0.0;
  vec2 n = gradOuter(px);
  vec2 ld = normalize(vec2(-0.56, -0.83));
  float dispAmt = clamp(uDisp / 14.0, 0.0, 1.0);

  float spec = pow(max(0.0, dot(n, ld)), 1.85) * smoothstep(bevel * 0.92, 0.0, inOut);
  float opp  = pow(max(0.0, dot(n, -ld)), 2.2) * smoothstep(bevel * 0.72, 0.0, inOut) * 0.56;
  float rim  = smoothstep(1.9, 0.0, abs(inOut - 0.85));
  float ang  = dot(n, normalize(vec2(0.75, -0.66)));
  vec3 prism = mix(vec3(0.32, 0.84, 1.0), vec3(1.0, 0.64, 0.48), smoothstep(-0.7, 0.7, ang));
  float fringe = smoothstep(bevel * 0.72, 0.7, inOut) * smoothstep(0.0, 1.8, inOut);

  // 3) 核心灵魂：水珠内部柔和发光的「扩散白水光」（绝无硬边内框，纯高斯平滑向外漫射！）
  vec2 rad = max(uDrop.zw + vec2(6.0, uBulge + 4.0), vec2(14.0));
  vec2 qCore = (px - (uDrop.xy + vec2(0.0, -rad.y * 0.10))) / (rad * 0.88);
  vec2 qHalo = (px - uDrop.xy) / (rad * 1.28);
  float coreGlow = exp(-dot(qCore, qCore) * 1.45);
  float haloGlow = exp(-dot(qHalo, qHalo) * 0.95) * 0.48;
  float waterGlow = clamp(coreGlow * 0.82 + haloGlow, 0.0, 1.0);
  // 中心发光白水光在按压/滑行瞬间更通透流光
  float glowStrength = mix(1.0, 0.72, uPress * 0.65);

  // 水体基色：未选中处极清透微雾冰水，选中水滴处由纯白内光柔和向外过渡
  vec3 clearGlass = mix(vec3(0.92, 0.96, 1.0), vec3(0.18, 0.26, 0.42), uDark);
  vec3 glowWhite  = mix(vec3(1.0, 1.0, 1.0), vec3(0.78, 0.90, 1.0), uDark);
  vec3 col = mix(clearGlass, glowWhite, clamp(waterGlow * 0.92 + slope * 0.35, 0.0, 1.0));

  col += prism * fringe * dispAmt * (uDark > 0.5 ? 0.36 : 0.22);
  col += vec3(1.0) * (spec * 0.96 + opp * 0.50 + rim * (uDark > 0.5 ? 0.50 : 0.88));
  col = clamp(col, 0.0, 1.0);

  // 透明度完全由「清透水膜 + 扩散白水光 + 曲面高光边」平滑决定，绝无任何突兀内圈界线！
  float baseA = uDark > 0.5 ? 0.14 : 0.10;
  float glowA = waterGlow * glowStrength * (uDark > 0.5 ? 0.34 : 0.56);
  float edgeA = slope * 0.28 + spec * 0.44 + opp * 0.22 + rim * 0.38;
  float alpha = clamp(baseA + glowA + edgeA, 0.0, 0.92) * smoothstep(0.0, 1.2, inOut);

  outColor = vec4(col * alpha, alpha);
}`;

  const activeNavList = new Set();
  const activeSwitchSet = new Set();
  const activeSliderSet = new Set();
  // Chrome 单标签页硬上限约 16 个 WebGL2 上下文；严格控制在 12 个以内，
  // 永远优先保住顶栏主导航 (.topbar-nav) / 文献列表 / 弹出流淌画布，绝不触发浏览器强杀！
  const MAX_DYNAMIC_GL = 12;

  function totalLiveGLContexts() {
    let n = activeNavList.size + activeSwitchSet.size + activeSliderSet.size;
    if (docListInst && docListInst.gl && !docListInst.gl.isContextLost()) n++;
    if (fabInst && fabInst.gl && !fabInst.gl.isContextLost()) n++;
    if (window.__liquidMorph && window.__liquidMorph.gl && !window.__liquidMorph.gl.isContextLost()) n++;
    return n;
  }

  function hasGLBudget(isPinned) {
    if (isPinned) return true;
    return totalLiveGLContexts() < MAX_DYNAMIC_GL;
  }

  class NavDropletGL {
    constructor(track) {
      this.track = track;
      this.isPinned = track.classList.contains("topbar-nav");
      this.pad = 48;
      this.lost = false;
      this.canvas = document.createElement("canvas");
      this.canvas.className = "lg-nav-gl";
      this.canvas.setAttribute("aria-hidden", "true");
      this.canvas.style.cssText =
        `position:absolute;left:-${this.pad}px;top:-${this.pad}px;width:calc(100% + ${this.pad * 2}px);height:calc(100% + ${this.pad * 2}px);pointer-events:none;z-index:0;will-change:transform;contain:paint;`;
      track.insertBefore(this.canvas, track.firstChild);
      this.gl = this.canvas.getContext("webgl2", { alpha: true, antialias: true, premultipliedAlpha: true });
      if (!this.gl) { this.canvas.remove(); return; }
      this._onLost = (ev) => {
        if (ev && ev.preventDefault) ev.preventDefault();
        this._handleLost();
      };
      this.canvas.addEventListener("webglcontextlost", this._onLost, false);
      track.setAttribute("data-lg-nav", "1");
      track.classList.add("has-gl-nav");
      let compiled;
      try {
        compiled = compileProgram(this.gl, navFsSrc, [
          "uRes", "uDpr", "uSmoothK", "uDisp", "uDark", "uPress", "uMotion", "uBulge", "uBar", "uDrop"
        ]);
      } catch (err) {
        this._handleLost();
        return;
      }
      this.prog = compiled.prog; this.U = compiled.U;
      this.dpr = 1;
      this.curX = 0; this.curW = 0;
      this.tgtX = 0; this.tgtW = 0;
      this.velX = 0; this.velW = 0;
      this.press = 0; this.tgtPress = 0;
      this.inited = false;
      this.raf = 0;
      this.lastT = 0;
      activeNavList.add(this);
      this.sync(true);
    }

    _handleLost() {
      this.lost = true;
      cancelAnimationFrame(this.raf);
      this.raf = 0;
      activeNavList.delete(this);
      if (this.track) navInstances.delete(this.track);
      this.gl = null;
      if (this.canvas && this.canvas.parentNode) this.canvas.remove();
      if (this.track && this.track.isConnected) {
        this.track.removeAttribute("data-lg-nav");
        this.track.classList.remove("has-gl-nav");
      }
    }

    dispose() {
      cancelAnimationFrame(this.raf);
      this.raf = 0;
      activeNavList.delete(this);
      if (this.canvas && this._onLost) {
        this.canvas.removeEventListener("webglcontextlost", this._onLost, false);
      }
      if (this.gl) {
        try {
          if (!this.gl.isContextLost()) {
            const ext = this.gl.getExtension("WEBGL_lose_context");
            if (ext) ext.loseContext();
          }
        } catch (_) {}
        this.gl = null;
      }
      if (this.canvas && this.canvas.parentNode) this.canvas.remove();
      if (this.track && this.track.isConnected) {
        this.track.removeAttribute("data-lg-nav");
        this.track.classList.remove("has-gl-nav");
      }
    }

    setPress(v) {
      this.tgtPress = v ? 1 : 0;
      this._wake();
    }

    sync(immediate, targetEl) {
      if (this.lost || !this.gl || this.gl.isContextLost()) {
        this._handleLost();
        return;
      }
      if (!this.track.isConnected) return;
      if (this.track.getAttribute("data-lg-nav") !== "1") this.track.setAttribute("data-lg-nav", "1");
      const active = targetEl || this.track.querySelector(".on, .is-active");
      if (!active) return;
      const tw = this.track.offsetWidth;
      const th = this.track.offsetHeight;
      if (!tw || !th) return;
      if (immediate || this.tw !== tw || this.th !== th) {
        this.dpr = Math.min(window.devicePixelRatio || 1, 2);
        const cw = Math.round((tw + this.pad * 2) * this.dpr);
        const ch = Math.round((th + this.pad * 2) * this.dpr);
        if (this.canvas.width !== cw || this.canvas.height !== ch) {
          this.canvas.width = cw;
          this.canvas.height = ch;
          this.gl.viewport(0, 0, cw, ch);
        }
        this.tw = tw; this.th = th;
      }
      const ax = active.offsetLeft + active.offsetWidth / 2;
      const aw = active.offsetWidth;
      if (!aw) return;
      this.tgtX = ax; this.tgtW = aw;
      if (immediate || !this.inited) {
        this.curX = ax; this.curW = aw;
        this.velX = 0; this.velW = 0;
        this.inited = true;
        this._render();
        return;
      }
      this._wake();
    }

    _wake() {
      if (this.raf || !this.gl) return;
      this.lastT = performance.now();
      const tick = (now) => {
        const dt = Math.min(0.022, Math.max(0.004, (now - this.lastT) / 1000));
        this.lastT = now;
        const k = 215, c = 16.5;
        this.velX += ((this.tgtX - this.curX) * k - this.velX * c) * dt;
        this.curX += this.velX * dt;
        this.velW += ((this.tgtW - this.curW) * k - this.velW * c) * dt;
        this.curW += this.velW * dt;
        this.press += (this.tgtPress - this.press) * Math.min(1, dt * 22);

        this._render();
        const done =
          Math.abs(this.tgtX - this.curX) < 0.15 && Math.abs(this.velX) < 0.5 &&
          Math.abs(this.tgtW - this.curW) < 0.15 && Math.abs(this.velW) < 0.5 &&
          Math.abs(this.tgtPress - this.press) < 0.01;
        if (done) {
          this.curX = this.tgtX; this.curW = this.tgtW; this.velX = 0; this.velW = 0; this.press = this.tgtPress;
          this._render();
          this.raf = 0;
        } else {
          this.raf = requestAnimationFrame(tick);
        }
      };
      this.raf = requestAnimationFrame(tick);
    }

    _render() {
      if (!this.gl || this.gl.isContextLost() || !this.tw || !this.th) return;
      const gl = this.gl;
      const speed = Math.abs(this.velX);
      const motion = Math.min(1.0, speed / 280);
      const stretch = Math.min(18, speed * 0.018);
      const barHH = this.th * 0.425; // 整体水滴上下宽度减少 15%（0.5 -> 0.425），更利落精致
      const dropHW = Math.max(14, this.curW * 0.5 + stretch + this.press * 2.5);
      const dropHH = Math.max(8.5, (barHH - 1.7) - stretch * 0.085);
      // 突起高度同步缩减 15%（顶栏 44px 突 ~5.3px，紧凑选项栏突 ~3.8px）
      const bulge = Math.max(3.7, Math.min(5.4, this.th * 0.132));
      const sk = Math.min(CFG.smoothK, this.th * 1.38);

      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.useProgram(this.prog);
      gl.uniform2f(this.U.uRes, this.canvas.width, this.canvas.height);
      gl.uniform1f(this.U.uDpr, this.dpr);
      gl.uniform1f(this.U.uSmoothK, sk);
      gl.uniform1f(this.U.uDisp, CFG.disp);
      gl.uniform1f(this.U.uDark, isDark());
      gl.uniform1f(this.U.uPress, this.press);
      gl.uniform1f(this.U.uMotion, motion);
      gl.uniform1f(this.U.uBulge, bulge);
      gl.uniform4f(this.U.uBar, this.pad + this.tw * 0.5, this.pad + this.th * 0.5, this.tw * 0.5, barHH);
      gl.uniform4f(this.U.uDrop, this.pad + this.curX, this.pad + this.th * 0.5, dropHW, dropHH);
      gl.drawArrays(gl.TRIANGLES, 0, 6);
    }
  }

  /* =========================================================================
   * 模块 F：左侧文献库「自然发光白水光 + 背景色折射」水滴切换引擎（.doc-list）
   * ========================================================================= */
  const docFsSrc = `#version 300 es
precision highp float;
out vec4 outColor;

uniform vec2 uRes;
uniform float uDpr;
uniform float uDark;
uniform float uDisp;
uniform float uPress;
uniform float uMotion;
uniform vec4 uDrop;
uniform vec4 uTrail;

float sdRoundBox(vec2 p, vec2 b, float r) {
  vec2 q = abs(p) - b + vec2(r);
  return min(max(q.x, q.y), 0.0) + length(max(q, 0.0)) - r;
}
float smin(float a, float b, float k) {
  float h = clamp(0.5 + 0.5 * (b - a) / max(k, 0.001), 0.0, 1.0);
  return mix(b, a, h) - k * h * (1.0 - h);
}

float docField(vec2 px) {
  float rD = min(17.0, min(uDrop.z, uDrop.w));
  float d0 = sdRoundBox(px - uDrop.xy, uDrop.zw, rD);
  if (uMotion < 0.015) return d0;
  float rT = min(15.0, min(uTrail.z, uTrail.w));
  float d1 = sdRoundBox(px - uTrail.xy, uTrail.zw, rT);
  return smin(d0, d1, 42.0 * uMotion);
}

vec2 docGrad(vec2 px) {
  float e = 1.1;
  return normalize(vec2(
    docField(px + vec2(e, 0.0)) - docField(px - vec2(e, 0.0)),
    docField(px + vec2(0.0, e)) - docField(px - vec2(0.0, e))
  ) + 1e-5);
}

void main() {
  vec2 px = vec2(gl_FragCoord.x, uRes.y - gl_FragCoord.y) / uDpr;
  float d = docField(px);

  if (d >= 0.0) {
    float sh = exp(-d * 0.24) * smoothstep(22.0, 0.0, d) * (uDark > 0.5 ? 0.38 : 0.16);
    vec3 shC = uDark > 0.5 ? vec3(0.02, 0.06, 0.18) : vec3(0.08, 0.26, 0.62);
    outColor = sh > 0.002 ? vec4(shC * sh, sh) : vec4(0.0);
    return;
  }

  float inside = -d;
  float bevel = 19.0;
  float slope = (inside < bevel) ? pow(1.0 - clamp(inside / bevel, 0.0, 1.0), 1.50) : 0.0;
  vec2 n = docGrad(px);
  vec2 ld = normalize(vec2(-0.56, -0.83));
  float spec = pow(max(0.0, dot(n, ld)), 1.75) * smoothstep(15.0, 0.0, inside);
  float opp  = pow(max(0.0, dot(n, -ld)), 2.1) * smoothstep(12.0, 0.0, inside) * 0.62;
  float rim  = smoothstep(2.0, 0.0, abs(inside - 0.9));

  // 内部柔和发光白水光从水滴核心向四周平滑漫射，边缘融合 Tahoe 背景天蓝/冰青折射
  vec2 qGlow = (px - (uDrop.xy + vec2(-uDrop.z * 0.12, -uDrop.w * 0.16))) / max(uDrop.zw * 1.05, vec2(24.0));
  float waterGlow = exp(-dot(qGlow, qGlow) * 1.15);

  float sideT = clamp(n.x * 0.5 + 0.5, 0.0, 1.0);
  vec3 bgRefract = mix(
    mix(vec3(0.38, 0.74, 1.0), vec3(0.62, 0.72, 1.0), sideT),
    mix(vec3(0.22, 0.56, 0.98), vec3(0.48, 0.54, 0.96), sideT),
    uDark
  );
  float ang  = dot(n, normalize(vec2(0.75, -0.66)));
  vec3 prism = mix(vec3(0.22, 0.84, 1.0), vec3(1.0, 0.62, 0.44), smoothstep(-0.7, 0.7, ang));
  float fringe = smoothstep(11.0, 0.8, inside) * smoothstep(0.0, 2.0, inside);

  vec3 glowCol = mix(vec3(1.0), vec3(0.76, 0.88, 1.0), uDark);
  vec3 col = mix(bgRefract, glowCol, clamp(waterGlow * 0.88 + (1.0 - slope) * 0.35, 0.0, 1.0));
  col += prism * fringe * clamp(uDisp / 14.0, 0.0, 1.0) * (0.32 + uMotion * 0.42 + uPress * 0.28);
  col += vec3(1.0) * (spec * 0.96 + opp * 0.56 + rim * (uDark > 0.5 ? 0.56 : 0.92));
  col = clamp(col, 0.0, 1.0);

  float clearBoost = clamp(uPress * 0.6 + uMotion * 0.35, 0.0, 1.0);
  float bodyA = (uDark > 0.5 ? 0.12 : 0.08) + waterGlow * mix(uDark > 0.5 ? 0.28 : 0.46, 0.18, clearBoost);
  float a = clamp(bodyA + slope * 0.38 + spec * 0.44 + opp * 0.24 + rim * 0.42, 0.0, 0.92) * smoothstep(0.0, 1.2, inside);
  outColor = vec4(col * a, a);
}`;

  let docListInst = null;
  function mountDocListDroplet() {
    const list = document.querySelector(".panel.left .doc-list");
    if (!list || !list.isConnected) return;
    if (docListInst && docListInst.list === list) {
      docListInst.sync(false);
      return;
    }
    const canvas = document.createElement("canvas");
    canvas.className = "lg-doc-gl";
    canvas.setAttribute("aria-hidden", "true");
    canvas.style.cssText = "position:absolute;left:0;top:0;width:100%;height:100%;pointer-events:none;z-index:0;will-change:transform;contain:paint;";
    list.insertBefore(canvas, list.firstChild);

    // 真实 SVG 凸透镜层（纯光学弯曲折射背景蓝青渐变，GPU 独立合成层，零效果删减！）
    const lens = document.createElement("div");
    lens.className = "lg-doc-lens lg-refract-host glass-clear";
    lens.style.willChange = "transform";
    lens.setAttribute("aria-hidden", "true");
    lens.setAttribute("data-refract", "1.65");
    lens.setAttribute("data-refract-bezel", "20");
    lens.setAttribute("data-refract-blur", "0.9");
    lens.setAttribute("data-refract-dispersion", "0.04");
    lens.setAttribute("data-refract-magnify", "0.045");
    list.insertBefore(lens, canvas.nextSibling);

    const gl = canvas.getContext("webgl2", { alpha: true, antialias: true, premultipliedAlpha: true });
    if (!gl) { canvas.remove(); lens.remove(); return; }
    canvas.addEventListener("webglcontextlost", (ev) => {
      ev.preventDefault();
      if (docListInst && docListInst.canvas === canvas) {
        cancelAnimationFrame(docListInst.raf);
        docListInst = null;
      }
      list.classList.remove("has-gl-docs");
    }, false);
    list.classList.add("has-gl-docs");

    const { prog, U } = compileProgram(gl, docFsSrc, [
      "uRes", "uDpr", "uDark", "uDisp", "uPress", "uMotion", "uDrop", "uTrail"
    ]);
    const st = {
      list, canvas, lens, gl, prog, U,
      dpr: 1, w: 0, h: 0, lw: 0, lh: 0,
      curY: 0, curH: 0, curX: 0, curW: 0,
      tgtY: 0, tgtH: 0, tgtX: 0, tgtW: 0,
      velY: 0, velH: 0,
      trailY: 0, trailH: 0,
      press: 0, tgtPress: 0,
      hasTarget: false, inited: false, raf: 0, lastT: 0,
    };

    const resizeBox = () => {
      const w = list.clientWidth;
      const h = list.clientHeight;
      if (!w || !h) return false;
      st.dpr = Math.min(window.devicePixelRatio || 1, 2);
      st.w = w; st.h = h;
      canvas.style.top = list.scrollTop + "px";
      canvas.style.width = w + "px";
      canvas.style.height = h + "px";
      const cw = Math.round(w * st.dpr);
      const ch = Math.round(h * st.dpr);
      if (canvas.width !== cw || canvas.height !== ch) {
        canvas.width = cw; canvas.height = ch; gl.viewport(0, 0, cw, ch);
      }
      return true;
    };

    const render = () => {
      if (!st.gl || st.gl.isContextLost()) return;
      if (!st.w || !st.h) { if (!resizeBox()) return; }
      canvas.style.top = list.scrollTop + "px";
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      if (!st.hasTarget) { lens.style.opacity = "0"; return; }

      const speed = Math.abs(st.velY);
      const motion = clamp01(speed / 380 + Math.abs(st.curY - st.trailY) / 85);
      const stretchY = Math.min(26, speed * 0.020);
      const pinchX = Math.min(6, speed * 0.0045);

      const targetW = Math.round(st.tgtW);
      const targetH = Math.round(st.tgtH);
      if (st.lw !== targetW || st.lh !== targetH) {
        st.lw = targetW; st.lh = targetH;
        lens.style.width = targetW + "px";
        lens.style.height = targetH + "px";
      }
      const lx = st.curX - targetW * 0.5;
      const ly = st.curY - targetH * 0.5;
      const sy = (st.curH + stretchY * 0.5) / Math.max(20, targetH);
      const sx = (st.curW - pinchX * 1.2) / Math.max(20, targetW);
      lens.style.opacity = "1";
      lens.style.transform = `translate3d(${lx.toFixed(1)}px, ${ly.toFixed(1)}px, 0) scale(${sx.toFixed(3)}, ${sy.toFixed(3)})`;

      const visY = st.curY - list.scrollTop;
      const visTY = st.trailY - list.scrollTop;
      if (visY + st.curH * 0.5 < -40 && visTY + st.trailH * 0.5 < -40) return;
      if (visY - st.curH * 0.5 > st.h + 40 && visTY - st.trailH * 0.5 > st.h + 40) return;

      const dhw = Math.max(20, st.curW * 0.5 - pinchX + st.press * 2.5);
      const dhh = Math.max(14, st.curH * 0.5 + stretchY + st.press * 2.2);
      const thw = Math.max(16, st.curW * 0.44 - pinchX * 1.5);
      const thh = Math.max(12, st.trailH * 0.42);

      gl.useProgram(prog);
      gl.uniform2f(U.uRes, canvas.width, canvas.height);
      gl.uniform1f(U.uDpr, st.dpr);
      gl.uniform1f(U.uDark, isDark());
      gl.uniform1f(U.uDisp, CFG.disp);
      gl.uniform1f(U.uPress, st.press);
      gl.uniform1f(U.uMotion, motion);
      gl.uniform4f(U.uDrop, st.curX, visY, dhw, dhh);
      gl.uniform4f(U.uTrail, st.curX, visTY, thw, thh);
      gl.drawArrays(gl.TRIANGLES, 0, 6);
    };

    const wake = () => {
      if (st.raf) return;
      st.lastT = performance.now();
      const tick = (now) => {
        const dt = Math.min(0.022, Math.max(0.004, (now - st.lastT) / 1000));
        st.lastT = now;
        const k = 205, c = 16.5;
        st.velY += ((st.tgtY - st.curY) * k - st.velY * c) * dt;
        st.curY += st.velY * dt;
        st.velH += ((st.tgtH - st.curH) * k - st.velH * c) * dt;
        st.curH += st.velH * dt;
        st.curX += (st.tgtX - st.curX) * Math.min(1, dt * 22);
        st.curW += (st.tgtW - st.curW) * Math.min(1, dt * 22);
        st.trailY += (st.curY - st.trailY) * Math.min(1, dt * 10.5);
        st.trailH += (st.curH - st.trailH) * Math.min(1, dt * 11.5);
        st.press += (st.tgtPress - st.press) * Math.min(1, dt * 22);

        render();
        const done =
          Math.abs(st.tgtY - st.curY) < 0.18 && Math.abs(st.velY) < 0.6 &&
          Math.abs(st.tgtH - st.curH) < 0.18 && Math.abs(st.velH) < 0.6 &&
          Math.abs(st.curY - st.trailY) < 0.35 &&
          Math.abs(st.tgtPress - st.press) < 0.01;
        if (done) {
          st.curY = st.tgtY; st.curH = st.tgtH; st.curX = st.tgtX; st.curW = st.tgtW;
          st.trailY = st.tgtY; st.trailH = st.tgtH;
          st.velY = 0; st.velH = 0; st.press = st.tgtPress;
          render();
          st.raf = 0;
        } else {
          st.raf = requestAnimationFrame(tick);
        }
      };
      st.raf = requestAnimationFrame(tick);
    };

    st.sync = (immediate, targetEl) => {
      if (!list.isConnected) return;
      if (immediate || !st.w || !st.h) resizeBox();
      const active = targetEl || list.querySelector(".doc-item.active, .doc-item.on");
      if (!active) { st.hasTarget = false; render(); return; }
      const aw = active.offsetWidth, ah = active.offsetHeight;
      if (!aw || !ah) return;
      st.hasTarget = true;
      st.tgtX = active.offsetLeft + aw * 0.5;
      st.tgtY = active.offsetTop + ah * 0.5;
      st.tgtW = aw;
      st.tgtH = ah;
      if (immediate || !st.inited) {
        st.curX = st.tgtX; st.curY = st.tgtY; st.curW = st.tgtW; st.curH = st.tgtH;
        st.trailY = st.tgtY; st.trailH = st.tgtH;
        st.velY = 0; st.velH = 0; st.inited = true;
        render();
        scheduleRefractRefresh(120);
        return;
      }
      wake();
    };

    list.addEventListener("scroll", () => { if (!st.raf) render(); }, { passive: true });
    list.addEventListener("pointerdown", (e) => {
      const main = e.target.closest(".doc-main");
      const item = main ? main.closest(".doc-item") : null;
      if (item) {
        st.tgtPress = 1;
        st.sync(false, item);
        wake();
      }
    }, true);
    const clearDocPress = () => {
      if (st.tgtPress) {
        st.tgtPress = 0;
        setTimeout(() => st.sync(false), 120);
        wake();
      }
    };
    window.addEventListener("pointerup", clearDocPress, true);
    window.addEventListener("pointercancel", clearDocPress, true);

    if (typeof ResizeObserver === "function") {
      let roRaf = 0;
      new ResizeObserver(() => {
        if (roRaf) return;
        roRaf = requestAnimationFrame(() => { roRaf = 0; resizeBox(); st.sync(true); });
      }).observe(list);
    }
    st.sync(true);
    docListInst = st;
  }

  const navInstances = new WeakMap();
  function pruneHiddenNavs() {
    // 1. 回收隐藏/移除的次级选项栏（顶栏主导航 .topbar-nav 永不主动卸载！）
    activeNavList.forEach((inst) => {
      if (inst.isPinned) {
        if (inst.lost || !inst.gl || inst.gl.isContextLost()) inst._handleLost();
        return;
      }
      if (!inst.track || !inst.track.isConnected || inst.track.offsetWidth === 0 || inst.track.offsetHeight === 0 || inst.lost || !inst.gl || inst.gl.isContextLost()) {
        navInstances.delete(inst.track);
        inst.dispose();
      }
    });
    // 2. 回收隐藏/移除的开关 WebGL2 上下文
    activeSwitchSet.forEach((sw) => {
      if (!sw.core || !sw.core.isConnected || sw.core.offsetWidth === 0 || !sw.gl || sw.gl.isContextLost()) {
        sw.dispose();
      }
    });
    // 3. 回收隐藏/移除的缩放滑块 WebGL2 上下文
    activeSliderSet.forEach((sl) => {
      if (!sl.el || !sl.el.isConnected || sl.el.offsetWidth === 0 || !sl.gl || sl.gl.isContextLost()) {
        sl.dispose();
      }
    });
  }
  function syncTrack(track, immediate) {
    if (!track || !track.isConnected) return;
    const isPinned = track.classList.contains("topbar-nav");
    // 不可见的选项栏暂不占用 WebGL2 上下文（防止超 16 上下文上限），显示时自动秒挂
    if (track.offsetWidth === 0 || track.offsetHeight === 0) return;
    // 抽屉刚滑入/滑出动画期间延迟挂载，避免首帧编译 WebGL2 拖慢抽屉滑入过渡
    if (track.closest(".el-drawer-fade-enter-active, .el-drawer-fade-leave-active")) return;
    let inst = navInstances.get(track);
    if (inst && (inst.lost || !inst.gl || inst.gl.isContextLost())) {
      inst._handleLost();
      inst = null;
    }
    if (!inst) {
      if (!hasGLBudget(isPinned)) return;
      inst = new NavDropletGL(track);
      if (inst.gl) navInstances.set(track, inst);
    }
    if (inst && inst.gl) inst.sync(immediate);
  }
  let _syncTimer = 0;
  let _syncRaf = 0;
  function scheduleSyncAll(immediate) {
    if (immediate) {
      cancelAnimationFrame(_syncRaf);
      clearTimeout(_syncTimer);
      _syncRaf = 0; _syncTimer = 0;
      syncAllNavs(true);
      return;
    }
    if (!_syncRaf) {
      _syncRaf = requestAnimationFrame(() => {
        _syncRaf = 0;
        syncAllNavs(false);
      });
    }
    clearTimeout(_syncTimer);
    _syncTimer = setTimeout(() => { _syncTimer = 0; syncAllNavs(false); }, 180);
  }
  function syncAllNavs(immediate) {
    pruneHiddenNavs();
    // 优先保证顶栏主导航最先获得 WebGL2 上下文
    const topNav = document.querySelector(".topbar-nav");
    if (topNav) {
      try { syncTrack(topNav, immediate); } catch (e) { console.error("[lg-nav-top]", e); }
    }
    document.querySelectorAll(TRACK_SEL).forEach((t) => {
      if (t === topNav) return;
      try { syncTrack(t, immediate); } catch (e) { console.error("[lg-nav]", e); }
    });
    try { mountDocListDroplet(); } catch (e) { console.error("[lg-docs]", e); }
    try { mountZoomSlider(); } catch (e) { console.error("[lg-slider]", e); }
    try { mountFabSplitter(); } catch (e) { console.error("[lg-fab]", e); }
    try { mountLiquidSwitches(); } catch (e) { console.error("[lg-switch]", e); }
  }

  /* =========================================================================
   * 模块 E：纯液态水 WebGL2 SDF 开关（悬停译 / 联动 / 流式输出 — 零实心蓝底）
   * ========================================================================= */
  const switchFsSrc = `#version 300 es
precision highp float;
out vec4 outColor;

uniform vec2 uRes;
uniform float uDpr;
uniform float uDark;
uniform float uDisp;
uniform float uPos;
uniform float uPress;
uniform float uVel;

float sdRoundBox(vec2 p, vec2 b, float r) {
  vec2 q = abs(p) - b + vec2(r);
  return min(max(q.x, q.y), 0.0) + length(max(q, 0.0)) - r;
}
float smin(float a, float b, float k) {
  float h = clamp(0.5 + 0.5 * (b - a) / max(k, 0.001), 0.0, 1.0);
  return mix(b, a, h) - k * h * (1.0 - h);
}

void main() {
  vec2 px = vec2(gl_FragCoord.x, uRes.y - gl_FragCoord.y) / uDpr;
  vec2 resCss = uRes / uDpr;
  float cx = resCss.x * 0.5;
  float cy = resCss.y * 0.5;

  float thw = max(16.0, (resCss.x - 20.0) * 0.5);
  float thh = max(9.5,  (resCss.y - 20.0) * 0.5);

  float restKhw = thh + 1.8;
  float restKhh = thh - 2.0;
  float stretch = min(5.0, abs(uVel) * 4.5);
  float act = clamp(uPress + abs(uVel) * 0.35, 0.0, 1.0);
  float khw = restKhw + uPress * 4.8 + stretch;
  float khh = restKhh + uPress * 3.8 - stretch * 0.14;
  float travel = max(3.0, thw - restKhw - 2.1);
  float kx = cx - travel + uPos * travel * 2.0;

  float dTrack = sdRoundBox(px - vec2(cx, cy), vec2(thw, thh), thh);
  float dKnob  = sdRoundBox(px - vec2(kx, cy), vec2(khw, khh), min(khw, khh));
  float dOuter = act > 0.02 ? smin(dTrack, dKnob, 6.5 * act) : min(dTrack, dKnob);

  if (dOuter >= 0.0) {
    float sh = exp(-dOuter * 0.38) * smoothstep(18.0, 0.0, dOuter) * (uDark > 0.5 ? 0.38 : 0.16) * (0.72 + uPress * 0.5);
    outColor = sh > 0.002 ? vec4((uDark > 0.5 ? vec3(0.01, 0.03, 0.10) : vec3(0.06, 0.16, 0.36)) * sh, sh) : vec4(0.0);
    return;
  }

  vec3 col = vec3(0.0);
  float a = 0.0;
  vec2 ld = normalize(vec2(-0.56, -0.83));
  float dispAmt = clamp(uDisp / 12.0, 0.0, 1.0);

  if (dOuter < 0.0) {
    float inT = max(0.0, -dOuter);
    float bevelT = 5.5;
    float slopeT = (inT < bevelT) ? pow(1.0 - clamp(inT / bevelT, 0.0, 1.0), 1.45) : 0.0;
    float yGrad = clamp((px.y - (cy - thh)) / (thh * 2.0), 0.0, 1.0);
    float onAmt = clamp(uPos, 0.0, 1.0);

    // 关闭：纯白清透液态玻璃；打开：柔和高级浅蓝色液态水光（全站所有开关统一：悬停译/联动/流式/高亮等）
    vec3 offLight = mix(vec3(0.95, 0.96, 0.98), vec3(1.0, 1.0, 1.0), yGrad);
    vec3 onLight  = mix(vec3(0.56, 0.79, 0.99), vec3(0.76, 0.90, 1.0), yGrad);
    vec3 offDark  = mix(vec3(0.80, 0.84, 0.90), vec3(0.92, 0.95, 0.99), yGrad);
    vec3 onDark   = mix(vec3(0.32, 0.62, 0.96), vec3(0.54, 0.78, 1.0), yGrad);

    vec3 tCol = mix(mix(offLight, onLight, onAmt), mix(offDark, onDark, onAmt), uDark);
    float topGlint = smoothstep(4.2, 0.4, abs(px.y - (cy - thh + 2.2))) * smoothstep(thw, thw - 8.0, abs(px.x - cx));
    float botCaustic = smoothstep(3.8, 0.3, abs(px.y - (cy + thh - 2.0))) * smoothstep(thw, thw - 8.0, abs(px.x - cx)) * (0.35 + onAmt * 0.55);
    float tRim = smoothstep(1.6, 0.0, abs(inT - 0.8));

    tCol += vec3(1.0) * (topGlint * (0.28 + onAmt * 0.25) + botCaustic * 0.30 + tRim * (uDark > 0.5 ? 0.36 : 0.65));
    // 关闭时纯白不染青蓝，打开时带柔和浅蓝棱镜水光
    tCol += vec3(0.24, 0.76, 1.0) * slopeT * dispAmt * onAmt * 0.28;
    tCol = clamp(tCol, 0.0, 1.0);

    float tA = clamp(mix(uDark > 0.5 ? 0.50 : 0.78, uDark > 0.5 ? 0.72 : 0.84, onAmt) + slopeT * 0.16 + tRim * 0.20, 0.0, 0.95) * smoothstep(0.0, 1.05, inT);
    col = tCol;
    a = tA;
  }

  if (dKnob < 4.5) {
    if (dKnob >= 0.0) {
      float kSh = exp(-dKnob * 0.72) * (uDark > 0.5 ? 0.40 : 0.18);
      col = mix(col, vec3(0.04, 0.12, 0.30), kSh * (1.0 - a * 0.25));
      a = max(a, kSh);
    } else {
      float inK = -dKnob;
      float e = 0.75;
      float kr = min(khw, khh);
      vec2 n = normalize(vec2(
        sdRoundBox(px + vec2(e, 0.0) - vec2(kx, cy), vec2(khw, khh), kr) -
        sdRoundBox(px - vec2(e, 0.0) - vec2(kx, cy), vec2(khw, khh), kr),
        sdRoundBox(px + vec2(0.0, e) - vec2(kx, cy), vec2(khw, khh), kr) -
        sdRoundBox(px - vec2(0.0, e) - vec2(kx, cy), vec2(khw, khh), kr)
      ) + 1e-5);

      float bevel = 5.5 + uPress * 3.2;
      float slope = (inK < bevel) ? pow(1.0 - clamp(inK / bevel, 0.0, 1.0), 1.4) : 0.0;
      float spec = pow(max(0.0, dot(n, ld)), 1.7) * smoothstep(bevel, 0.0, inK);
      float opp  = pow(max(0.0, dot(n, -ld)), 2.1) * smoothstep(bevel * 0.85, 0.0, inK) * 0.62;
      float rim  = smoothstep(1.5, 0.0, abs(inK - 0.75));
      float ang  = dot(n, normalize(vec2(0.75, -0.66)));
      vec3 prism = mix(vec3(0.22, 0.82, 1.0), vec3(1.0, 0.58, 0.42), smoothstep(-0.7, 0.7, ang));
      float fringe = smoothstep(6.0, 0.6, inK) * smoothstep(0.0, 1.3, inK);

      vec3 lensCol = mix(vec3(1.0), vec3(0.86, 0.94, 1.0), slope * 0.65);
      if (uDark > 0.5) lensCol = mix(vec3(0.92, 0.96, 1.0), vec3(0.56, 0.74, 0.98), slope * 0.55);
      lensCol += prism * fringe * dispAmt * (0.28 + act * 0.62);
      lensCol += vec3(1.0) * (spec * 0.98 + opp * 0.56 + rim * (0.84 + act * 0.16));
      lensCol = clamp(lensCol, 0.0, 1.0);

      float centerA = mix(uDark > 0.5 ? 0.76 : 0.84, 0.14, act);
      float kA = clamp(centerA + slope * 0.44 + spec * 0.38 + rim * 0.48, 0.0, 0.98) * smoothstep(0.0, 1.05, inK);

      col = mix(col, lensCol, kA);
      a = max(a, kA);
    }
  }
  outColor = vec4(col * a, a);
}`;

  const swInstances = new WeakMap();
  function mountOneSwitch(swEl) {
    if (!swEl || !swEl.isConnected || swEl.offsetWidth === 0) return;
    const core = swEl.querySelector(".el-switch__core");
    if (!core) return;
    if (core.getAttribute("data-lg-sw") !== "1") core.setAttribute("data-lg-sw", "1");

    const existing = swInstances.get(core);
    if (existing) {
      if (!existing.gl || existing.gl.isContextLost()) { existing.dispose(); }
      else { existing.sync(); return; }
    }
    if (!hasGLBudget(false)) return;

    const canvas = document.createElement("canvas");
    canvas.className = "lg-sw-gl";
    canvas.setAttribute("aria-hidden", "true");
    canvas.style.cssText =
      "position:absolute;left:-10px;top:-10px;width:calc(100% + 20px);height:calc(100% + 20px);pointer-events:none;z-index:2;";
    core.appendChild(canvas);
    const gl = canvas.getContext("webgl2", { alpha: true, antialias: true, premultipliedAlpha: true });
    if (!gl) { canvas.remove(); core.removeAttribute("data-lg-sw"); return; }

    let compiled;
    try {
      compiled = compileProgram(gl, switchFsSrc, ["uRes", "uDpr", "uDark", "uDisp", "uPos", "uPress", "uVel"]);
    } catch (_) {
      canvas.remove(); core.removeAttribute("data-lg-sw"); return;
    }
    const { prog, U } = compiled;
    const isOn = () => swEl.classList.contains("is-checked");
    const st = { core, canvas, gl, pos: isOn() ? 1 : 0, tgt: isOn() ? 1 : 0, vel: 0, press: 0, tgtPress: 0, pulseUntil: 0, raf: 0, lastT: 0 };
    st.dispose = () => {
      cancelAnimationFrame(st.raf);
      st.raf = 0;
      activeSwitchSet.delete(st);
      swInstances.delete(core);
      if (st.mo) { st.mo.disconnect(); st.mo = null; }
      if (st.gl) {
        try {
          if (!st.gl.isContextLost()) {
            const ext = st.gl.getExtension("WEBGL_lose_context");
            if (ext) ext.loseContext();
          }
        } catch (_) {}
        st.gl = null;
      }
      if (canvas.parentNode) canvas.remove();
      if (core.isConnected) core.removeAttribute("data-lg-sw");
    };
    canvas.addEventListener("webglcontextlost", (ev) => { ev.preventDefault(); st.dispose(); }, false);
    activeSwitchSet.add(st);

    const draw = () => {
      if (!core.isConnected) return;
      if (core.getAttribute("data-lg-sw") !== "1") core.setAttribute("data-lg-sw", "1");
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const w = core.offsetWidth || 46;
      const h = core.offsetHeight || 24;
      const cw = Math.round((w + 20) * dpr);
      const ch = Math.round((h + 20) * dpr);
      if (!cw || !ch) return;
      if (canvas.width !== cw || canvas.height !== ch) { canvas.width = cw; canvas.height = ch; gl.viewport(0, 0, cw, ch); }
      gl.clearColor(0, 0, 0, 0); gl.clear(gl.COLOR_BUFFER_BIT);
      gl.useProgram(prog);
      gl.uniform2f(U.uRes, cw, ch);
      gl.uniform1f(U.uDpr, dpr);
      gl.uniform1f(U.uDark, isDark());
      gl.uniform1f(U.uDisp, CFG.disp);
      gl.uniform1f(U.uPos, st.pos);
      gl.uniform1f(U.uPress, st.press);
      gl.uniform1f(U.uVel, st.vel);
      gl.drawArrays(gl.TRIANGLES, 0, 6);
    };

    const wake = () => {
      if (st.raf) return;
      st.lastT = performance.now();
      const tick = (now) => {
        const dt = Math.min(0.022, Math.max(0.004, (now - st.lastT) / 1000));
        st.lastT = now;
        const k = 240, c = 17.5;
        st.vel += ((st.tgt - st.pos) * k - st.vel * c) * dt;
        st.pos += st.vel * dt;
        const pGoal = (st.tgtPress || now < st.pulseUntil) ? 1 : 0;
        st.press += (pGoal - st.press) * Math.min(1, dt * 22);
        draw();
        const done =
          Math.abs(st.tgt - st.pos) < 0.003 && Math.abs(st.vel) < 0.02 &&
          Math.abs(pGoal - st.press) < 0.01 && now >= st.pulseUntil;
        if (done) { st.pos = st.tgt; st.vel = 0; st.press = pGoal; draw(); st.raf = 0; }
        else { st.raf = requestAnimationFrame(tick); }
      };
      st.raf = requestAnimationFrame(tick);
    };

    st.sync = () => {
      const next = isOn() ? 1 : 0;
      if (next !== st.tgt) { st.tgt = next; st.pulseUntil = performance.now() + 230; }
      wake();
    };
    swEl.addEventListener("pointerdown", () => { st.tgtPress = 1; wake(); });
    const release = () => { st.tgtPress = 0; requestAnimationFrame(st.sync); wake(); };
    swEl.addEventListener("pointerup", release);
    swEl.addEventListener("pointercancel", release);
    swEl.addEventListener("pointerleave", () => { if (st.tgtPress) { st.tgtPress = 0; wake(); } });
    swEl.addEventListener("click", () => { st.pulseUntil = performance.now() + 230; requestAnimationFrame(st.sync); });
    st.mo = new MutationObserver(() => st.sync());
    st.mo.observe(swEl, { attributes: true, attributeFilter: ["class"] });

    draw();
    swInstances.set(core, st);
  }

  function mountLiquidSwitches() {
    document.querySelectorAll(".el-switch").forEach((el) => {
      try { mountOneSwitch(el); } catch (e) { console.error("[lg-sw]", e); }
    });
  }

  /* =========================================================================
   * 模块 C：纯液态水缩放滑杆（#lgZoomSlider — 无蓝条 + GPU 满帧预览）
   * ========================================================================= */
  const sliderFsSrc = `#version 300 es
precision highp float;
out vec4 outColor;

uniform vec2 uRes;
uniform float uDpr;
uniform float uDark;
uniform float uDisp;
uniform float uVal;
uniform float uPress;
uniform float uVel;

float sdRoundBox(vec2 p, vec2 b, float r) {
  vec2 q = abs(p) - b + vec2(r);
  return min(max(q.x, q.y), 0.0) + length(max(q, 0.0)) - r;
}
float smin(float a, float b, float k) {
  float h = clamp(0.5 + 0.5 * (b - a) / max(k, 0.001), 0.0, 1.0);
  return mix(b, a, h) - k * h * (1.0 - h);
}

void main() {
  vec2 px = vec2(gl_FragCoord.x, uRes.y - gl_FragCoord.y) / uDpr;
  vec2 resCss = uRes / uDpr;
  float cy = resCss.y * 0.5;
  float padX = 20.0;
  float trackW = max(20.0, resCss.x - padX * 2.0);
  float trackH = 4.2;
  float knobX = padX + uVal * trackW;
  float stretch = min(7.0, abs(uVel) * 9.5);
  float act = clamp(uPress + abs(uVel) * 0.4, 0.0, 1.0);
  float khw = 13.5 + uPress * 5.6 + stretch;
  float khh = 8.8  + uPress * 4.4 - stretch * 0.14;

  float dTrack = sdRoundBox(px - vec2(resCss.x * 0.5, cy), vec2(trackW * 0.5, trackH), trackH);
  float dKnob  = sdRoundBox(px - vec2(knobX, cy), vec2(khw, khh), min(khw, khh));
  float dOuter = smin(dTrack, dKnob, 4.5 + uPress * 6.5 + stretch * 0.8);

  if (dOuter >= 0.0) {
    float sh = exp(-dOuter * 0.34) * smoothstep(18.0, 0.0, dOuter) * (uDark > 0.5 ? 0.38 : 0.16);
    outColor = sh > 0.002 ? vec4((uDark > 0.5 ? vec3(0.01, 0.03, 0.10) : vec3(0.06, 0.16, 0.36)) * sh, sh) : vec4(0.0);
    return;
  }

  vec3 col = vec3(0.0);
  float a = 0.0;
  vec2 ld = normalize(vec2(-0.56, -0.83));
  float dispAmt = clamp(uDisp / 12.0, 0.0, 1.0);

  if (dOuter < 0.0) {
    float inT = -dOuter;
    float slopeT = (inT < 4.5) ? pow(1.0 - clamp(inT / 4.5, 0.0, 1.0), 1.45) : 0.0;
    float yNorm = clamp((px.y - (cy - trackH)) / (trackH * 2.0), 0.0, 1.0);
    float leftSide = smoothstep(knobX + 4.0, knobX - 4.0, px.x);

    vec3 baseLight = mix(vec3(0.74, 0.80, 0.88), vec3(0.92, 0.96, 1.0), yNorm);
    vec3 fillLight = mix(vec3(0.86, 0.93, 0.99), vec3(1.0, 1.0, 1.0), yNorm);
    vec3 baseDark  = mix(vec3(0.16, 0.21, 0.32), vec3(0.28, 0.36, 0.52), yNorm);
    vec3 fillDark  = mix(vec3(0.28, 0.38, 0.56), vec3(0.50, 0.62, 0.82), yNorm);

    vec3 tCol = mix(mix(baseLight, fillLight, leftSide), mix(baseDark, fillDark, leftSide), uDark);
    float glint = smoothstep(2.2, 0.2, abs(px.y - (cy - trackH + 1.3)));
    float rimT = smoothstep(1.5, 0.0, abs(inT - 0.75));
    tCol += vec3(1.0) * (glint * (0.28 + leftSide * 0.34) + rimT * (uDark > 0.5 ? 0.36 : 0.64));
    tCol += vec3(0.24, 0.80, 1.0) * slopeT * dispAmt * 0.20;
    tCol = clamp(tCol, 0.0, 1.0);

    float tA = clamp(mix(uDark > 0.5 ? 0.44 : 0.42, uDark > 0.5 ? 0.62 : 0.60, leftSide) + slopeT * 0.24 + rimT * 0.26, 0.0, 0.92) * smoothstep(0.0, 1.0, inT);
    col = tCol;
    a = tA;
  }

  if (dKnob < 4.5) {
    if (dKnob >= 0.0) {
      float kSh = exp(-dKnob * 0.68) * (uDark > 0.5 ? 0.36 : 0.18);
      col = mix(col, vec3(0.04, 0.12, 0.30), kSh);
      a = max(a, kSh);
    } else {
      float inK = -dKnob;
      float e = 0.8;
      float kr = min(khw, khh);
      vec2 n = normalize(vec2(
        sdRoundBox(px + vec2(e, 0.0) - vec2(knobX, cy), vec2(khw, khh), kr) -
        sdRoundBox(px - vec2(e, 0.0) - vec2(knobX, cy), vec2(khw, khh), kr),
        sdRoundBox(px + vec2(0.0, e) - vec2(knobX, cy), vec2(khw, khh), kr) -
        sdRoundBox(px - vec2(0.0, e) - vec2(knobX, cy), vec2(khw, khh), kr)
      ) + 1e-5);
      float bevel = 6.2 + uPress * 2.8;
      float slope = (inK < bevel) ? pow(1.0 - clamp(inK / bevel, 0.0, 1.0), 1.4) : 0.0;
      float spec = pow(max(0.0, dot(n, ld)), 1.7) * smoothstep(bevel, 0.0, inK);
      float opp  = pow(max(0.0, dot(n, -ld)), 2.1) * smoothstep(bevel * 0.85, 0.0, inK) * 0.60;
      float rim  = smoothstep(1.5, 0.0, abs(inK - 0.78));
      float ang  = dot(n, normalize(vec2(0.75, -0.66)));
      vec3 prism = mix(vec3(0.22, 0.82, 1.0), vec3(1.0, 0.58, 0.42), smoothstep(-0.7, 0.7, ang));

      vec3 kCol = mix(vec3(1.0), vec3(0.86, 0.94, 1.0), slope * 0.68);
      if (uDark > 0.5) kCol = mix(vec3(0.92, 0.96, 1.0), vec3(0.56, 0.74, 0.98), slope * 0.56);
      kCol += prism * smoothstep(6.2, 0.6, inK) * dispAmt * (0.30 + act * 0.62);
      kCol += vec3(1.0) * (spec * 0.98 + opp * 0.55 + rim * (0.86 + act * 0.14));
      kCol = clamp(kCol, 0.0, 1.0);

      float centerA = mix(uDark > 0.5 ? 0.74 : 0.84, 0.14, act);
      float kA = clamp(centerA + slope * 0.42 + spec * 0.36 + rim * 0.46, 0.0, 0.98) * smoothstep(0.0, 1.05, inK);
      col = mix(col, kCol, kA);
      a = max(a, kA);
    }
  }
  outColor = vec4(col * a, a);
}`;

  const zoomSliderMap = new WeakMap();
  function mountOneZoomSlider(el) {
    if (!el || el.offsetWidth === 0) return;
    const prev = zoomSliderMap.get(el);
    if (prev) {
      if (!prev.gl || prev.gl.isContextLost()) { prev.dispose(); }
      else { prev.syncFromAttr(); return; }
    }
    if (!hasGLBudget(false)) return;
    const canvas = document.createElement("canvas");
    canvas.setAttribute("aria-hidden", "true");
    canvas.style.cssText = "position:absolute;inset:-8px -12px;width:calc(100% + 24px);height:calc(100% + 16px);pointer-events:none;";
    el.appendChild(canvas);
    const gl = canvas.getContext("webgl2", { alpha: true, antialias: true, premultipliedAlpha: true });
    if (!gl) { canvas.remove(); return; }

    let compiled;
    try {
      compiled = compileProgram(gl, sliderFsSrc, ["uRes", "uDpr", "uDark", "uDisp", "uVal", "uPress", "uVel"]);
    } catch (_) {
      canvas.remove(); return;
    }
    const { prog, U } = compiled;
    const minV = Number(el.dataset.min || 50), maxV = Number(el.dataset.max || 250);
    const stepV = Math.max(1, Number(el.dataset.step || 5));
    const isPdf = el.id === "lgZoomSlider";
    const st = {
      el, canvas, gl, val: 0.25, cur: 0.25, vel: 0, press: 0, tgtPress: 0, drag: false, raf: 0, lastT: 0,
      startZoom: 100, pendingPct: 100, previewFrames: [], pctBtn: null,
    };
    st.dispose = () => {
      cancelAnimationFrame(st.raf);
      st.raf = 0;
      activeSliderSet.delete(st);
      zoomSliderMap.delete(el);
      if (st.mo) { st.mo.disconnect(); st.mo = null; }
      if (st.gl) {
        try {
          if (!st.gl.isContextLost()) {
            const ext = st.gl.getExtension("WEBGL_lose_context");
            if (ext) ext.loseContext();
          }
        } catch (_) {}
        st.gl = null;
      }
      if (canvas.parentNode) canvas.remove();
    };
    canvas.addEventListener("webglcontextlost", (ev) => { ev.preventDefault(); st.dispose(); }, false);
    activeSliderSet.add(st);

    const draw = () => {
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const cw = Math.round((el.offsetWidth + 24) * dpr), ch = Math.round((el.offsetHeight + 16) * dpr);
      if (!cw || !ch) return;
      if (canvas.width !== cw || canvas.height !== ch) { canvas.width = cw; canvas.height = ch; gl.viewport(0, 0, cw, ch); }
      gl.clearColor(0, 0, 0, 0); gl.clear(gl.COLOR_BUFFER_BIT);
      gl.useProgram(prog);
      gl.uniform2f(U.uRes, cw, ch);
      gl.uniform1f(U.uDpr, dpr);
      gl.uniform1f(U.uDark, isDark());
      gl.uniform1f(U.uDisp, CFG.disp);
      gl.uniform1f(U.uVal, st.cur);
      gl.uniform1f(U.uPress, st.press);
      gl.uniform1f(U.uVel, st.vel);
      gl.drawArrays(gl.TRIANGLES, 0, 6);
    };

    const wake = () => {
      if (st.raf) return;
      st.lastT = performance.now();
      const tick = (now) => {
        const dt = Math.min(0.022, Math.max(0.004, (now - st.lastT) / 1000)); st.lastT = now;
        const next = st.cur + (st.val - st.cur) * Math.min(1, dt * 24);
        st.vel = (next - st.cur) / Math.max(dt, 0.008) * 0.14;
        st.cur = next;
        st.press += (st.tgtPress - st.press) * Math.min(1, dt * 22);
        draw();
        if (Math.abs(st.val - st.cur) < 0.002 && Math.abs(st.tgtPress - st.press) < 0.01 && Math.abs(st.vel) < 0.005) {
          st.cur = st.val; st.press = st.tgtPress; st.vel = 0; draw(); st.raf = 0;
        } else { st.raf = requestAnimationFrame(tick); }
      };
      st.raf = requestAnimationFrame(tick);
    };

    st.syncFromAttr = () => {
      const z = Number(el.getAttribute("data-val") || 100);
      st.val = clamp01((z - minV) / (maxV - minV));
      wake();
    };

    const collectVisibleFrames = () => {
      if (!isPdf) return [];
      const stage = document.querySelector(".panel.center .page-stage");
      if (!stage) return [];
      const cur = stage.querySelector(".page-frame.is-cur");
      const out = [];
      if (cur) {
        if (cur.previousElementSibling && cur.previousElementSibling.classList.contains("page-frame")) out.push(cur.previousElementSibling);
        out.push(cur);
        if (cur.nextElementSibling && cur.nextElementSibling.classList.contains("page-frame")) out.push(cur.nextElementSibling);
      } else {
        const first = stage.querySelector(".page-frame");
        if (first) out.push(first);
      }
      return out;
    };

    const applyGpuPreview = (pct) => {
      if (st.pctBtn) st.pctBtn.textContent = pct + "%";
      if (!isPdf) {
        el.dispatchEvent(new CustomEvent("lg-zoom", { detail: pct }));
        return;
      }
      const ratio = pct / Math.max(25, st.startZoom);
      for (const f of st.previewFrames) {
        f.style.willChange = "transform";
        f.style.transformOrigin = "50% 0%";
        f.style.transform = Math.abs(ratio - 1) < 0.001 ? "" : `scale(${ratio.toFixed(4)})`;
      }
    };

    const clearGpuPreview = () => {
      for (const f of st.previewFrames) {
        f.style.transform = "";
        f.style.transformOrigin = "";
        f.style.willChange = "";
      }
      st.previewFrames = [];
    };

    const updateFromPointer = (e) => {
      const r = el.getBoundingClientRect();
      const t = clamp01((e.clientX - r.left - 8) / Math.max(10, r.width - 16));
      st.val = t;
      const pct = Math.max(minV, Math.min(maxV, Math.round((minV + t * (maxV - minV)) / stepV) * stepV));
      if (pct !== st.pendingPct) {
        st.pendingPct = pct;
        applyGpuPreview(pct);
      }
      wake();
    };

    el.addEventListener("pointerdown", (e) => {
      st.drag = true;
      st.tgtPress = 1;
      st.startZoom = Number(el.getAttribute("data-val") || 100);
      st.pendingPct = st.startZoom;
      st.pctBtn = el.closest(".pdf-float-dock")?.querySelector(".pfd-pct") || null;
      st.previewFrames = collectVisibleFrames();
      el.setPointerCapture(e.pointerId);
      updateFromPointer(e);
    });
    el.addEventListener("pointermove", (e) => { if (st.drag) updateFromPointer(e); });
    const endDrag = () => {
      if (!st.drag) return;
      st.drag = false;
      st.tgtPress = 0;
      const finalPct = st.pendingPct;
      clearGpuPreview();
      el.dispatchEvent(new CustomEvent("lg-zoom", { detail: finalPct }));
      wake();
    };
    el.addEventListener("pointerup", endDrag);
    el.addEventListener("pointercancel", endDrag);

    st.mo = new MutationObserver(() => { if (!st.drag) st.syncFromAttr(); });
    st.mo.observe(el, { attributes: true, attributeFilter: ["data-val"] });
    st.syncFromAttr();
    zoomSliderMap.set(el, st);
  }
  function mountZoomSlider() {
    document.querySelectorAll(".lg-zoom-slider").forEach(mountOneZoomSlider);
  }

  /* =========================================================================
   * 模块 D：WebGL2 SDF 浮球放射分裂菜单（#lgFabWrap）
   * ========================================================================= */
  const fabFsSrc = `#version 300 es
precision highp float;
out vec4 outColor;

uniform vec2 uRes;
uniform float uDpr;
uniform float uDark;
uniform float uSmoothK;
uniform float uDisp;
uniform vec4 uOrbs[5];

float smin(float a, float b, float k) {
  float h = clamp(0.5 + 0.5 * (b - a) / max(k, 0.001), 0.0, 1.0);
  return mix(b, a, h) - k * h * (1.0 - h);
}
float fabD(vec2 px) {
  float d = length(px - uOrbs[0].xy) - uOrbs[0].z;
  for (int i = 1; i < 5; i++) {
    if (uOrbs[i].w < 0.01) continue;
    float di = length(px - uOrbs[i].xy) - uOrbs[i].z;
    d = smin(d, di, uSmoothK * 0.50 * uOrbs[i].w);
  }
  return d;
}
vec2 fabGrad(vec2 px) {
  float e = 1.0;
  return normalize(vec2(fabD(px + vec2(e, 0.0)) - fabD(px - vec2(e, 0.0)), fabD(px + vec2(0.0, e)) - fabD(px - vec2(0.0, e))) + 1e-5);
}
void main() {
  vec2 px = vec2(gl_FragCoord.x, uRes.y - gl_FragCoord.y) / uDpr;
  float d = fabD(px);
  if (d >= 0.0) {
    float sh = exp(-d * 0.11) * (uDark > 0.5 ? 0.44 : 0.20);
    outColor = sh > 0.002 ? vec4(vec3(0.05, 0.16, 0.40) * sh, sh) : vec4(0.0);
    return;
  }
  float inside = -d;
  float bevel = 14.0;
  float slope = (inside < bevel) ? pow(1.0 - clamp(inside / bevel, 0.0, 1.0), 1.5) : 0.0;
  vec2 n = fabGrad(px);
  vec2 ld = normalize(vec2(-0.62, -0.78));
  float spec = pow(max(0.0, dot(n, ld)), 1.8) * smoothstep(12.0, 0.0, inside);
  float opp  = pow(max(0.0, dot(n, -ld)), 2.4) * smoothstep(8.0, 0.0, inside) * 0.52;
  float rim  = smoothstep(2.0, 0.0, abs(inside - 0.9));
  float ang  = dot(n, normalize(vec2(0.75, -0.66)));
  vec3 prism = mix(vec3(0.22, 0.78, 1.0), vec3(1.0, 0.56, 0.40), smoothstep(-0.7, 0.7, ang));
  float fringe = smoothstep(9.0, 0.7, inside) * smoothstep(0.0, 1.8, inside);

  vec3 col = mix(
    mix(vec3(0.97, 0.99, 1.0), vec3(0.84, 0.93, 1.0), slope * 0.80),
    mix(vec3(0.10, 0.16, 0.28), vec3(0.24, 0.38, 0.62), slope * 0.88),
    uDark
  );
  col += prism * fringe * clamp(uDisp / 14.0, 0.0, 1.0) * (uDark > 0.5 ? 0.56 : 0.36);
  col += vec3(1.0) * (spec * 0.92 + opp * 0.46 + rim * (uDark > 0.5 ? 0.52 : 0.86));
  col = clamp(col, 0.0, 1.0);
  float a = clamp((uDark > 0.5 ? 0.62 : 0.56) + slope * 0.32 + spec * 0.26 + rim * 0.24, 0.0, 0.94) * smoothstep(0.0, 1.15, inside);
  outColor = vec4(col * a, a);
}`;

  let fabInst = null;
  function mountFabSplitter() {
    const wrap = document.getElementById("lgFabWrap");
    if (!wrap || wrap.offsetWidth === 0) return;
    if (fabInst && fabInst.wrap === wrap) { fabInst.draw(); return; }
    const mainBtn = wrap.querySelector("#lgFabMain");
    const subs = Array.from(wrap.querySelectorAll(".lg-fab-sub"));
    if (!mainBtn || subs.length < 4) return;

    const BOX = 236;
    const canvas = document.createElement("canvas");
    canvas.setAttribute("aria-hidden", "true");
    canvas.style.cssText = `position:absolute;right:-26px;bottom:-26px;width:${BOX}px;height:${BOX}px;pointer-events:none;z-index:0;`;
    wrap.insertBefore(canvas, wrap.firstChild);
    const gl = canvas.getContext("webgl2", { alpha: true, antialias: true, premultipliedAlpha: true });
    if (!gl) { canvas.remove(); return; }

    const { prog, U } = compileProgram(gl, fabFsSrc, ["uRes", "uDpr", "uDark", "uSmoothK", "uDisp", "uOrbs"]);
    const orbs = new Float32Array(20);
    const ANGLES = [-Math.PI * 0.98, -Math.PI * 0.80, -Math.PI * 0.62, -Math.PI * 0.46];
    const DIST = 102;
    const st = { wrap, open: false, anim: false, opening: true, t0: 0, dur: 460, raf: 0 };

    const renderFrame = (lin, p) => {
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const cw = Math.round(BOX * dpr), ch = Math.round(BOX * dpr);
      if (canvas.width !== cw || canvas.height !== ch) { canvas.width = cw; canvas.height = ch; gl.viewport(0, 0, cw, ch); }
      const mcx = BOX - 53, mcy = BOX - 53;
      orbs[0] = mcx; orbs[1] = mcy; orbs[2] = 25 + Math.sin(lin * Math.PI) * 3.0; orbs[3] = 1.0;

      const rev = clamp01((lin - 0.30) / 0.55);
      for (let i = 0; i < 4; i++) {
        const dx = Math.cos(ANGLES[i]) * DIST * p;
        const dy = Math.sin(ANGLES[i]) * DIST * p;
        orbs[(i + 1) * 4] = mcx + dx;
        orbs[(i + 1) * 4 + 1] = mcy + dy;
        orbs[(i + 1) * 4 + 2] = 10 + 13.5 * Math.max(0, p);
        orbs[(i + 1) * 4 + 3] = Math.min(1, lin * 2.6);
        subs[i].style.transform = `translate(calc(-50% + ${dx.toFixed(1)}px), calc(-50% + ${dy.toFixed(1)}px))`;
        subs[i].style.opacity = String(rev.toFixed(3));
        subs[i].style.pointerEvents = (st.open && rev > 0.6) ? "auto" : "none";
      }

      gl.clearColor(0, 0, 0, 0); gl.clear(gl.COLOR_BUFFER_BIT);
      gl.useProgram(prog);
      gl.uniform2f(U.uRes, cw, ch);
      gl.uniform1f(U.uDpr, dpr);
      gl.uniform1f(U.uDark, isDark());
      gl.uniform1f(U.uSmoothK, CFG.smoothK);
      gl.uniform1f(U.uDisp, CFG.disp);
      gl.uniform4fv(U.uOrbs, orbs);
      gl.drawArrays(gl.TRIANGLES, 0, 6);
    };

    st.draw = () => renderFrame(st.open ? 1 : 0, st.open ? 1 : 0);
    const toggle = (forceClose) => {
      const next = forceClose ? false : !st.open;
      if (next === st.open && !st.anim) return;
      st.open = next; st.anim = true; st.opening = next;
      st.t0 = performance.now(); st.dur = next ? 460 : 320;
      mainBtn.textContent = next ? "×" : "＋";
      cancelAnimationFrame(st.raf);
      const tick = (now) => {
        const raw = Math.min(1, (now - st.t0) / st.dur);
        const lin = st.opening ? raw : (1 - raw);
        const p = st.opening ? springEase(raw) : (1 - springEase(raw));
        renderFrame(lin, p);
        if (raw < 1) st.raf = requestAnimationFrame(tick);
        else { st.anim = false; st.raf = 0; }
      };
      st.raf = requestAnimationFrame(tick);
    };
    mainBtn.addEventListener("click", () => toggle(false));
    subs.forEach((b) => b.addEventListener("click", () => toggle(true)));
    st.draw();
    fabInst = st;
  }

  /* =========================================================================
   * 模块 B：紧致包围盒 WebGL2 SDF 液态流淌引擎（弹出菜单 + 右栏/中栏双联液态编排）
   * ========================================================================= */
  const popFsSrc = `#version 300 es
precision highp float;
out vec4 outColor;

uniform vec2 uRes;
uniform float uDpr;
uniform float uMergeK;
uniform float uEmitAmt;
uniform float uDisp;
uniform float uAlpha;
uniform float uDark;
uniform vec4 uR0;
uniform vec4 uR1;
uniform vec2 uRadii;

float sdRoundBox(vec2 p, vec2 b, float r) {
  vec2 q = abs(p) - b + vec2(r);
  return min(max(q.x, q.y), 0.0) + length(max(q, 0.0)) - r;
}
float smin(float a, float b, float k) {
  float h = clamp(0.5 + 0.5 * (b - a) / max(k, 0.001), 0.0, 1.0);
  return mix(b, a, h) - k * h * (1.0 - h);
}

float glassD(vec2 px) {
  float d1 = sdRoundBox(px - uR1.xy, uR1.zw, uRadii.y);
  if (uEmitAmt < 0.01) return d1;
  vec2 b0 = uR0.zw * mix(0.25, 1.0, uEmitAmt);
  float r0 = min(uRadii.x, min(b0.x, b0.y));
  float d0 = sdRoundBox(px - uR0.xy, b0, r0) + (1.0 - uEmitAmt) * 18.0;
  return smin(d0, d1, uMergeK);
}

vec2 gradD(vec2 px) {
  float e = 1.1;
  return normalize(vec2(
    glassD(px + vec2(e, 0.0)) - glassD(px - vec2(e, 0.0)),
    glassD(px + vec2(0.0, e)) - glassD(px - vec2(0.0, e))
  ) + 1e-5);
}

void main() {
  if (uAlpha < 0.004) { outColor = vec4(0.0); return; }
  vec2 px = vec2(gl_FragCoord.x, uRes.y - gl_FragCoord.y) / uDpr;
  float d = glassD(px);

  if (d >= 0.0) {
    float sh = exp(-d * 0.085) * (uDark > 0.5 ? 0.36 : 0.16) * uAlpha;
    if (sh < 0.002) { outColor = vec4(0.0); return; }
    vec3 shCol = uDark > 0.5 ? vec3(0.01, 0.03, 0.09) : vec3(0.06, 0.16, 0.38);
    outColor = vec4(shCol * sh, sh);
    return;
  }

  float inside = -d;
  float bevel = 18.0;
  float x = clamp(inside / bevel, 0.0, 1.0);
  float slope = (inside < bevel) ? pow(1.0 - x, 1.55) : 0.0;
  vec2 n2 = gradD(px);

  vec3 lightCol = mix(vec3(0.985, 0.992, 1.0), vec3(0.84, 0.93, 1.0), slope * 0.78);
  vec3 darkCol  = mix(vec3(0.09, 0.13, 0.22), vec3(0.20, 0.30, 0.50), slope * 0.82);
  vec3 col = mix(lightCol, darkCol, uDark);

  vec2 lightDir = normalize(vec2(-0.62, -0.78));
  float spec = pow(max(0.0, dot(n2, lightDir)), 1.9) * smoothstep(14.0, 0.0, inside);
  float oppSpec = pow(max(0.0, dot(n2, -lightDir)), 2.4) * smoothstep(10.0, 0.0, inside) * 0.54;

  float dispAmt = clamp(uDisp / 16.0, 0.0, 1.0);
  float ang = dot(n2, normalize(vec2(0.75, -0.66)));
  vec3 prism = mix(vec3(0.22, 0.80, 1.0), vec3(1.0, 0.58, 0.42), smoothstep(-0.7, 0.7, ang));
  float fringe = smoothstep(11.0, 0.8, inside) * smoothstep(0.0, 2.0, inside);
  float innerRing = smoothstep(2.4, 0.0, abs(inside - 1.1));

  col = mix(col, uDark > 0.5 ? vec3(0.78, 0.90, 1.0) : vec3(0.50, 0.70, 0.94), innerRing * 0.38);
  col += prism * fringe * dispAmt * (uDark > 0.5 ? 0.56 : 0.40);
  col += vec3(1.0) * (spec * 0.90 + oppSpec * 0.46);
  col = clamp(col, 0.0, 1.0);

  float aa = smoothstep(0.0, 1.25, inside);
  float bodyA = mix(0.62, 0.72, uDark) + slope * 0.24 + spec * 0.20 + innerRing * 0.16;
  float a = clamp(bodyA, 0.0, 0.94) * aa * uAlpha;
  outColor = vec4(col * a, a);
}`;

  class PopoverMorphGL {
    constructor() {
      this.canvas = document.createElement("canvas");
      this.canvas.id = "lg-morph-canvas";
      this.canvas.setAttribute("aria-hidden", "true");
      this.canvas.style.cssText =
        "position:fixed;left:0;top:0;width:1px;height:1px;pointer-events:none;z-index:1998;display:none;";
      document.body.appendChild(this.canvas);
      this.gl = this.canvas.getContext("webgl2", { alpha: true, antialias: true, premultipliedAlpha: true });
      if (!this.gl) return;
      const { prog, U } = compileProgram(this.gl, popFsSrc, [
        "uRes", "uDpr", "uMergeK", "uEmitAmt", "uDisp", "uAlpha", "uDark", "uR0", "uR1", "uRadii"
      ]);
      this.prog = prog; this.U = U;
      this.dpr = 1;
      this.box = { left: 0, top: 0, w: 1, h: 1 };
      this.raf = 0;
      this.job = null;
      this.safetyTimer = 0;
    }

    _fitBox(r0, end, margin = 52) {
      const minX = Math.max(0, Math.floor(Math.min(r0.cx - r0.hw, end.cx - end.hw) - margin));
      const minY = Math.max(0, Math.floor(Math.min(r0.cy - r0.hh, end.cy - end.hh) - margin));
      const maxX = Math.min(window.innerWidth, Math.ceil(Math.max(r0.cx + r0.hw, end.cx + end.hw) + margin));
      const maxY = Math.min(window.innerHeight, Math.ceil(Math.max(r0.cy + r0.hh, end.cy + end.hh) + margin));
      const w = Math.max(64, maxX - minX);
      const h = Math.max(64, maxY - minY);
      this.dpr = Math.min(window.devicePixelRatio || 1, 2);
      this.box = { left: minX, top: minY, w, h };
      this.canvas.style.left = minX + "px";
      this.canvas.style.top = minY + "px";
      this.canvas.style.width = w + "px";
      this.canvas.style.height = h + "px";
      const cw = Math.round(w * this.dpr);
      const ch = Math.round(h * this.dpr);
      if (this.canvas.width !== cw || this.canvas.height !== ch) {
        this.canvas.width = cw;
        this.canvas.height = ch;
        this.gl.viewport(0, 0, cw, ch);
      }
    }

    _draw(r0, r1, mergeK, emitAmt, alpha) {
      const gl = this.gl;
      const bx = this.box.left, by = this.box.top;
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.useProgram(this.prog);
      gl.uniform2f(this.U.uRes, this.canvas.width, this.canvas.height);
      gl.uniform1f(this.U.uDpr, this.dpr);
      gl.uniform1f(this.U.uMergeK, mergeK);
      gl.uniform1f(this.U.uEmitAmt, emitAmt);
      gl.uniform1f(this.U.uDisp, CFG.disp);
      gl.uniform1f(this.U.uAlpha, alpha);
      gl.uniform1f(this.U.uDark, isDark());
      gl.uniform4f(this.U.uR0, r0.cx - bx, r0.cy - by, r0.hw, r0.hh);
      gl.uniform4f(this.U.uR1, r1.cx - bx, r1.cy - by, r1.hw, r1.hh);
      gl.uniform2f(this.U.uRadii, Math.min(r0.r, Math.min(r0.hw, r0.hh)), Math.min(r1.r, Math.min(r1.hw, r1.hh)));
      gl.drawArrays(gl.TRIANGLES, 0, 6);
    }

    _run(job, maxMs) {
      if (!this.gl) return;
      if (this.job && this.job.abort) this.job.abort();
      cancelAnimationFrame(this.raf);
      clearTimeout(this.safetyTimer);
      this.job = job;
      this.canvas.style.display = "block";
      const finish = () => {
        if (this.job !== job) return;
        this.job = null;
        cancelAnimationFrame(this.raf);
        clearTimeout(this.safetyTimer);
        if (job.done) job.done();
        this.gl.clearColor(0, 0, 0, 0);
        this.gl.clear(this.gl.COLOR_BUFFER_BIT);
        this.canvas.style.display = "none";
      };
      this.safetyTimer = setTimeout(finish, (maxMs || 520) + 120);
      const tick = (now) => {
        if (this.job !== job) return;
        if (!job.step(now)) this.raf = requestAnimationFrame(tick);
        else finish();
      };
      const now0 = performance.now();
      if (!job.step(now0)) this.raf = requestAnimationFrame(tick);
      else finish();
    }

    playOpen(tr, popEl) {
      const prevBf = popEl.style.getPropertyValue("backdrop-filter");
      const prevWbf = popEl.style.getPropertyValue("-webkit-backdrop-filter");
      popEl.classList.add("lg-morph-active");
      popEl.style.setProperty("backdrop-filter", "none", "important");
      popEl.style.setProperty("-webkit-backdrop-filter", "none", "important");
      popEl.style.setProperty("box-shadow", "none", "important");
      popEl.style.transform = "";
      popEl.style.opacity = "0";
      const pr = popEl.getBoundingClientRect();
      if (!pr.width || !pr.height) {
        popEl.classList.remove("lg-morph-active");
        popEl.style.opacity = "";
        popEl.style.removeProperty("box-shadow");
        if (prevBf) popEl.style.setProperty("backdrop-filter", prevBf, "important");
        else popEl.style.removeProperty("backdrop-filter");
        if (prevWbf) popEl.style.setProperty("-webkit-backdrop-filter", prevWbf, "important");
        else popEl.style.removeProperty("-webkit-backdrop-filter");
        return;
      }

      const popZ = parseInt(getComputedStyle(popEl).zIndex, 10) || 2001;
      this.canvas.style.zIndex = String(Math.max(100, popZ - 1));

      const r0 = {
        cx: tr.left + tr.width / 2,
        cy: tr.top + tr.height / 2,
        hw: Math.min(tr.width / 2, 42),
        hh: Math.min(tr.height / 2, 16),
        r: Math.min(tr.height / 2, 16),
      };
      const end = {
        cx: pr.left + pr.width / 2,
        cy: pr.top + pr.height / 2,
        hw: pr.width / 2,
        hh: pr.height / 2,
        r: 22,
      };
      this._fitBox(r0, end);

      const ox = Math.max(0, Math.min(pr.width, r0.cx - pr.left));
      const oy = Math.max(-24, Math.min(pr.height, r0.cy - pr.top));
      popEl.style.transformOrigin = `${ox.toFixed(1)}px ${oy.toFixed(1)}px`;

      const t0 = performance.now();
      const dark = isDark() > 0.5;
      const clearDom = () => {
        popEl.classList.remove("lg-morph-active");
        popEl.style.opacity = "";
        popEl.style.filter = "";
        popEl.style.transform = "";
        popEl.style.transformOrigin = "";
        popEl.style.removeProperty("background");
        popEl.style.removeProperty("box-shadow");
        if (prevBf) popEl.style.setProperty("backdrop-filter", prevBf, "important");
        else popEl.style.removeProperty("backdrop-filter");
        if (prevWbf) popEl.style.setProperty("-webkit-backdrop-filter", prevWbf, "important");
        else popEl.style.removeProperty("-webkit-backdrop-filter");
        setTimeout(() => { mountPopRefract(popEl); syncAllNavs(true); }, 80);
      };

      this._run({
        abort: clearDom,
        done: clearDom,
        step: (now) => {
          const raw = Math.min(1, Math.max(0, (now - t0) / CFG.openDur));
          const p = springEase(raw);

          const startHW = Math.min(r0.hw, 24);
          const startHH = Math.min(r0.hh, 14);
          const cur = {
            cx: r0.cx + (end.cx - r0.cx) * p,
            cy: r0.cy + (end.cy - r0.cy) * p,
            hw: Math.max(12, startHW + (end.hw - startHW) * p),
            hh: Math.max(10, startHH + (end.hh - startHH) * p),
            r: 22,
          };

          const rise = smoothstep(0.0, 0.14, raw);
          const pinch = 1.0 - smoothstep(0.28, 0.60, raw);
          const mergeK = 54.0 * rise * pinch;
          const emitAmt = 1.0 - smoothstep(0.32, 0.60, raw);

          const shellT = smoothstep(0.58, 0.94, raw);
          const glAlpha = 1.0 - shellT;
          this._draw(r0, cur, mergeK, emitAmt, glAlpha);

          const contentAlpha = smoothstep(0.10, 0.50, raw);
          const sc = 0.54 + 0.46 * p;
          const blurPx = (1.0 - smoothstep(0.12, 0.54, raw)) * 4.5;
          const bgAlpha = (shellT * (dark ? 0.84 : 0.78)).toFixed(3);
          popEl.style.setProperty("background", dark ? `rgba(18, 25, 42, ${bgAlpha})` : `rgba(252, 254, 255, ${bgAlpha})`, "important");
          popEl.style.opacity = contentAlpha.toFixed(3);
          popEl.style.filter = blurPx > 0.15 ? `blur(${blurPx.toFixed(1)}px)` : "";
          popEl.style.transform = raw < 0.99 ? `scale(${sc.toFixed(4)})` : "";
          return raw >= 1;
        },
      }, CFG.openDur);
    }

    playClose(tr, fromR) {
      if (!tr || !fromR || !fromR.width) return;
      this.canvas.style.zIndex = "2040";
      const r0 = {
        cx: tr.left + tr.width / 2,
        cy: tr.top + tr.height / 2,
        hw: Math.min(tr.width / 2, 40),
        hh: Math.min(tr.height / 2, 16),
        r: Math.min(tr.height / 2, 16),
      };
      const end = {
        cx: fromR.left + fromR.width / 2,
        cy: fromR.top + fromR.height / 2,
        hw: fromR.width / 2,
        hh: fromR.height / 2,
        r: 22,
      };
      this._fitBox(r0, end);
      const t0 = performance.now();
      this._run({
        step: (now) => {
          const raw = Math.min(1, Math.max(0, (now - t0) / CFG.closeDur));
          const p = 1 - smoothstep(0, 1, raw);
          const cur = {
            cx: r0.cx + (end.cx - r0.cx) * p,
            cy: r0.cy + (end.cy - r0.cy) * p,
            hw: Math.max(10, Math.min(r0.hw, 22) + (end.hw - Math.min(r0.hw, 22)) * p),
            hh: Math.max(8, Math.min(r0.hh, 14) + (end.hh - Math.min(r0.hh, 14)) * p),
            r: 22,
          };
          const mergeK = 42.0 * smoothstep(0.05, 0.45, raw) * (1.0 - smoothstep(0.75, 1.0, raw));
          const emitAmt = smoothstep(0.15, 0.55, raw);
          const fade = 1.0 - smoothstep(0.60, 1.0, raw);
          this._draw(r0, cur, mergeK, emitAmt, fade * 0.88);
          return raw >= 1;
        },
      }, CFG.closeDur);
    }

    playPanelExpand(tr, panelEl, centerEl, prevCenterR) {
      if (!panelEl || !panelEl.isConnected) return;
      panelEl.classList.add("lg-panel-morph");
      panelEl.style.transform = "";
      panelEl.style.opacity = "0";
      const pr = panelEl.getBoundingClientRect();
      if (!pr.width || !pr.height) {
        panelEl.classList.remove("lg-panel-morph");
        panelEl.style.opacity = "";
        return;
      }

      const curCenterR = centerEl ? centerEl.getBoundingClientRect() : null;
      const deltaC = (prevCenterR && curCenterR) ? Math.max(0, prevCenterR.width - curCenterR.width) : 0;
      const centerInner = centerEl ? Array.from(centerEl.children).filter((c) => !c.classList.contains("center-head")) : [];

      const r0 = tr && tr.width > 4 ? {
        cx: tr.left + tr.width / 2,
        cy: tr.top + tr.height / 2,
        hw: Math.min(tr.width / 2, 26),
        hh: Math.min(tr.height / 2, 54),
        r: Math.min(tr.width / 2, 20),
      } : {
        cx: window.innerWidth - 14,
        cy: pr.top + pr.height * 0.5,
        hw: 14, hh: 46, r: 14,
      };
      const end = {
        cx: pr.left + pr.width / 2,
        cy: pr.top + pr.height / 2,
        hw: pr.width / 2,
        hh: pr.height / 2,
        r: 26,
      };
      this._fitBox(r0, end, 44);
      this.canvas.style.zIndex = "38";

      const ox = Math.max(0, Math.min(pr.width, r0.cx - pr.left));
      const oy = Math.max(0, Math.min(pr.height, r0.cy - pr.top));
      panelEl.style.transformOrigin = `${ox.toFixed(1)}px ${oy.toFixed(1)}px`;

      const t0 = performance.now();
      const clearDom = () => {
        panelEl.classList.remove("lg-panel-morph");
        panelEl.style.opacity = "";
        panelEl.style.filter = "";
        panelEl.style.transform = "";
        panelEl.style.transformOrigin = "";
        if (centerEl) {
          centerEl.style.transform = "";
          centerEl.style.transformOrigin = "";
          centerEl.style.willChange = "";
          centerInner.forEach((c) => { c.style.transform = ""; c.style.willChange = ""; });
        }
        scheduleRefractRefresh(120);
      };

      this._run({
        abort: clearDom,
        done: clearDom,
        step: (now) => {
          const raw = Math.min(1, Math.max(0, (now - t0) / CFG.panelOpenDur));
          const p = springEase(raw);

          const cur = {
            cx: r0.cx + (end.cx - r0.cx) * p,
            cy: r0.cy + (end.cy - r0.cy) * p,
            hw: Math.max(16, r0.hw + (end.hw - r0.hw) * p),
            hh: Math.max(36, r0.hh + (end.hh - r0.hh) * p),
            r: 26,
          };
          const rise = smoothstep(0.0, 0.16, raw);
          const pinch = 1.0 - smoothstep(0.30, 0.64, raw);
          const mergeK = 74.0 * rise * pinch;
          const emitAmt = 1.0 - smoothstep(0.36, 0.64, raw);

          const shellT = smoothstep(0.56, 0.94, raw);
          this._draw(r0, cur, mergeK, emitAmt, 1.0 - shellT);

          if (centerEl && deltaC > 20) {
            const rem = Math.max(0, 1 - p);
            const sx = 1 + Math.min(0.06, (deltaC / Math.max(400, curCenterR.width)) * 0.14 * rem);
            centerEl.style.willChange = "transform";
            centerEl.style.transformOrigin = "0% 50%";
            centerEl.style.transform = raw < 0.99 ? `scaleX(${sx.toFixed(4)})` : "";
            const shiftX = (deltaC * 0.36 * rem).toFixed(1);
            centerInner.forEach((c) => {
              c.style.willChange = "transform";
              c.style.transform = raw < 0.99 ? `translate3d(${shiftX}px, 0, 0)` : "";
            });
          }

          const contentA = smoothstep(0.16, 0.62, raw);
          const scX = 0.42 + 0.58 * p;
          const scY = 0.54 + 0.46 * p;
          const blurPx = (1.0 - smoothstep(0.18, 0.60, raw)) * 7.0;
          panelEl.style.opacity = contentA.toFixed(3);
          panelEl.style.filter = blurPx > 0.2 ? `blur(${blurPx.toFixed(1)}px)` : "";
          panelEl.style.transform = raw < 0.99 ? `scale(${scX.toFixed(4)}, ${scY.toFixed(4)})` : "";
          return raw >= 1;
        },
      }, CFG.panelOpenDur);
    }

    playPanelCollapse(fromR, targetRect, centerEl, prevCenterR) {
      const curCenterR = centerEl ? centerEl.getBoundingClientRect() : null;
      const deltaC = (prevCenterR && curCenterR) ? Math.max(0, curCenterR.right - prevCenterR.right) : 0;
      const centerInner = centerEl ? Array.from(centerEl.children).filter((c) => !c.classList.contains("center-head")) : [];

      if (!fromR || !fromR.width) return;
      const r0 = targetRect && targetRect.width > 4 ? {
        cx: targetRect.left + targetRect.width / 2,
        cy: targetRect.top + targetRect.height / 2,
        hw: Math.min(targetRect.width / 2, 22),
        hh: Math.min(targetRect.height / 2, 48),
        r: 14,
      } : {
        cx: window.innerWidth - 14,
        cy: fromR.top + fromR.height * 0.5,
        hw: 14, hh: 46, r: 14,
      };
      const end = {
        cx: fromR.left + fromR.width / 2,
        cy: fromR.top + fromR.height / 2,
        hw: fromR.width / 2,
        hh: fromR.height / 2,
        r: 26,
      };
      const spanBox = prevCenterR ? {
        cx: (prevCenterR.right + Math.max(end.cx + end.hw, r0.cx + r0.hw)) * 0.5,
        cy: end.cy,
        hw: Math.max(end.hw, (Math.max(end.cx + end.hw, r0.cx + r0.hw) - prevCenterR.right) * 0.5 + 40),
        hh: end.hh,
        r: 26,
      } : end;
      this._fitBox(r0, spanBox, 48);
      this.canvas.style.zIndex = "38";

      if (centerEl && deltaC > 12) {
        centerEl.style.willChange = "clip-path, transform";
        centerEl.style.clipPath = `inset(0 ${deltaC.toFixed(1)}px 0 0 round 26px)`;
        centerInner.forEach((c) => {
          c.style.willChange = "transform";
          c.style.transform = `translate3d(${(-deltaC * 0.5).toFixed(1)}px, 0, 0)`;
        });
      }

      const clearCenter = () => {
        if (centerEl) {
          centerEl.style.clipPath = "";
          centerEl.style.transform = "";
          centerEl.style.willChange = "";
          centerInner.forEach((c) => { c.style.transform = ""; c.style.willChange = ""; });
        }
        scheduleRefractRefresh(120);
      };

      const t0 = performance.now();
      this._run({
        abort: clearCenter,
        done: clearCenter,
        step: (now) => {
          const raw = Math.min(1, Math.max(0, (now - t0) / CFG.panelCloseDur));
          const pExpand = springEase(raw);

          if (centerEl && deltaC > 12) {
            const insetR = Math.max(0, deltaC * (1 - pExpand));
            centerEl.style.clipPath = insetR > 0.4 ? `inset(0 ${insetR.toFixed(1)}px 0 0 round 26px)` : "";
            const shiftX = -deltaC * 0.5 * (1 - pExpand);
            centerInner.forEach((c) => {
              c.style.transform = Math.abs(shiftX) > 0.3 ? `translate3d(${shiftX.toFixed(1)}px, 0, 0)` : "";
            });
          }

          const pShrink = 1.0 - smoothstep(0.0, 0.88, raw);
          const cur = {
            cx: r0.cx + (end.cx - r0.cx) * pShrink,
            cy: r0.cy + (end.cy - r0.cy) * pShrink,
            hw: Math.max(14, r0.hw + (end.hw - r0.hw) * pShrink),
            hh: Math.max(36, r0.hh + (end.hh - r0.hh) * pShrink),
            r: 26,
          };
          const mergeK = 72.0 * smoothstep(0.06, 0.48, raw) * (1.0 - smoothstep(0.76, 1.0, raw));
          const emitAmt = smoothstep(0.14, 0.52, raw);
          const fade = 1.0 - smoothstep(0.62, 1.0, raw);
          this._draw(r0, cur, mergeK, emitAmt, fade * 0.86);
          return raw >= 1;
        },
      }, CFG.panelCloseDur);
    }
  }

  let refractTimer = 0;
  function scheduleRefractRefresh(delay) {
    clearTimeout(refractTimer);
    refractTimer = setTimeout(() => {
      if (window.LiquidGlassRefraction) window.LiquidGlassRefraction.refresh();
    }, delay || 360);
  }

  function mountPopRefract(el) {
    if (!el || !el.isConnected) return;
    if (!el.hasAttribute("data-refract")) {
      el.classList.add("lg-refract-host");
      el.setAttribute("data-refract", "1.05");
      el.setAttribute("data-refract-bezel", "16");
      el.setAttribute("data-refract-blur", "5.5");
      el.setAttribute("data-refract-dispersion", "0.03");
      el.setAttribute("data-refract-magnify", "0.015");
    }
    scheduleRefractRefresh(40);
  }

  function boot() {
    const applyTheme = (dark) => {
      document.documentElement.setAttribute("data-theme", dark ? "dark" : "light");
      try { localStorage.setItem("sciagent_lg_theme", dark ? "dark" : "light"); } catch (_) {}
      const btn = document.getElementById("lgThemeToggle");
      if (btn) {
        btn.title = dark ? "当前：深色夜幕玻璃（点击切浅色冰川）" : "当前：浅色冰川玻璃（点击切深色夜幕）";
        btn.innerHTML = dark
          ? '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="3"/><path d="M8 1.5v1.6M8 12.9v1.6M1.5 8h1.6M12.9 8h1.6M3.4 3.4l1.1 1.1M11.5 11.5l1.1 1.1M12.6 3.4l-1.1 1.1M4.5 11.5l-1.1 1.1"/></svg>'
          : '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M13.2 10.2A5.6 5.6 0 0 1 5.8 2.8a5.8 5.8 0 1 0 7.4 7.4z"/></svg>';
      }
      syncAllNavs(true);
      scheduleRefractRefresh();
    };
    try { if (localStorage.getItem("sciagent_lg_theme") === "dark") applyTheme(true); } catch (_) {}
    document.addEventListener("click", (e) => {
      const tb = e.target && e.target.closest ? e.target.closest("#lgThemeToggle") : null;
      if (tb) applyTheme(document.documentElement.getAttribute("data-theme") !== "dark");
    });

    requestAnimationFrame(() => requestAnimationFrame(() => {
      syncAllNavs(true);
      scheduleRefractRefresh();
    }));
    window.addEventListener("resize", () => { syncAllNavs(true); scheduleRefractRefresh(); });

    // 全站所有选项栏即时响应按压与点击（零延迟起步）
    let activePressNav = null;
    document.addEventListener("pointerdown", (e) => {
      const btn = e.target && e.target.closest ? e.target.closest(ITEM_SEL) : null;
      const nav = e.target && e.target.closest ? e.target.closest(TRACK_SEL) : null;
      if (nav && nav.offsetWidth > 0) {
        let inst = navInstances.get(nav);
        if (inst && (inst.lost || !inst.gl || inst.gl.isContextLost())) {
          inst._handleLost();
          inst = null;
        }
        if (!inst && hasGLBudget(nav.classList.contains("topbar-nav"))) {
          inst = new NavDropletGL(nav);
          if (inst.gl) navInstances.set(nav, inst);
        }
        if (inst && inst.gl) {
          inst.setPress(true);
          if (btn) inst.sync(false, btn);
          activePressNav = inst;
        }
      }
    }, true);
    const clearPress = () => {
      if (activePressNav) { activePressNav.setPress(false); activePressNav = null; }
    };
    window.addEventListener("pointerup", clearPress, true);
    window.addEventListener("pointercancel", clearPress, true);

    document.addEventListener("click", (e) => {
      const nav = e.target && e.target.closest ? e.target.closest(TRACK_SEL) : null;
      if (nav) {
        const btn = e.target.closest(ITEM_SEL);
        let inst = navInstances.get(nav);
        if (inst && (inst.lost || !inst.gl || inst.gl.isContextLost())) {
          inst._handleLost();
          inst = null;
        }
        if (!inst && hasGLBudget(nav.classList.contains("topbar-nav"))) {
          inst = new NavDropletGL(nav);
          if (inst.gl) navInstances.set(nav, inst);
        }
        if (inst && inst.gl) inst.sync(false, btn || null);
        // 统一节流调度，避免连续点击顶栏时叠加多次 WebGL2 上下文重建造成卡顿
        scheduleSyncAll(false);
        scheduleRefractRefresh(420);
      }
    });

    if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const morph = new PopoverMorphGL();
    if (!morph.gl) return;
    window.__liquidMorph = morph;

    /* ---- 右侧智能问答 & 中栏同步液态扩缩监听 ---- */
    let rightIntent = null;
    let cachedCenterR = null;
    let cachedRightR = null;

    const snapshotLayoutRects = () => {
      const c = document.querySelector(".panel.center");
      const r = document.querySelector(".panel.right");
      if (c) { const cr = c.getBoundingClientRect(); if (cr.width > 80) cachedCenterR = cr; }
      if (r) { const rr = r.getBoundingClientRect(); if (rr.width > 80) cachedRightR = rr; }
    };

    const captureRightIntent = (e) => {
      snapshotLayoutRects();
      const tab = e.target && e.target.closest ? e.target.closest(".right-expand-tab") : null;
      const colBtn = e.target && e.target.closest ? e.target.closest(".qa-collapse-btn") : null;
      const topToggle = e.target && e.target.closest ? e.target.closest(".topbar-right .pane-toggle:last-child") : null;
      if (!tab && !colBtn && !topToggle) return;
      const layout = document.querySelector(".layout");
      const panelR = document.querySelector(".panel.right");
      const panelC = document.querySelector(".panel.center");
      const isHidden = layout && layout.classList.contains("hide-right");
      const srcEl = tab || topToggle || colBtn;
      const pRect = panelR && !isHidden ? panelR.getBoundingClientRect() : cachedRightR;
      const cRect = panelC ? panelC.getBoundingClientRect() : cachedCenterR;
      rightIntent = {
        rect: srcEl.getBoundingClientRect(),
        panelRect: pRect && pRect.width > 20 ? pRect : null,
        centerRect: cRect && cRect.width > 20 ? cRect : null,
        ts: performance.now(),
      };
    };
    document.addEventListener("pointerdown", captureRightIntent, true);
    document.addEventListener("click", captureRightIntent, true);

    let lastRightHidden = null;
    const checkRightPanelState = () => {
      const layout = document.querySelector(".layout");
      if (!layout) return;
      const hidden = layout.classList.contains("hide-right");
      if (lastRightHidden === null) { lastRightHidden = hidden; snapshotLayoutRects(); return; }
      if (hidden === lastRightHidden) return;
      lastRightHidden = hidden;

      const fresh = rightIntent && (performance.now() - rightIntent.ts < 900) ? rightIntent : null;
      rightIntent = null;
      const panelC = document.querySelector(".panel.center");
      const prevCenterR = (fresh && fresh.centerRect) || cachedCenterR;

      if (!hidden) {
        const panelR = document.querySelector(".panel.right");
        if (panelR) {
          panelR.classList.add("lg-panel-morph");
          panelR.style.opacity = "0";
          const tabR = fresh ? fresh.rect : null;
          requestAnimationFrame(() => morph.playPanelExpand(tabR, panelR, panelC, prevCenterR));
        }
      } else {
        const prevRightR = (fresh && fresh.panelRect) || cachedRightR;
        if (prevRightR) {
          if (panelC && prevCenterR) {
            const curC = panelC.getBoundingClientRect();
            const d0 = Math.max(0, curC.right - prevCenterR.right);
            if (d0 > 12) panelC.style.clipPath = `inset(0 ${d0.toFixed(1)}px 0 0 round 26px)`;
          }
          requestAnimationFrame(() => {
            const tabEl = document.querySelector(".right-expand-tab");
            const tgtR = tabEl ? tabEl.getBoundingClientRect() : null;
            morph.playPanelCollapse(prevRightR, tgtR, panelC, prevCenterR);
            if (tabEl) {
              tabEl.classList.add("lg-tab-pop");
              setTimeout(() => tabEl.classList.remove("lg-tab-pop"), 400);
            }
          });
        }
      }
      setTimeout(snapshotLayoutRects, 560);
    };

    /* ---- 弹出菜单流淌监听 ---- */
    const TRIGGER_SEL = ".sys-capsule, .user-capsule, .more-btn, .sess-icon-btn, .sess-trigger";
    let lastTrigger = null;
    const popState = new WeakMap();

    const isVis = (el) => {
      if (!el || !el.isConnected || el.style.display === "none" || el.getAttribute("aria-hidden") === "true") return false;
      const r = el.getBoundingClientRect();
      return r.width > 20 && r.height > 20;
    };

    const resolveTriggerRect = (popEl) => {
      if (lastTrigger && (performance.now() - lastTrigger.ts < 1200)) {
        return lastTrigger.el.isConnected ? lastTrigger.el.getBoundingClientRect() : lastTrigger.rect;
      }
      if (popEl && popEl.id) {
        const esc = popEl.id.replace(/["\\]/g, "\\$&");
        const ref = document.querySelector(`[aria-describedby="${esc}"], [aria-controls="${esc}"]`);
        if (ref && ref.isConnected) {
          const r = ref.getBoundingClientRect();
          if (r.width > 4 && r.height > 4) return r;
        }
      }
      if (document.activeElement && document.activeElement.closest) {
        const ref = document.activeElement.closest(TRIGGER_SEL);
        if (ref && ref.isConnected) {
          const r = ref.getBoundingClientRect();
          if (r.width > 4 && r.height > 4) return r;
        }
      }
      return null;
    };

    const inspect = (el) => {
      if (!el || el.nodeType !== 1 || !el.classList.contains("el-popover")) return;
      const vis = isVis(el);
      const prev = popState.get(el) || { vis: false, tr: null, lastR: null };
      if (vis && !prev.vis) {
        const tr = resolveTriggerRect(el);
        if (tr) {
          el.classList.add("lg-morph-active");
          el.style.opacity = "0";
          popState.set(el, { vis: true, tr, lastR: el.getBoundingClientRect() });
          requestAnimationFrame(() => {
            if (!isVis(el)) { el.classList.remove("lg-morph-active"); el.style.opacity = ""; return; }
            popState.set(el, { vis: true, tr, lastR: el.getBoundingClientRect() });
            morph.playOpen(tr, el);
          });
          return;
        }
        popState.set(el, { vis: true, tr: null, lastR: el.getBoundingClientRect() });
        mountPopRefract(el);
      } else if (!vis && prev.vis) {
        popState.set(el, { vis: false, tr: null, lastR: null });
        if (prev.tr && prev.lastR) morph.playClose(prev.tr, prev.lastR);
      }
    };

    const recordTrigger = (e) => {
      const trg = e.target && e.target.closest ? e.target.closest(TRIGGER_SEL) : null;
      if (trg) {
        lastTrigger = { el: trg, rect: trg.getBoundingClientRect(), ts: performance.now() };
        requestAnimationFrame(() => document.querySelectorAll(".el-popover.el-popper").forEach(inspect));
      }
    };
    document.addEventListener("pointerdown", recordTrigger, true);
    document.addEventListener("click", recordTrigger, true);

    const mo = new MutationObserver((muts) => {
      let navDirty = false;
      let docDirty = false;
      let refractDirty = false;
      for (const m of muts) {
        if (m.type === "attributes" && m.target && m.target.classList) {
          const cl = m.target.classList;
          if (cl.contains("el-popover")) inspect(m.target);
          if (cl.contains("layout")) checkRightPanelState();
          if (cl.contains("doc-item")) docDirty = true;
          if (cl.contains("tnav-btn") || cl.contains("wtab") || cl.contains("el-radio-button") ||
              cl.contains("ms-btn") || cl.contains("auth-tab") || cl.contains("cf-tab") || cl.contains("cf-pill") ||
              cl.contains("viz-fmt") || cl.contains("whist-fbtn") || cl.contains("ann-vis-btn") || cl.contains("ann-scope-btn") ||
              cl.contains("write-wrap") || cl.contains("el-drawer") || cl.contains("el-overlay")) navDirty = true;
        } else if (m.type === "childList") {
          if (m.target && m.target.classList && m.target.classList.contains("doc-list")) docDirty = true;
          m.addedNodes.forEach((n) => {
            if (n.nodeType !== 1) return;
            if (n.classList && n.classList.contains("el-popover")) inspect(n);
            if (n.classList && n.classList.contains("doc-item")) docDirty = true;
            if (n.id === "lgFabWrap" || n.id === "lgZoomSlider" ||
                (n.matches && (n.matches(TRACK_SEL) || n.matches(".pdf-float-dock, .el-switch")))) navDirty = true;
            if (n.hasAttribute && n.hasAttribute("data-refract")) refractDirty = true;
            if (n.querySelectorAll) {
              n.querySelectorAll(".el-popover.el-popper").forEach(inspect);
              if (n.querySelector(TRACK_SEL + ", #lgZoomSlider, #lgFabWrap, .el-switch")) navDirty = true;
              if (n.querySelector(".doc-list, .doc-item")) docDirty = true;
              if (n.querySelector("[data-refract]")) refractDirty = true;
            }
          });
        }
      }
      if (navDirty) {
        scheduleSyncAll(false);
      }
      if (docDirty) requestAnimationFrame(() => { if (docListInst) docListInst.sync(false); else mountDocListDroplet(); });
      if (refractDirty) scheduleRefractRefresh();
    });
    mo.observe(document.body, { subtree: true, childList: true, attributes: true, attributeFilter: ["style", "aria-hidden", "class"] });
    setTimeout(snapshotLayoutRects, 300);
    window.addEventListener("resize", () => setTimeout(snapshotLayoutRects, 120));
    checkRightPanelState();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
