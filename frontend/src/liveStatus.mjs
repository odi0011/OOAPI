export function applyResults(prev, updates) {
  if (!prev?.accounts) return prev;
  return {...prev, accounts: prev.accounts.map(row => {
    const event = updates[row.id];
    const run = event?.run;
    if (!event?.done || !run?.id || run.id <= (row.runs.at(-1)?.id || 0)) return row;
    return {...row, runs: [...row.runs, run].slice(-60),
      dispatch_paused: event.dispatch_paused, auth_paused: event.auth_paused};
  })};
}

export function reconcileStatus(prev, incoming) {
  if (!prev?.accounts) return incoming;
  const recent = new Map(prev.accounts.map(row => [row.id, row]));
  return {...incoming, accounts: incoming.accounts.map(row => {
    const local = recent.get(row.id);
    return (local?.runs.at(-1)?.id || 0) > (row.runs.at(-1)?.id || 0) ? local : row;
  })};
}
