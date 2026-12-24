import React, { useEffect, useRef } from 'react';
import { createPortal } from 'react-dom';

const GLYPHS = 'ODAI0123456789ABCDEFGHKLMNPQRSTUVWXYZ';
const CELL = 17;
const TILE = 14;
const RADIUS = 3.8;

function clamp(v, lo, hi) {
  return v < lo ? lo : v > hi ? hi : v;
}

function drawRoundedRect(ctx, x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}

// Smooth ODAI brand blue liquid palette (with a subtle electric indigo crest on click splashes)
function tileColor(density, heat) {
  const d = clamp(density, 0, 1);
  // 4-stop ramp: ice mist -> sky periwinkle -> ODAI cobalt (#315fde) -> deep sapphire / indigo flash
  let r;
  let g;
  let b;
  if (d < 0.35) {
    const t = d / 0.35;
    r = 226 + (168 - 226) * t;
    g = 235 + (194 - 235) * t;
    b = 255 + (252 - 255) * t;
  } else if (d < 0.72) {
    const t = (d - 0.35) / 0.37;
    r = 168 + (74 - 168) * t;
    g = 194 + (117 - 194) * t;
    b = 252 + (236 - 252) * t;
  } else {
    const t = (d - 0.72) / 0.28;
    r = 74 + (49 - 74) * t;
    g = 117 + (95 - 117) * t;
    b = 236 + (222 - 236) * t;
  }

  // Click-splash energy adds a crisp electric indigo-violet tint before cooling back to ODAI blue
  if (heat > 0.02) {
    const h = clamp(heat, 0, 1) * 0.55;
    r = r + (108 - r) * h;
    g = g + (78 - g) * h;
    b = b + (246 - b) * h;
  }

  const alpha = clamp(Math.pow(d, 0.78) * 1.08, 0, 0.96);
  return {
    bg: `rgba(${Math.round(r)}, ${Math.round(g)}, ${Math.round(b)}, ${alpha.toFixed(3)})`,
    glyphAlpha: d > 0.24 ? clamp((d - 0.24) / 0.36, 0, 0.96) : 0,
    darkGlyph: d < 0.42,
  };
}

export default function AuthGlyphStream({ active }) {
  const canvasRef = useRef(null);

  useEffect(() => {
    if (!active) return undefined;
    const canvas = canvasRef.current;
    if (!canvas) return undefined;
    const ctx = canvas.getContext('2d');
    if (!ctx) return undefined;

    const reducedMotion = Boolean(window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches);

    let width = 0;
    let height = 0;
    let cols = 0;
    let rows = 0;
    let offsetX = 0;
    let offsetY = 0;
    let dpr = 1;

    let density = new Float32Array(0);
    let nextDensity = new Float32Array(0);
    let vx = new Float32Array(0);
    let vy = new Float32Array(0);
    let nextVx = new Float32Array(0);
    let nextVy = new Float32Array(0);
    let heat = new Float32Array(0);
    let nextHeat = new Float32Array(0);
    let glyphs = new Uint8Array(0);
    let scrambleCd = new Uint8Array(0);

    const splashes = [];

    function resize() {
      width = window.innerWidth;
      height = window.innerHeight;
      dpr = Math.min(window.devicePixelRatio || 1, 2);
      canvas.width = Math.round(width * dpr);
      canvas.height = Math.round(height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

      cols = Math.ceil(width / CELL) + 1;
      rows = Math.ceil(height / CELL) + 1;
      offsetX = Math.floor((width - cols * CELL) * 0.5);
      offsetY = Math.floor((height - rows * CELL) * 0.5);

      const n = cols * rows;
      density = new Float32Array(n);
      nextDensity = new Float32Array(n);
      vx = new Float32Array(n);
      vy = new Float32Array(n);
      nextVx = new Float32Array(n);
      nextVy = new Float32Array(n);
      heat = new Float32Array(n);
      nextHeat = new Float32Array(n);
      glyphs = new Uint8Array(n);
      scrambleCd = new Uint8Array(n);
      for (let i = 0; i < n; i++) {
        glyphs[i] = Math.floor(Math.random() * GLYPHS.length);
      }

      if (reducedMotion) {
        // Static tasteful corner clusters for reduced-motion preference
        seedBrush(width * 0.14, height * 0.28, 2.2, 0.72, 0, 0, 0);
        seedBrush(width * 0.19, height * 0.34, 1.8, 0.52, 0, 0, 0);
        seedBrush(width * 0.84, height * 0.7, 2.4, 0.75, 0, 0, 0);
        seedBrush(width * 0.79, height * 0.75, 1.7, 0.5, 0, 0, 0);
        renderFrame();
      }
    }

    function seedBrush(px, py, radiusCells, strength, velX, velY, heatBoost) {
      const gx = (px - offsetX) / CELL - 0.5;
      const gy = (py - offsetY) / CELL - 0.5;
      const r = Math.ceil(radiusCells);
      const minC = Math.max(0, Math.floor(gx - r));
      const maxC = Math.min(cols - 1, Math.ceil(gx + r));
      const minR = Math.max(0, Math.floor(gy - r));
      const maxR = Math.min(rows - 1, Math.ceil(gy + r));

      for (let row = minR; row <= maxR; row++) {
        for (let col = minC; col <= maxC; col++) {
          const dx = col - gx;
          const dy = row - gy;
          const dist = Math.hypot(dx, dy);
          if (dist > radiusCells) continue;
          const falloff = Math.pow(1 - dist / radiusCells, 1.35);
          const idx = row * cols + col;
          const add = strength * falloff;
          density[idx] = Math.min(1.08, density[idx] + add);
          vx[idx] = clamp(vx[idx] + velX * falloff, -1.8, 1.8);
          vy[idx] = clamp(vy[idx] + velY * falloff, -1.8, 1.8);
          if (heatBoost > 0) {
            heat[idx] = Math.min(1, heat[idx] + heatBoost * falloff);
          }
          if (add > 0.16 && scrambleCd[idx] === 0) {
            glyphs[idx] = Math.floor(Math.random() * GLYPHS.length);
            scrambleCd[idx] = 5;
          }
        }
      }
    }

    function pourSegment(x0, y0, x1, y1, radiusCells, strength, heatBoost = 0) {
      const dx = x1 - x0;
      const dy = y1 - y0;
      const dist = Math.hypot(dx, dy);
      const steps = Math.max(1, Math.min(28, Math.ceil(dist / (CELL * 0.45))));
      const speedNorm = clamp(dist / 30, 0.3, 1.55);
      const dirX = dist > 0.5 ? (dx / dist) * speedNorm * 0.62 : 0;
      const dirY = dist > 0.5 ? (dy / dist) * speedNorm * 0.62 : 0;

      for (let s = 0; s <= steps; s++) {
        const t = s / steps;
        seedBrush(
          x0 + dx * t,
          y0 + dy * t,
          radiusCells,
          strength / Math.pow(steps, 0.38),
          dirX,
          dirY,
          heatBoost,
        );
      }
    }

    function triggerSplash(x, y) {
      seedBrush(x, y, 2.2, 0.92, 0, 0, 0.92);
      const count = 7;
      for (let i = 0; i < count; i++) {
        const angle = (Math.PI * 2 * i) / count + (Math.random() - 0.5) * 0.48;
        const speed = 2.4 + Math.random() * 3.0;
        splashes.push({
          x,
          y,
          vx: Math.cos(angle) * speed,
          vy: Math.sin(angle) * speed - 0.65,
          life: 1,
          decay: 0.048 + Math.random() * 0.025,
          radius: 1.1 + Math.random() * 0.75,
        });
      }
    }

    let lastPtrX = null;
    let lastPtrY = null;
    let lastInteractAt = 0;
    let idlePrevA = null;
    let idlePrevB = null;

    function onPointerMove(e) {
      const x = e.clientX;
      const y = e.clientY;
      lastInteractAt = performance.now();
      idlePrevA = null;
      idlePrevB = null;

      if (lastPtrX === null || Math.hypot(x - lastPtrX, y - lastPtrY) > 260) {
        seedBrush(x, y, 2.0, 0.72, 0, 0.16, 0);
      } else {
        pourSegment(lastPtrX, lastPtrY, x, y, 2.05, 0.78, 0);
      }
      lastPtrX = x;
      lastPtrY = y;
    }

    function onPointerDown(e) {
      if (e.target && typeof e.target.closest === 'function' && e.target.closest('.auth-shell')) {
        return;
      }
      lastInteractAt = performance.now();
      triggerSplash(e.clientX, e.clientY);
    }

    function onPointerLeave() {
      lastPtrX = null;
      lastPtrY = null;
    }

    function stepFluid(now) {
      // Gentle ambient liquid comets in side margins when idle
      const idleFor = now - lastInteractAt;
      if (idleFor > 2400 || lastInteractAt === 0) {
        const t = now * 0.00118;
        const leftMargin = Math.max(92, (width - 480) * 0.34);
        const ax = leftMargin + Math.sin(t * 1.1) * Math.min(110, leftMargin * 0.62);
        const ay = height * 0.52 + Math.sin(t * 0.72 + 0.4) * Math.min(210, height * 0.28);
        if (idlePrevA) {
          pourSegment(idlePrevA.x, idlePrevA.y, ax, ay, 1.55, 0.44, 0.12);
        } else {
          seedBrush(ax, ay, 1.55, 0.44, 0.18, 0.14, 0.12);
        }
        idlePrevA = { x: ax, y: ay };

        if (width >= 960) {
          const rightBase = width - leftMargin;
          const bx = rightBase + Math.cos(t * 0.94 + 1.6) * Math.min(110, leftMargin * 0.62);
          const by = height * 0.48 + Math.cos(t * 0.68 + 0.9) * Math.min(200, height * 0.27);
          if (idlePrevB) {
            pourSegment(idlePrevB.x, idlePrevB.y, bx, by, 1.5, 0.42, 0.1);
          } else {
            seedBrush(bx, by, 1.5, 0.42, -0.18, 0.14, 0.1);
          }
          idlePrevB = { x: bx, y: by };
        }
      }

      // Advance click-splash droplets
      for (let i = splashes.length - 1; i >= 0; i--) {
        const s = splashes[i];
        const nx = s.x + s.vx * 2.55;
        const ny = s.y + s.vy * 2.55;
        pourSegment(s.x, s.y, nx, ny, s.radius * s.life + 0.7, 0.56 * s.life, 0.85 * s.life);
        s.x = nx;
        s.y = ny;
        s.vx *= 0.89;
        s.vy = s.vy * 0.89 + 0.22;
        s.life -= s.decay;
        if (s.life <= 0.08) splashes.splice(i, 1);
      }

      // Semi-Lagrangian advection + soft diffusion for liquid pour feel
      const decay = 0.952;
      const velDecay = 0.9;
      const heatDecay = 0.925;
      const gravity = 0.036;

      for (let row = 0; row < rows; row++) {
        const rowOff = row * cols;
        for (let col = 0; col < cols; col++) {
          const idx = rowOff + col;
          const d0 = density[idx];

          // Backtrace slightly along local velocity + subtle downward pour
          const bCol = clamp(col - vx[idx] * 0.42, 0, cols - 1.001);
          const bRow = clamp(row - (vy[idx] + gravity) * 0.42, 0, rows - 1.001);
          const c0 = bCol | 0;
          const r0 = bRow | 0;
          const fc = bCol - c0;
          const fr = bRow - r0;

          const i00 = r0 * cols + c0;
          const i10 = i00 + 1;
          const i01 = i00 + cols;
          const i11 = i01 + 1;

          const advD =
            density[i00] * (1 - fc) * (1 - fr) +
            density[i10] * fc * (1 - fr) +
            density[i01] * (1 - fc) * fr +
            density[i11] * fc * fr;

          // Subtle 4-neighbor liquid surface cohesion
          const nUp = row > 0 ? density[idx - cols] : 0;
          const nDn = row < rows - 1 ? density[idx + cols] : 0;
          const nLt = col > 0 ? density[idx - 1] : 0;
          const nRt = col < cols - 1 ? density[idx + 1] : 0;
          const neighborAvg = (nUp + nDn + nLt + nRt) * 0.25;

          const blended = (advD * 0.72 + d0 * 0.16 + neighborAvg * 0.12) * decay;
          nextDensity[idx] = blended < 0.012 ? 0 : blended;

          const advVx =
            vx[i00] * (1 - fc) * (1 - fr) +
            vx[i10] * fc * (1 - fr) +
            vx[i01] * (1 - fc) * fr +
            vx[i11] * fc * fr;
          const advVy =
            vy[i00] * (1 - fc) * (1 - fr) +
            vy[i10] * fc * (1 - fr) +
            vy[i01] * (1 - fc) * fr +
            vy[i11] * fc * fr;
          nextVx[idx] = Math.abs(advVx) < 0.005 ? 0 : advVx * velDecay;
          nextVy[idx] = Math.abs(advVy) < 0.005 ? 0 : advVy * velDecay;

          const advHeat =
            heat[i00] * (1 - fc) * (1 - fr) +
            heat[i10] * fc * (1 - fr) +
            heat[i01] * (1 - fc) * fr +
            heat[i11] * fc * fr;
          nextHeat[idx] = advHeat < 0.01 ? 0 : advHeat * heatDecay;

          if (scrambleCd[idx] > 0) scrambleCd[idx] -= 1;
          else if (blended > 0.58 && Math.random() < 0.09) {
            glyphs[idx] = Math.floor(Math.random() * GLYPHS.length);
            scrambleCd[idx] = 6;
          }
        }
      }

      // Swap buffers (zero allocations per frame)
      let tmp = density; density = nextDensity; nextDensity = tmp;
      tmp = vx; vx = nextVx; nextVx = tmp;
      tmp = vy; vy = nextVy; nextVy = tmp;
      tmp = heat; heat = nextHeat; nextHeat = tmp;
    }

    function renderFrame() {
      ctx.clearRect(0, 0, width, height);
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.font = '700 9px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';

      for (let row = 0; row < rows; row++) {
        const cy = offsetY + row * CELL + CELL * 0.5;
        const rowOff = row * cols;
        for (let col = 0; col < cols; col++) {
          const idx = rowOff + col;
          const d = density[idx];
          if (d < 0.065) continue;

          const cx = offsetX + col * CELL + CELL * 0.5;
          const scale = 0.64 + 0.36 * clamp(d / 0.65, 0, 1);
          const sz = TILE * scale;
          const x = cx - sz * 0.5;
          const y = cy - sz * 0.5;
          const r = RADIUS * scale;

          const { bg, glyphAlpha, darkGlyph } = tileColor(d, heat[idx]);
          drawRoundedRect(ctx, x, y, sz, sz, r);
          ctx.fillStyle = bg;
          ctx.fill();

          if (glyphAlpha > 0.03) {
            ctx.fillStyle = darkGlyph
              ? `rgba(49, 95, 222, ${(glyphAlpha * 0.82).toFixed(3)})`
              : `rgba(255, 255, 255, ${glyphAlpha.toFixed(3)})`;
            ctx.fillText(GLYPHS[glyphs[idx]], cx, cy + 0.5);
          }
        }
      }
    }

    resize();
    window.addEventListener('resize', resize);

    let rafId = 0;
    if (!reducedMotion) {
      window.addEventListener('pointermove', onPointerMove, { passive: true });
      window.addEventListener('pointerdown', onPointerDown, { passive: true });
      window.addEventListener('blur', onPointerLeave);

      const loop = (now) => {
        if (!document.hidden) {
          stepFluid(now);
          renderFrame();
        }
        rafId = requestAnimationFrame(loop);
      };
      rafId = requestAnimationFrame(loop);
    }

    return () => {
      cancelAnimationFrame(rafId);
      window.removeEventListener('resize', resize);
      window.removeEventListener('pointermove', onPointerMove);
      window.removeEventListener('pointerdown', onPointerDown);
      window.removeEventListener('blur', onPointerLeave);
    };
  }, [active]);

  if (!active || typeof document === 'undefined') return null;

  return createPortal(
    <div className="auth-glyph-backdrop" aria-hidden="true">
      <canvas ref={canvasRef} className="auth-glyph-canvas" />
    </div>,
    document.body,
  );
}
