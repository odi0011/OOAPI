// One read at a time. A tab coming back to the foreground must not wait
// behind the five-second hidden-tab timer (a whole bidding decision).
export function startCommunityPoll(read, ms, doc=document, timers=globalThis) {
  let alive=true, pending=false, timer=null;
  function stopTimer(){if(timer!==null)timers.clearTimeout(timer);timer=null}
  async function run(){
    if(!alive||pending)return;
    stopTimer();pending=true;
    try{await read()}finally{
      pending=false;
      if(alive)timer=timers.setTimeout(run,doc.hidden?Math.max(ms,5000):ms);
    }
  }
  function visible(){if(!doc.hidden&&alive&&!pending)void run()}
  doc.addEventListener('visibilitychange',visible);
  void run();
  return ()=>{alive=false;stopTimer();doc.removeEventListener('visibilitychange',visible)};
}
