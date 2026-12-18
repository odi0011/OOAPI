import {useState,useEffect} from 'react';
import {Popover, Skeleton} from 'antd';
import {CheckOutlined} from '@ant-design/icons';
import {GroupIcon, GroupAccessBadge} from './GroupIcon';
import {ModelList, ModelTag} from './Models';
import {Faces} from './TestLine';
import {DailyUsage} from './StatusBars';
import {watchGroups} from './wallet';
import {api} from './api';

function Tags({models,apps,icons}) {
  const [open,setOpen]=useState(false);
  const list=Object.entries(models).map(([id,appId])=>({
    id,name:id,iconApp:apps.find(a=>a.id===appId) || {id:appId}
  }));
  const app={id:'group',short:'分组'};
  return <Popover trigger="click" open={open} onOpenChange={setOpen} placement="bottomLeft"
    destroyOnHidden content={<ModelList app={app} icons={icons} account={{}} catalog={{models:list}}/>}>
    <button type="button" className="rail-models" aria-expanded={open} aria-label={`查看全部 ${list.length} 个模型`}>
      {list.slice(0,2).map(model=><ModelTag key={model.id} {...{app,icons,model}}/>)}
      {list.length>2 && <span className="rail-more" aria-hidden="true">+{list.length-2}</span>}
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
  return <aside className="group-rail" aria-label="可用分组">
    <header className="rail-caption">
      <h2>可用分组 <span>{groups.length || '–'}</span></h2>
      {groups.some(g=>g.id===selected)
        ? <button type="button" onClick={()=>setSelected(null)}>清除筛选</button>
        : <span>按分组筛选 Key</span>}
    </header>
    <div className="rail-list">
    {!groups.length && <Skeleton active title paragraph={{rows:3}}/>}
    {groups.map(g=>{
      const card=cards?.[g.id], apps=groupApps[g.id] || [];
      return <article key={g.id} className="rail-card" data-selected={selected===g.id}>
        <button type="button" className="rail-head" aria-pressed={selected===g.id}
          onClick={()=>setSelected(selected===g.id ? null : g.id)}>
          <GroupIcon apps={apps} size={32}/>
          <span className="rail-info">
            <span className="rail-title"><b title={g.name}>{g.name}</b><GroupAccessBadge visibility={g.visibility}/></span>
            {g.description && <small title={g.description}>{g.description}</small>}
          </span>
          <Faces id={'g:'+g.id}/>
          {selected===g.id && <CheckOutlined className="rail-checked" aria-hidden="true"/>}
        </button>
        {!cards ? <Skeleton active title={false} paragraph={{rows:3}}/> : !card ? <small>数据暂不可用</small> : <>
          {Object.keys(card.models).length ? <Tags models={card.models} apps={apps} icons={icons}/>
            : card.loading ? <span className="model-placeholders" aria-label="加载模型"><i/><i/></span>
            : <small>{card.failed ? '模型加载失败' : '无匹配模型'}</small>}
          <DailyUsage showDetails={false} usage={card.usage}/>
        </>}
      </article>;
    })}
    </div>
  </aside>;
}
