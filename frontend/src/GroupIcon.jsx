import { LockOutlined } from '@ant-design/icons';
import LoadingIcon from './LoadingIcon';
import React from 'react';
import {factorClass,fmtFactor} from './shared';
import { HoverTooltip as Tooltip } from './hoverIntent.jsx';

export function GroupFactor({value}) {
  if(value==null)return null;
  return <span className={'group-factor factor-text '+factorClass(value)} aria-label={'分组倍率 '+fmtFactor(value)}>{fmtFactor(value)}</span>;
}


export function GroupAccessBadge({ visibility }) {
  if (visibility !== 'exclusive') return null;
  return <Tooltip title="仅授权用户及超级管理员可用"><span className="key-exclusive">
    <LockOutlined aria-hidden="true" />专属
  </span></Tooltip>;
}

export function appGroup(id) {
  return id === 'workbuddy_ai' ? 'workbuddy' : id.replace(/_global$/, '');
}

export function GroupIcon({ apps, size = 34 }) {
  const unique = new Map();
  for (const app of apps.filter(Boolean)) {
    if (!unique.has(appGroup(app.id))) unique.set(appGroup(app.id), app);
  }
  const list = [...unique.values()].slice(0, 9);

  const n = list.length;
  const layouts = {
    1: [[50,50,83]],
    2: [[31,31,66],[69,69,66]],
    3: [[50,25,55],[23,72,54],[77,72,54]],
    4: [[24,24,49],[76,26,49],[24,76,49],[76,76,49]],
    5: [[21,22,43],[79,22,43],[21,78,43],[79,78,43],[50,50,49]],
    6: [[19,24,37],[50,19,37],[81,24,37],[19,74,37],[50,80,37],[81,74,37]],
  };
  return <span className="group-glass" style={{width:size, height:size}}>
    {!n && <span style={{display:'grid',placeItems:'center',height:'100%'}}>—</span>}
    {list.map((app,i) => {
      const [x,y,d] = layouts[n]?.[i] || [17 + 33*(i%3) + (i>=6 ? (9-n)*16.5 : 0),17+33*Math.floor(i/3),34];
      const side = Math.round(size*d/100 * (n === 1 ? 1 : .86));
      return <span key={app.id} style={{position:'absolute',left:(50+(x-50)*.86)+'%',top:(50+(y-50)*.86)+'%',width:side,height:side,
        transform:'translate(-50%,-50%)', borderRadius:'30%',overflow:'hidden',background:'#fff',
        boxShadow:'0 0 0 0.7px white, 0 1px 2px #17254b30',display:'grid',placeItems:'center'}}>
        <LoadingIcon src={app.icon} size={side} fallback={app.short || app.id} />
      </span>;
    })}
  </span>;
}
