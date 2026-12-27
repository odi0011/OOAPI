import React, { useEffect, useRef, useState } from 'react';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';

const LOGO_GLYPH_D =
  'M10.6 7H14.6L10.78 25H6.78ZM16.4 7H20.1L25.22 13.5 24.16 18.5 16.28 25H12.58L13.47 20.8H15.47L20.32 16.8 20.66 15.2 17.51 11.2H15.51Z';

export function OdaiLogoSvg({ size = 56, className = '' }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 32 32"
      xmlns="http://www.w3.org/2000/svg"
      className={className}
      aria-hidden="true"
    >
      <circle cx="16" cy="16" r="16" fill="#18181b" />
      <path fill="#ffffff" d={LOGO_GLYPH_D} />
    </svg>
  );
}

// Curated crisp silhouette painters (in 32x32 viewBox space) for Halftone Dot Matrix Particle Morph
function drawOdaiMark(ctx) {
  ctx.fillStyle = '#000000';
  ctx.beginPath();
  ctx.arc(16, 16, 15.2, 0, Math.PI * 2);
  ctx.fill();
  ctx.globalCompositeOperation = 'destination-out';
  ctx.fill(new Path2D(LOGO_GLYPH_D));
  ctx.globalCompositeOperation = 'source-over';
}

function drawSparkMark(ctx) {
  // Concave 4-point AI spark with crisp hollow diamond core
  ctx.fillStyle = '#000000';
  ctx.beginPath();
  ctx.moveTo(16, 1.8);
  ctx.quadraticCurveTo(16.6, 15.4, 30.2, 16);
  ctx.quadraticCurveTo(16.6, 16.6, 16, 30.2);
  ctx.quadraticCurveTo(15.4, 16.6, 1.8, 16);
  ctx.quadraticCurveTo(15.4, 15.4, 16, 1.8);
  ctx.closePath();
  ctx.fill();

  ctx.globalCompositeOperation = 'destination-out';
  ctx.beginPath();
  ctx.arc(16, 16, 3.2, 0, Math.PI * 2);
  ctx.fill();
  ctx.globalCompositeOperation = 'source-over';
}

function drawHexPrismMark(ctx) {
  // Clean geometric hexagon ring with centered dot (API gateway node)
  const drawHex = (r) => {
    ctx.beginPath();
    for (let i = 0; i < 6; i++) {
      const a = (Math.PI / 3) * i - Math.PI / 2;
      const x = 16 + Math.cos(a) * r;
      const y = 16 + Math.sin(a) * r;
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.closePath();
  };
  ctx.fillStyle = '#000000';
  drawHex(14.8);
  ctx.fill();

  ctx.globalCompositeOperation = 'destination-out';
  drawHex(8.2);
  ctx.fill();
  ctx.globalCompositeOperation = 'source-over';

  ctx.fillStyle = '#000000';
  ctx.beginPath();
  ctx.arc(16, 16, 4.1, 0, Math.PI * 2);
  ctx.fill();
}

const SHAPE_PAINTERS = [drawOdaiMark, drawSparkMark, drawHexPrismMark];
const HOLD_MS = [3600, 2100, 2100];
const MORPH_MS = 1050;

// 4x4 supersampled halftone dot matrix sampling so diagonal cuts & curves have true optical halftone radii
function sampleHalftoneMatrix(painter, gridN, canvasSize) {
  const superScale = 4;
  const res = gridN * superScale;
  const off = document.createElement('canvas');
  off.width = res;
  off.height = res;
  const octx = off.getContext('2d');
  if (!octx) return [];

  octx.clearRect(0, 0, res, res);
  octx.save();
  octx.scale(res / 32, res / 32);
  painter(octx);
  octx.restore();

  const data = octx.getImageData(0, 0, res, res).data;
  const pad = 4;
  const usable = canvasSize - pad * 2;
  const step = usable / (gridN - 1);
  const maxDotR = step * 0.48;
  const pts = [];

  for (let gy = 0; gy < gridN; gy++) {
    for (let gx = 0; gx < gridN; gx++) {
      let sum = 0;
      const sy0 = gy * superScale;
      const sx0 = gx * superScale;
      for (let dy = 0; dy < superScale; dy++) {
        for (let dx = 0; dx < superScale; dx++) {
          const idx = ((sy0 + dy) * res + (sx0 + dx)) * 4 + 3;
          sum += data[idx];
        }
      }
      const coverage = sum / (superScale * superScale * 255);
      if (coverage < 0.08) continue;

      const x = pad + gx * step;
      const y = pad + gy * step;
      const r = maxDotR * Math.pow(coverage, 0.56);
      const nx = (gx / (gridN - 1)) * 2 - 1;
      const ny = (gy / (gridN - 1)) * 2 - 1;
      const angle = Math.atan2(ny, nx);
      const dist = Math.hypot(nx, ny);
      pts.push({ x, y, r, nx, ny, angle, dist, coverage });
    }
  }

  // Deterministic polar-ring sort so dot pairings between shapes flow smoothly without chaotic criss-crossing
  pts.sort((a, b) => {
    const ringA = Math.floor(a.dist * 5);
    const ringB = Math.floor(b.dist * 5);
    if (ringA !== ringB) return ringA - ringB;
    return a.angle - b.angle;
  });
  return pts;
}

function easeInOutQuart(t) {
  return t < 0.5 ? 8 * t * t * t * t : 1 - Math.pow(-2 * t + 2, 4) / 2;
}

function clamp(v, lo, hi) {
  return v < lo ? lo : v > hi ? hi : v;
}

export default function AuthLogoParticles({ size = 64, triggerKey = '' }) {
  const canvasRef = useRef(null);
  const ctrlRef = useRef(null);
  const [reducedMotion, setReducedMotion] = useState(false);

  const stageSize = size;
  const gridN = size >= 58 ? 25 : 23;

  useEffect(() => {
    const mq = window.matchMedia?.('(prefers-reduced-motion: reduce)');
    if (mq?.matches) {
      setReducedMotion(true);
      return undefined;
    }

    const canvas = canvasRef.current;
    if (!canvas) return undefined;
    const ctx = canvas.getContext('2d');
    if (!ctx) return undefined;

    const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
    canvas.width = Math.round(stageSize * dpr);
    canvas.height = Math.round(stageSize * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    const shapes = SHAPE_PAINTERS.map((fn) => sampleHalftoneMatrix(fn, gridN, stageSize));
    const maxCount = Math.max(...shapes.map((s) => s.length));
    const cx = stageSize * 0.5;
    const cy = stageSize * 0.5;

    // Build fixed-length particle pool with persistent per-dot spring offsets for hover physics
    const pool = Array.from({ length: maxCount }, (_, i) => {
      const p0 = shapes[0][i];
      return {
        sx: p0 ? p0.x : cx,
        sy: p0 ? p0.y : cy,
        sr: p0 ? p0.r : 0,
        tx: p0 ? p0.x : cx,
        ty: p0 ? p0.y : cy,
        tr: p0 ? p0.r : 0,
        delay: 0,
        swirl: (i % 2 === 0 ? 1 : -1) * (4.5 + (i % 7) * 0.85),
        ox: 0,
        oy: 0,
        ovx: 0,
        ovy: 0,
      };
    });

    let currentIdx = 0;
    let state = 'intro'; // 'intro' | 'hold' | 'morph'
    let phaseStart = performance.now();
    let ptrX = -999;
    let ptrY = -999;
    let ptrActive = false;
    let rafId = 0;

    function setupIntro() {
      const target = shapes[0];
      for (let i = 0; i < maxCount; i++) {
        const pt = target[i];
        const p = pool[i];
        if (pt) {
          // Crisp halftone materialization: dots assemble from tight radial dispersion into exact halftone grid
          const spread = 1.42 + (i % 5) * 0.08;
          p.sx = cx + (pt.x - cx) * spread;
          p.sy = cy + (pt.y - cy) * spread;
          p.sr = 0;
          p.tx = pt.x;
          p.ty = pt.y;
          p.tr = pt.r;
          p.delay = clamp((pt.nx * 0.42 + pt.ny * 0.42 + 0.85) * 0.22, 0, 0.34);
        } else {
          p.sx = cx; p.sy = cy; p.sr = 0;
          p.tx = cx; p.ty = cy; p.tr = 0;
          p.delay = 0;
        }
      }
      currentIdx = 0;
      state = 'intro';
      phaseStart = performance.now();
    }

    function startMorphTo(nextIdx) {
      const src = shapes[currentIdx];
      const dst = shapes[nextIdx];
      for (let i = 0; i < maxCount; i++) {
        const p = pool[i];
        const a = src[i];
        const b = dst[i];
        if (a) {
          p.sx = a.x; p.sy = a.y; p.sr = a.r;
        } else {
          p.sx = b ? b.x : cx;
          p.sy = b ? b.y : cy;
          p.sr = 0;
        }
        if (b) {
          p.tx = b.x; p.ty = b.y; p.tr = b.r;
        } else {
          p.tx = a ? a.x : cx;
          p.ty = a ? a.y : cy;
          p.tr = 0;
        }
        const ref = b || a;
        const wave = ref ? (ref.nx * 0.48 + ref.ny * 0.48 + 1) * 0.5 : 0.5;
        p.delay = wave * 0.28;
      }
      currentIdx = nextIdx;
      state = 'morph';
      phaseStart = performance.now();
    }

    setupIntro();

    ctrlRef.current = {
      next: () => startMorphTo((currentIdx + 1) % shapes.length),
      setPointer: (x, y, active) => {
        ptrX = x;
        ptrY = y;
        ptrActive = active;
      },
    };

    const draw = (now) => {
      if (document.hidden) {
        rafId = requestAnimationFrame(draw);
        return;
      }

      const elapsed = now - phaseStart;
      let rawT = 1;

      if (state === 'intro') {
        rawT = clamp(elapsed / 820, 0, 1);
        if (rawT >= 1) {
          state = 'hold';
          phaseStart = now;
        }
      } else if (state === 'hold') {
        if (elapsed >= HOLD_MS[currentIdx]) {
          startMorphTo((currentIdx + 1) % shapes.length);
          rawT = 0;
        }
      } else if (state === 'morph') {
        rawT = clamp(elapsed / MORPH_MS, 0, 1);
        if (rawT >= 1) {
          state = 'hold';
          phaseStart = now;
        }
      }

      ctx.clearRect(0, 0, stageSize, stageSize);

      for (let i = 0; i < maxCount; i++) {
        const p = pool[i];
        let x;
        let y;
        let r;
        let energy = 0;

        if (state === 'hold') {
          x = p.tx;
          y = p.ty;
          r = p.tr;
        } else {
          const local = clamp((rawT - p.delay) / (1 - p.delay), 0, 1);
          const u = easeInOutQuart(local);
          const arc = Math.sin(local * Math.PI);
          const dx = p.tx - p.sx;
          const dy = p.ty - p.sy;
          const len = Math.hypot(dx, dy) || 1;
          // Perpendicular arc displacement during morph so dots flow like an organic halftone wave
          const lift = state === 'morph' ? arc * p.swirl * Math.min(1, len / 18) : arc * p.swirl * 0.28;
          x = p.sx + dx * u - (dy / len) * lift;
          y = p.sy + dy * u + (dx / len) * lift;
          r = p.sr + (p.tr - p.sr) * u;
          // Subtle halftone dot pulse mid-flight
          if (state === 'morph' && p.sr > 0.1 && p.tr > 0.1) {
            r *= 1 - arc * 0.14;
          }
          energy = arc * Math.min(1, len / 14 + (Math.abs(p.tr - p.sr) > 0.2 ? 0.55 : 0));
        }

        // Tactile spring repulsion when cursor glides over the halftone matrix
        if (ptrActive && r > 0.15) {
          const mdx = x - ptrX;
          const mdy = y - ptrY;
          const dist = Math.hypot(mdx, mdy);
          const influence = 20;
          if (dist < influence && dist > 0.1) {
            const push = (1 - dist / influence) * 4.2;
            p.ovx += (mdx / dist) * push * 0.28;
            p.ovy += (mdy / dist) * push * 0.28;
          }
        }
        p.ovx = (p.ovx - p.ox * 0.22) * 0.72;
        p.ovy = (p.ovy - p.oy * 0.22) * 0.72;
        p.ox += p.ovx;
        p.oy += p.ovy;
        if (Math.abs(p.ox) < 0.02 && Math.abs(p.ovx) < 0.02) { p.ox = 0; p.ovx = 0; }
        if (Math.abs(p.oy) < 0.02 && Math.abs(p.ovy) < 0.02) { p.oy = 0; p.ovy = 0; }

        if (r < 0.16) continue;

        const dispEnergy = Math.min(1, Math.hypot(p.ox, p.oy) / 5.5);
        const accentMix = clamp(Math.max(energy * 0.85, dispEnergy * 0.9), 0, 1);

        // Pure crisp #18181b halftone ink at rest; shifts cleanly toward ODAI #315fde while morphing or perturbed
        const cr = Math.round(24 + (49 - 24) * accentMix);
        const cg = Math.round(24 + (95 - 24) * accentMix);
        const cb = Math.round(27 + (222 - 27) * accentMix);

        ctx.fillStyle = `rgb(${cr},${cg},${cb})`;
        ctx.beginPath();
        ctx.arc(x + p.ox, y + p.oy, r, 0, Math.PI * 2);
        ctx.fill();
      }

      rafId = requestAnimationFrame(draw);
    };

    rafId = requestAnimationFrame(draw);
    return () => {
      cancelAnimationFrame(rafId);
      ctrlRef.current = null;
    };
  }, [stageSize, gridN, triggerKey]);

  function handlePointerMove(e) {
    const rect = e.currentTarget.getBoundingClientRect();
    ctrlRef.current?.setPointer(e.clientX - rect.left, e.clientY - rect.top, true);
  }

  return (
    <Tooltip title="点击切换粒子形变">
      <button
        type="button"
        className="auth-logo-morph"
        style={{ width: stageSize, height: stageSize }}
        onClick={() => ctrlRef.current?.next()}
        onPointerMove={handlePointerMove}
        onPointerLeave={() => ctrlRef.current?.setPointer(-999, -999, false)}
        aria-label="切换 ODAI 粒子形变"
      >
        {reducedMotion ? (
          <OdaiLogoSvg size={stageSize - 8} />
        ) : (
          <canvas
            ref={canvasRef}
            className="auth-logo-morph-canvas"
            style={{ width: stageSize, height: stageSize }}
            aria-hidden="true"
          />
        )}
      </button>
    </Tooltip>
  );
}
