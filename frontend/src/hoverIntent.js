// Shared hover-intent timing, tooltip group warm-up, timer and safe-triangle logic.
// Pure JavaScript: no React or DOM dependency, safe to import directly from node:test.

export const HOVER_TIMING = Object.freeze({
  tooltipDelay: 500,
  tooltipGroupWindow: 400,
  hoverCardDelay: 700,
  hoverCardLeave: 300,
  previewDelay: 900,
  previewLeave: 400,
  menuSwitchDelay: 200,
});

/**
 * Keyboard focus must reveal a tooltip immediately: it never waits for the
 * 500ms hover delay or a warmed tooltip group. Touch/click keeps its own path.
 */
export function focusTooltipIntent() {
  return Object.freeze({
    source: 'focus',
    delayMs: 0,
    immediate: true,
    bypassGroupWarmup: true,
  });
}

/** Resolve the show delay for a hover-intent source (focus/click are instant). */
export function tooltipDelayForSource(source, hoverDelayMs = HOVER_TIMING.tooltipDelay) {
  if (source === 'focus' || source === 'click') return 0;
  const value = Number(hoverDelayMs);
  return Number.isFinite(value) ? Math.max(0, value) : 0;
}

/** True for Escape/Esc keydown events (also accepts keyboard-event-like objects). */
export function isEscapeKeyEvent(event) {
  if (!event) return false;
  return event.key === 'Escape' || event.key === 'Esc' || event.keyCode === 27;
}

const DEFAULT_GROUP = 'default';
const EPSILON = 1e-9;

function normalizeGroupId(groupId) {
  return groupId === undefined || groupId === null || groupId === '' ? DEFAULT_GROUP : String(groupId);
}

function normalizeOptions(options) {
  if (typeof options === 'function') return { now: options };
  return options && typeof options === 'object' ? options : {};
}

/**
 * Tracks tooltip groups so that a group pays the 500ms first-hover delay once,
 * then stays warm while a tooltip is visible and for 400ms after it closes.
 */
export class TooltipGroupRegistry {
  constructor(options = {}) {
    const config = normalizeOptions(options);
    const now = config.now || config.clock || Date.now;
    this._now = typeof now === 'function' ? now : () => Number(now);
    this._tooltipDelay = Number.isFinite(config.tooltipDelay) ? config.tooltipDelay : HOVER_TIMING.tooltipDelay;
    this._groupWindow = Number.isFinite(config.groupWindow)
      ? config.groupWindow
      : (Number.isFinite(config.tooltipGroupWindow) ? config.tooltipGroupWindow : HOVER_TIMING.tooltipGroupWindow);
    this._groups = new Map();
    this._listeners = new Set();
  }

  _prune(now = this._now()) {
    let removed = 0;
    for (const [groupId, state] of this._groups) {
      if (!state.shown && state.warmUntil !== null && state.warmUntil <= now) {
        this._groups.delete(groupId);
        removed += 1;
      }
    }
    return removed;
  }

  _notify() {
    if (!this._listeners.size) return;
    for (const listener of [...this._listeners]) {
      try {
        listener();
      } catch {
        // A broken subscriber must not break other groups.
      }
    }
  }

  /** Remove expired warm-window entries; returns the number of removed groups. */
  pruneExpired(now = this._now()) {
    return this._prune(now);
  }

  prune(now = this._now()) {
    return this.pruneExpired(now);
  }

  /** Current hover-enter delay (ms) for a group: 500ms cold, 0 while warm. */
  enterDelayFor(groupId = DEFAULT_GROUP) {
    return this.snapshotFor(groupId).delay;
  }

  /** Remaining warm-window time (ms); 0 while shown, cold or after expiry. */
  warmRemainingFor(groupId = DEFAULT_GROUP) {
    return this.snapshotFor(groupId).remaining;
  }

  /** Snapshot of delay/remaining state, pruning expired groups on the way. */
  snapshotFor(groupId = DEFAULT_GROUP) {
    const id = normalizeGroupId(groupId);
    const now = this._now();
    this._prune(now);
    const state = this._groups.get(id);
    if (!state) {
      return { delay: this._tooltipDelay, remaining: 0, shown: false, warm: false };
    }
    if (state.shown) {
      return { delay: 0, remaining: 0, shown: true, warm: true };
    }
    const remaining = state.warmUntil === null ? 0 : state.warmUntil - now;
    if (remaining > 0) {
      return { delay: 0, remaining, shown: false, warm: true };
    }
    this._groups.delete(id);
    return { delay: this._tooltipDelay, remaining: 0, shown: false, warm: false };
  }

  /** Mark a tooltip in this group as actually visible; group becomes warm. */
  markShown(groupId = DEFAULT_GROUP) {
    const id = normalizeGroupId(groupId);
    const now = this._now();
    this._prune(now);
    const previous = this._groups.get(id);
    if (previous && previous.shown) return;
    this._groups.set(id, {
      shown: true,
      shownAt: now,
      hiddenAt: null,
      warmUntil: null,
    });
    this._notify();
  }

  /** Mark the visible tooltip as closed; keep the group warm for 400ms. */
  markHidden(groupId = DEFAULT_GROUP) {
    const id = normalizeGroupId(groupId);
    const now = this._now();
    this._prune(now);
    const state = this._groups.get(id);
    if (!state || !state.shown) return;
    state.shown = false;
    state.hiddenAt = now;
    state.warmUntil = now + this._groupWindow;
    this._notify();
  }

  isShown(groupId = DEFAULT_GROUP) {
    const id = normalizeGroupId(groupId);
    this._prune(this._now());
    const state = this._groups.get(id);
    return Boolean(state && state.shown);
  }

  isWarm(groupId = DEFAULT_GROUP) {
    return this.snapshotFor(groupId).warm;
  }

  /** Subscribe to group state changes; returns an unsubscribe function. */
  subscribe(listener) {
    if (typeof listener !== 'function') return () => {};
    this._listeners.add(listener);
    return () => {
      this._listeners.delete(listener);
    };
  }

  reset() {
    const changed = this._groups.size > 0;
    this._groups.clear();
    if (changed) this._notify();
  }

  get size() {
    this._prune(this._now());
    return this._groups.size;
  }
}

export function createTooltipGroupRegistry(options) {
  return new TooltipGroupRegistry(options);
}

export const defaultTooltipGroupRegistry = new TooltipGroupRegistry();
export const tooltipGroupRegistry = defaultTooltipGroupRegistry;

// ---------------------------------------------------------------------------
// Hover timers
// ---------------------------------------------------------------------------

/**
 * One cancellable timer slot. Repeated schedule() calls replace the old timer;
 * cancel()/dispose() prevents the callback from running; callbacks run once.
 */
export function createHoverTimer(timers = {}) {
  const setTimer = timers.setTimer || timers.setTimeout || ((fn, ms) => setTimeout(fn, ms));
  const clearTimer = timers.clearTimer || timers.clearTimeout || ((id) => clearTimeout(id));
  let handle = null;
  let pending = false;
  let generation = 0;

  const cancel = () => {
    generation += 1;
    pending = false;
    if (handle !== null) {
      const current = handle;
      handle = null;
      clearTimer(current);
    }
  };

  const schedule = (delay, callback) => {
    cancel();
    if (typeof callback !== 'function') return;
    const numericDelay = Number(delay);
    const ms = Number.isFinite(numericDelay) ? Math.max(0, numericDelay) : 0;
    const token = generation;
    pending = true;
    const id = setTimer(() => {
      if (!pending || token !== generation) return;
      pending = false;
      handle = null;
      callback();
    }, ms);
    if (pending && token === generation) {
      handle = id;
    }
  };

  const isPending = () => pending;

  return {
    schedule,
    cancel,
    dispose: cancel,
    isPending,
    get pending() {
      return pending;
    },
  };
}

// ---------------------------------------------------------------------------
// Safe triangle geometry
// ---------------------------------------------------------------------------

function toFinite(value) {
  if (value === null || value === undefined || value === '') return null;
  const number = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(number) ? number : null;
}

function toPoint(value) {
  if (!value) return null;
  if (Array.isArray(value)) {
    const x = toFinite(value[0]);
    const y = toFinite(value[1]);
    return x === null || y === null ? null : { x, y };
  }
  const x = toFinite(value.x);
  const y = toFinite(value.y);
  return x === null || y === null ? null : { x, y };
}

function isPointLike(value) {
  return toPoint(value) !== null;
}

function cross(a, b, c) {
  return (b.x - a.x) * (c.y - a.y) - (b.y - a.y) * (c.x - a.x);
}

function rectFromBounds(left, top, right, bottom) {
  const minX = Math.min(left, right);
  const maxX = Math.max(left, right);
  const minY = Math.min(top, bottom);
  const maxY = Math.max(top, bottom);
  return {
    left: minX,
    top: minY,
    right: maxX,
    bottom: maxY,
    width: maxX - minX,
    height: maxY - minY,
  };
}

function normalizeRect(input) {
  if (!input || typeof input !== 'object' || Array.isArray(input)) return null;
  let left = toFinite(input.left);
  let top = toFinite(input.top);
  let right = toFinite(input.right);
  let bottom = toFinite(input.bottom);
  const x = toFinite(input.x);
  const y = toFinite(input.y);
  const width = toFinite(input.width);
  const height = toFinite(input.height);
  if (left === null && right === null && x !== null) {
    left = x;
    if (width !== null) right = x + width;
  } else if (left === null && right !== null && width !== null) {
    left = right - width;
  } else if (right === null && left !== null && width !== null) {
    right = left + width;
  }
  if (top === null && bottom === null && y !== null) {
    top = y;
    if (height !== null) bottom = y + height;
  } else if (top === null && bottom !== null && height !== null) {
    top = bottom - height;
  } else if (bottom === null && top !== null && height !== null) {
    bottom = top + height;
  }
  if (left === null || top === null || right === null || bottom === null) return null;
  return rectFromBounds(left, top, right, bottom);
}

function resolveTargetShape(target, secondCorner) {
  if (secondCorner !== undefined) {
    const a = toPoint(target);
    const b = toPoint(secondCorner);
    if (a && b) {
      return {
        corners: [a, b],
        rect: rectFromBounds(a.x, a.y, b.x, b.y),
      };
    }
    return null;
  }
  if (Array.isArray(target)) {
    if (target.length === 2 && isPointLike(target[0]) && isPointLike(target[1])) {
      const a = toPoint(target[0]);
      const b = toPoint(target[1]);
      return {
        corners: [a, b],
        rect: rectFromBounds(a.x, a.y, b.x, b.y),
      };
    }
    if (target.length === 4 && target.every((value) => toFinite(value) !== null)) {
      const rect = rectFromBounds(
        toFinite(target[0]),
        toFinite(target[1]),
        toFinite(target[2]),
        toFinite(target[3]),
      );
      return { corners: null, rect };
    }
  }
  if (target && typeof target === 'object' && target.a != null && target.b != null) {
    const a = toPoint(target.a);
    const b = toPoint(target.b);
    if (a && b) {
      return {
        corners: [a, b],
        rect: rectFromBounds(a.x, a.y, b.x, b.y),
      };
    }
  }
  const rect = normalizeRect(target);
  return rect ? { corners: null, rect } : null;
}

function pointInRect(point, rect) {
  return point.x >= rect.left - EPSILON
    && point.x <= rect.right + EPSILON
    && point.y >= rect.top - EPSILON
    && point.y <= rect.bottom + EPSILON;
}

function pointOnSegment(point, a, b) {
  if (Math.abs(cross(a, b, point)) > EPSILON) return false;
  const minX = Math.min(a.x, b.x) - EPSILON;
  const maxX = Math.max(a.x, b.x) + EPSILON;
  const minY = Math.min(a.y, b.y) - EPSILON;
  const maxY = Math.max(a.y, b.y) + EPSILON;
  return point.x >= minX && point.x <= maxX && point.y >= minY && point.y <= maxY;
}

/** Boundary-inclusive triangle test (vertices may be {x,y} or [x,y]). */
export function pointInTriangle(point, a, b, c) {
  const p = toPoint(point);
  const va = toPoint(a);
  const vb = toPoint(b);
  const vc = toPoint(c);
  if (!p || !va || !vb || !vc) return false;
  const area = cross(va, vb, vc);
  if (Math.abs(area) <= EPSILON) {
    return pointOnSegment(p, va, vb) || pointOnSegment(p, vb, vc) || pointOnSegment(p, vc, va);
  }
  const d1 = cross(va, vb, p);
  const d2 = cross(vb, vc, p);
  const d3 = cross(vc, va, p);
  const hasNegative = d1 < -EPSILON || d2 < -EPSILON || d3 < -EPSILON;
  const hasPositive = d1 > EPSILON || d2 > EPSILON || d3 > EPSILON;
  return !(hasNegative && hasPositive);
}

function nearestPointOnRect(point, rect) {
  return {
    x: Math.min(Math.max(point.x, rect.left), rect.right),
    y: Math.min(Math.max(point.y, rect.top), rect.bottom),
  };
}

function selectSafeTriangleCorners(origin, rect) {
  const insideX = origin.x >= rect.left && origin.x <= rect.right;
  const insideY = origin.y >= rect.top && origin.y <= rect.bottom;
  if (insideX && insideY) {
    return [
      { x: rect.left, y: rect.top },
      { x: rect.right, y: rect.bottom },
    ];
  }
  if (!insideX && !insideY) {
    const gapX = origin.x < rect.left ? rect.left - origin.x : origin.x - rect.right;
    const gapY = origin.y < rect.top ? rect.top - origin.y : origin.y - rect.bottom;
    if (gapX >= gapY) {
      return origin.x < rect.left
        ? [{ x: rect.left, y: rect.top }, { x: rect.left, y: rect.bottom }]
        : [{ x: rect.right, y: rect.top }, { x: rect.right, y: rect.bottom }];
    }
    return origin.y < rect.top
      ? [{ x: rect.left, y: rect.top }, { x: rect.right, y: rect.top }]
      : [{ x: rect.left, y: rect.bottom }, { x: rect.right, y: rect.bottom }];
  }
  if (!insideX) {
    return origin.x < rect.left
      ? [{ x: rect.left, y: rect.top }, { x: rect.left, y: rect.bottom }]
      : [{ x: rect.right, y: rect.top }, { x: rect.right, y: rect.bottom }];
  }
  return origin.y < rect.top
    ? [{ x: rect.left, y: rect.top }, { x: rect.right, y: rect.top }]
    : [{ x: rect.left, y: rect.bottom }, { x: rect.right, y: rect.bottom }];
}

/** Two corners of the submenu edge facing origin (used to build the safe triangle). */
export function safeTriangleCorners(originPoint, submenu, secondCorner) {
  const origin = toPoint(originPoint);
  if (!origin) return null;
  const shape = resolveTargetShape(submenu, secondCorner);
  if (!shape) return null;
  if (shape.corners) return shape.corners.map((corner) => ({ ...corner }));
  return selectSafeTriangleCorners(origin, shape.rect);
}

/**
 * True when pointer moved from prevPoint to currentPoint diagonally toward the
 * submenu, staying inside the safe triangle formed by prevPoint and the near
 * two corners of the submenu. Accepts a rect (DOMRect/getBoundingClientRect
 * shape or {left,top,right,bottom}) or two corner points ([a,b] or a,b args).
 */
export function isMovingTowardSubmenu(prevPoint, currentPoint, submenu, secondCorner) {
  const prev = toPoint(prevPoint);
  const current = toPoint(currentPoint);
  if (!prev || !current) return false;
  const dx = current.x - prev.x;
  const dy = current.y - prev.y;
  if (Math.abs(dx) <= EPSILON && Math.abs(dy) <= EPSILON) return false;
  const shape = resolveTargetShape(submenu, secondCorner);
  if (!shape) return false;
  const { rect } = shape;
  const currentInRect = pointInRect(current, rect);
  if (!shape.corners) {
    const prevInRect = pointInRect(prev, rect);
    if (currentInRect) return true;
    if (prevInRect) return false;
  } else if (currentInRect) {
    return true;
  }
  const corners = shape.corners || selectSafeTriangleCorners(prev, rect);
  if (!pointInTriangle(current, prev, corners[0], corners[1])) return false;
  let target;
  if (shape.corners) {
    target = {
      x: (corners[0].x + corners[1].x) / 2,
      y: (corners[0].y + corners[1].y) / 2,
    };
  } else {
    target = nearestPointOnRect(prev, rect);
  }
  const tx = target.x - prev.x;
  const ty = target.y - prev.y;
  if (Math.abs(tx) <= EPSILON && Math.abs(ty) <= EPSILON) return false;
  return dx * tx + dy * ty > 0;
}

/**
 * Menu switch decision: true means wait HOVER_TIMING.menuSwitchDelay (200ms)
 * because the pointer is moving through the safe triangle toward the submenu;
 * false means switch/close immediately.
 */
export function shouldDelayMenuSwitch(prevPoint, currentPoint, submenu, secondCorner) {
  return isMovingTowardSubmenu(prevPoint, currentPoint, submenu, secondCorner);
}

/** Convenience helper returning the actual delay (ms): 200 or 0. */
export function menuSwitchDelayFor(prevPoint, currentPoint, submenu, secondCorner) {
  return shouldDelayMenuSwitch(prevPoint, currentPoint, submenu, secondCorner)
    ? HOVER_TIMING.menuSwitchDelay
    : 0;
}
