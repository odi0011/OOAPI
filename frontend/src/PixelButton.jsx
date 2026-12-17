import React, { useCallback, useEffect, useRef, useState } from 'react';

const CELL = 5;
const PIXEL = 4;
const HALF = PIXEL / 2;
const DECAY_MS = 420;
const RIPPLE_MS = 820;
const RIPPLE_BAND = 22;
const RIPPLE_RATE = 0.24;
const MAX_ALPHA = 0.38;

function baseLevel() {
  const value = Math.random();
  return value < 0.55 ? 0.03 : value < 0.82 ? 0.06 : value < 0.95 ? 0.09 : 0.13;
}

function sparkLevel() {
  const value = Math.random();
  return value < 0.4 ? 0.1 : value < 0.72 ? 0.16 : value < 0.92 ? 0.23 : 0.3;
}

function useReducedMotion() {
  const [reduced, setReduced] = useState(() => (
    typeof window !== 'undefined' && Boolean(window.matchMedia?.('(prefers-reduced-motion: reduce)').matches)
  ));
  useEffect(() => {
    const query = window.matchMedia?.('(prefers-reduced-motion: reduce)');
    if (!query) return undefined;
    const update = () => setReduced(query.matches);
    update();
    query.addEventListener?.('change', update);
    return () => query.removeEventListener?.('change', update);
  }, []);
  return reduced;
}

function useSwap(value, duration) {
  const [swap, setSwap] = useState({ current: value, prev: null });
  if (swap.current !== value) setSwap({ current: value, prev: swap.current });
  useEffect(() => {
    if (swap.prev == null) return undefined;
    const timer = setTimeout(() => setSwap((current) => ({ ...current, prev: null })), duration);
    return () => clearTimeout(timer);
  }, [swap.prev, duration]);
  return swap;
}

const iconProps = { width: 24, height: 24, fill: 'none', viewBox: '0 0 24 24', 'aria-hidden': 'true' };

function SparkleIcon() {
  return <svg {...iconProps}>
    <path stroke="currentColor" strokeLinecap="round" strokeLinejoin="round" strokeWidth="2"
      d="m6.054 8.38 5.756-4.513c1.638-1.284 2.457-1.926 3.018-1.863.485.055.912.366 1.136.828.26.533-.003 1.58-.53 3.673l-.44 1.753c-.211.838-.316 1.257-.244 1.62.064.32.221.611.45.83.259.249.652.361 1.438.585l.51.146c1.512.432 2.268.648 2.57 1.087.264.382.348.872.23 1.328-.137.526-.772 1.014-2.041 1.99l-5.652 4.342c-1.628 1.25-2.442 1.876-3 1.81a1.46 1.46 0 0 1-1.129-.831c-.257-.532.003-1.565.522-3.63l.394-1.568c.211-.838.316-1.257.244-1.621a1.6 1.6 0 0 0-.45-.83c-.259-.248-.652-.36-1.438-.585l-.568-.162c-1.496-.427-2.244-.64-2.546-1.077a1.63 1.63 0 0 1-.234-1.322c.132-.524.756-1.013 2.004-1.99Z" />
  </svg>;
}

function TerminalIcon() {
  return <svg {...iconProps}>
    <path stroke="currentColor" strokeLinecap="round" strokeLinejoin="round" strokeWidth="2"
      d="m7 12 2-2-2-2m5 4h3M3 11c0-2.8 0-4.2.545-5.27A5 5 0 0 1 5.73 3.545C6.8 3 8.2 3 11 3h2c2.8 0 4.2 0 5.27.545a5 5 0 0 1 2.185 2.185C21 6.8 21 8.2 21 11v2c0 2.8 0 4.2-.545 5.27a5 5 0 0 1-2.185 2.185C17.2 21 15.8 21 13 21h-2c-2.8 0-4.2 0-5.27-.545a5 5 0 0 1-2.185-2.185C3 17.2 3 15.8 3 13z" />
  </svg>;
}

function CheckIcon() {
  return <svg {...iconProps}>
    <path stroke="currentColor" strokeLinecap="round" strokeWidth="2" d="m5.5 12.5 4.517 5.225.4-.701a28.6 28.6 0 0 1 8.7-9.42L20 7" />
  </svg>;
}

function LoaderIcon() {
  return <svg {...iconProps}>
    <path stroke="currentColor" strokeLinecap="round" strokeWidth="2" d="M21 12a9 9 0 1 1-6.219-8.56" />
  </svg>;
}

function PhaseIcon({ phase, reduced }) {
  if (phase === 'generating') {
    return <span className={`pixel-btn-spinner${reduced ? ' is-reduced' : ''}`}><LoaderIcon /></span>;
  }
  if (phase === 'copied') return <CheckIcon />;
  if (phase === 'ready') return <TerminalIcon />;
  return <SparkleIcon />;
}

export default function PixelPromptButton({
  label = '创建 API Key',
  busyLabel = '正在准备…',
  successLabel = '已创建 API Key',
  readyLabel = '再次创建',
  busyStatus = '正在准备创建 API Key',
  successStatus = 'API Key 已创建',
  duration = 1.8,
  color = '#2b5cfd',
  glowRadius = 72,
  sparkRate = 0.16,
  onAction,
  disabled = false,
  className = '',
}) {
  const reduced = useReducedMotion();
  const [phase, setPhase] = useState('idle');
  const [burst, setBurst] = useState(0);
  const timers = useRef([]);
  const buttonRef = useRef(null);
  const canvasRef = useRef(null);
  const stateRef = useRef({ cells: [], width: 0, height: 0, pointer: null, hovering: false, ripples: [], awake: false });
  const propsRef = useRef({ busy: false, reduced, glowRadius, sparkRate });
  const busy = phase === 'generating';
  propsRef.current = { busy, reduced, glowRadius, sparkRate };

  const draw = useCallback(() => {
    const canvas = canvasRef.current;
    const context = canvas?.getContext('2d');
    if (!canvas || !context) return;
    const state = stateRef.current;
    const { reduced: reduce, glowRadius: radius } = propsRef.current;
    context.clearRect(0, 0, state.width, state.height);
    const pointer = reduce && state.hovering ? state.pointer : null;
    for (const cell of state.cells) {
      let alpha = cell.base + cell.lit;
      if (pointer) {
        const distance = Math.hypot(cell.x + HALF - pointer.x, cell.y + HALF - pointer.y);
        if (cell.gate < (1 - distance / radius) * 0.55) alpha += cell.level;
      }
      context.fillStyle = `rgba(255,255,255,${Math.min(alpha, MAX_ALPHA).toFixed(3)})`;
      context.fillRect(cell.x, cell.y, PIXEL, PIXEL);
    }
  }, []);

  useEffect(() => {
    const button = buttonRef.current;
    const canvas = canvasRef.current;
    const context = canvas?.getContext('2d');
    if (!button || !canvas || !context) return undefined;
    const state = stateRef.current;
    const setup = () => {
      const width = button.offsetWidth;
      const height = button.offsetHeight;
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      state.width = width;
      state.height = height;
      canvas.width = Math.round(width * dpr);
      canvas.height = Math.round(height * dpr);
      context.setTransform(dpr, 0, 0, dpr, 0, 0);
      const columns = Math.ceil(width / CELL);
      const rows = Math.ceil(height / CELL);
      const offsetX = (width - columns * CELL) / 2;
      const offsetY = (height - rows * CELL) / 2;
      state.cells = [];
      for (let row = 0; row < rows; row += 1) {
        for (let column = 0; column < columns; column += 1) {
          state.cells.push({
            x: offsetX + column * CELL,
            y: offsetY + row * CELL,
            base: baseLevel(),
            lit: 0,
            gate: Math.random(),
            level: sparkLevel(),
          });
        }
      }
      draw();
    };
    setup();
    const observer = new ResizeObserver(setup);
    observer.observe(button);
    return () => observer.disconnect();
  }, [draw]);

  useEffect(() => { stateRef.current.awake = true; }, [busy, reduced]);

  const addRipple = useCallback((point, strength) => {
    const state = stateRef.current;
    if (propsRef.current.reduced) return;
    state.ripples = [...state.ripples.slice(-5), { ...point, t0: performance.now(), strength }];
    state.awake = true;
  }, []);

  useEffect(() => {
    if (!burst) return;
    addRipple({ x: stateRef.current.width / 2, y: stateRef.current.height / 2 }, 1);
  }, [burst, addRipple]);

  useEffect(() => {
    let frame;
    let last = null;
    const tick = (now) => {
      frame = requestAnimationFrame(tick);
      const state = stateRef.current;
      if (!state.awake) { last = now; return; }
      const { busy: isBusy, reduced: reduce, glowRadius: radius, sparkRate: rate } = propsRef.current;
      if (reduce) {
        state.ripples = [];
        for (const cell of state.cells) cell.lit = 0;
        draw();
        state.awake = false;
        last = now;
        return;
      }
      const time = performance.now();
      const delta = Math.min(48, last == null ? 16.67 : now - last);
      last = now;
      const scale = delta / 16.67;
      const decay = Math.exp(-delta / DECAY_MS);
      state.ripples = state.ripples.filter((ripple) => time - ripple.t0 < RIPPLE_MS);
      const maxRadius = Math.hypot(state.width, state.height) * 0.9;
      let active = false;
      for (const cell of state.cells) {
        cell.lit *= decay;
        if (cell.lit < 0.004) cell.lit = 0;
        const centerX = cell.x + HALF;
        const centerY = cell.y + HALF;
        const light = (multiplier) => {
          cell.level = sparkLevel();
          cell.lit = Math.max(cell.lit, cell.level * multiplier);
        };
        if (state.hovering && state.pointer) {
          const proximity = 1 - Math.hypot(centerX - state.pointer.x, centerY - state.pointer.y) / radius;
          if (proximity > 0 && Math.random() < (proximity ** 1.5) * rate * scale) light(0.55 + 0.45 * proximity);
        }
        for (const ripple of state.ripples) {
          const progress = (time - ripple.t0) / RIPPLE_MS;
          if (Math.abs(Math.hypot(centerX - ripple.x, centerY - ripple.y) - progress * maxRadius) < RIPPLE_BAND / 2
            && Math.random() < RIPPLE_RATE * ripple.strength * scale) {
            light(1 - progress * 0.6);
          }
        }
        if (isBusy && Math.random() < 0.004 * scale) light(0.7);
        if (cell.lit > 0) active = true;
      }
      draw();
      state.awake = active || state.hovering || state.ripples.length > 0 || isBusy;
    };
    frame = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(frame);
  }, [draw]);

  const pointFromEvent = (event) => {
    const element = buttonRef.current;
    const rect = element.getBoundingClientRect();
    const ratio = rect.width ? element.offsetWidth / rect.width : 1;
    return { x: (event.clientX - rect.left) * ratio, y: (event.clientY - rect.top) * ratio };
  };

  useEffect(() => () => { timers.current.forEach(clearTimeout); }, []);

  const runAction = async (source) => {
    try {
      const result = await onAction?.();
      if (result === 'cancel') {
        setPhase(source);
        return;
      }
      setPhase('copied');
      setBurst((value) => value + 1);
      timers.current.push(setTimeout(() => setPhase('ready'), 2000));
    } catch {
      setPhase(source);
    }
  };

  const handleClick = (event) => {
    if (event.detail === 0) addRipple({ x: stateRef.current.width / 2, y: stateRef.current.height / 2 }, 1);
    if (disabled || phase === 'generating') return;
    timers.current.forEach(clearTimeout);
    timers.current = [];
    if (phase === 'idle') {
      setPhase('generating');
      timers.current.push(setTimeout(() => { void runAction('idle'); }, duration * 1000));
    } else {
      void runAction('ready');
    }
  };

  const handlePointerEnter = (event) => {
    if (disabled) return;
    const state = stateRef.current;
    state.pointer = pointFromEvent(event);
    state.hovering = true;
    state.awake = true;
    if (event.pointerType === 'mouse') addRipple(state.pointer, 0.6);
  };

  const handlePointerMove = (event) => {
    if (disabled) return;
    const state = stateRef.current;
    state.pointer = pointFromEvent(event);
    state.awake = true;
  };

  const handlePointerLeave = () => {
    if (disabled) return;
    const state = stateRef.current;
    state.hovering = false;
    state.awake = true;
  };

  const handlePointerDown = (event) => {
    if (disabled) return;
    addRipple(pointFromEvent(event), 1);
  };

  const text = phase === 'generating' ? busyLabel : phase === 'copied' ? successLabel : phase === 'ready' ? readyLabel : label;
  const status = phase === 'generating' ? busyStatus : phase === 'copied' ? successStatus : '';
  const textSwap = useSwap(text, 280);
  const iconSwap = useSwap(phase, 380);
  const dark = `color-mix(in oklab, ${color}, black 55%)`;
  const rim = `color-mix(in oklab, ${color}, black 32%)`;
  const alpha = (value, percent) => `color-mix(in oklab, ${value} ${percent}%, transparent)`;
  const style = {
    backgroundColor: color,
    boxShadow: [
      'inset 0 1px 0 0 rgb(255 255 255 / 0.35)',
      `inset 0 -1px 0 0 ${alpha(dark, 35)}`,
      `0 0 0 1px ${rim}`,
      `0 6px 16px -6px ${alpha(color, 55)}`,
      `0 1px 2px ${alpha(rim, 30)}`,
    ].join(', '),
    textShadow: `0 1px 1px ${alpha(dark, 35)}`,
    '--pixel-focus': alpha(color, 40),
  };

  return <>
    <button ref={buttonRef} type="button" aria-busy={busy} aria-disabled={busy} disabled={disabled}
      className={`pixel-prompt-btn${className ? ` ${className}` : ''}`} style={style}
      onClick={handleClick} onPointerEnter={handlePointerEnter} onPointerMove={handlePointerMove}
      onPointerLeave={handlePointerLeave} onPointerDown={handlePointerDown}>
      <canvas ref={canvasRef} aria-hidden="true" className="pixel-btn-canvas" />
      <span aria-hidden="true" className="pixel-btn-glow"
        style={{ background: `linear-gradient(180deg, rgb(255 255 255 / 0.12), transparent 45%, ${alpha(dark, 18)})` }} />
      <span className="pixel-btn-label-wrap">
        {textSwap.prev != null && !reduced && <span key={`out-${textSwap.prev}`} aria-hidden="true"
          className="pixel-btn-label pixel-btn-label-exit">{textSwap.prev}</span>}
        <span key={`in-${textSwap.current}`}
          className={`pixel-btn-label${textSwap.prev != null && !reduced ? ' pixel-btn-label-enter' : ''}`}>
          {textSwap.current}
        </span>
      </span>
      <span className="pixel-btn-icon-wrap">
        {iconSwap.prev != null && !reduced && <span key={`out-${iconSwap.prev}`} aria-hidden="true"
          className="pixel-btn-icon pixel-btn-icon-exit"><PhaseIcon phase={iconSwap.prev} reduced={reduced} /></span>}
        <span key={`in-${iconSwap.current}`} aria-hidden="true"
          className={`pixel-btn-icon${iconSwap.prev != null && !reduced ? ' pixel-btn-icon-enter' : ''}`}>
          <PhaseIcon phase={iconSwap.current} reduced={reduced} />
        </span>
      </span>
    </button>
    <span role="status" aria-live="polite" className="sr-only">{status}</span>
  </>;
}
