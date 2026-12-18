import {api} from './api.js';

// Bound the entire response (headers AND JSON body). This is an observation
// deadline, not proof that a timed-out mutation was rejected by the server.
export async function communityRequest(path, options={}, timeoutMs=8000){
  const controller=new AbortController();
  const parent=options.signal;
  let expired=false;
  const cancel=()=>controller.abort();
  if(parent?.aborted) cancel();
  else parent?.addEventListener('abort',cancel,{once:true});
  const timer=setTimeout(()=>{expired=true;cancel()},timeoutMs);
  try{return await api(path,{...options,signal:controller.signal})}
  catch(error){
    if(parent?.aborted)throw error;
    if((options.method||'GET')==='POST' && (!error?.status || error.status>=500)){
      const uncertain=new Error('未确认操作结果，正在重新同步，请勿重复操作。');
      uncertain.uncertain=true;
      throw uncertain;
    }
    if(expired)throw new Error('连接超时，请重试。');
    throw error;
  }finally{
    clearTimeout(timer);
    parent?.removeEventListener('abort',cancel);
  }
}
