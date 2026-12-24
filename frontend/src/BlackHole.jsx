import React, { forwardRef, useEffect, useImperativeHandle, useRef } from 'react';

function hexToRgb01(hex, fallback = [0.192, 0.373, 0.871]) {
  if (typeof hex !== 'string') return fallback;
  const clean = hex.trim().replace(/^#/, '');
  const full = clean.length === 3
    ? clean.split('').map((c) => c + c).join('')
    : clean;
  if (!/^[0-9a-fA-F]{6}$/.test(full)) return fallback;
  return [
    parseInt(full.slice(0, 2), 16) / 255,
    parseInt(full.slice(2, 4), 16) / 255,
    parseInt(full.slice(4, 6), 16) / 255,
  ];
}

const VERT_SRC = `
attribute vec2 aPos;
void main() {
  gl_Position = vec4(aPos, 0.0, 1.0);
}
`;

// Faithful Light-Theme Ink-Rendering Black Hole matching React Bits Pro:
// Pure white void sphere, delicate 1px hairline photon ring that darkens where passing ribbons graze it,
// and continuous smoky ink ribbons formed by sequentially phased orbiting light beads in gravitational lensing warp.
const FRAG_SRC = `
precision highp float;

uniform vec2 uRes;
uniform float uTime;
uniform float uIntro;
uniform float uGulp;
uniform vec2 uMouse;
uniform vec3 uBgColor;
uniform vec3 uCoreColor;
uniform vec3 uEdgeColor;
uniform float uLightMode;
uniform float uZoom;
uniform float uOrbSize;
uniform float uGlow;
uniform float uContrast;
uniform float uDistanceFade;
uniform float uMirrorSplits;
uniform float uWarpEnabled;
uniform float uBloom;
uniform float uRingIntensity;
uniform float uOpacity;
uniform int uParticleCount;

const float PI = 3.14159265359;
const float TAU = 6.28318530718;

mat2 rot2(float a) {
  float c = cos(a);
  float s = sin(a);
  return mat2(c, -s, s, c);
}

float hash21(vec2 p) {
  p = fract(p * vec2(123.34, 456.21));
  p += dot(p, p + 45.32);
  return fract(p.x * p.y);
}

// Smooth C-infinity gravitational lensing warp (zero branch cut anywhere!)
vec2 lensWarp(vec2 p, float rH, float mirrorSplits, float warpOn, float t) {
  float r = length(p);
  float safeR = max(r, rH * 0.72);
  // Einstein radial deflection: stretches rays near the horizon into sweeping curved arcs
  float radial = safeR - (rH * rH * 0.94) / safeR;
  float ang = atan(p.y, p.x);

  // Integer harmonic fold (mirrorSplits=2 => 2 symmetric lensing wings, 100% periodic across -PI/+PI)
  float m = max(1.0, floor(mirrorSplits + 0.5));
  float gravTwist = 0.65 * pow(rH / safeR, 1.25);

  // Smooth folded lensing space
  vec2 folded = vec2(
    cos(m * ang + gravTwist - 0.35),
    sin(m * ang + gravTwist - 0.35)
  ) * pow(max(0.008, radial), 0.72);

  // Blend in gravitational inversion component so ribbons sweep cleanly out to the edges of the viewport
  vec2 inv = p * (1.0 - (rH * rH) / (safeR * safeR + 0.04));
  inv = rot2(0.42 * pow(rH / safeR, 1.4) + 0.05 * sin(t * 0.25)) * inv;

  vec2 warped = mix(inv, folded, 0.52);
  return mix(p, warped, warpOn);
}

void main() {
  float minDim = min(uRes.x, uRes.y);
  vec2 uv = (gl_FragCoord.xy - 0.5 * uRes) / minDim;

  vec2 mOff = (uMouse - 0.5) * 0.05;
  vec2 p = (uv - mOff * 0.35) * uZoom;

  float r = length(p);
  float rH = 0.44;
  float px = uZoom / minDim;

  // Compute primary & gentle outer lensing coordinates (both C-infinity seam-free)
  vec2 q = lensWarp(p, rH, uMirrorSplits, uWarpEnabled, uTime);
  vec2 qOuter = rot2(-0.34) * (p * (1.0 - uWarpEnabled * (rH * rH * 0.85) / (max(r, rH * 0.8) * max(r, rH * 0.8) + 0.05)));

  // Gulp contraction + intro spin-in
  float introSpin = (1.0 - uIntro) * 2.2;
  float orbScale = (1.0 - 0.30 * uGulp) * (0.72 + 0.28 * uIntro);

  // Sequentially phased orbiting beads fuse seamlessly into long, continuous, smoky ink ribbons!
  float acc = 0.0;
  float bloomAcc = 0.0;
  float countF = max(1.0, float(uParticleCount));

  for (int i = 0; i < 30; i++) {
    if (i >= uParticleCount) break;
    float fi = float(i);
    float ratio = fi / countF;

    // Coherent harmonic stream — neighboring beads overlap smoothly into a continuous smoky ribbon
    float tHead = uTime * 0.52 + introSpin;
    float trail = fi * 0.135;
    float rad = uOrbSize * orbScale * (0.58 + 0.42 * sin(ratio * PI) + 0.14 * cos(tHead * 0.4 + fi * 0.32));
    float a1 = tHead - trail;
    float a2 = tHead * 0.72 - trail * 0.88 + 0.9;

    // Sweeping curved trajectory in warped space
    vec2 orb = vec2(
      cos(a1) * rad * 1.15 + 0.22 * cos(a2 * 2.0),
      sin(a2) * rad * 0.86 + 0.16 * sin(a1 * 1.5)
    );
    float d = length(q - orb);

    // Secondary graceful long sweeping ribbon extending smoothly across the canvas & behind glass sidebar
    vec2 orbWide = rot2(0.28 + tHead * 0.12) * vec2(
      cos(a1 * 0.85 + 1.1) * uOrbSize * orbScale * 1.48,
      sin(a1 * 0.85 + 1.1) * uOrbSize * orbScale * 0.56 + 0.18 * cos(a2)
    );
    float dWide = length(qOuter - orbWide);

    // Smooth taper at head & tail of the ribbon
    float taper = 0.52 + 0.62 * sin(ratio * PI);
    float w = uGlow * taper;

    acc += w / (d + 0.082);
    acc += (w * 0.58) / (dWide + 0.125);
    bloomAcc += (w * 1.05) / (d * d + 0.095);
    bloomAcc += (w * 0.68) / (dWide * dWide + 0.16);
  }

  // Distance gathering + generous pure-white negative space
  float distAtten = 1.0 / (1.0 + uDistanceFade * r * r * 0.68);
  float outside = smoothstep(rH - px * 0.6, rH + px * 1.6, r);

  // Subtle brightening as ribbons wrap tightly past the photon sphere
  float graze = 1.0 + 0.42 * exp(-max(0.0, r - rH) * 5.2);
  float lightVal = acc * distAtten * graze * uIntro;
  float mistVal = bloomAcc * distAtten * uBloom * uIntro;

  // Contrast curve shapes silky, seamless unbroken smoky ink ribbons with crisp white breathing space
  float ribbon = pow(max(lightVal * 0.40 - 0.56, 0.0), max(0.85, uContrast * 0.58));
  float mist = pow(max(mistVal * 0.11 - 0.17, 0.0), 1.18);

  // Delicate gossamer 1px photon ring around the white sphere; intensifies smoothly where ribbons pass behind
  float ringHair = exp(-pow((r - rH) / max(px * 1.05, 0.0014), 2.0));
  float ringSoft = exp(-pow((r - rH) / max(px * 3.4, 0.0045), 2.0)) * 0.15;
  float behind = clamp(ribbon * 0.90 + mist * 0.50, 0.0, 1.6);
  float ringAlpha = clamp((0.14 + 0.58 * smoothstep(0.04, 0.85, behind)) * (ringHair + ringSoft) * uRingIntensity * uIntro, 0.0, 0.82);

  vec3 col;
  if (uLightMode > 0.5) {
    vec3 paper = uBgColor;
    vec3 softMist = mix(paper, uEdgeColor, 0.40);
    vec3 deepInk = mix(uEdgeColor * 0.28, uCoreColor, 0.55);

    col = paper;
    col = mix(col, softMist, clamp(mist * 0.62 * outside, 0.0, 0.72));
    col = mix(col, uEdgeColor, clamp(smoothstep(0.02, 0.58, ribbon) * 0.92 * outside, 0.0, 0.94));
    col = mix(col, deepInk, clamp(smoothstep(0.42, 1.38, ribbon) * 0.90 * outside, 0.0, 0.93));

    // Pure white inner sphere + delicate hairline photon ring
    col = mix(paper, col, outside);
    vec3 ringCol = mix(mix(paper, uEdgeColor, 0.52), deepInk, smoothstep(0.08, 0.88, behind));
    col = mix(col, ringCol, ringAlpha);
  } else {
    vec3 darkCol = uBgColor;
    darkCol += uEdgeColor * mist * 0.58 * outside;
    darkCol += mix(uEdgeColor, uCoreColor, smoothstep(0.2, 1.25, ribbon)) * ribbon * 0.92 * outside;
    darkCol = mix(uBgColor, darkCol, outside);
    darkCol += mix(uEdgeColor, uCoreColor, 0.65) * ringAlpha * 1.1;
    col = 1.0 - exp(-darkCol * 1.15);
  }

  float dither = (hash21(gl_FragCoord.xy + fract(uTime) * 19.0) - 0.5) / 255.0;
  col = clamp(col + dither, 0.0, 1.0);
  gl_FragColor = vec4(col, uOpacity);
}
`;

const BlackHole = forwardRef(function BlackHole({
  width = '100%',
  height = '100%',
  speed = 1,
  zoom = 1.8,
  particleCount = 13,
  orbSize = 0.75,
  glow = 0.08,
  contrast = 3,
  mirrorSplits = 2,
  warpEnabled = true,
  distanceFade = 0.35,
  colors = ['#0f1f54', '#315fde'],
  backgroundColor = '#ffffff',
  opacity = 1,
  bloom = 1,
  ringIntensity = 1,
  cursorInteraction = true,
  cursorIntensity = 1,
  intro = true,
  paused = false,
  dpr = 2,
  className = '',
  style,
  children,
}, ref) {
  const hostRef = useRef(null);
  const canvasRef = useRef(null);
  const animStateRef = useRef({
    introProgress: intro ? 0.35 : 1,
    gulp: 0,
    gulpVel: 0,
    hoverTarget: 0,
    hoverCur: 0,
  });

  const propsRef = useRef({});
  propsRef.current = {
    speed, zoom, particleCount, orbSize, glow, contrast, mirrorSplits,
    warpEnabled, distanceFade, colors, backgroundColor, opacity, bloom,
    ringIntensity, cursorInteraction, cursorIntensity, intro, paused, dpr,
  };

  useImperativeHandle(ref, () => ({
    gulp(strength = 1) {
      const st = animStateRef.current;
      st.gulpVel += Math.max(0.2, Math.min(2.5, Number(strength) || 1)) * 4.4;
    },
    replay() {
      animStateRef.current.introProgress = 0;
    },
  }), []);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return undefined;

    const gl = canvas.getContext('webgl', {
      alpha: backgroundColor === 'transparent',
      antialias: true,
      depth: false,
      stencil: false,
      powerPreference: 'high-performance',
    });
    if (!gl) return undefined;

    const compile = (type, src) => {
      const sh = gl.createShader(type);
      gl.shaderSource(sh, src);
      gl.compileShader(sh);
      if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
        const info = gl.getShaderInfoLog(sh);
        gl.deleteShader(sh);
        throw new Error(info || 'BlackHole shader compile failed');
      }
      return sh;
    };

    let program;
    let vs;
    let fs;
    let buf;
    try {
      vs = compile(gl.VERTEX_SHADER, VERT_SRC);
      fs = compile(gl.FRAGMENT_SHADER, FRAG_SRC);
      program = gl.createProgram();
      gl.attachShader(program, vs);
      gl.attachShader(program, fs);
      gl.linkProgram(program);
      if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
        throw new Error(gl.getProgramInfoLog(program) || 'BlackHole link failed');
      }
      gl.useProgram(program);

      buf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
      const aPos = gl.getAttribLocation(program, 'aPos');
      gl.enableVertexAttribArray(aPos);
      gl.vertexAttribPointer(aPos, 2, gl.FLOAT, false, 0, 0);
    } catch {
      return undefined;
    }

    const loc = {
      uRes: gl.getUniformLocation(program, 'uRes'),
      uTime: gl.getUniformLocation(program, 'uTime'),
      uIntro: gl.getUniformLocation(program, 'uIntro'),
      uGulp: gl.getUniformLocation(program, 'uGulp'),
      uMouse: gl.getUniformLocation(program, 'uMouse'),
      uBgColor: gl.getUniformLocation(program, 'uBgColor'),
      uCoreColor: gl.getUniformLocation(program, 'uCoreColor'),
      uEdgeColor: gl.getUniformLocation(program, 'uEdgeColor'),
      uLightMode: gl.getUniformLocation(program, 'uLightMode'),
      uZoom: gl.getUniformLocation(program, 'uZoom'),
      uOrbSize: gl.getUniformLocation(program, 'uOrbSize'),
      uGlow: gl.getUniformLocation(program, 'uGlow'),
      uContrast: gl.getUniformLocation(program, 'uContrast'),
      uDistanceFade: gl.getUniformLocation(program, 'uDistanceFade'),
      uMirrorSplits: gl.getUniformLocation(program, 'uMirrorSplits'),
      uWarpEnabled: gl.getUniformLocation(program, 'uWarpEnabled'),
      uBloom: gl.getUniformLocation(program, 'uBloom'),
      uRingIntensity: gl.getUniformLocation(program, 'uRingIntensity'),
      uOpacity: gl.getUniformLocation(program, 'uOpacity'),
      uParticleCount: gl.getUniformLocation(program, 'uParticleCount'),
    };

    const reduceMotion = typeof window !== 'undefined'
      && Boolean(window.matchMedia?.('(prefers-reduced-motion: reduce)').matches);

    const mouse = { tx: 0.5, ty: 0.5, x: 0.5, y: 0.5 };
    const onPointerMove = (e) => {
      if (!propsRef.current.cursorInteraction || !window.innerWidth || !window.innerHeight) return;
      mouse.tx = Math.min(1, Math.max(0, e.clientX / window.innerWidth));
      mouse.ty = Math.min(1, Math.max(0, 1 - e.clientY / window.innerHeight));
      const dx = mouse.tx - 0.5;
      const dy = mouse.ty - 0.5;
      animStateRef.current.hoverTarget = Math.hypot(dx, dy) < 0.36 ? 1 : 0.25;
    };
    const onPointerLeave = () => {
      mouse.tx = 0.5;
      mouse.ty = 0.5;
      animStateRef.current.hoverTarget = 0;
    };
    const onPointerDown = (e) => {
      if (!propsRef.current.cursorInteraction) return;
      if (e.target?.closest?.('.app-sider, .ant-drawer, button, a')) return;
      const intensity = Math.max(0.2, Math.min(3, Number(propsRef.current.cursorIntensity) || 1));
      animStateRef.current.gulpVel += 4.2 * intensity;
    };

    const resize = () => {
      const cap = Math.min(window.devicePixelRatio || 1, Number(propsRef.current.dpr) || 2, 1.75);
      const rect = canvas.getBoundingClientRect();
      const w = Math.max(1, Math.round((rect.width || window.innerWidth) * cap));
      const h = Math.max(1, Math.round((rect.height || window.innerHeight) * cap));
      if (canvas.width !== w || canvas.height !== h) {
        canvas.width = w;
        canvas.height = h;
        gl.viewport(0, 0, w, h);
      }
    };

    resize();
    window.addEventListener('resize', resize, { passive: true });
    if (!reduceMotion) {
      window.addEventListener('pointermove', onPointerMove, { passive: true });
      window.addEventListener('pointerleave', onPointerLeave, { passive: true });
      window.addEventListener('pointerdown', onPointerDown, { passive: true });
    }

    let raf = 0;
    let disposed = false;
    let lastTs = performance.now();
    let simTime = 5.2;

    if (reduceMotion) {
      animStateRef.current.introProgress = 1;
    }

    const renderFrame = (now) => {
      if (disposed) return;
      const dt = Math.min(0.05, Math.max(0, (now - lastTs) / 1000));
      lastTs = now;
      const p = propsRef.current;
      const st = animStateRef.current;

      if (!reduceMotion && !p.paused) {
        const hoverEase = 1 - Math.exp(-dt * 4.0);
        st.hoverCur += (st.hoverTarget - st.hoverCur) * hoverEase;
        const ci = p.cursorInteraction ? Number(p.cursorIntensity ?? 1) : 0;
        const speedBoost = 1 + st.hoverCur * 0.72 * ci;
        simTime += dt * (Number(p.speed) || 1) * speedBoost;

        if (p.intro && st.introProgress < 1) {
          st.introProgress = Math.min(1, st.introProgress + Math.max(dt, 0.04) * 1.6);
        } else if (!p.intro) {
          st.introProgress = 1;
        }

        const stiffness = 28.0;
        const damping = 6.2;
        const accGulp = -stiffness * st.gulp - damping * st.gulpVel;
        st.gulpVel += accGulp * dt;
        st.gulp += st.gulpVel * dt;
        if (Math.abs(st.gulp) < 1e-4 && Math.abs(st.gulpVel) < 1e-4) {
          st.gulp = 0;
          st.gulpVel = 0;
        }

        const mEase = 1 - Math.exp(-dt * 5.0);
        mouse.x += (mouse.tx - mouse.x) * mEase;
        mouse.y += (mouse.ty - mouse.y) * mEase;
      }

      const bgRgb = p.backgroundColor === 'transparent'
        ? [1, 1, 1]
        : hexToRgb01(p.backgroundColor, [1, 1, 1]);
      const bgLum = 0.2126 * bgRgb[0] + 0.7152 * bgRgb[1] + 0.0722 * bgRgb[2];
      const lightMode = p.backgroundColor === 'transparent' || bgLum > 0.5 ? 1.0 : 0.0;

      const coreRgb = hexToRgb01(p.colors?.[0], lightMode ? [0.06, 0.12, 0.33] : [1, 1, 1]);
      const edgeRgb = hexToRgb01(p.colors?.[1], [0.192, 0.373, 0.871]);
      const introEased = 1 - Math.pow(1 - st.introProgress, 3);

      gl.uniform2f(loc.uRes, canvas.width, canvas.height);
      gl.uniform1f(loc.uTime, simTime);
      gl.uniform1f(loc.uIntro, introEased);
      gl.uniform1f(loc.uGulp, Math.max(-0.25, Math.min(1.0, st.gulp)));
      gl.uniform2f(loc.uMouse, mouse.x, mouse.y);
      gl.uniform3f(loc.uBgColor, bgRgb[0], bgRgb[1], bgRgb[2]);
      gl.uniform3f(loc.uCoreColor, coreRgb[0], coreRgb[1], coreRgb[2]);
      gl.uniform3f(loc.uEdgeColor, edgeRgb[0], edgeRgb[1], edgeRgb[2]);
      gl.uniform1f(loc.uLightMode, lightMode);
      gl.uniform1f(loc.uZoom, Number(p.zoom) || 1.8);
      gl.uniform1f(loc.uOrbSize, Number(p.orbSize) || 0.75);
      gl.uniform1f(loc.uGlow, Number(p.glow) || 0.08);
      gl.uniform1f(loc.uContrast, Number(p.contrast) || 3);
      gl.uniform1f(loc.uDistanceFade, Number(p.distanceFade) || 0.35);
      gl.uniform1f(loc.uMirrorSplits, Number(p.mirrorSplits) || 2);
      gl.uniform1f(loc.uWarpEnabled, p.warpEnabled ? 1.0 : 0.0);
      gl.uniform1f(loc.uBloom, Number(p.bloom) || 1);
      gl.uniform1f(loc.uRingIntensity, Number(p.ringIntensity) || 1);
      gl.uniform1f(loc.uOpacity, Number(p.opacity ?? 1));
      gl.uniform1i(loc.uParticleCount, Math.max(1, Math.min(30, Math.round(Number(p.particleCount) || 13))));

      gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);

      if (!reduceMotion && !document.hidden) {
        raf = requestAnimationFrame(renderFrame);
      }
    };

    const onVisibility = () => {
      if (disposed || reduceMotion) return;
      if (document.hidden) {
        cancelAnimationFrame(raf);
        raf = 0;
      } else if (!raf) {
        lastTs = performance.now();
        raf = requestAnimationFrame(renderFrame);
      }
    };
    document.addEventListener('visibilitychange', onVisibility);
    renderFrame(performance.now());

    return () => {
      disposed = true;
      cancelAnimationFrame(raf);
      document.removeEventListener('visibilitychange', onVisibility);
      window.removeEventListener('resize', resize);
      window.removeEventListener('pointermove', onPointerMove);
      window.removeEventListener('pointerleave', onPointerLeave);
      window.removeEventListener('pointerdown', onPointerDown);
      try {
        gl.deleteBuffer(buf);
        gl.deleteProgram(program);
        gl.deleteShader(vs);
        gl.deleteShader(fs);
      } catch {
        // ignore cleanup errors
      }
    };
  }, [backgroundColor]);

  return (
    <div
      ref={hostRef}
      className={`black-hole-root${className ? ` ${className}` : ''}`}
      style={{ width, height, position: 'relative', overflow: 'hidden', ...style }}
    >
      <canvas ref={canvasRef} aria-hidden="true" className="black-hole-canvas" />
      {children}
    </div>
  );
});

export default BlackHole;
