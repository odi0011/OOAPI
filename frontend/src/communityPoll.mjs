// One read at a time. A tab coming back to the foreground must not wait
// behind the five-second hidden-tab timer (a whole bidding decision).
export function startCommunityPoll(read, ms, doc=document, timers=globalThis) {
  let alive=true, pending=false, timer=null, failures=0;
  function stopTimer(){if(timer!==null)timers.clearTimeout(timer);timer=null}
  async function run(){
    if(!alive||pending)return;
    stopTimer();pending=true;
    let ok=false;
    try{ok=(await read())!==false}catch{ok=false}finally{
      pending=false;
      if(ok)failures=0;else failures++;
      const delay=ok?ms:Math.min(ms*2**failures,15000);
      if(alive)timer=timers.setTimeout(run,doc.hidden?Math.max(delay,5000):delay);
    }
  }
  function visible(){if(!doc.hidden&&alive&&!pending)void run()}
  doc.addEventListener('visibilitychange',visible);
  void run();
  return ()=>{alive=false;stopTimer();doc.removeEventListener('visibilitychange',visible)};
}
