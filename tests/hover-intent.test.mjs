import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  HOVER_TIMING,
  TooltipGroupRegistry,
  createTooltipGroupRegistry,
  defaultTooltipGroupRegistry,
  createHoverTimer,
  focusTooltipIntent,
  tooltipDelayForSource,
  isEscapeKeyEvent,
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

test('tooltip focus intent is immediate and ignores hover delay/group warm-up', () => {
  const intent = focusTooltipIntent();
  assert.equal(intent.source, 'focus');
  assert.equal(intent.immediate, true);
  assert.equal(intent.delayMs, 0);
  assert.equal(intent.bypassGroupWarmup, true);

  assert.equal(tooltipDelayForSource('focus', 500), 0);
  assert.equal(tooltipDelayForSource('focus', 5000), 0);
  assert.equal(tooltipDelayForSource('click', 500), 0);
  assert.equal(tooltipDelayForSource('hover', 500), 500);
  assert.equal(tooltipDelayForSource('hover', -10), 0);
});

test('isEscapeKeyEvent recognizes Escape/Esc keyboard events', () => {
  assert.equal(isEscapeKeyEvent({ key: 'Escape' }), true);
  assert.equal(isEscapeKeyEvent({ key: 'Esc' }), true);
  assert.equal(isEscapeKeyEvent({ key: 'Enter' }), false);
  assert.equal(isEscapeKeyEvent({ keyCode: 27 }), true);
  assert.equal(isEscapeKeyEvent(null), false);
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

const srcDir = fileURLToPath(new URL('../frontend/src/', import.meta.url));

function loadSources() {
  return readdirSync(srcDir)
    .filter((name) => /\.(?:jsx?|tsx?)$/.test(name))
    .map((name) => {
      const source = readFileSync(join(srcDir, name), 'utf8');
      const antdImports = [...source.matchAll(/import\s+([^;'"]+?)\s+from\s+['"]antd['"]/g)]
        .map((match) => match[1]);
      return { name, source, antdImports };
    });
}

test('all app tooltips route through HoverTooltip and no file imports Tooltip from antd', () => {
  const sources = loadSources();
  const directTooltipImports = sources
    .filter(({ name, antdImports }) => name !== 'hoverIntent.jsx'
      && antdImports.some((clause) => /\bTooltip\b/.test(clause)))
    .map(({ name }) => name);
  assert.deepEqual(directTooltipImports, []);

  const tooltipUsers = sources.filter(({ name, source }) => name !== 'hoverIntent.jsx'
    && source.includes('<Tooltip'));
  assert.ok(tooltipUsers.length >= 19);
  for (const { name, source } of tooltipUsers) {
    assert.match(
      source,
      /import\s*\{[^}]*\bHoverTooltip as Tooltip\b[^}]*\}\s*from\s*['"]\.\/hoverIntent\.jsx['"]/,
      `${name} must import HoverTooltip as Tooltip from ./hoverIntent.jsx`,
    );
  }
  const keysPage = sources.find(({ name }) => name === 'KeysPage.jsx');
  assert.doesNotMatch(keysPage.source, /mouseEnterDelay\s*=/);
});

test('model-list popovers use HoverPreview while the controlled RunTip keeps Popover', () => {
  const sources = new Map(loadSources().map((item) => [item.name, item]));
  for (const name of ['GroupRail.jsx', 'Models.jsx']) {
    const { source, antdImports } = sources.get(name);
    assert.ok(antdImports.every((clause) => !/\bPopover\b/.test(clause)), `${name} must not import Popover from antd`);
    assert.match(source, /import\s*\{[^}]*\bHoverPreview\b[^}]*\}\s*from\s*['"]\.\/hoverIntent\.jsx['"]/);
    assert.match(source, /<HoverPreview\b/);
  }
  const statusBars = sources.get('StatusBars.jsx');
  assert.ok(statusBars.antdImports.some((clause) => /\bPopover\b/.test(clause)));
  assert.match(statusBars.source, /<Popover\b[^>]*\btrigger=\{\[\]\}/);
});

test('all Dropdown call sites use HoverDropdown and no file imports Dropdown from antd', () => {
  const sources = loadSources();
  const directDropdownImports = sources
    .filter(({ name, antdImports }) => name !== 'hoverIntent.jsx'
      && antdImports.some((clause) => /\bDropdown\b/.test(clause)))
    .map(({ name }) => name);
  assert.deepEqual(directDropdownImports, []);

  for (const name of ['App.jsx', 'Hosting.jsx', 'OwnerCards.jsx']) {
    const { source } = sources.find((item) => item.name === name);
    assert.match(source, /import\s*\{[^}]*\bHoverDropdown\b[^}]*\}\s*from\s*['"]\.\/hoverIntent\.jsx['"]/);
    assert.match(source, /<HoverDropdown\b/);
  }
});

test('AccountApps and StatusBars centralize hover timers and clean them up', () => {
  const sources = new Map(loadSources().map((item) => [item.name, item]));
  const app = sources.get('App.jsx');
  assert.match(app.source, /import\s*\{[^}]*\bcreateHoverTimer\b[^}]*\}\s*from\s*['"]\.\/hoverIntent\.js['"]/);
  assert.match(app.source, /HOVER_TIMING\.menuSwitchDelay/);
  assert.match(app.source, /HOVER_TIMING\.hoverCardLeave/);
  assert.match(app.source, /\.dispose\(\)/);

  const statusBars = sources.get('StatusBars.jsx');
  assert.match(statusBars.source, /import\s*\{[^}]*\bcreateHoverTimer\b[^}]*\}\s*from\s*['"]\.\/hoverIntent\.js['"]/);
  assert.match(statusBars.source, /HOVER_TIMING\.hoverCardDelay/);
  assert.match(statusBars.source, /HOVER_TIMING\.hoverCardLeave/);
  assert.match(statusBars.source, /\.dispose\(\)/);
});

test('HoverTooltip opens immediately on keyboard focus, closes on blur and Escape', () => {
  const hoverSource = readFileSync(join(srcDir, 'hoverIntent.jsx'), 'utf8');
  const start = hoverSource.indexOf('function HoverTooltipImpl');
  const end = hoverSource.indexOf('export const HoverTooltip');
  assert.ok(start >= 0 && end > start);
  const tooltipImpl = hoverSource.slice(start, end);
  assert.match(tooltipImpl, /requestOpen\(true, focusTooltipIntent\(\)\)/);
  assert.match(tooltipImpl, /onFocus:\s*handleFocusOpen/);
  assert.match(tooltipImpl, /onBlur:\s*handleBlurClose/);
  assert.match(tooltipImpl, /isEscapeKeyEvent/);
  assert.match(tooltipImpl, /requestOpen\(false, \{ source: 'blur' \}\)/);
  assert.match(tooltipImpl, /requestOpen\(false, \{ source: 'escape' \}\)/);
});

test('HoverPopover and HoverDropdown close on Escape and restore trigger focus', () => {
  const hoverSource = readFileSync(join(srcDir, 'hoverIntent.jsx'), 'utf8');
  const popoverStart = hoverSource.indexOf('function HoverPopoverImpl');
  const popoverEnd = hoverSource.indexOf('function createHoverPopover');
  assert.ok(popoverStart >= 0 && popoverEnd > popoverStart);
  const popoverImpl = hoverSource.slice(popoverStart, popoverEnd);
  const dropdownStart = hoverSource.indexOf('function HoverDropdownImpl');
  const dropdownEnd = hoverSource.indexOf('export const HoverDropdown');
  assert.ok(dropdownStart >= 0 && dropdownEnd > dropdownStart);
  const dropdownImpl = hoverSource.slice(dropdownStart, dropdownEnd);

  for (const [name, block] of [['HoverPopover', popoverImpl], ['HoverDropdown', dropdownImpl]]) {
    assert.match(block, /isEscapeKeyEvent/, `${name} must handle Escape`);
    assert.match(block, /focusElement\(triggerElRef\.current\)/, `${name} must restore trigger focus`);
    assert.match(block, /requestOpen\(false, \{ source: 'escape' \}\)/, `${name} must close on Escape`);
    assert.match(block, /onFocus:\s*recordTrigger/, `${name} must capture trigger focus`);
  }
  assert.match(hoverSource, /export const HoverDropdown = forwardRef\(function HoverDropdown[\s\S]*?return <HoverDropdownImpl/);
  assert.match(createHoverPopoverSource(hoverSource), /<HoverPopoverImpl/);
});

function createHoverPopoverSource(source) {
  const start = source.indexOf('function createHoverPopover');
  assert.ok(start >= 0);
  return source.slice(start, source.indexOf('export const HoverCard', start));
}

test('focus-visible fallback and sub-stylesheets keep keyboard focus visible', () => {
  const styles = readFileSync(join(srcDir, 'styles.css'), 'utf8');
  const fallbackStart = styles.lastIndexOf('/* Keyboard focus visibility fallback');
  assert.ok(fallbackStart >= 0, 'styles.css must define a global focus-visible fallback');
  const fallback = styles.slice(fallbackStart);
  assert.match(fallback, /button:focus-visible/);
  assert.match(fallback, /a:focus-visible/);
  assert.match(fallback, /\[role="button"\]:focus-visible/);
  assert.match(fallback, /input:focus-visible/);
  assert.match(fallback, /select:focus-visible/);
  assert.match(fallback, /textarea:focus-visible/);
  assert.match(fallback, /\[tabindex\]:focus-visible/);
  assert.match(fallback, /outline:\s*2px solid var\(--primary\)/);
  assert.match(fallback, /outline-offset:\s*2px/);
  assert.match(fallback, /:focus:not\(:focus-visible\)/);
  assert.doesNotMatch(styles, /\.account-apps button:focus-visible[^{}]*\{[^}]*outline:\s*none/);

  const ownerCss = readFileSync(join(srcDir, 'owner-cards.css'), 'utf8');
  assert.match(ownerCss, /\.oc-card:focus-visible/);
  const inboxCss = readFileSync(join(srcDir, 'inbox.css'), 'utf8');
  assert.match(inboxCss, /\.od-bell:focus-visible/);
  const communityCss = readFileSync(join(srcDir, 'community.css'), 'utf8');
  assert.match(communityCss, /:focus-visible/);
});

test('controlled menus expose correct aria state and return focus on Escape', () => {
  const sources = new Map(loadSources().map((item) => [item.name, item]));
  const statusBars = sources.get('StatusBars.jsx').source;
  assert.match(statusBars, /aria-expanded=\{open\}/);
  assert.match(statusBars, /strip\.current\?\.focus/);
  assert.match(statusBars, /event\.key === 'Escape'/);

  const groupRail = sources.get('GroupRail.jsx').source;
  assert.match(groupRail, /aria-expanded=\{open\}/);
  assert.match(groupRail, /aria-haspopup="dialog"/);

  const models = sources.get('Models.jsx').source;
  assert.match(models, /aria-expanded=\{open\}/);
  assert.match(models, /aria-haspopup="dialog"/);

  const app = sources.get('App.jsx').source;
  assert.match(app, /aria-expanded=\{sortOpen\}/);
  assert.match(app, /aria-haspopup="menu"/);
  assert.match(app, /account-apps-more/);
  assert.match(app, /Escape/);
});
