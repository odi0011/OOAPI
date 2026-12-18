// Read layout once per new hand snapshot, never per card on every clock tick.
export function measureDealtHand(container){
  return new Map(Array.from(container.children, el=>[el.dataset.card,{el,x:el.offsetLeft}]));
}
export function animateDealtHand(before,after){
  const animations=[];
  let added=0;
  for(const [key,{el,x}] of after){
    if(typeof el.animate!=='function')continue;
    const old=before.get(key);
    if(!old){
      animations.push(el.animate([
        {opacity:0,transform:'translate(10px,-16px) rotate(4deg)'},
        {opacity:1,transform:'none'}
      ],{duration:200,delay:(added++)*34,easing:'ease-out',fill:'backwards'}));
    } else if(old.x!==x){
      animations.push(el.animate([
        {transform:`translateX(${old.x-x}px)`},{transform:'none'}
      ],{duration:230,easing:'ease-out'}));
    }
  }
  return animations;
}
