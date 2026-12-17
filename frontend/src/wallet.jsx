import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { fmtOD } from './shared';

export function AnimatedNumber({ value, formatter = fmtOD, duration = 650 }) {
  const target = Number.isFinite(Number(value)) ? Number(value) : 0;
  const [shown, setShown] = useState(target);
  const shownRef = useRef(target);
  shownRef.current = shown;

  useEffect(() => {
    const reduce = typeof window !== 'undefined' && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    const from = shownRef.current;
    if (reduce || duration <= 0 || Math.abs(target - from) < 1e-9) {
      setShown(target);
      return undefined;
    }
    let frame;
    const started = performance.now();
    const tick = (now) => {
      const progress = Math.min(1, (now - started) / duration);
      const eased = 1 - (1 - progress) ** 3;
      setShown(progress < 1 ? from + (target - from) * eased : target);
      if (progress < 1) frame = requestAnimationFrame(tick);
    };
    frame = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(frame);
  }, [target, duration]);

  return formatter(shown);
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

const ROLL_STAGGER = 18;
const ROLL_DURATION = 560;

function rollCells(text, prevText, direction, seq) {
  const chars = [...text];
  const prevChars = prevText == null ? [] : [...prevText];
  return chars.map((char, index) => {
    const fromRight = chars.length - 1 - index;
    const prevIndex = prevChars.length - 1 - fromRight;
    const prevChar = prevIndex >= 0 ? prevChars[prevIndex] : null;
    const changed = prevText != null && prevChar !== char;
    return {
      pos: fromRight,
      char,
      prev: changed ? prevChar : null,
      direction,
      seq: changed ? seq : 0,
      delay: Math.min(fromRight, 7) * ROLL_STAGGER,
      digit: char >= '0' && char <= '9',
    };
  });
}

export function RollingNumber({ value, formatter = fmtOD, className = '', duration = ROLL_DURATION }) {
  const reduced = useReducedMotion();
  const numeric = Number.isFinite(Number(value)) ? Number(value) : 0;
  const text = formatter(numeric);
  const [cells, setCells] = useState(() => rollCells(text, null, 'up', 0));
  const last = useRef({ text, value: numeric, seq: 0 });

  useLayoutEffect(() => {
    const previous = last.current;
    if (previous.text === text) {
      previous.value = numeric;
      return undefined;
    }
    const seq = previous.seq + 1;
    const direction = numeric >= previous.value ? 'up' : 'down';
    last.current = { text, value: numeric, seq };
    setCells(rollCells(text, previous.text, direction, seq));
    if (reduced) return undefined;
    const timer = setTimeout(() => {
      setCells((current) => current.map((cell) => (cell.prev != null ? { ...cell, prev: null } : cell)));
    }, duration + 320);
    return () => clearTimeout(timer);
  }, [text, numeric, reduced, duration]);

  useEffect(() => {
    if (!reduced) return;
    setCells((current) => (current.some((cell) => cell.prev != null)
      ? current.map((cell) => ({ ...cell, prev: null })) : current));
  }, [reduced]);

  const rootClass = `rolling-number${className ? ` ${className}` : ''}`;
  if (reduced) return <span className={rootClass}>{text}</span>;

  return <>
    <span className={rootClass} aria-hidden="true">
      {cells.map((cell) => (
        <span key={cell.pos} className={`roll-cell${cell.digit ? ' is-digit' : ' is-punct'}`}
          style={{ '--roll-delay': `${cell.delay}ms`, '--roll-duration': `${duration}ms` }}>
          {cell.prev != null && (
            <span key={`old-${cell.seq}`} className={`roll-char roll-old roll-${cell.direction}`}>{cell.prev || ' '}</span>
          )}
          <span key={`new-${cell.seq}`}
            className={`roll-char roll-new${cell.prev != null ? ` roll-${cell.direction}` : ''}`}>{cell.char}</span>
        </span>
      ))}
    </span>
    <span className="sr-only">{text}</span>
  </>;
}

function socketUrl() {
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${protocol}//${window.location.host}/api/ws/wallet`;
}

export function useWalletLive(userId, onBalance, onExpired) {
  const [state, setState] = useState({ connected: false, totals: null });
  const balanceRef = useRef(onBalance);
  const expiredRef = useRef(onExpired);
  balanceRef.current = onBalance;
  expiredRef.current = onExpired;

  useEffect(() => {
    if (!userId) {
      setState({ connected: false, totals: null });
      return undefined;
    }
    let socket;
    let retry;
    let attempt = 0;
    let disposed = false;

    const connect = () => {
      if (disposed || document.hidden || (socket && socket.readyState < 2)) return;
      try {
        socket = new WebSocket(socketUrl());
      } catch {
        return schedule();
      }
      socket.onopen = () => {
        attempt = 0;
        setState((prev) => ({ ...prev, connected: true }));
      };
      socket.onmessage = (event) => {
        let message;
        try { message = JSON.parse(event.data); } catch { return; }
        if (message.type !== 'wallet') return;
        setState({ connected: true, totals: message });
        balanceRef.current?.(message.balance_od);
      };
      socket.onerror = () => { try { socket.close(); } catch { /* ignore */ } };
      socket.onclose = (event) => {
        setState((prev) => ({ ...prev, connected: false }));
        if (event.code === 4401) {
          expiredRef.current?.();
          return;
        }
        schedule();
      };
    };

    const schedule = () => {
      if (disposed || document.hidden) return;
      const delay = Math.min(12000, 700 * 2 ** attempt) + Math.random() * 450;
      attempt = Math.min(attempt + 1, 5);
      clearTimeout(retry);
      retry = setTimeout(connect, delay);
    };

    const visibility = () => {
      if (document.hidden) {
        clearTimeout(retry);
        if (socket && socket.readyState < 2) socket.close();
      } else if (!socket || socket.readyState >= 2) {
        attempt = 0;
        connect();
      }
    };

    connect();
    document.addEventListener('visibilitychange', visibility);
    return () => {
      disposed = true;
      clearTimeout(retry);
      document.removeEventListener('visibilitychange', visibility);
      if (socket) {
        socket.onclose = null;
        socket.onerror = null;
        socket.close();
      }
    };
  }, [userId]);

  return state;
}
