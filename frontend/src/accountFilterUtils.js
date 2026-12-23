export function availability(runs = []) {
  const recent = runs.slice(-60).filter(r => r.kind !== 'image');
  const ok = recent.filter(r => r.status === 'success' || r.status === 'already').length;
  const total = ok + recent.filter(r => r.status === 'failed').length;
  return total ? Number((100 * ok / total).toFixed(2)) : null;
}

export function consecutiveFailureCount(runs = []) {
  let failures = 0;
  for (let index = runs.length - 1; index >= 0; index -= 1) {
    const run = runs[index];
    if (run?.kind === 'image') continue;
    if (run?.status !== 'failed') break;
    failures += 1;
  }
  return failures;
}

export function accountStats(account) {
  const {calls=0,input=0,output=0,read=0,write=0}=account.daily_usage || {};
  return {calls, tokens:input+output, cached:read+write, hit:input>0 ? Math.min(100,100*read/input) : null};
}

export function overall(row, peak) {
  if(row.rate==null && row.hit==null && !row.calls) return null;
  return .6*(row.rate??0)+.25*(row.hit??0)+15*Math.log1p(row.calls)/Math.log1p(Math.max(1,peak));
}

export function matches(row, f) {
  return (!f.search || row.text.includes(f.search.trim().toLowerCase()))
    && (!f.regions?.length || f.regions.includes(row.region))
    && (!f.models?.length || row.models.some(m => f.models.includes(m.id)
      && (!f.cool || !!row.account.model_cooldowns?.[m.id] === (f.cool==='yes'))))
    && (!f.cool || f.models?.length || (Object.keys(row.account.model_cooldowns||{}).length>0)===(f.cool==='yes'))
    && (!f.access || row.access.includes(f.access))
    && (!f.proxy || Boolean(row.account.profile?.proxy_id || row.account.proxy?.id)===(f.proxy==='yes'))
    && (!f.noHit || row.hit==null)
    && (!f.hitRange || (row.hit!=null && row.hit>=f.hitRange[0] && row.hit<=f.hitRange[1]))
    && ['calls','tokens','cached'].every(k=>(f[k+'Min']==null || row[k]>=f[k+'Min']) &&
      (f[k+'Max']==null || row[k]<=f[k+'Max']))
    && (!f.groups?.length || row.groups.some(id => f.groups.includes(id)))
    && (f.unknown ? row.rate == null :
      (f.min == null || (row.rate != null && row.rate >= f.min)) &&
      (f.max == null || (row.rate != null && row.rate <= f.max)));
}
