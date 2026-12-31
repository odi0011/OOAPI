// Overview rows use "pending"; hosting rows carry the detailed review state.
export function canBindGroup(account) {
  return !!account && !account.pending && account.group_assignable === true;
}

export function reviewActions(row) {
  const draft = !!row.draft || row.state === 'draft';
  const closed = ['rejected', 'withdrawn'].includes(row.state)
    || ['已驳回', '已撤回'].includes(row.state_label);
  const pending = !closed && !draft && !!row.pending_by
    && (!row.state || row.state === 'pending');
  const live = !draft && !closed && !row.pending_by && row.state !== 'pending';
  return {
    draft, pending, live,
    reopen: closed && !row.stopped,
    withdraw: !closed && !!row.shared,
  };
}
