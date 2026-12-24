import React, { useEffect, useMemo, useRef } from 'react';
import { Tooltip } from 'antd';
import { formatTokens } from './logAnalytics';

const VERT_SRC = `
attribute vec2 a_pos;
varying vec2 v_uv;
void main() {
  v_uv = a_pos * 0.5 + 0.5;
  gl_Position = vec4(a_pos, 0.0, 1.0);
}
`;

// Luminous rising volumetric flame shader (inspired by Shader Card)
const FRAG_SRC = `
precision mediump float;
varying vec2 v_uv;
uniform float u_time;
uniform vec2 u_res;
uniform vec2 u_mouse;

float hash(vec2 p) {
  p = fract(p * vec2(123.34, 456.21));
  p += dot(p, p + 45.32);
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
  for (int i = 0; i < 5; i++) {
    v += a * noise(p);
    p = rot * p * 2.04 + vec2(0.15, -0.35);
    a *= 0.5;
  }
  return v;
}

void main() {
  vec2 uv = v_uv;
  float t = u_time;

  // Aspect-balanced coordinates anchored at bottom center, softly leaned by hover cursor
  float lean = (u_mouse.x - 0.5) * 0.28 * pow(uv.y, 1.1);
  vec2 p = vec2((uv.x - 0.5 - lean) * (u_res.x / max(1.0, u_res.y)), uv.y);

  // Domain-warped upward turbulent flame flow
  vec2 q = vec2(
    fbm(vec2(p.x * 2.3, p.y * 1.9 - t * 0.58)),
    fbm(vec2(p.x * 2.3 + 4.2, p.y * 1.9 - t * 0.72 + 1.8))
  );
  float n = fbm(vec2(p.x * 2.6 + q.x * 1.25, p.y * 2.2 - t * 0.92 + q.y * 0.85));

  // Tapered flame plume rising from bottom edge
  float widthFalloff = 1.0 - smoothstep(0.05, 0.76 - uv.y * 0.28, abs(p.x + (q.x - 0.5) * 0.26));
  float heightFalloff = pow(1.0 - uv.y, 1.18);
  float flame = (heightFalloff * (0.58 + 0.72 * widthFalloff)) + (n - 0.42) * 0.68 * (1.0 - uv.y * 0.52);

  // Secondary rising ember tongues
  float tongue = smoothstep(0.18, 0.85, flame);
  float core = smoothstep(0.56, 1.08, flame);
  float rimGlow = smoothstep(0.04, 0.55, flame) * (1.0 - smoothstep(0.55, 0.95, uv.y));

  // Obsidian night backdrop -> deep ember violet -> molten orange -> sunlit gold-white core
  vec3 obsidian = vec3(0.045, 0.052, 0.088);
  vec3 ember = vec3(0.36, 0.08, 0.22);
  vec3 crimson = vec3(0.84, 0.24, 0.10);
  vec3 amber = vec3(1.00, 0.54, 0.16);
  vec3 gold = vec3(1.00, 0.89, 0.62);

  vec3 col = obsidian;
  col = mix(col, ember, rimGlow * 0.75);
  col = mix(col, crimson, smoothstep(0.16, 0.56, flame));
  col = mix(col, amber, tongue * 0.92);
  col = mix(col, gold, core * 0.88);

  // Subtle incandescent base bar & edge glow
  float baseHeat = exp(-uv.y * 8.5) * (0.45 + 0.55 * n);
  col += vec3(1.0, 0.68, 0.30) * baseHeat * 0.26;

  // Keep upper region calm and high-contrast for crisp typography
  float topMask = smoothstep(0.36, 0.96, uv.y);
  col = mix(col, obsidian, topMask * 0.48);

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
    return { prefix: '发第一条请求，点亮你的', work: '词元星火', suffix: '' };
  }
  const hit = MILESTONES.find((m) => n >= m.min) || MILESTONES[MILESTONES.length - 1];
  if (hit.multi) {
    const ratio = n / hit.unit;
    const label = ratio >= 10 ? Math.round(ratio).toLocaleString('zh-CN') : ratio.toFixed(1).replace(/\.0$/, '');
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
  ctx.fillStyle = '#0b0d16';
  ctx.fillRect(0, 0, w, h);

  const sway = (mx - 0.5) * w * 0.24;
  const cx = w * 0.5 + sway + Math.sin(t * 1.2) * 14;
  const g1 = ctx.createRadialGradient(cx, h * 1.04, 6, cx, h * 0.72, h * 0.92);
  g1.addColorStop(0, 'rgba(255, 224, 148, 0.92)');
  g1.addColorStop(0.28, 'rgba(255, 132, 38, 0.72)');
  g1.addColorStop(0.58, 'rgba(186, 48, 32, 0.42)');
  g1.addColorStop(0.84, 'rgba(72, 18, 52, 0.18)');
  g1.addColorStop(1, 'rgba(11, 13, 22, 0)');
  ctx.fillStyle = g1;
  ctx.fillRect(0, 0, w, h);

  const cx2 = w * 0.5 - sway * 0.6 + Math.cos(t * 0.9) * 24;
  const g2 = ctx.createRadialGradient(cx2, h * 0.98, 4, cx2, h * 0.64, h * 0.62);
  g2.addColorStop(0, 'rgba(255, 198, 92, 0.55)');
  g2.addColorStop(0.55, 'rgba(232, 76, 26, 0.24)');
  g2.addColorStop(1, 'rgba(11, 13, 22, 0)');
  ctx.fillStyle = g2;
  ctx.fillRect(0, 0, w, h);
}

export default function TokenMilestoneCard({ data = null }) {
  const cardRef = useRef(null);
  const canvasRef = useRef(null);
  const mouseRef = useRef({ x: 0.5, y: 0.5, tx: 0.5, ty: 0.5 });

  const totalTokens = Number(data?.total_tokens) || 0;
  const totalRequests = Number(data?.total_requests) || 0;
  const beatCount = Number(data?.beat_count) || 0;
  const beatPct = Number(data?.beat_pct) || 0;
  const totalUsers = Number(data?.total_users) || 1;
  const rank = Number(data?.rank) || 1;
  const peerAvatars = Array.isArray(data?.peer_avatars) ? data.peer_avatars.slice(0, 4) : [];

  const metaphor = useMemo(() => describeTokenMilestone(totalTokens), [totalTokens]);

  const beatText = useMemo(() => {
    if (totalTokens <= 0) return '完成首次调用解锁排名，继续加油！';
    if (beatCount > 0) {
      const pctLabel = beatPct >= 100
        ? '100%'
        : `${Number.isInteger(beatPct) ? beatPct : beatPct.toFixed(1)}%`;
      return `您超过了 ${pctLabel} 的用户，继续加油！`;
    }
    if (totalUsers <= 1) return '当前位居榜首，继续加油！';
    return '刚刚启程追赶前列，继续加油！';
  }, [totalTokens, beatCount, beatPct, totalUsers]);

  const rankTooltip = totalUsers > 1
    ? `当前第 ${rank} 名 / 共 ${totalUsers} 位用户，已超越 ${beatCount} 位用户`
    : '当前平台第 1 名';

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
      renderAt(2.4);
    } else {
      const loop = (now) => {
        if (!document.hidden) {
          renderAt((now - start) * 0.001 + 1.8);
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

  const extraCount = Math.max(0, beatCount - peerAvatars.length);

  return (
    <section
      ref={cardRef}
      className="logs-widget token-shader-card"
      aria-label="累计词元里程碑"
      onPointerMove={handlePointerMove}
      onPointerLeave={handlePointerLeave}
    >
      <canvas ref={canvasRef} className="token-shader-canvas" aria-hidden="true" />
      <div className="token-shader-sheen" aria-hidden="true" />

      <div className="token-shader-inner">
        <div className="token-shader-head">
          <span className="token-shader-kicker">累计消耗词元</span>
          <span className="token-shader-req" title={`历史共发起 ${totalRequests.toLocaleString('zh-CN')} 次调用`}>
            {totalRequests.toLocaleString('zh-CN')} 次
          </span>
        </div>

        <div className="token-shader-body">
          <Tooltip title={`精确累计 ${totalTokens.toLocaleString('zh-CN')} tokens`}>
            <div className="token-shader-metric">
              <b>{formatTokens(totalTokens, true)}</b>
              <small>tokens</small>
            </div>
          </Tooltip>
          <p className="token-shader-metaphor">
            <span>{metaphor.prefix}</span>
            <strong>{metaphor.work}</strong>
            {metaphor.suffix && <span>{metaphor.suffix}</span>}
          </p>
        </div>

        <Tooltip title={rankTooltip}>
          <div className="token-shader-foot">
            {peerAvatars.length > 0 && (
              <div className="token-peer-stack" aria-hidden="true">
                {peerAvatars.map((src, idx) => (
                  <img key={`${src}-${idx}`} src={src} alt="" className="token-peer-avatar" />
                ))}
                {extraCount > 0 && <span className="token-peer-more">+{extraCount}</span>}
              </div>
            )}
            <span className="token-peer-text">{beatText}</span>
          </div>
        </Tooltip>
      </div>
    </section>
  );
}
