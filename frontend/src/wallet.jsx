import { updateActivity } from './TestLine';
import { useEffect, useRef, useState } from 'react';
import { fmtOD } from './shared';

let watching = false;
export function watchGroups(value) {
  watching = value;
  window.dispatchEvent(new Event('odai-group-watch'));
}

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

    const syncGroups = () => {
      if (socket?.readyState === 1) socket.send(watching ? 'groups:on' : 'groups:off');
    };
    window.addEventListener('odai-group-watch',syncGroups);
    const connect = () => {
      if (disposed || document.hidden || (socket && socket.readyState < 2)) return;
      try {
        socket = new WebSocket(socketUrl());
      } catch {
        return schedule();
      }
      socket.onopen = () => {
        if (watching) syncGroups();
        attempt = 0;
        setState((prev) => ({ ...prev, connected: true }));
      };
      socket.onmessage = (event) => {
        let message;
        try { message = JSON.parse(event.data); } catch { return; }
        if (message.type === 'activity') return updateActivity(message.rows, message.summary);
        if (message.type !== 'wallet') return;
        setState({ connected: true, totals: message });
        balanceRef.current?.(message.balance_od);
      };
      socket.onerror = () => { try { socket.close(); } catch { /* ignore */ } };
      socket.onclose = (event) => {
        updateActivity({}, null);
        setState((prev) => ({ ...prev, connected: false }));
        if (event.code === 4401) {
          if (!disposed) expiredRef.current?.();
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
      window.removeEventListener('odai-group-watch',syncGroups);
      updateActivity({}, null);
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
