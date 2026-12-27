import {useState,useEffect} from 'react';
import {Skeleton} from 'antd';
import {HoverPreview, HoverTooltip as Tooltip} from './hoverIntent.jsx';
import {CheckOutlined} from '@ant-design/icons';
import {GroupFactor,GroupIcon, GroupAccessBadge} from './GroupIcon';
import {ModelList, ModelTag} from './Models';
import {Faces, useLiveFaces} from './TestLine';
import {watchGroups} from './wallet';
import {api} from './api';

function Tags({models,apps,icons,max=2}) {
  const [open,setOpen]=useState(false);
  const list=Object.entries(models).map(([id,appId])=>({
    id,name:id,iconApp:apps.find(a=>a.id===appId) || {id:appId}
  }));
  const shown=list.slice(0,max);
  const rest=list.length-shown.length;
  const app={id:'group',short:'分组'};
  return <HoverPreview trigger="click" open={open} onOpenChange={setOpen} placement="bottomLeft"
    destroyOnHidden content={<ModelList app={app} icons={icons} account={{}} catalog={{models:list}}/>}>
    <button type="button" className="rail-models" aria-expanded={open} aria-haspopup="dialog"
      aria-label={`查看全部 ${list.length} 个模型`}
      onKeyDown={e => { if (e.key === 'Escape' && open) { e.preventDefault(); setOpen(false); e.currentTarget.focus(); } }}>
      {shown.map(model=><ModelTag key={model.id} {...{app,icons,model}}/>)}
      {rest>0 && <span className="rail-more" aria-hidden="true">+{rest}</span>}
    </button>
  </HoverPreview>;
}

function RailCard({g,card,cardsReady,apps,icons,selected,onSelect}) {
  const live=useLiveFaces('g:'+g.id);
  const hasModels=Boolean(card && Object.keys(card.models || {}).length);
  return <article className="rail-card" data-exclusive={g.visibility==="exclusive"} data-selected={selected}>
    <button type="button" className="rail-head" disabled={g.preview} aria-pressed={selected} onClick={onSelect}>
      <GroupIcon apps={apps} size={30}/>
      <span className="rail-info">
        <span className="rail-title"><Tooltip title={g.name}><b>{g.name}</b></Tooltip><GroupFactor value={g.price_factor}/><GroupAccessBadge visibility={g.visibility}/></span>
        {g.description && <Tooltip title={g.description}><small>{g.description}</small></Tooltip>}
      </span>
      {selected && <CheckOutlined className="rail-checked" aria-hidden="true"/>}
    </button>
    {!g.preview && <div className="rail-foot">
      {live && <Faces id={'g:'+g.id}/>}
      {!cardsReady ? (
        <span className="model-placeholders rail-foot-sk" aria-label="加载模型"><i/><i/></span>
      ) : !card ? (
        <small>数据暂不可用</small>
      ) : hasModels ? (
        <Tags models={card.models} apps={apps} icons={icons} max={live ? 1 : 2}/>
      ) : card.loading ? (
        <span className="model-placeholders rail-foot-sk" aria-label="加载模型"><i/><i/></span>
      ) : (
        <small>{card.failed ? '模型加载失败' : '无匹配模型'}</small>
      )}
    </div>}
  </article>;
}

export function GroupRail({groups,groupApps,icons,loading,selected,setSelected,cards:externalCards}) {
  const [innerCards,setInnerCards]=useState(null);
  const managed = externalCards !== undefined;
  const cards = managed ? externalCards : innerCards;
  useEffect(()=>{
    watchGroups(true);
    return ()=>watchGroups(false);
  },[]);
  useEffect(()=>{
    if(managed || !groups.length) return;
    let disposed=false,busy=false,timer,attempt=0;
    async function refresh(){
      if(document.hidden || busy || disposed) return;
      clearTimeout(timer);
      let delay=60000;
      busy=true;
      try {
        const res=await api('/api/my/group-cards');
        if(!disposed) setInnerCards(res.cards || {});
        if(Object.values(res.cards || {}).some(c=>c.loading)) {
          delay=Math.min(8000,1000*2**attempt++);
        } else attempt=0;
      } catch { if(!disposed) setInnerCards(prev=>prev || {}); }
      finally {busy=false;if(!disposed) timer=setTimeout(refresh,delay);}
    }
    refresh();

    document.addEventListener('visibilitychange',refresh);
    return ()=>{disposed=true;clearTimeout(timer);document.removeEventListener('visibilitychange',refresh);};
  },[groups,managed]);
  const loadingGroups = Boolean(loading) && !groups.length;
  return <aside className="group-rail" aria-label="分组列表">
    <header className="rail-caption">
      <h2>分组列表 <span>{groups.length || '–'}</span></h2>
      {groups.some(g=>g.id===selected)
        ? <button type="button" onClick={()=>setSelected(null)}>清除筛选</button>
        : groups.length ? <span>筛选 API Key</span> : null}
    </header>
    <div className="rail-list">
    {!groups.length && (loadingGroups
      ? <div className="rail-card rail-skeleton" role="status" aria-label="正在加载分组" aria-busy="true">
          <Skeleton active title paragraph={{rows:2}}/>
        </div>
      : <div className="rail-empty">暂无分组</div>)}
    {groups.map(g=><RailCard
      key={g.id}
      g={g}
      card={cards?.[g.id]}
      cardsReady={Boolean(cards)}
      apps={groupApps[g.id] || []}
      icons={icons}
      selected={selected===g.id}
      onSelect={()=>setSelected(selected===g.id ? null : g.id)}
    />)}
    </div>
  </aside>;
}
