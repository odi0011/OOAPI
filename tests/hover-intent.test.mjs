import assert from 'node:assert/strict';
import test from 'node:test';
import {
  HOVER_TIMING,
  TooltipGroupRegistry,
  createTooltipGroupRegistry,
  defaultTooltipGroupRegistry,
  createHoverTimer,
  pointInTriangle,
  safeTriangleCorners,
  isMovingTowardSubmenu,
  shouldDelayMenuSwitch,
  menuSwitchDelayFor,
} from '../frontend/src/hoverIntent.js';

test('HOVER_TIMING exposes the agreed centralized timings', () => {
  assert.deepEqual(HOVER_TIMING, {
    tooltipDelay: 500,
    tooltipGroupWindow: 400,
    hoverCardDelay: 700,
    hoverCardLeave: 300,
    previewDelay: 900,
    previewLeave: 400,
    menuSwitchDelay: 200,
  });
  assert.ok(Object.isFrozen(HOVER_TIMING));
  assert.ok(HOVER_TIMING.menuSwitchDelay >= 150 && HOVER_TIMING.menuSwitchDelay <= 250);
  assert.equal(typeof defaultTooltipGroupRegistry.enterDelayFor, 'function');
  assert.ok(defaultTooltipGroupRegistry instanceof TooltipGroupRegistry);
});

test('tooltip group waits 500ms on first hover, is instant after shown, and expires 400ms after hide', () => {
  let now = 1000;
  const registry = createTooltipGroupRegistry({ now: () => now });

  assert.equal(registry.enterDelayFor('beta'), 500);
  registry.markHidden('beta');
  assert.equal(registry.enterDelayFor('beta'), 500, 'hide without show must not prewarm');

  registry.markShown('beta');
  assert.equal(registry.enterDelayFor('beta'), 0);
  assert.equal(registry.enterDelayFor('other'), 500, 'other groups stay cold');

  now += 1000;
  assert.equal(registry.enterDelayFor('beta'), 0, 'shown group stays warm');

  registry.markHidden('beta');
  now += 399;
  assert.equal(registry.enterDelayFor('beta'), 0, 'still inside 400ms window');
  now += 1;
  assert.equal(registry.enterDelayFor('beta'), 500, 'window expiry restores 500ms');
});

test('tooltip groups are isolated and re-showing resets the warm window', () => {
  let now = 0;
  const registry = new TooltipGroupRegistry({ now: () => now });

  registry.markShown('a');
  registry.markHidden('a');
  assert.equal(registry.enterDelayFor('b'), 500);
  assert.equal(registry.enterDelayFor('a'), 0);

  now = 300;
  registry.markShown('a');
  assert.equal(registry.enterDelayFor('a'), 0);
  registry.markHidden('a');
  now = 699;
  assert.equal(registry.enterDelayFor('a'), 0);
  now = 700;
  assert.equal(registry.enterDelayFor('a'), 500);
});

test('expired tooltip group state is pruned and subscribers can unsubscribe', () => {
  let now = 0;
  const registry = createTooltipGroupRegistry({ now: () => now });
  registry.markShown('expired');
  registry.markHidden('expired');
  registry.markShown('open');
  assert.equal(registry.size, 2);

  let notifications = 0;
  const unsubscribe = registry.subscribe(() => { notifications += 1; });

  now = 400;
  assert.equal(registry.pruneExpired(), 1);
  assert.equal(registry.size, 1);
  assert.equal(registry.isWarm('expired'), false);
  assert.equal(registry.enterDelayFor('expired'), 500);

  registry.markHidden('open');
  assert.equal(notifications, 1);
  unsubscribe();
  registry.reset();
  assert.equal(registry.size, 0);
  assert.equal(notifications, 1);
});

test('hover timer executes once and cancel stops a pending callback', () => {
  let captured = null;
  let cleared = 0;
  const timer = createHoverTimer({
    setTimer(fn, ms) {
      captured = { fn, ms };
      return 7;
    },
    clearTimer() {
      cleared += 1;
    },
  });

  let calls = 0;
  timer.schedule(500, () => { calls += 1; });
  assert.equal(captured.ms, 500);
  assert.equal(timer.isPending(), true);

  captured.fn();
  captured.fn();
  assert.equal(calls, 1);
  assert.equal(timer.isPending(), false);

  timer.schedule(300, () => { calls += 1; });
  assert.equal(timer.isPending(), true);
  timer.cancel();
  assert.equal(cleared, 1);
  assert.equal(timer.isPending(), false);
  captured.fn();
  assert.equal(calls, 1, 'cancelled callback must not run');
});

test('repeated schedule replaces the old timer and dispose cancels it', () => {
  let nextId = 1;
  const tasks = new Map();
  const cleared = [];
  const timer = createHoverTimer({
    setTimer(fn) {
      const id = nextId++;
      tasks.set(id, fn);
      return id;
    },
    clearTimer(id) {
      cleared.push(id);
      tasks.delete(id);
    },
  });

  const calls = [];
  timer.schedule(700, () => calls.push('first'));
  const first = [...tasks.values()][0];
  timer.schedule(900, () => calls.push('second'));

  assert.deepEqual(cleared, [1]);
  assert.equal(tasks.size, 1);

  first();
  assert.deepEqual(calls, [], 'stale callback from replaced timer is ignored');

  const second = [...tasks.values()][0];
  second();
  second();
  assert.deepEqual(calls, ['second'], 'latest callback runs exactly once');
  assert.equal(timer.isPending(), false);

  let disposed = null;
  const secondTimer = createHoverTimer({
    setTimer(fn) {
      disposed = fn;
      return 2;
    },
    clearTimer() {},
  });
  let disposedCalls = 0;
  secondTimer.schedule(200, () => { disposedCalls += 1; });
  secondTimer.dispose();
  disposed();
  assert.equal(disposedCalls, 0);
});

test('pointInTriangle includes interior, edges, vertices and excludes outside points', () => {
  const a = { x: 0, y: 0 };
  const b = { x: 10, y: 0 };
  const c = { x: 0, y: 10 };

  assert.equal(pointInTriangle({ x: 2, y: 2 }, a, b, c), true);
  assert.equal(pointInTriangle({ x: 5, y: 0 }, a, b, c), true, 'edge is inside');
  assert.equal(pointInTriangle({ x: 5, y: 5 }, a, b, c), true, 'hypotenuse boundary is inside');
  assert.equal(pointInTriangle(a, a, b, c), true, 'vertex is inside');
  assert.equal(pointInTriangle({ x: 5, y: 5.01 }, a, b, c), false);
  assert.equal(pointInTriangle({ x: -1, y: 0 }, a, b, c), false);
  assert.equal(pointInTriangle({ x: 11, y: 0 }, a, b, c), false);
  assert.equal(pointInTriangle([2, 2], [0, 0], [10, 0], [0, 10]), true);

  assert.equal(pointInTriangle({ x: 5, y: 0 }, { x: 0, y: 0 }, { x: 10, y: 0 }, { x: 20, y: 0 }), true);
  assert.equal(pointInTriangle({ x: 5, y: 1 }, { x: 0, y: 0 }, { x: 10, y: 0 }, { x: 20, y: 0 }), false);
});

test('isMovingTowardSubmenu detects diagonal movement inside the safe triangle only', () => {
  const submenu = { left: 100, top: 0, right: 200, bottom: 100 };
  const domRectLike = {
    left: 100, top: 0, right: 200, bottom: 100, width: 100, height: 100, x: 100, y: 0,
  };

  // Diagonal up-right toward the left edge of the submenu.
  assert.equal(isMovingTowardSubmenu({ x: 0, y: 50 }, { x: 20, y: 45 }, submenu), true);
  assert.equal(isMovingTowardSubmenu({ x: 0, y: 50 }, { x: 20, y: 45 }, domRectLike), true);
  // Boundary point on the triangle edge still counts.
  assert.equal(isMovingTowardSubmenu({ x: 0, y: 50 }, { x: 20, y: 40 }, submenu), true);
  // Too steep / outside the safe triangle.
  assert.equal(isMovingTowardSubmenu({ x: 0, y: 50 }, { x: 20, y: 35 }, submenu), false);
  // Moving away from the submenu.
  assert.equal(isMovingTowardSubmenu({ x: 20, y: 45 }, { x: 0, y: 50 }, submenu), false);
  // Standing still.
  assert.equal(isMovingTowardSubmenu({ x: 0, y: 50 }, { x: 0, y: 50 }, submenu), false);
  // Moving into the submenu body.
  assert.equal(isMovingTowardSubmenu({ x: 0, y: 50 }, { x: 150, y: 50 }, submenu), true);

  // Two explicit corner points (arguments and array forms).
  assert.equal(isMovingTowardSubmenu({ x: 0, y: 50 }, { x: 20, y: 45 }, { x: 100, y: 0 }, { x: 100, y: 100 }), true);
  assert.equal(isMovingTowardSubmenu({ x: 0, y: 50 }, { x: 20, y: 45 }, [{ x: 100, y: 0 }, { x: 100, y: 100 }]), true);
  assert.equal(isMovingTowardSubmenu({ x: 0, y: 50 }, { x: 20, y: 35 }, [{ x: 100, y: 0 }, { x: 100, y: 100 }]), false);

  assert.deepEqual(safeTriangleCorners({ x: 0, y: 50 }, submenu), [
    { x: 100, y: 0 },
    { x: 100, y: 100 },
  ]);
});

test('shouldDelayMenuSwitch delays 200ms inside the safe triangle and switches immediately otherwise', () => {
  const submenu = { left: 100, top: 0, right: 200, bottom: 100 };

  assert.equal(shouldDelayMenuSwitch({ x: 0, y: 50 }, { x: 20, y: 45 }, submenu), true);
  assert.equal(menuSwitchDelayFor({ x: 0, y: 50 }, { x: 20, y: 45 }, submenu), HOVER_TIMING.menuSwitchDelay);
  assert.equal(menuSwitchDelayFor({ x: 0, y: 50 }, { x: 20, y: 45 }, submenu), 200);

  assert.equal(shouldDelayMenuSwitch({ x: 0, y: 50 }, { x: 20, y: 35 }, submenu), false);
  assert.equal(menuSwitchDelayFor({ x: 0, y: 50 }, { x: 20, y: 35 }, submenu), 0);

  assert.equal(shouldDelayMenuSwitch({ x: 20, y: 45 }, { x: 0, y: 50 }, submenu), false);
  assert.equal(menuSwitchDelayFor({ x: 20, y: 45 }, { x: 0, y: 50 }, submenu), 0);
});
