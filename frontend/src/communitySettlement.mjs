// Both stages display the same final cards. Polling can jump straight to done.
export function finalFrameKey(room, minimized) {
  if (minimized || !['settling', 'done'].includes(room?.stage) ||
      !room?.players?.some(player => player.mine)) return null;
  return room.round_id ?? null;
}

export function afterFinalFrame(key, ready, schedule = setTimeout, cancel = clearTimeout) {
  if (key == null) return;
  let active = true;
  const timer = schedule(() => { if (active) ready(key); }, 1000);
  return () => { active = false; cancel(timer); };
}

export function personalResult(delta) {
  return delta > 0 ? '本局获胜' : delta < 0 ? '本局落败' : '本局结束';
}
