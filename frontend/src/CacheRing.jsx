export default function CacheRing({ ratio }) {
  const r = 5.5, c = 2 * Math.PI * r;
  const pct = ratio == null ? 0 : Math.min(100, Math.max(0, ratio));
  return (
    <svg className="cache-ring" viewBox="0 0 16 16" width="13" height="13" aria-hidden="true">
      <circle className="cache-ring-track" cx="8" cy="8" r={r} fill="none" strokeWidth="2.3" />
      {pct > 0 && (
        <circle
          className="cache-ring-arc"
          cx="8"
          cy="8"
          r={r}
          fill="none"
          stroke="currentColor"
          strokeWidth="2.3"
          strokeDasharray={c}
          strokeDashoffset={c * (1 - pct / 100)}
          transform="rotate(-90 8 8)"
        />
      )}
    </svg>
  );
}
