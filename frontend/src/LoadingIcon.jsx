import React, { useState } from 'react';

export default function LoadingIcon({ src, size, fallback, className = '' }) {
  const [result, setResult] = useState(null);
  const state = !src ? 'error' : result?.src === src ? result.state : 'pending';
  return <span aria-hidden="true" className={`loading-icon ${className}`} data-state={state}
    style={{ width:size, height:size, fontSize:Math.max(9,Math.round(size*.48)) }}>
    {state === 'error' ? String(fallback || '?').slice(0,1).toUpperCase() :
      <img key={src} src={src} alt="" onLoad={() => setResult({src,state:'ready'})}
        onError={() => setResult({src,state:'error'})} />}
  </span>;
}
