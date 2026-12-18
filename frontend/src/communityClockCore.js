// Anchor server Unix seconds to a monotonic local tick, not to Date.now().
export const clockAnchor=(serverNow,mono)=>({epoch:Number.isFinite(serverNow)?serverNow:0,mono});
export const clockRead=(anchor,mono)=>anchor.epoch+Math.max(0,mono-anchor.mono)/1000;
