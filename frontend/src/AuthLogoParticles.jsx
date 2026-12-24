import React, { useEffect, useRef, useState } from 'react';

const LOGO_GLYPH_D =
  'M10.6 7H14.6L10.78 25H6.78ZM16.4 7H20.1L25.22 13.5 24.16 18.5 16.28 25H12.58L13.47 20.8H15.47L20.32 16.8 20.66 15.2 17.51 11.2H15.51Z';

export function OdaiLogoSvg({ size = 44, className = '' }) {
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

function sampleLogoTargets(logoSize, cx, cy) {
  const sampleRes = 64;
  const off = document.createElement('canvas');
  off.width = sampleRes;
  off.height = sampleRes;
  const octx = off.getContext('2d');
  if (!octx) return [];

  const scale = sampleRes / 32;
  octx.save();
  octx.scale(scale, scale);
  octx.fillStyle = '#0000ff';
  octx.beginPath();
  octx.arc(16, 16, 15.4, 0, Math.PI * 2);
  octx.fill();
  octx.fillStyle = '#ff00ff';
  octx.fill(new Path2D(LOGO_GLYPH_D));
  octx.restore();

  const img = octx.getImageData(0, 0, sampleRes, sampleRes).data;
  const bodyPts = [];
  const glyphPts = [];
  const step = 3;

  for (let y = 1; y < sampleRes; y += step) {
    for (let x = 1; x < sampleRes; x += step) {
      const idx = (y * sampleRes + x) * 4;
      const r = img[idx];
      const b = img[idx + 2];
      if (b < 120) continue;
      const nx = (x / sampleRes - 0.5) * logoSize;
      const ny = (y / sampleRes - 0.5) * logoSize;
      const tx = cx + nx;
      const ty = cy + ny;
      const isGlyph = r > 120;
      const pt = { tx, ty, nx, ny, isGlyph };
      if (isGlyph) glyphPts.push(pt);
      else bodyPts.push(pt);
    }
  }

  return [...bodyPts, ...glyphPts];
}

function quadBezier(p0, p1, p2, t) {
  const inv = 1 - t;
  return inv * inv * p0 + 2 * inv * t * p1 + t * t * p2;
}

function clamp(v, lo, hi) {
  return Math.max(lo, Math.min(hi, v));
}

function easeOutQuint(t) {
  return 1 - Math.pow(1 - t, 5);
}

function easeInOutCubic(t) {
  return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
}

function strokeSmoothBezierTrail(ctx, sx, sy, cpx, cpy, tx, ty, tStart, tEnd, easeFn, steps = 6) {
  ctx.beginPath();
  for (let s = 0; s <= steps; s++) {
    const frac = tStart + ((tEnd - tStart) * s) / steps;
    const u = easeFn(frac);
    const x = quadBezier(sx, cpx, tx, u);
    const y = quadBezier(sy, cpy, ty, u);
    if (s === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  }
  ctx.stroke();
}

function makeParticles(targets, canvasW, canvasH, cx, cy, logoSize, burst = false) {
  const pad = 14;
  const maxRx = Math.min(canvasW * 0.44, logoSize * 2.55);
  const maxRy = Math.min(canvasH * 0.34, logoSize * 0.96);
  const logoR = logoSize * 0.5;

  return targets.map((pt, idx) => {
    const baseAngle = Math.atan2(pt.ny, pt.nx);
    // Counter-rotating streams: dark orb spirals clockwise, white emblem spirals counter-clockwise
    const swirlDir = pt.isGlyph ? -1 : 1;
    const angleSpread = baseAngle + swirlDir * (0.9 + Math.random() * 1.25);
    const radialFactor = burst ? (0.58 + Math.random() * 0.42) : (0.64 + Math.random() * 0.36);
    const sx = clamp(cx + Math.cos(angleSpread) * maxRx * radialFactor, pad, canvasW - pad);
    const sy = clamp(cy + Math.sin(angleSpread) * maxRy * radialFactor, pad, canvasH - pad);

    const midX = (sx + pt.tx) * 0.5;
    const midY = (sy + pt.ty) * 0.5;
    const dx = pt.tx - sx;
    const dy = pt.ty - sy;
    const curveAmt = (0.32 + Math.random() * 0.28) * swirlDir;
    const cpx = clamp(midX - dy * curveAmt, pad, canvasW - pad);
    const cpy = clamp(midY + dx * curveAmt, pad, canvasH - pad);

    const dist = Math.hypot(pt.nx, pt.ny) / Math.max(1, logoR);
    const delay = (burst ? 0 : 25) + (1 - dist) * 140 + Math.random() * 170;
    const duration = 760 + Math.random() * 340;
    const radius = pt.isGlyph ? (1.25 + Math.random() * 0.6) : (1.3 + Math.random() * 0.85);
    const accent = !pt.isGlyph && Math.random() < 0.4;
    const hasTrail = pt.isGlyph || idx % 2 === 0;

    return {
      ...pt,
      sx,
      sy,
      cpx,
      cpy,
      delay,
      duration,
      radius,
      accent,
      hasTrail,
    };
  });
}

function spawnAmbientSpark(canvasW, canvasH, cx, cy, logoSize, now) {
  const pad = 12;
  const angle = Math.random() * Math.PI * 2;
  const swirl = Math.random() < 0.5 ? 1 : -1;
  const startRx = logoSize * (1.25 + Math.random() * 0.95);
  const startRy = logoSize * (0.7 + Math.random() * 0.45);
  const sx = clamp(cx + Math.cos(angle) * startRx, pad, canvasW - pad);
  const sy = clamp(cy + Math.sin(angle) * startRy, pad, canvasH - pad);

  const endAngle = angle + swirl * (0.65 + Math.random() * 0.48);
  const rEdge = logoSize * 0.46;
  const tx = cx + Math.cos(endAngle) * rEdge;
  const ty = cy + Math.sin(endAngle) * rEdge;

  const midX = (sx + tx) * 0.5;
  const midY = (sy + ty) * 0.5;
  const dx = tx - sx;
  const dy = ty - sy;
  const curve = (0.36 + Math.random() * 0.22) * swirl;

  return {
    sx,
    sy,
    tx,
    ty,
    cpx: clamp(midX - dy * curve, pad, canvasW - pad),
    cpy: clamp(midY + dx * curve, pad, canvasH - pad),
    born: now,
    duration: 1350 + Math.random() * 700,
    size: 1.15 + Math.random() * 0.55,
    hue: Math.random() < 0.72 ? 'blue' : 'ink',
  };
}

export default function AuthLogoParticles({ size = 44, triggerKey = '' }) {
  const canvasRef = useRef(null);
  const coreRef = useRef(null);
  const replayRef = useRef(null);
  const [reducedMotion, setReducedMotion] = useState(false);

  // Compact layout slot keeps modal tight while transparent canvas extends freely with zero edge clipping
  const slotSize = size + 8;
  const canvasW = Math.round(size * 6.8);
  const canvasH = Math.round(size * 2.85);

  useEffect(() => {
    const core = coreRef.current;
    const setCoreStyle = (opacity, scale) => {
      if (!core) return;
      core.style.opacity = String(opacity);
      core.style.transform = `scale(${scale})`;
    };

    const mq = window.matchMedia?.('(prefers-reduced-motion: reduce)');
    if (mq?.matches) {
      setReducedMotion(true);
      setCoreStyle(1, 1);
      return undefined;
    }

    const canvas = canvasRef.current;
    if (!canvas) return undefined;
    const ctx = canvas.getContext('2d');
    if (!ctx) {
      setCoreStyle(1, 1);
      return undefined;
    }

    const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
    canvas.width = Math.round(canvasW * dpr);
    canvas.height = Math.round(canvasH * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    const cx = canvasW * 0.5;
    const cy = canvasH * 0.5;
    const targets = sampleLogoTargets(size, cx, cy);

    let particles = makeParticles(targets, canvasW, canvasH, cx, cy, size, false);
    let startTime = performance.now();
    let totalDuration = Math.max(...particles.map((p) => p.delay + p.duration), 1150);
    let ambientSparks = [];
    let lastAmbientAt = 0;
    let rippleStart = 0;
    let hovered = false;
    let rafId = 0;
    let settled = false;

    setCoreStyle(0, 0.92);

    const triggerReplay = (burst = true) => {
      particles = makeParticles(targets, canvasW, canvasH, cx, cy, size, burst);
      startTime = performance.now();
      totalDuration = Math.max(...particles.map((p) => p.delay + p.duration), 1080);
      rippleStart = 0;
      settled = false;
      ambientSparks = [];
      setCoreStyle(0, 0.92);
    };

    replayRef.current = {
      replay: () => triggerReplay(true),
      setHover: (val) => { hovered = val; },
    };

    const drawFrame = (now) => {
      if (document.hidden) {
        rafId = requestAnimationFrame(drawFrame);
        return;
      }

      ctx.clearRect(0, 0, canvasW, canvasH);
      const elapsed = now - startTime;
      const overall = Math.min(1, elapsed / totalDuration);

      if (!settled) {
        const glowAlpha = Math.sin(Math.min(1, overall * 1.12) * Math.PI) * 0.16;
        if (glowAlpha > 0.004) {
          const grad = ctx.createRadialGradient(cx, cy, 2, cx, cy, size * 1.15);
          grad.addColorStop(0, `rgba(49, 95, 222, ${glowAlpha.toFixed(3)})`);
          grad.addColorStop(0.55, `rgba(49, 95, 222, ${(glowAlpha * 0.3).toFixed(3)})`);
          grad.addColorStop(1, 'rgba(49, 95, 222, 0)');
          ctx.fillStyle = grad;
          ctx.beginPath();
          ctx.arc(cx, cy, size * 1.15, 0, Math.PI * 2);
          ctx.fill();
        }

        const fadeIn = overall <= 0.65 ? 0 : easeInOutCubic((overall - 0.65) / 0.35);
        setCoreStyle(fadeIn.toFixed(3), (0.92 + 0.08 * fadeIn).toFixed(4));

        if (overall >= 0.76 && !rippleStart) {
          rippleStart = now;
        }

        const particleMasterFade = overall > 0.84 ? Math.max(0, 1 - (overall - 0.84) / 0.16) : 1;

        for (let i = 0; i < particles.length; i++) {
          const p = particles[i];
          const local = (elapsed - p.delay) / p.duration;
          if (local <= 0) continue;
          const clamped = Math.min(1, local);
          const u = easeOutQuint(clamped);

          const x = quadBezier(p.sx, p.cpx, p.tx, u);
          const y = quadBezier(p.sy, p.cpy, p.ty, u);

          // Delicate multi-step curved light filament behind flying particles
          if (p.hasTrail && clamped < 0.92) {
            const tailAlpha = (1 - clamped) * 0.27 * particleMasterFade;
            if (tailAlpha > 0.01) {
              ctx.lineWidth = p.radius * 0.64;
              ctx.lineCap = 'round';
              ctx.lineJoin = 'round';
              ctx.strokeStyle = p.isGlyph
                ? `rgba(96, 145, 255, ${(tailAlpha * 0.9).toFixed(3)})`
                : p.accent
                  ? `rgba(49, 95, 222, ${tailAlpha.toFixed(3)})`
                  : `rgba(24, 24, 27, ${(tailAlpha * 0.55).toFixed(3)})`;
              strokeSmoothBezierTrail(
                ctx, p.sx, p.sy, p.cpx, p.cpy, p.tx, p.ty,
                Math.max(0, clamped - 0.11), clamped, easeOutQuint, 6,
              );
            }
          }

          const appear = Math.min(1, clamped * 4.5);
          const alpha = appear * particleMasterFade;
          if (alpha <= 0.01) continue;

          ctx.beginPath();
          ctx.arc(x, y, p.radius * (1.14 - 0.24 * u), 0, Math.PI * 2);
          if (p.isGlyph) {
            const r = Math.round(118 + (255 - 118) * u);
            const g = Math.round(162 + (255 - 162) * u);
            ctx.fillStyle = `rgba(${r}, ${g}, 255, ${alpha.toFixed(3)})`;
          } else if (p.accent) {
            const r = Math.round(49 + (24 - 49) * u);
            const g = Math.round(95 + (24 - 95) * u);
            const b = Math.round(222 + (27 - 222) * u);
            ctx.fillStyle = `rgba(${r}, ${g}, ${b}, ${alpha.toFixed(3)})`;
          } else {
            ctx.fillStyle = `rgba(24, 24, 27, ${(alpha * 0.94).toFixed(3)})`;
          }
          ctx.fill();
        }

        if (overall >= 1) {
          settled = true;
          setCoreStyle(1, 1);
          lastAmbientAt = now;
        }
      }

      if (rippleStart) {
        const rt = (now - rippleStart) / 640;
        if (rt < 1) {
          const easeR = easeOutQuint(rt);
          const r = size * 0.5 + easeR * (size * 0.5);
          const alpha = (1 - rt) * 0.36;
          ctx.beginPath();
          ctx.arc(cx, cy, r, 0, Math.PI * 2);
          ctx.lineWidth = 1.25;
          ctx.strokeStyle = `rgba(49, 95, 222, ${alpha.toFixed(3)})`;
          ctx.stroke();
        } else {
          rippleStart = 0;
        }
      }

      if (settled) {
        const interval = hovered ? 160 : 500;
        const maxCount = hovered ? 14 : 6;
        if (now - lastAmbientAt > interval && ambientSparks.length < maxCount) {
          ambientSparks.push(spawnAmbientSpark(canvasW, canvasH, cx, cy, size, now));
          lastAmbientAt = now;
        }

        const nextSparks = [];
        for (let i = 0; i < ambientSparks.length; i++) {
          const s = ambientSparks[i];
          const t = (now - s.born) / s.duration;
          if (t >= 1) continue;
          nextSparks.push(s);

          const u = easeInOutCubic(t);
          const x = quadBezier(s.sx, s.cpx, s.tx, u);
          const y = quadBezier(s.sy, s.cpy, s.ty, u);

          const env = Math.sin(t * Math.PI);
          const alpha = env * (hovered ? 0.65 : 0.42);
          const colorRgb = s.hue === 'blue' ? '49, 95, 222' : '24, 24, 27';

          ctx.lineWidth = s.size * 0.72;
          ctx.lineCap = 'round';
          ctx.lineJoin = 'round';
          ctx.strokeStyle = `rgba(${colorRgb}, ${(alpha * 0.52).toFixed(3)})`;
          strokeSmoothBezierTrail(
            ctx, s.sx, s.sy, s.cpx, s.cpy, s.tx, s.ty,
            Math.max(0, t - 0.14), t, easeInOutCubic, 6,
          );

          ctx.beginPath();
          ctx.arc(x, y, s.size * (0.72 + 0.3 * env), 0, Math.PI * 2);
          ctx.fillStyle = `rgba(${colorRgb}, ${alpha.toFixed(3)})`;
          ctx.fill();
        }
        ambientSparks = nextSparks;
      }

      rafId = requestAnimationFrame(drawFrame);
    };

    rafId = requestAnimationFrame(drawFrame);
    return () => {
      cancelAnimationFrame(rafId);
      replayRef.current = null;
    };
  }, [size, canvasW, canvasH, triggerKey]);

  return (
    <button
      type="button"
      className="auth-logo-stage"
      style={{ width: slotSize, height: slotSize }}
      onClick={() => replayRef.current?.replay()}
      onMouseEnter={() => replayRef.current?.setHover(true)}
      onMouseLeave={() => replayRef.current?.setHover(false)}
      aria-label="ODAI"
      title="点击重播粒子聚合动画"
    >
      <span
        ref={coreRef}
        className="auth-logo-core"
        style={{
          width: size,
          height: size,
          opacity: reducedMotion ? 1 : 0,
        }}
      >
        <OdaiLogoSvg size={size} />
      </span>
      {!reducedMotion && (
        <canvas
          ref={canvasRef}
          className="auth-logo-canvas"
          style={{ width: canvasW, height: canvasH }}
          aria-hidden="true"
        />
      )}
    </button>
  );
}
