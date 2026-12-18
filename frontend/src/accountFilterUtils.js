export function availability(runs = []) {
  const recent = runs.slice(-60);
  const ok = recent.filter(r => r.status === 'success' || r.status === 'already').length;
  const total = ok + recent.filter(r => r.status === 'failed').length;
  return total ? Number((100 * ok / total).toFixed(2)) : null;
}

export function matches(row, f) {
  return (!f.search || row.text.includes(f.search.trim().toLowerCase()))
    && (!f.regions?.length || f.regions.includes(row.region))
    && (!f.models?.length || row.models.some(m => f.models.includes(m.id)))
    && (!f.groups?.length || row.groups.some(id => f.groups.includes(id)))
    && (f.unknown ? row.rate == null :
      (f.min == null || (row.rate != null && row.rate >= f.min)) &&
      (f.max == null || (row.rate != null && row.rate <= f.max)));
}
