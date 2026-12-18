import {useEffect,useMemo,useReducer} from 'react';
import {clockAnchor,clockRead} from './communityClockCore.js';

// Epochs come from authenticated room/lobby snapshots. Never extrapolate
// them with the operating system wall clock (which may jump under NTP).
export default function useCommunityClock(serverNow, running, period=250) {
  const anchor=useMemo(()=>clockAnchor(serverNow,performance.now()),[serverNow]);
  const [,tick]=useReducer(n=>n+1,0);
  useEffect(()=>{
    if(!running)return undefined;
    const t=setInterval(tick,period);
    return ()=>clearInterval(t);
  },[running,period]);
  return clockRead(anchor,performance.now());
}
