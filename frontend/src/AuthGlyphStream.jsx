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

function tileColor(density, heat) {
  const d = clamp(density, 0, 1);
  let r;
  let g;
  let b;
  if (d < 0.34) {
    const t = d / 0.34;
    r = 228 + (165 - 228) * t;
    g = 237 + (192 - 237) * t;
    b = 255 + (252 - 255) * t;
  } else if (d < 0.7) {
    const t = (d - 0.34) / 0.36;
    r = 165 + (72 - 165) * t;
    g = 192 + (116 - 192) * t;
    b = 252 + (236 - 252) * t;
  } else {
    const t = (d - 0.7) / 0.3;
    r = 72 + (49 - 72) * t;
    g = 116 + (95 - 116) * t;
    b = 236 + (222 - 236) * t;
  }

  if (heat > 0.02) {
    const h = clamp(heat, 0, 1) * 0.52;
    r += (104 - r) * h;
    g += (78 - g) * h;
    b += (246 - b) * h;
  }

  const alpha = clamp(Math.pow(d, 0.74) * 1.08, 0, 0.96);
  return {
    bg: `rgba(${Math.round(r)}, ${Math.round(g)}, ${Math.round(b)}, ${alpha.toFixed(3)})`,
    glyphAlpha: d > 0.22 ? clamp((d - 0.22) / 0.34, 0, 0.96) : 0,
    darkGlyph: d < 0.4,
  };
}

// Project a point that fell inside the modal box onto the nearest point on its perimeter
function pushOutsideBox(x, y, box, margin) {
  if (!box) return { x, y, hit: false, nx: 0, ny: 0 };
  const l = box.left - margin;
  const r = box.right + margin;
  const t = box.top - margin;
  const b = box.bottom + margin;
  if (x <= l || x >= r || y <= t || y >= b) {
    return { x, y, hit: false, nx: 0, ny: 0 };
  }
  const dL = x - l;
  const dR = r - x;
  const dT = y - t;
  const dB = b - y;
  const m = Math.min(dL, dR, dT, dB);
  if (m === dL) return { x: l, y, hit: true, nx: -1, ny: 0 };
  if (m === dR) return { x: r, y, hit: true, nx: 1, ny: 0 };
  if (m === dT) return { x, y: t, hit: true, nx: 0, ny: -1 };
  return { x, y: b, hit: true, nx: 0, ny: 1 };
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
    let solid = new Uint8Array(0);

    let modalBox = null;
    let modalEl = null;
    let lastBoxCheck = 0;
    // Smoothed edge-contact intensity for modal border illumination
    const edgeGlow = { left: 0, right: 0, top: 0, bottom: 0 };

    const splashes = [];

    // Autonomous liquid stream head — seamlessly continues right from cursor's last position & direction
    const auto = {
      x: 160,
      y: 260,
      vx: 3.2,
      vy: 1.9,
      angle: 0.54,
      prevX: 160,
      prevY: 260,
      initialized: false,
      wanderSeed: Math.random() * 100,
    };

    function rebuildSolidMask() {
      solid.fill(0);
      if (!modalBox || !cols || !rows) return;
      const inset = 4;
      const l = modalBox.left + inset;
      const r = modalBox.right - inset;
      const t = modalBox.top + inset;
      const b = modalBox.bottom - inset;
      const minC = Math.max(0, Math.floor((l - offsetX) / CELL));
      const maxC = Math.min(cols - 1, Math.ceil((r - offsetX) / CELL));
      const minR = Math.max(0, Math.floor((t - offsetY) / CELL));
      const maxR = Math.min(rows - 1, Math.ceil((b - offsetY) / CELL));
      for (let row = minR; row <= maxR; row++) {
        const cy = offsetY + row * CELL + CELL * 0.5;
        if (cy < t || cy > b) continue;
        const off = row * cols;
        for (let col = minC; col <= maxC; col++) {
          const cx = offsetX + col * CELL + CELL * 0.5;
          if (cx >= l && cx <= r) {
            solid[off + col] = 1;
            density[off + col] = 0;
          }
        }
      }
    }

    function syncModalBox(now, force = false) {
      if (!force && now - lastBoxCheck < 220) return;
      lastBoxCheck = now;
      const el = document.querySelector('.auth-shell');
      modalEl = el;
      if (!el) {
        if (modalBox) {
          modalBox = null;
          rebuildSolidMask();
        }
        return;
      }
      const r = el.getBoundingClientRect();
      if (r.width < 40 || r.height < 40) return;
      const changed =
        !modalBox ||
        Math.abs(modalBox.left - r.left) > 1.5 ||
        Math.abs(modalBox.top - r.top) > 1.5 ||
        Math.abs(modalBox.width - r.width) > 1.5 ||
        Math.abs(modalBox.height - r.height) > 1.5;
      if (changed) {
        modalBox = { left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height };
        rebuildSolidMask();
      }
    }

    function applyModalEdgeGlow() {
      if (!modalEl) return;
      const peak = Math.max(edgeGlow.left, edgeGlow.right, edgeGlow.top, edgeGlow.bottom);
      if (peak < 0.02) {
        if (modalEl.style.getPropertyValue('--auth-stream-shadow')) {
          modalEl.style.removeProperty('--auth-stream-shadow');
          modalEl.style.removeProperty('--auth-stream-border');
        }
        return;
      }
      const dx = (edgeGlow.right - edgeGlow.left) * 14;
      const dy = (edgeGlow.bottom - edgeGlow.top) * 14;
      const blur = Math.round(24 + peak * 24);
      const alpha = (peak * 0.34).toFixed(3);
      const borderAlpha = (0.08 + peak * 0.36).toFixed(3);
      modalEl.style.setProperty(
        '--auth-stream-shadow',
        `${dx.toFixed(1)}px ${dy.toFixed(1)}px ${blur}px -4px rgba(49, 95, 222, ${alpha})`,
      );
      modalEl.style.setProperty('--auth-stream-border', `rgba(49, 95, 222, ${borderAlpha})`);
    }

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
      solid = new Uint8Array(n);
      for (let i = 0; i < n; i++) {
        glyphs[i] = Math.floor(Math.random() * GLYPHS.length);
      }

      syncModalBox(performance.now(), true);

      if (!auto.initialized) {
        const startX = Math.max(76, modalBox ? modalBox.left * 0.45 : width * 0.16);
        const startY = height * 0.34;
        auto.x = startX;
        auto.y = startY;
        auto.prevX = startX;
        auto.prevY = startY;
        auto.angle = 0.48;
        auto.vx = Math.cos(auto.angle) * 3.8;
        auto.vy = Math.sin(auto.angle) * 3.8;
        auto.initialized = true;
      }

      if (reducedMotion) {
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
          const idx = row * cols + col;
          if (solid[idx]) continue;
          const dx = col - gx;
          const dy = row - gy;
          const dist = Math.hypot(dx, dy);
          if (dist > radiusCells) continue;
          const falloff = Math.pow(1 - dist / radiusCells, 1.3);
          const add = strength * falloff;
          density[idx] = Math.min(1.12, density[idx] + add);
          vx[idx] = clamp(vx[idx] + velX * falloff, -2.0, 2.0);
          vy[idx] = clamp(vy[idx] + velY * falloff, -2.0, 2.0);
          if (heatBoost > 0) {
            heat[idx] = Math.min(1, heat[idx] + heatBoost * falloff);
          }
          if (add > 0.14 && scrambleCd[idx] === 0) {
            glyphs[idx] = Math.floor(Math.random() * GLYPHS.length);
            scrambleCd[idx] = 5;
          }
        }
      }
    }

    function registerEdgeImpact(nx, ny, boost) {
      if (nx < 0) edgeGlow.left = Math.min(1, edgeGlow.left + boost);
      else if (nx > 0) edgeGlow.right = Math.min(1, edgeGlow.right + boost);
      if (ny < 0) edgeGlow.top = Math.min(1, edgeGlow.top + boost);
      else if (ny > 0) edgeGlow.bottom = Math.min(1, edgeGlow.bottom + boost);
    }

    function pourSegment(x0, y0, x1, y1, radiusCells, strength, heatBoost = 0) {
      const dx = x1 - x0;
      const dy = y1 - y0;
      const dist = Math.hypot(dx, dy);
      const steps = Math.max(1, Math.min(30, Math.ceil(dist / (CELL * 0.45))));
      const speedNorm = clamp(dist / 26, 0.35, 1.65);
      const dirX = dist > 0.5 ? (dx / dist) * speedNorm * 0.68 : 0;
      const dirY = dist > 0.5 ? (dy / dist) * speedNorm * 0.68 : 0;

      for (let s = 0; s <= steps; s++) {
        const t = s / steps;
        let px = x0 + dx * t;
        let py = y0 + dy * t;
        let curVx = dirX;
        let curVy = dirY;
        let curHeat = heatBoost;

        // If the stream touches the modal box, wrap/deflect along its exterior edge instead of disappearing behind it
        if (modalBox) {
          const out = pushOutsideBox(px, py, modalBox, 10);
          if (out.hit) {
            px = out.x;
            py = out.y;
            // Slide tangentially along the modal edge and light up that rim
            if (out.nx !== 0) {
              curVx = out.nx * 0.55;
              curVy = (dirY >= 0 ? 1 : -1) * Math.max(0.45, Math.abs(dirY) * 1.15);
            } else {
              curVy = out.ny * 0.55;
              curVx = (dirX >= 0 ? 1 : -1) * Math.max(0.45, Math.abs(dirX) * 1.15);
            }
            curHeat = Math.max(curHeat, 0.58);
            registerEdgeImpact(out.nx, out.ny, 0.14);
          }
        }

        seedBrush(
          px,
          py,
          radiusCells,
          strength / Math.pow(steps, 0.34),
          curVx,
          curVy,
          curHeat,
        );
      }
    }

    function triggerSplash(x, y) {
      seedBrush(x, y, 2.25, 0.95, 0, 0, 0.95);
      const count = 8;
      for (let i = 0; i < count; i++) {
        const angle = (Math.PI * 2 * i) / count + (Math.random() - 0.5) * 0.45;
        const speed = 2.6 + Math.random() * 3.2;
        splashes.push({
          x,
          y,
          vx: Math.cos(angle) * speed,
          vy: Math.sin(angle) * speed - 0.65,
          life: 1,
          decay: 0.04 + Math.random() * 0.022,
          radius: 1.15 + Math.random() * 0.75,
        });
      }
    }

    let lastPtrX = null;
    let lastPtrY = null;
    let lastMoveAt = 0;
    let pointerInsideModal = false;
    let smoothedVx = 3.2;
    let smoothedVy = 1.6;

    function onPointerMove(e) {
      const now = performance.now();
      const rawX = e.clientX;
      const rawY = e.clientY;

      const inside = Boolean(
        modalBox &&
        rawX > modalBox.left + 2 &&
        rawX < modalBox.right - 2 &&
        rawY > modalBox.top + 2 &&
        rawY < modalBox.bottom - 2,
      );
      pointerInsideModal = inside;

      if (inside) {
        // When user moves cursor inside the modal card, let the autonomous stream keep flowing smoothly outside
        lastPtrX = null;
        lastPtrY = null;
        return;
      }

      lastMoveAt = now;
      if (lastPtrX === null || Math.hypot(rawX - lastPtrX, rawY - lastPtrY) > 280) {
        seedBrush(rawX, rawY, 2.0, 0.78, 0, 0.16, 0);
      } else {
        const dx = rawX - lastPtrX;
        const dy = rawY - lastPtrY;
        const d = Math.hypot(dx, dy);
        if (d > 0.8) {
          smoothedVx = smoothedVx * 0.65 + (dx / d) * clamp(d * 0.45, 2.6, 5.4) * 0.35;
          smoothedVy = smoothedVy * 0.65 + (dy / d) * clamp(d * 0.45, 2.6, 5.4) * 0.35;
        }
        pourSegment(lastPtrX, lastPtrY, rawX, rawY, 2.05, 0.84, 0);
      }

      lastPtrX = rawX;
      lastPtrY = rawY;

      // Sync autonomous head continuously to cursor so handoff on pause/leave starts from THIS EXACT point & heading
      auto.x = rawX;
      auto.y = rawY;
      auto.prevX = rawX;
      auto.prevY = rawY;
      auto.vx = smoothedVx;
      auto.vy = smoothedVy;
      auto.angle = Math.atan2(smoothedVy, smoothedVx);
    }

    function onPointerDown(e) {
      if (e.target && typeof e.target.closest === 'function' && e.target.closest('.auth-shell')) {
        return;
      }
      lastMoveAt = performance.now();
      triggerSplash(e.clientX, e.clientY);
      auto.x = e.clientX;
      auto.y = e.clientY;
      auto.prevX = e.clientX;
      auto.prevY = e.clientY;
    }

    function onPointerOut(e) {
      // Immediately hand off to autonomous cruising from the exit point when mouse leaves the viewport
      if (!e.relatedTarget) {
        lastPtrX = null;
        lastPtrY = null;
        lastMoveAt = performance.now() - 240;
      }
    }

    function stepAutoStream(now) {
      // Smoothly take over ~180ms after mouse stops/leaves/enters modal — continues right from cursor's last spot!
      const idleMs = now - lastMoveAt;
      const shouldCruise = lastMoveAt === 0 || pointerInsideModal || idleMs > 180;
      if (!shouldCruise) return;

      const t = now * 0.001 + auto.wanderSeed;
      // Gentle organic liquid steering
      const steer = Math.sin(t * 0.85) * 0.032 + Math.cos(t * 1.42) * 0.022;
      let speed = Math.hypot(auto.vx, auto.vy);
      if (speed < 1.8) speed = 3.8;
      // Settle gradually to a graceful cruising speed (~4.1 px/frame)
      speed += (4.1 - speed) * 0.06;

      auto.angle = Math.atan2(auto.vy, auto.vx) + steer;
      let nvx = Math.cos(auto.angle) * speed;
      let nvy = Math.sin(auto.angle) * speed;

      // Soft viewport boundary steering (bounce gracefully inside margins)
      const pad = 42;
      if (auto.x < pad) nvx += (pad - auto.x) * 0.045;
      else if (auto.x > width - pad) nvx -= (auto.x - (width - pad)) * 0.045;
      if (auto.y < pad) nvy += (pad - auto.y) * 0.045;
      else if (auto.y > height - pad) nvy -= (auto.y - (height - pad)) * 0.045;

      // Smooth physical collision & tangential surfing around the login/register modal box!
      let hitModal = false;
      if (modalBox) {
        const halo = 26;
        const l = modalBox.left - halo;
        const r = modalBox.right + halo;
        const top = modalBox.top - halo;
        const bot = modalBox.bottom + halo;

        if (auto.x > l && auto.x < r && auto.y > top && auto.y < bot) {
          const out = pushOutsideBox(auto.x, auto.y, modalBox, halo);
          if (out.hit) {
            hitModal = true;
            // Repel away from wall and redirect tangentially along the card perimeter
            if (out.nx !== 0) {
              nvx = out.nx * Math.max(1.4, Math.abs(nvx) * 0.65);
              nvy += (nvy >= 0 ? 1 : -1) * 0.75;
            } else {
              nvy = out.ny * Math.max(1.4, Math.abs(nvy) * 0.65);
              nvx += (nvx >= 0 ? 1 : -1) * 0.75;
            }
            registerEdgeImpact(out.nx, out.ny, 0.24);
          }
        }
      }

      const nLen = Math.hypot(nvx, nvy) || 1;
      auto.vx = (nvx / nLen) * speed;
      auto.vy = (nvy / nLen) * speed;

      let nx = clamp(auto.x + auto.vx, 14, width - 14);
      let ny = clamp(auto.y + auto.vy, 14, height - 14);

      if (modalBox) {
        const clampedOut = pushOutsideBox(nx, ny, modalBox, 12);
        if (clampedOut.hit) {
          nx = clampedOut.x;
          ny = clampedOut.y;
          hitModal = true;
          registerEdgeImpact(clampedOut.nx, clampedOut.ny, 0.28);
        }
      }

      pourSegment(auto.prevX, auto.prevY, nx, ny, 1.85, 0.66, hitModal ? 0.65 : 0.1);
      auto.prevX = nx;
      auto.prevY = ny;
      auto.x = nx;
      auto.y = ny;
    }

    function stepFluid(now) {
      syncModalBox(now, false);
      stepAutoStream(now);

      // Advance click-splash droplets — with real physical ricochet off the modal card!
      for (let i = splashes.length - 1; i >= 0; i--) {
        const s = splashes[i];
        let nx = s.x + s.vx * 2.55;
        let ny = s.y + s.vy * 2.55;
        let impactBoost = 0.85 * s.life;

        if (modalBox) {
          const hit = pushOutsideBox(nx, ny, modalBox, 8);
          if (hit.hit) {
            nx = hit.x;
            ny = hit.y;
            if (hit.nx !== 0) {
              s.vx = hit.nx * Math.abs(s.vx) * 0.78;
              s.vy *= 1.08;
            } else {
              s.vy = hit.ny * Math.abs(s.vy) * 0.78;
              s.vx *= 1.08;
            }
            impactBoost = 1.0;
            registerEdgeImpact(hit.nx, hit.ny, 0.42 * s.life);
          }
        }

        pourSegment(s.x, s.y, nx, ny, s.radius * s.life + 0.75, 0.6 * s.life, impactBoost);
        s.x = nx;
        s.y = ny;
        s.vx *= 0.9;
        s.vy = s.vy * 0.9 + 0.2;
        s.life -= s.decay;
        if (s.life <= 0.08) splashes.splice(i, 1);
      }

      // Decay modal edge contact glow smoothly
      edgeGlow.left *= 0.92;
      edgeGlow.right *= 0.92;
      edgeGlow.top *= 0.92;
      edgeGlow.bottom *= 0.92;
      applyModalEdgeGlow();

      // Longer-tail semi-Lagrangian advection + solid-box deflection
      const decay = 0.971;
      const velDecay = 0.925;
      const heatDecay = 0.935;
      const gravity = 0.026;

      for (let row = 0; row < rows; row++) {
        const rowOff = row * cols;
        for (let col = 0; col < cols; col++) {
          const idx = rowOff + col;
          if (solid[idx]) {
            nextDensity[idx] = 0;
            nextVx[idx] = 0;
            nextVy[idx] = 0;
            nextHeat[idx] = 0;
            continue;
          }

          const d0 = density[idx];
          const bCol = clamp(col - vx[idx] * 0.4, 0, cols - 1.001);
          const bRow = clamp(row - (vy[idx] + gravity) * 0.4, 0, rows - 1.001);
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

          // Exclude solid cells from neighbor diffusion so liquid hugs & pools crisply along the modal border
          let nSum = 0;
          let nCnt = 0;
          let touchesWall = false;
          if (row > 0) {
            if (solid[idx - cols]) touchesWall = true;
            else { nSum += density[idx - cols]; nCnt++; }
          }
          if (row < rows - 1) {
            if (solid[idx + cols]) touchesWall = true;
            else { nSum += density[idx + cols]; nCnt++; }
          }
          if (col > 0) {
            if (solid[idx - 1]) touchesWall = true;
            else { nSum += density[idx - 1]; nCnt++; }
          }
          if (col < cols - 1) {
            if (solid[idx + 1]) touchesWall = true;
            else { nSum += density[idx + 1]; nCnt++; }
          }
          const neighborAvg = nCnt > 0 ? nSum / nCnt : 0;

          const blended = (advD * 0.78 + d0 * 0.14 + neighborAvg * 0.08) * decay;
          nextDensity[idx] = blended < 0.01 ? 0 : blended;

          let advVx =
            vx[i00] * (1 - fc) * (1 - fr) +
            vx[i10] * fc * (1 - fr) +
            vx[i01] * (1 - fc) * fr +
            vx[i11] * fc * fr;
          let advVy =
            vy[i00] * (1 - fc) * (1 - fr) +
            vy[i10] * fc * (1 - fr) +
            vy[i01] * (1 - fc) * fr +
            vy[i11] * fc * fr;

          // Deflect velocity smoothly along modal wall perimeter
          if (touchesWall) {
            if (col > 0 && solid[idx - 1] && advVx < 0) advVx = -advVx * 0.5;
            if (col < cols - 1 && solid[idx + 1] && advVx > 0) advVx = -advVx * 0.5;
            if (row > 0 && solid[idx - cols] && advVy < 0) advVy = -advVy * 0.5;
            if (row < rows - 1 && solid[idx + cols] && advVy > 0) advVy = -advVy * 0.5;
          }

          nextVx[idx] = Math.abs(advVx) < 0.004 ? 0 : advVx * velDecay;
          nextVy[idx] = Math.abs(advVy) < 0.004 ? 0 : advVy * velDecay;

          const advHeat =
            heat[i00] * (1 - fc) * (1 - fr) +
            heat[i10] * fc * (1 - fr) +
            heat[i01] * (1 - fc) * fr +
            heat[i11] * fc * fr;
          nextHeat[idx] = advHeat < 0.01 ? 0 : advHeat * heatDecay;

          if (scrambleCd[idx] > 0) scrambleCd[idx] -= 1;
          else if (blended > 0.56 && Math.random() < 0.085) {
            glyphs[idx] = Math.floor(Math.random() * GLYPHS.length);
            scrambleCd[idx] = 6;
          }
        }
      }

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
          if (solid[idx]) continue;
          const d = density[idx];
          if (d < 0.055) continue;

          const cx = offsetX + col * CELL + CELL * 0.5;
          const scale = 0.62 + 0.38 * clamp(d / 0.62, 0, 1);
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
              ? `rgba(49, 95, 222, ${(glyphAlpha * 0.84).toFixed(3)})`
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
      window.addEventListener('mouseout', onPointerOut, { passive: true });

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
      window.removeEventListener('mouseout', onPointerOut);
      if (modalEl) {
        modalEl.style.removeProperty('--auth-stream-shadow');
        modalEl.style.removeProperty('--auth-stream-border');
      }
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
