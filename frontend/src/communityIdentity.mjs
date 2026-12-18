// Self uses the same authenticated profile as the site header. A peer must
// never cause a browser request to an off-site avatar host.
export function avatarSource(seat, user) {
  if (!seat || seat.bot) return undefined;
  if (seat.mine && user?.avatar) return user.avatar;
  const src = seat.avatar;
  return typeof src === 'string' && /^\/static\/avatars\/[a-zA-Z0-9_-]+\.(?:png|svg|webp|jpe?g)$/.test(src)
    ? src : undefined;
}

export function seatName(seat, user) {
  if (!seat) return '空座';
  const name = seat.mine ? user?.username || seat.name : seat.name;
  return (name || '牌友') + (seat.bot ? ' · 系统' : '');
}
