import React, { useEffect, useMemo, useRef } from 'react';
import { formatNumber } from './formatters.mjs';
import { formatTokens } from './logAnalytics';

const VERT_SRC = `
attribute vec2 a_pos;
varying vec2 v_uv;
void main() {
  v_uv = a_pos * 0.5 + 0.5;
  gl_Position = vec4(a_pos, 0.0, 1.0);
}
`;

// Light-mode Shader Card: pure white surface with a soft-feathered luminous ODAI-blue flame rising from bottom
const FRAG_SRC = `
precision mediump float;
varying vec2 v_uv;
uniform float u_time;
uniform vec2 u_res;
uniform vec2 u_mouse;

float hash(vec2 p) {
  p = fract(p * vec2(127.1, 311.7));
  p += dot(p, p + 34.53);
  return fract(p.x * p.y);
}

float noise(vec2 p) {
  vec2 i = floor(p);
  vec2 f = fract(p);
  vec2 u = f * f * (3.0 - 2.0 * f);
  return mix(
    mix(hash(i), hash(i + vec2(1.0, 0.0)), u.x),
    mix(hash(i + vec2(0.0, 1.0)), hash(i + vec2(1.0, 1.0)), u.x),
    u.y
  );
}

float fbm(vec2 p) {
  float v = 0.0;
  float a = 0.52;
  mat2 rot = mat2(0.80, 0.60, -0.60, 0.80);
  for (int i = 0; i < 4; i++) {
    v += a * noise(p);
    p = rot * p * 2.02 + vec2(0.12, -0.28);
    a *= 0.5;
  }
  return v;
}

void main() {
  vec2 uv = v_uv;
  float t = u_time;
  float aspect = u_res.x / max(1.0, u_res.y);

  // Sculpted silhouette anchored bottom-center/right, gently leaning with hover cursor
  float sway = (u_mouse.x - 0.5) * 0.24 * pow(uv.y, 0.9);
  vec2 p = vec2((uv.x - 0.56 - sway) * aspect, uv.y);

  // Smooth low-frequency organic flame billows rising upward
  vec2 warp = vec2(
    fbm(vec2(p.x * 1.9, p.y * 1.65 - t * 0.42)),
    fbm(vec2(p.x * 1.9 + 3.7, p.y * 1.65 - t * 0.55 + 1.4))
  );
  float billow = fbm(vec2(p.x * 2.15 + (warp.x - 0.5) * 0.95, p.y * 1.85 - t * 0.68 + (warp.y - 0.5) * 0.7));

  // Primary tall central-right flame plume + secondary left lick (matches reference silhouette)
  float mainDist = abs(p.x + (warp.x - 0.5) * 0.32) / max(0.22, 0.72 - uv.y * 0.58);
  float mainPlume = (1.0 - smoothstep(0.32, 1.15, mainDist)) * (1.0 - smoothstep(0.18, 0.76, uv.y));

  float leftLickDist = length(vec2((p.x + 0.36 + (warp.y - 0.5) * 0.16) * 1.5, (uv.y - 0.24) * 2.1));
  float leftLick = (1.0 - smoothstep(0.18, 0.66, leftLickDist));

  float rightPool = (1.0 - smoothstep(0.0, 0.48, uv.y)) * smoothstep(-0.35, 0.48, p.x);

  float field = max(mainPlume, max(leftLick * 0.84, rightPool * 0.92));
  field += (billow - 0.46) * 0.44 * (1.0 - smoothstep(0.38, 0.86, uv.y));
  // Anchor solidly across the bottom strip
  field = max(field, (1.0 - smoothstep(0.0, 0.28, uv.y)) * 0.88);

  // Softly feathered silhouette mask (sharp enough to read as a flame plume, soft enough to feel luminous)
  float mask = smoothstep(0.20, 0.56, field);
  float inner = smoothstep(0.46, 0.88, field);

  // Subtle tactile matte grain inside the flame body (signature Shader Card finish)
  float grain = (hash(gl_FragCoord.xy + fract(t * 0.17) * 97.0) - 0.5) * 0.032;

  // Pure white surface -> luminous sky-cobalt rim -> ODAI brand blue (#315fde) core
  vec3 white = vec3(1.0, 1.0, 1.0);
  vec3 softBlue = vec3(0.44, 0.59, 0.97);
  vec3 brandBlue = vec3(0.192, 0.373, 0.871); // #315fde
  vec3 deepCore = vec3(0.24, 0.42, 0.92);

  vec3 flameCol = mix(softBlue, brandBlue, smoothstep(0.15, 0.72, field));
  flameCol = mix(flameCol, deepCore, inner * 0.55);
  flameCol += grain;

  // Keep upper typography crisp white while sculpted flame licks up naturally from bottom-right
  float topKeep = 1.0 - smoothstep(0.54, 0.78, uv.y);
  float finalMask = clamp(mask * topKeep * 0.90, 0.0, 1.0);

  vec3 col = mix(white, flameCol, finalMask);
  gl_FragColor = vec4(col, 1.0);
}
`;

const MILESTONES = [
  { min: 300_000_000, unit: 150_000_000, prefix: '相当于手搓了', work: '座小型图书馆', multi: true },
  { min: 100_000_000, unit: 65_000_000, prefix: '相当于写完', work: '《大英百科全书》', unitName: '部', multi: true },
  { min: 30_000_000, unit: 12_500_000, prefix: '相当于写完', work: '《金庸武侠全集》', unitName: '套', multi: true },
  { min: 10_000_000, unit: 5_200_000, prefix: '相当于写完', work: '《四大名著》', unitName: '套', multi: true },
  { min: 4_000_000, unit: 2_600_000, prefix: '相当于写完', work: '《哈利·波特》全集', unitName: '套', multi: true },
  { min: 1_800_000, unit: 1_300_000, prefix: '相当于写完', work: '《三体》三部曲', unitName: '套', multi: true },
  { min: 900_000, unit: 1_050_000, prefix: '相当于写了一本', work: '《红楼梦》', multi: false },
  { min: 360_000, unit: 420_000, prefix: '相当于写了一本', work: '《三体》', multi: false },
  { min: 140_000, unit: 280_000, prefix: '相当于写了一本', work: '《围城》', multi: false },
  { min: 50_000, unit: 150_000, prefix: '相当于写了一本', work: '《活着》', multi: false },
  { min: 15_000, unit: 28_000, prefix: '相当于写了一本', work: '《小王子》', multi: false },
  { min: 3_000, unit: 10_000, prefix: '相当于写完一篇', work: '《阿Q正传》', multi: false },
  { min: 1, unit: 1_000, prefix: '相当于写完一篇', work: '《出师表》', multi: false },
];

function describeTokenMilestone(tokens) {
  const n = Math.max(0, Number(tokens) || 0);
  if (n <= 0) {
    return { prefix: '发第一条请求，点亮你的', work: 'Token 里程碑', suffix: '' };
  }
  const hit = MILESTONES.find((m) => n >= m.min) || MILESTONES[MILESTONES.length - 1];
  if (hit.multi) {
    const ratio = n / hit.unit;
    const label = ratio >= 10
      ? formatNumber(Math.round(ratio))
      : formatNumber(ratio, { maximumFractionDigits: 1 });
    if (hit.unitName) {
      return { prefix: `${hit.prefix} ${label} ${hit.unitName}`, work: hit.work, suffix: '' };
    }
    return { prefix: `${hit.prefix} ${label} `, work: hit.work, suffix: '' };
  }
  return { prefix: hit.prefix, work: hit.work, suffix: '' };
}

function initWebGLFlame(canvas) {
  const gl = canvas.getContext('webgl', { alpha: false, antialias: false, powerPreference: 'low-power' })
    || canvas.getContext('experimental-webgl');
  if (!gl) return null;

  const compile = (type, src) => {
    const sh = gl.createShader(type);
    gl.shaderSource(sh, src);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      gl.deleteShader(sh);
      return null;
    }
    return sh;
  };
  const vs = compile(gl.VERTEX_SHADER, VERT_SRC);
  const fs = compile(gl.FRAGMENT_SHADER, FRAG_SRC);
  if (!vs || !fs) return null;

  const prog = gl.createProgram();
  gl.attachShader(prog, vs);
  gl.attachShader(prog, fs);
  gl.linkProgram(prog);
  if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
    gl.deleteProgram(prog);
    return null;
  }

  const buf = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, buf);
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);

  const aPos = gl.getAttribLocation(prog, 'a_pos');
  const uTime = gl.getUniformLocation(prog, 'u_time');
  const uRes = gl.getUniformLocation(prog, 'u_res');
  const uMouse = gl.getUniformLocation(prog, 'u_mouse');

  return {
    draw(w, h, t, mx, my) {
      gl.viewport(0, 0, w, h);
      gl.useProgram(prog);
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      gl.enableVertexAttribArray(aPos);
      gl.vertexAttribPointer(aPos, 2, gl.FLOAT, false, 0, 0);
      gl.uniform1f(uTime, t);
      gl.uniform2f(uRes, w, h);
      gl.uniform2f(uMouse, mx, my);
      gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
    },
    destroy() {
      gl.deleteBuffer(buf);
      gl.deleteProgram(prog);
      gl.deleteShader(vs);
      gl.deleteShader(fs);
    },
  };
}

function drawCanvas2DFallback(ctx, w, h, t, mx) {
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, 0, w, h);

  const sway = (mx - 0.5) * w * 0.2;
  const cx = w * 0.56 + sway + Math.sin(t * 1.1) * 12;
  const g1 = ctx.createRadialGradient(cx, h * 0.96, 8, cx, h * 0.72, h * 0.66);
  g1.addColorStop(0, 'rgba(49, 95, 222, 0.86)');
  g1.addColorStop(0.52, 'rgba(92, 134, 246, 0.58)');
  g1.addColorStop(0.84, 'rgba(138, 172, 252, 0.22)');
  g1.addColorStop(1, 'rgba(255, 255, 255, 0)');
  ctx.fillStyle = g1;
  ctx.fillRect(0, 0, w, h);

  const cx2 = w * 0.34 - sway * 0.5 + Math.cos(t * 0.85) * 14;
  const g2 = ctx.createRadialGradient(cx2, h * 0.92, 4, cx2, h * 0.76, h * 0.44);
  g2.addColorStop(0, 'rgba(72, 118, 242, 0.55)');
  g2.addColorStop(0.65, 'rgba(125, 160, 252, 0.2)');
  g2.addColorStop(1, 'rgba(255, 255, 255, 0)');
  ctx.fillStyle = g2;
  ctx.fillRect(0, 0, w, h);
}

export default function TokenMilestoneCard({ data = null }) {
  const cardRef = useRef(null);
  const canvasRef = useRef(null);
  const mouseRef = useRef({ x: 0.5, y: 0.5, tx: 0.5, ty: 0.5 });

  const totalTokens = Number(data?.total_tokens) || 0;
  const beatCount = Number(data?.beat_count) || 0;
  const beatPct = Number(data?.beat_pct) || 0;
  const peerAvatars = Array.isArray(data?.peer_avatars) ? data.peer_avatars.slice(0, 4) : [];

  const metaphor = useMemo(() => describeTokenMilestone(totalTokens), [totalTokens]);

  const beatText = useMemo(() => {
    if (totalTokens <= 0) return '完成首次调用，继续加油！';
    if (beatCount > 0) {
      const pctLabel = beatPct >= 100
        ? '100%'
        : `${Number.isInteger(beatPct) ? beatPct : beatPct.toFixed(1)}%`;
      return `您超过了 ${pctLabel} 的用户，继续加油！`;
    }
    return '继续加油，冲向更高里程碑！';
  }, [totalTokens, beatCount, beatPct]);

  useEffect(() => {
    const card = cardRef.current;
    const canvas = canvasRef.current;
    if (!card || !canvas) return undefined;

    const reducedMotion = Boolean(window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches);
    const glFlame = initWebGLFlame(canvas);
    const ctx2d = glFlame ? null : canvas.getContext('2d');

    let w = 270;
    let h = 250;
    const resize = () => {
      const rect = card.getBoundingClientRect();
      const dpr = Math.min(window.devicePixelRatio || 1, 1.5);
      w = Math.max(120, Math.round((rect.width || 270) * dpr));
      h = Math.max(120, Math.round((rect.height || 250) * dpr));
      canvas.width = w;
      canvas.height = h;
    };
    resize();
    const ro = new ResizeObserver(resize);
    ro.observe(card);

    const start = performance.now();
    let rafId = 0;

    const renderAt = (sec) => {
      const m = mouseRef.current;
      m.x += (m.tx - m.x) * 0.08;
      m.y += (m.ty - m.y) * 0.08;
      if (glFlame) {
        glFlame.draw(w, h, sec, m.x, m.y);
      } else if (ctx2d) {
        drawCanvas2DFallback(ctx2d, w, h, sec, m.x);
      }
    };

    if (reducedMotion) {
      renderAt(2.2);
    } else {
      const loop = (now) => {
        if (!document.hidden) {
          renderAt((now - start) * 0.001 + 1.6);
        }
        rafId = requestAnimationFrame(loop);
      };
      rafId = requestAnimationFrame(loop);
    }

    return () => {
      cancelAnimationFrame(rafId);
      ro.disconnect();
      glFlame?.destroy();
    };
  }, []);

  const handlePointerMove = (e) => {
    const rect = e.currentTarget.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    mouseRef.current.tx = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    mouseRef.current.ty = Math.max(0, Math.min(1, 1 - (e.clientY - rect.top) / rect.height));
  };

  const handlePointerLeave = () => {
    mouseRef.current.tx = 0.5;
    mouseRef.current.ty = 0.5;
  };

  return (
    <section
      ref={cardRef}
      className="logs-widget token-shader-card"
      aria-label="累计 Token 里程碑"
      onPointerMove={handlePointerMove}
      onPointerLeave={handlePointerLeave}
    >
      <canvas ref={canvasRef} className="token-shader-canvas" aria-hidden="true" />

      <div className="token-shader-inner">
        <div className="token-shader-head">
          <span className="token-shader-kicker">累计消耗 Token</span>
        </div>

        <div className="token-shader-body">
          <div className="token-shader-metric">
            <b>{formatTokens(totalTokens, true)}</b>
            <small>Token</small>
          </div>
          <p className="token-shader-metaphor">
            <span>{metaphor.prefix}</span>
            <strong>{metaphor.work}</strong>
            {metaphor.suffix && <span>{metaphor.suffix}</span>}
          </p>
        </div>

        <div className="token-shader-foot">
          {peerAvatars.length > 0 && (
            <div className="token-peer-stack" aria-hidden="true">
              {peerAvatars.map((src, idx) => (
                <img key={`${src}-${idx}`} src={src} alt="" className="token-peer-avatar" />
              ))}
            </div>
          )}
          <span className="token-peer-text">{beatText}</span>
        </div>
      </div>
    </section>
  );
}
