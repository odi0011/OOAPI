import {useState,useEffect} from 'react';
import {Popover,Skeleton,Input} from 'antd';
import {GroupIcon} from './GroupIcon';
import {ModelTag} from './Models';
import {Faces} from './TestLine';
import {DailyUsage} from './StatusBars';
import {watchGroups} from './wallet';
import {api} from './api';

function Tags({models,apps,icons}) {
  const [open,setOpen]=useState(false);
  const [q,setQ]=useState('');
  const ids=Object.keys(models);
  const tag=id=><ModelTag key={id} app={apps.find(a=>a.id===models[id]) || {id:models[id]}} model={{id,name:id}} icons={icons}/>;
  if(!ids.length) return <small>无匹配模型</small>;
  return <Popover trigger="click" placement="bottom" open={open} onOpenChange={setOpen} destroyOnHidden
    content={() => <div className="model-list">
      <Input value={q} onChange={e=>setQ(e.target.value)} allowClear placeholder={'搜索模型（'+ids.length+'）'}/>
      <div className="model-cloud">{ids.filter(id=>id.toLowerCase().includes(q.trim().toLowerCase())).map(tag)}</div>
    </div>}>
    <button type="button" className="rail-tags" aria-expanded={open} aria-label={'查看全部 '+ids.length+' 个模型'}>
      {ids.slice(0,2).map(tag)}{ids.length>2 && <small>+{ids.length-2}</small>}
    </button>
  </Popover>;
}

export function GroupRail({groups,groupApps,icons,loading,selected,setSelected}) {
  const [cards,setCards]=useState(null);
  useEffect(()=>{
    watchGroups(true);
    return ()=>watchGroups(false);
  },[]);
  useEffect(()=>{
    if(!groups.length) return;
    let disposed=false,busy=false,timer,attempt=0;
    async function refresh(){
      if(document.hidden || busy || disposed) return;
      clearTimeout(timer);
      let delay=60000;
      busy=true;
      try {
        const res=await api('/api/my/group-cards');
        if(!disposed) setCards(res.cards || {});
        if(Object.values(res.cards || {}).some(c=>c.loading)) {
          delay=Math.min(8000,1000*2**attempt++);
        } else attempt=0;
      } catch { if(!disposed) setCards(prev=>prev || {}); }
      finally {busy=false;if(!disposed) timer=setTimeout(refresh,delay);}
    }
    refresh();

    document.addEventListener('visibilitychange',refresh);
    return ()=>{disposed=true;clearTimeout(timer);document.removeEventListener('visibilitychange',refresh);};
  },[groups]);
  if(!groups.length && !loading) return null;
  return <aside className="group-rail" aria-label="分组">
    {!groups.length && <Skeleton active title paragraph={{rows:3}}/>}
    {groups.map(g=>{
      const card=cards?.[g.id], apps=groupApps[g.id] || [];
      return <article key={g.id} className="rail-card" data-selected={selected===g.id}>
        <button type="button" className="rail-head" aria-pressed={selected===g.id}
          onClick={()=>setSelected(selected===g.id ? null : g.id)}>
          <GroupIcon apps={apps} size={29}/>
          <span><b title={g.name}>{g.name}</b>{g.description && <small title={g.description}>{g.description}</small>}<Faces id={'g:'+g.id}/></span>
        </button>
        {!cards ? <Skeleton active title={false} paragraph={{rows:3}}/> : !card ? <small>数据暂不可用</small> : <>
          {Object.keys(card.models).length ? <Tags models={card.models} apps={apps} icons={icons}/>
            : card.loading ? <span className="model-placeholders" aria-label="加载模型"><i/><i/></span>
            : <small>{card.failed ? '模型加载失败' : '无匹配模型'}</small>}
          <DailyUsage usage={card.usage}/>
        </>}
      </article>;
    })}
  </aside>;
}
