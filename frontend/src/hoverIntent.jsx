import React, {
  cloneElement,
  forwardRef,
  isValidElement,
  useCallback,
  useEffect,
  useReducer,
  useRef,
  useState,
} from 'react';
import { Dropdown, Popover, Tooltip } from 'antd';
import {
  HOVER_TIMING,
  createHoverTimer,
  defaultTooltipGroupRegistry,
  focusTooltipIntent,
  isEscapeKeyEvent,
  shouldDelayMenuSwitch,
} from './hoverIntent.js';

const DEFAULT_TOOLTIP_LEAVE_MS = 100;

function normalizeTriggerList(trigger, fallback = ['hover']) {
  if (trigger === undefined || trigger === null) return [...fallback];
  const list = Array.isArray(trigger) ? trigger : [trigger];
  return list.filter((item) => typeof item === 'string' && item.length > 0);
}

function triggerIncludesHover(trigger) {
  return normalizeTriggerList(trigger, ['hover']).includes('hover');
}

function stripHoverTrigger(triggerList) {
  return triggerList.filter((item) => item !== 'hover');
}

function explicitDelayMs(seconds) {
  if (seconds === undefined || seconds === null) return null;
  const value = Number(seconds);
  return Number.isFinite(value) ? Math.max(0, value * 1000) : null;
}

function delayMsOrDefault(seconds, fallbackMs) {
  return explicitDelayMs(seconds) ?? fallbackMs;
}

function focusElement(element) {
  if (!element || typeof element.focus !== 'function') return;
  try {
    element.focus({ preventScroll: true });
  } catch {
    try {
      element.focus();
    } catch {
      // Ignore focus failures on detached/unfocusable nodes.
    }
  }
}

function attachDropdownAria(children, open) {
  if (!isValidElement(children)) return children;
  const type = children.type;
  const typeName = typeof type === 'string' ? type : (type?.displayName || type?.name || '');
  // Tooltip wrappers do not forward aria state to their trigger child; those
  // call sites pass aria-expanded explicitly through a controlled open value.
  if (typeName === 'HoverTooltip' || typeName === 'Tooltip') return children;
  const next = {};
  if (children.props?.['aria-expanded'] === undefined) next['aria-expanded'] = open;
  if (children.props?.['aria-haspopup'] === undefined) next['aria-haspopup'] = 'menu';
  return Object.keys(next).length ? cloneElement(children, next) : children;
}

function chainHandlers(existing, ours) {
  if (typeof existing !== 'function') return ours;
  if (typeof ours !== 'function') return existing;
  return function chainedHandler(event, ...rest) {
    existing.call(this, event, ...rest);
    ours.call(this, event, ...rest);
  };
}

function attachHoverHandlers(children, handlers) {
  const mergedProps = {};
  for (const key of Object.keys(handlers)) {
    const existing = isValidElement(children) && children.props ? children.props[key] : undefined;
    mergedProps[key] = chainHandlers(existing, handlers[key]);
  }
  if (isValidElement(children) && children.type !== React.Fragment) {
    return cloneElement(children, mergedProps);
  }
  return <span {...mergedProps}>{children}</span>;
}

function assignRef(target, value) {
  if (typeof target === 'function') {
    target(value);
    return;
  }
  if (target && typeof target === 'object') {
    try {
      target.current = value;
    } catch {
      // Ignore read-only refs.
    }
  }
}

function useMergedRefs(forwardedRef, internalRef) {
  const refsRef = useRef([forwardedRef, internalRef]);
  refsRef.current = [forwardedRef, internalRef];
  return useCallback((node) => {
    for (const target of refsRef.current) assignRef(target, node);
  }, []);
}

function useHoverIntentController({
  open,
  visible,
  defaultOpen,
  defaultVisible,
  onOpenChange,
  onVisibleChange,
  getShowDelay,
  getLeaveDelay,
  canOpen,
  disabled = false,
}) {
  const controlled = open !== undefined || visible !== undefined;
  const controlledOpen = open !== undefined ? Boolean(open) : Boolean(visible);
  const [innerOpen, setInnerOpen] = useState(() => Boolean(defaultOpen ?? defaultVisible ?? false));
  const mergedOpen = controlled ? controlledOpen : innerOpen;
  const mergedOpenRef = useRef(mergedOpen);
  mergedOpenRef.current = mergedOpen;
  const controlledRef = useRef(controlled);
  controlledRef.current = controlled;
  const configRef = useRef({});
  configRef.current = {
    onOpenChange,
    onVisibleChange,
    getShowDelay,
    getLeaveDelay,
    canOpen,
    disabled,
  };
  const timerRef = useRef(null);
  if (!timerRef.current) timerRef.current = createHoverTimer();

  const cancelPending = useCallback(() => {
    timerRef.current?.cancel();
  }, []);

  const applyOpen = useCallback((next, ...args) => {
    const target = Boolean(next);
    if (mergedOpenRef.current === target) return;
    mergedOpenRef.current = target;
    if (!controlledRef.current) setInnerOpen(target);
    const config = configRef.current;
    if (typeof config.onOpenChange === 'function') config.onOpenChange(target, ...args);
    if (typeof config.onVisibleChange === 'function') config.onVisibleChange(target);
  }, []);

  const requestOpen = useCallback((next, ...args) => {
    const target = Boolean(next);
    timerRef.current?.cancel();
    if (mergedOpenRef.current === target) return;
    const config = configRef.current;
    if (target && typeof config.canOpen === 'function' && !config.canOpen()) return;
    applyOpen(target, ...args);
  }, [applyOpen]);

  const scheduleHoverOpen = useCallback(() => {
    const config = configRef.current;
    if (config.disabled) return;
    timerRef.current?.cancel();
    if (mergedOpenRef.current) return;
    if (typeof config.canOpen === 'function' && !config.canOpen()) return;
    const value = typeof config.getShowDelay === 'function' ? config.getShowDelay() : config.getShowDelay;
    const delay = Number.isFinite(Number(value)) ? Math.max(0, Number(value)) : 0;
    if (delay <= 0) {
      applyOpen(true);
      return;
    }
    timerRef.current?.schedule(delay, () => {
      if (mergedOpenRef.current) return;
      const latest = configRef.current;
      if (latest.disabled) return;
      if (typeof latest.canOpen === 'function' && !latest.canOpen()) return;
      applyOpen(true);
    });
  }, [applyOpen]);

  const scheduleHoverClose = useCallback(() => {
    const config = configRef.current;
    if (config.disabled) return;
    timerRef.current?.cancel();
    if (!mergedOpenRef.current) return;
    const value = typeof config.getLeaveDelay === 'function' ? config.getLeaveDelay() : config.getLeaveDelay;
    const delay = Number.isFinite(Number(value)) ? Math.max(0, Number(value)) : 0;
    if (delay <= 0) {
      applyOpen(false);
      return;
    }
    timerRef.current?.schedule(delay, () => {
      if (!mergedOpenRef.current) return;
      applyOpen(false);
    });
  }, [applyOpen]);

  const keepHoverOpen = useCallback(() => {
    if (!mergedOpenRef.current) return;
    timerRef.current?.cancel();
  }, []);

  const handleBaseOpenChange = useCallback((next, ...args) => {
    timerRef.current?.cancel();
    const config = configRef.current;
    if (next && typeof config.canOpen === 'function' && !config.canOpen()) return;
    applyOpen(next, ...args);
  }, [applyOpen]);

  useEffect(() => {
    timerRef.current?.cancel();
  }, [mergedOpen]);

  useEffect(() => () => {
    timerRef.current?.cancel();
  }, []);

  return {
    mergedOpen,
    mergedOpenRef,
    requestOpen,
    applyOpen,
    handleBaseOpenChange,
    scheduleHoverOpen,
    scheduleHoverClose,
    keepHoverOpen,
    cancelPending,
    timerRef,
  };
}

function usePopupDomBinding(getNode, active, handlers) {
  const handlersRef = useRef(handlers);
  handlersRef.current = handlers;
  const getNodeRef = useRef(getNode);
  getNodeRef.current = getNode;

  useEffect(() => {
    if (!active || typeof window === 'undefined') return undefined;
    let boundNode = null;
    let frame = 0;
    let attempts = 0;
    let disposed = false;

    const onEnter = (event) => handlersRef.current?.onEnter?.(event);
    const onLeave = (event) => handlersRef.current?.onLeave?.(event);
    const detach = () => {
      if (!boundNode) return;
      boundNode.removeEventListener('mouseenter', onEnter);
      boundNode.removeEventListener('mouseleave', onLeave);
      boundNode = null;
    };
    const bind = () => {
      if (disposed) return;
      const node = getNodeRef.current?.();
      if (!node) {
        if (attempts < 30) {
          attempts += 1;
          frame = typeof requestAnimationFrame === 'function'
            ? requestAnimationFrame(bind)
            : setTimeout(bind, 16);
        }
        return;
      }
      if (node === boundNode) return;
      detach();
      boundNode = node;
      node.addEventListener('mouseenter', onEnter);
      node.addEventListener('mouseleave', onLeave);
    };

    bind();
    return () => {
      disposed = true;
      if (frame) {
        if (typeof cancelAnimationFrame === 'function') cancelAnimationFrame(frame);
        clearTimeout(frame);
      }
      detach();
    };
  }, [active]);
}

function useGroupDelaySnapshot(registry, groupId, enabled) {
  const [, refresh] = useReducer((value) => value + 1, 0);
  const snapshot = enabled
    ? registry.snapshotFor(groupId)
    : { delay: HOVER_TIMING.tooltipDelay, remaining: 0, shown: false, warm: false };

  useEffect(() => {
    if (!enabled) return undefined;
    return registry.subscribe(refresh);
  }, [registry, enabled]);

  const remaining = snapshot.remaining;
  useEffect(() => {
    if (!enabled || !(remaining > 0)) return undefined;
    const handle = setTimeout(refresh, remaining + 1);
    return () => clearTimeout(handle);
  }, [enabled, registry, groupId, remaining]);

  return snapshot;
}

function useGroupTracking(registry, groupId, enabled, visible) {
  const shownGroupRef = useRef(null);

  useEffect(() => {
    const previous = shownGroupRef.current;
    if (previous !== null && (previous !== groupId || !enabled || !visible)) {
      registry.markHidden(previous);
      shownGroupRef.current = null;
    }
    if (enabled && visible) {
      registry.markShown(groupId);
      shownGroupRef.current = groupId;
    }
  }, [registry, groupId, enabled, visible]);

  useEffect(() => () => {
    const shown = shownGroupRef.current;
    if (shown !== null) {
      registry.markHidden(shown);
      shownGroupRef.current = null;
    }
  }, [registry]);
}

function HoverTooltipImpl({ group = 'default', forwardedRef, ...props }) {
  const {
    trigger,
    open,
    visible,
    defaultOpen,
    defaultVisible,
    onOpenChange,
    onVisibleChange,
    mouseEnterDelay,
    mouseLeaveDelay,
    children,
    ...tooltipRest
  } = props;

  const baseTrigger = stripHoverTrigger(normalizeTriggerList(trigger, ['hover']));
  const groupId = group === undefined || group === null || group === '' ? 'default' : String(group);
  const registry = defaultTooltipGroupRegistry;
  // Explicit mouseEnterDelay/mouseLeaveDelay props win for antd compatibility
  // (e.g. existing callers passing 0.35); otherwise the group registry decides.
  const explicitEnterMs = explicitDelayMs(mouseEnterDelay);
  const useGroupDelay = explicitEnterMs === null;
  const snapshot = useGroupDelaySnapshot(registry, groupId, useGroupDelay);
  const showDelayMs = useGroupDelay ? snapshot.delay : explicitEnterMs;
  const leaveDelayMs = delayMsOrDefault(mouseLeaveDelay, DEFAULT_TOOLTIP_LEAVE_MS);
  const hasTitle = Boolean(tooltipRest.title) || Boolean(tooltipRest.overlay) || tooltipRest.title === 0;

  const controller = useHoverIntentController({
    open,
    visible,
    defaultOpen,
    defaultVisible,
    onOpenChange,
    onVisibleChange,
    getShowDelay: () => showDelayMs,
    getLeaveDelay: () => leaveDelayMs,
    canOpen: () => hasTitle,
  });
  const {
    mergedOpen,
    requestOpen,
    handleBaseOpenChange,
    scheduleHoverOpen,
    scheduleHoverClose,
    keepHoverOpen,
  } = controller;

  useGroupTracking(registry, groupId, true, mergedOpen);

  const handleFocusOpen = useCallback(() => {
    if (!hasTitle) return;
    // Keyboard focus opens immediately, bypassing the hover delay and group warm-up.
    requestOpen(true, focusTooltipIntent());
  }, [hasTitle, requestOpen]);

  const handleBlurClose = useCallback((event) => {
    if (event?.currentTarget?.contains?.(event.relatedTarget)) return;
    requestOpen(false, { source: 'blur' });
  }, [requestOpen]);

  useEffect(() => {
    if (!mergedOpen || typeof document === 'undefined') return undefined;
    const onKeyDown = (event) => {
      if (!isEscapeKeyEvent(event)) return;
      requestOpen(false, { source: 'escape' });
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [mergedOpen, requestOpen]);

  const internalRef = useRef(null);
  const mergedRef = useMergedRefs(forwardedRef, internalRef);
  const getPopupNode = useCallback(() => {
    const current = internalRef.current;
    return current && current.popupElement ? current.popupElement : null;
  }, []);
  usePopupDomBinding(getPopupNode, mergedOpen, {
    onEnter: keepHoverOpen,
    onLeave: scheduleHoverClose,
  });

  const child = attachHoverHandlers(children, {
    onMouseEnter: scheduleHoverOpen,
    onMouseLeave: scheduleHoverClose,
    onFocus: handleFocusOpen,
    onBlur: handleBlurClose,
  });

  return (
    <Tooltip
      {...tooltipRest}
      ref={mergedRef}
      trigger={baseTrigger}
      open={mergedOpen}
      onOpenChange={handleBaseOpenChange}
    >
      {child}
    </Tooltip>
  );
}

export const HoverTooltip = forwardRef(function HoverTooltip(props, ref) {
  const { group, ...tooltipProps } = props;
  if (!triggerIncludesHover(props.trigger)) {
    return <Tooltip {...tooltipProps} ref={ref} />;
  }
  return <HoverTooltipImpl {...tooltipProps} group={group} forwardedRef={ref} />;
});
HoverTooltip.displayName = 'HoverTooltip';

function HoverPopoverImpl({ Base, forwardedRef, props, showDelay, leaveDelay }) {
  const {
    trigger,
    open,
    visible,
    defaultOpen,
    defaultVisible,
    onOpenChange,
    onVisibleChange,
    mouseEnterDelay,
    mouseLeaveDelay,
    children,
    ...popoverRest
  } = props;

  const hasHoverTrigger = triggerIncludesHover(trigger);
  const baseTrigger = stripHoverTrigger(normalizeTriggerList(trigger, ['hover']));
  const showDelayMs = explicitDelayMs(mouseEnterDelay) ?? showDelay;
  const leaveDelayMs = explicitDelayMs(mouseLeaveDelay) ?? leaveDelay;

  const controller = useHoverIntentController({
    open,
    visible,
    defaultOpen,
    defaultVisible,
    onOpenChange,
    onVisibleChange,
    getShowDelay: () => showDelayMs,
    getLeaveDelay: () => leaveDelayMs,
  });
  const {
    mergedOpen,
    requestOpen,
    handleBaseOpenChange,
    scheduleHoverOpen,
    scheduleHoverClose,
    keepHoverOpen,
  } = controller;

  const triggerElRef = useRef(null);
  const recordTrigger = useCallback((event) => {
    if (event?.currentTarget) triggerElRef.current = event.currentTarget;
  }, []);

  useEffect(() => {
    if (!mergedOpen || typeof document === 'undefined') return undefined;
    const onKeyDown = (event) => {
      if (!isEscapeKeyEvent(event)) return;
      requestOpen(false, { source: 'escape' });
      focusElement(triggerElRef.current);
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [mergedOpen, requestOpen]);

  const handleTriggerEnter = useCallback((event) => {
    recordTrigger(event);
    scheduleHoverOpen();
  }, [recordTrigger, scheduleHoverOpen]);

  const internalRef = useRef(null);
  const mergedRef = useMergedRefs(forwardedRef, internalRef);
  const getPopupNode = useCallback(() => {
    const current = internalRef.current;
    return current && current.popupElement ? current.popupElement : null;
  }, []);
  usePopupDomBinding(getPopupNode, hasHoverTrigger && mergedOpen, {
    onEnter: keepHoverOpen,
    onLeave: scheduleHoverClose,
  });

  const child = attachHoverHandlers(children, {
    onFocus: recordTrigger,
    onClick: recordTrigger,
    onKeyDown: recordTrigger,
    ...(hasHoverTrigger ? { onMouseEnter: handleTriggerEnter, onMouseLeave: scheduleHoverClose } : {}),
  });

  return (
    <Base
      {...popoverRest}
      ref={mergedRef}
      trigger={baseTrigger}
      open={mergedOpen}
      onOpenChange={handleBaseOpenChange}
    >
      {child}
    </Base>
  );
}

function createHoverPopover(displayName, showDelay, leaveDelay) {
  const Wrapped = forwardRef(function HoverPopover(props, ref) {
    return (
      <HoverPopoverImpl
        Base={Popover}
        forwardedRef={ref}
        props={props}
        showDelay={showDelay}
        leaveDelay={leaveDelay}
      />
    );
  });
  Wrapped.displayName = displayName;
  return Wrapped;
}

export const HoverCard = createHoverPopover(
  'HoverCard',
  HOVER_TIMING.hoverCardDelay,
  HOVER_TIMING.hoverCardLeave,
);

export const HoverPreview = createHoverPopover(
  'HoverPreview',
  HOVER_TIMING.previewDelay,
  HOVER_TIMING.previewLeave,
);

function eventPoint(event) {
  if (!event) return null;
  const x = Number(event.clientX);
  const y = Number(event.clientY);
  if (!Number.isFinite(x) || !Number.isFinite(y)) return null;
  return { x, y };
}

function elementRect(element) {
  if (!element || typeof element.getBoundingClientRect !== 'function') return null;
  const rect = element.getBoundingClientRect();
  if (!rect) return null;
  if (![rect.left, rect.top, rect.right, rect.bottom].every((value) => Number.isFinite(value))) {
    return null;
  }
  return rect;
}

function HoverDropdownImpl(props) {
  const {
    trigger,
    open,
    visible,
    defaultOpen,
    defaultVisible,
    onOpenChange,
    onVisibleChange,
    disabled = false,
    popupRender,
    dropdownRender,
    children,
    ...dropdownRest
  } = props;

  const hasHoverTrigger = triggerIncludesHover(trigger);
  const baseTrigger = stripHoverTrigger(normalizeTriggerList(trigger, ['hover']));
  const controller = useHoverIntentController({
    open,
    visible,
    defaultOpen,
    defaultVisible,
    onOpenChange,
    onVisibleChange,
    getShowDelay: () => HOVER_TIMING.menuSwitchDelay,
    getLeaveDelay: () => HOVER_TIMING.menuSwitchDelay,
    disabled,
  });
  const {
    mergedOpen,
    mergedOpenRef,
    requestOpen,
    handleBaseOpenChange,
    scheduleHoverOpen,
    keepHoverOpen,
    cancelPending,
    timerRef,
  } = controller;

  const disabledRef = useRef(disabled);
  disabledRef.current = disabled;
  const triggerElRef = useRef(null);
  const popupAnchorRef = useRef(null);
  const lastPointRef = useRef(null);
  const prevPointRef = useRef(null);

  const recordTrigger = useCallback((event) => {
    if (event?.currentTarget) triggerElRef.current = event.currentTarget;
  }, []);

  useEffect(() => {
    if (!mergedOpen || typeof document === 'undefined') return undefined;
    const onKeyDown = (event) => {
      if (!isEscapeKeyEvent(event)) return;
      cancelPending();
      requestOpen(false, { source: 'escape' });
      focusElement(triggerElRef.current);
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [cancelPending, mergedOpen, requestOpen]);

  const recordPoint = useCallback((point) => {
    if (!point) return;
    const last = lastPointRef.current;
    if (!last) {
      lastPointRef.current = point;
      return;
    }
    if (last.x === point.x && last.y === point.y) return;
    prevPointRef.current = last;
    lastPointRef.current = point;
  }, []);

  const readTrajectory = useCallback((event) => {
    const point = eventPoint(event);
    if (point) {
      const last = lastPointRef.current;
      if (last && (last.x !== point.x || last.y !== point.y)) {
        prevPointRef.current = last;
        lastPointRef.current = point;
      } else if (!last) {
        lastPointRef.current = point;
      }
    }
    const current = lastPointRef.current;
    const prev = prevPointRef.current || current;
    return { prev, current };
  }, []);

  const getPopupElement = useCallback(() => {
    const anchor = popupAnchorRef.current;
    if (!anchor) return null;
    if (typeof anchor.closest === 'function') {
      const root = anchor.closest('.ant-dropdown');
      if (root) return root;
    }
    return anchor.parentElement || null;
  }, []);

  const handleTriggerEnter = useCallback((event) => {
    if (disabledRef.current) return;
    triggerElRef.current = event.currentTarget || triggerElRef.current;
    recordPoint(eventPoint(event));
    scheduleHoverOpen();
  }, [recordPoint, scheduleHoverOpen]);

  const scheduleCloseWithSafeTriangle = useCallback((event, targetElement) => {
    cancelPending();
    const { prev, current } = readTrajectory(event);
    const targetRect = elementRect(targetElement);
    const shouldDelay = Boolean(
      prev && current && targetRect && shouldDelayMenuSwitch(prev, current, targetRect),
    );
    const close = () => requestOpen(false, { source: 'trigger' });
    if (shouldDelay) timerRef.current?.schedule(HOVER_TIMING.menuSwitchDelay, close);
    else close();
  }, [cancelPending, readTrajectory, requestOpen, timerRef]);

  const handleTriggerLeave = useCallback((event) => {
    if (disabledRef.current) {
      cancelPending();
      return;
    }
    if (!mergedOpenRef.current) {
      cancelPending();
      return;
    }
    scheduleCloseWithSafeTriangle(event, getPopupElement());
  }, [cancelPending, getPopupElement, mergedOpenRef, scheduleCloseWithSafeTriangle]);

  const handlePopupEnter = useCallback((event) => {
    if (disabledRef.current) return;
    recordPoint(eventPoint(event));
    keepHoverOpen();
  }, [keepHoverOpen, recordPoint]);

  const handlePopupLeave = useCallback((event) => {
    if (disabledRef.current) return;
    if (!mergedOpenRef.current) return;
    scheduleCloseWithSafeTriangle(event, triggerElRef.current);
  }, [mergedOpenRef, scheduleCloseWithSafeTriangle]);

  useEffect(() => {
    if (!hasHoverTrigger || !mergedOpen || typeof document === 'undefined') return undefined;
    const onMove = (event) => recordPoint(eventPoint(event));
    document.addEventListener('mousemove', onMove, { passive: true });
    return () => document.removeEventListener('mousemove', onMove);
  }, [hasHoverTrigger, mergedOpen, recordPoint]);

  usePopupDomBinding(getPopupElement, hasHoverTrigger && mergedOpen, {
    onEnter: handlePopupEnter,
    onLeave: handlePopupLeave,
  });

  const renderOverlay = useCallback((node) => {
    const rendered = typeof popupRender === 'function'
      ? popupRender(node)
      : (typeof dropdownRender === 'function' ? dropdownRender(node) : node);
    return (
      <div className="hover-intent-dropdown-shell" style={{ display: 'contents' }}>
        <div ref={popupAnchorRef} className="hover-intent-dropdown-anchor" style={{ display: 'contents' }}>
          {rendered}
        </div>
      </div>
    );
  }, [popupRender, dropdownRender]);

  const child = attachDropdownAria(attachHoverHandlers(children, {
    onFocus: recordTrigger,
    onClick: recordTrigger,
    onKeyDown: recordTrigger,
    ...(hasHoverTrigger ? {
      onMouseEnter: handleTriggerEnter,
      onMouseLeave: handleTriggerLeave,
    } : {}),
  }), mergedOpen);

  // mouseEnterDelay/mouseLeaveDelay remain in dropdownRest for API compatibility;
  // antd's own hover trigger is stripped, so intent is driven by createHoverTimer
  // plus safe-triangle checks through the wrapper's child/popup handlers.

  return (
    <Dropdown
      {...dropdownRest}
      disabled={disabled}
      trigger={baseTrigger}
      open={mergedOpen}
      onOpenChange={handleBaseOpenChange}
      popupRender={renderOverlay}
    >
      {child}
    </Dropdown>
  );
}

export const HoverDropdown = forwardRef(function HoverDropdown(props, _ref) {
  return <HoverDropdownImpl {...props} />;
});
HoverDropdown.displayName = 'HoverDropdown';

export {
  HOVER_TIMING,
  createHoverTimer,
  shouldDelayMenuSwitch,
};
