import{r as c,j as q}from"./react-vendor-D9FgcR64.js";function A(w,b=[.192,.373,.871]){if(typeof w!="string")return b;const g=w.trim().replace(/^#/,""),f=g.length===3?g.split("").map(v=>v+v).join(""):g;return/^[0-9a-fA-F]{6}$/.test(f)?[parseInt(f.slice(0,2),16)/255,parseInt(f.slice(2,4),16)/255,parseInt(f.slice(4,6),16)/255]:b}const be=`
attribute vec2 aPos;
void main() {
  gl_Position = vec4(aPos, 0.0, 1.0);
}
`,ve=`
precision highp float;

uniform vec2 uRes;
uniform float uTime;
uniform float uIntro;
uniform float uGulp;
uniform vec2 uMouse;
uniform vec3 uBgColor;
uniform vec3 uCoreColor;
uniform vec3 uEdgeColor;
uniform float uLightMode;
uniform float uZoom;
uniform float uOrbSize;
uniform float uGlow;
uniform float uContrast;
uniform float uDistanceFade;
uniform float uMirrorSplits;
uniform float uWarpEnabled;
uniform float uBloom;
uniform float uRingIntensity;
uniform float uOpacity;
uniform int uParticleCount;

const float PI = 3.14159265359;
const float TAU = 6.28318530718;

mat2 rot2(float a) {
  float c = cos(a);
  float s = sin(a);
  return mat2(c, -s, s, c);
}

float hash21(vec2 p) {
  p = fract(p * vec2(123.34, 456.21));
  p += dot(p, p + 45.32);
  return fract(p.x * p.y);
}

// Smooth C-infinity gravitational lensing warp (zero branch cut anywhere!)
vec2 lensWarp(vec2 p, float rH, float mirrorSplits, float warpOn, float t) {
  float r = length(p);
  float safeR = max(r, rH * 0.72);
  // Einstein radial deflection: stretches rays near the horizon into sweeping curved arcs
  float radial = safeR - (rH * rH * 0.94) / safeR;
  float ang = atan(p.y, p.x);

  // Integer harmonic fold (mirrorSplits=2 => 2 symmetric lensing wings, 100% periodic across -PI/+PI)
  float m = max(1.0, floor(mirrorSplits + 0.5));
  float gravTwist = 0.65 * pow(rH / safeR, 1.25);

  // Smooth folded lensing space
  vec2 folded = vec2(
    cos(m * ang + gravTwist - 0.35),
    sin(m * ang + gravTwist - 0.35)
  ) * pow(max(0.008, radial), 0.72);

  // Blend in gravitational inversion component so ribbons sweep cleanly out to the edges of the viewport
  vec2 inv = p * (1.0 - (rH * rH) / (safeR * safeR + 0.04));
  inv = rot2(0.42 * pow(rH / safeR, 1.4) + 0.05 * sin(t * 0.25)) * inv;

  vec2 warped = mix(inv, folded, 0.52);
  return mix(p, warped, warpOn);
}

void main() {
  float minDim = min(uRes.x, uRes.y);
  vec2 uv = (gl_FragCoord.xy - 0.5 * uRes) / minDim;

  vec2 mOff = (uMouse - 0.5) * 0.05;
  vec2 p = (uv - mOff * 0.35) * uZoom;

  float r = length(p);
  float rH = 0.44;
  float px = uZoom / minDim;

  // Compute primary & gentle outer lensing coordinates (both C-infinity seam-free)
  vec2 q = lensWarp(p, rH, uMirrorSplits, uWarpEnabled, uTime);
  vec2 qOuter = rot2(-0.34) * (p * (1.0 - uWarpEnabled * (rH * rH * 0.85) / (max(r, rH * 0.8) * max(r, rH * 0.8) + 0.05)));

  // Gulp contraction + intro spin-in
  float introSpin = (1.0 - uIntro) * 2.2;
  float orbScale = (1.0 - 0.30 * uGulp) * (0.72 + 0.28 * uIntro);

  // Sequentially phased orbiting beads fuse seamlessly into long, continuous, smoky ink ribbons!
  float acc = 0.0;
  float bloomAcc = 0.0;
  float countF = max(1.0, float(uParticleCount));

  for (int i = 0; i < 30; i++) {
    if (i >= uParticleCount) break;
    float fi = float(i);
    float ratio = fi / countF;

    // Coherent harmonic stream — neighboring beads overlap smoothly into a continuous smoky ribbon
    float tHead = uTime * 0.52 + introSpin;
    float trail = fi * 0.135;
    float rad = uOrbSize * orbScale * (0.58 + 0.42 * sin(ratio * PI) + 0.14 * cos(tHead * 0.4 + fi * 0.32));
    float a1 = tHead - trail;
    float a2 = tHead * 0.72 - trail * 0.88 + 0.9;

    // Sweeping curved trajectory in warped space
    vec2 orb = vec2(
      cos(a1) * rad * 1.15 + 0.22 * cos(a2 * 2.0),
      sin(a2) * rad * 0.86 + 0.16 * sin(a1 * 1.5)
    );
    float d = length(q - orb);

    // Secondary graceful long sweeping ribbon extending smoothly across the canvas & behind glass sidebar
    vec2 orbWide = rot2(0.28 + tHead * 0.12) * vec2(
      cos(a1 * 0.85 + 1.1) * uOrbSize * orbScale * 1.48,
      sin(a1 * 0.85 + 1.1) * uOrbSize * orbScale * 0.56 + 0.18 * cos(a2)
    );
    float dWide = length(qOuter - orbWide);

    // Smooth taper at head & tail of the ribbon
    float taper = 0.52 + 0.62 * sin(ratio * PI);
    float w = uGlow * taper;

    acc += w / (d + 0.082);
    acc += (w * 0.58) / (dWide + 0.125);
    bloomAcc += (w * 1.05) / (d * d + 0.095);
    bloomAcc += (w * 0.68) / (dWide * dWide + 0.16);
  }

  // Distance gathering + generous pure-white negative space
  float distAtten = 1.0 / (1.0 + uDistanceFade * r * r * 0.68);
  float outside = smoothstep(rH - px * 0.6, rH + px * 1.6, r);

  // Subtle brightening as ribbons wrap tightly past the photon sphere
  float graze = 1.0 + 0.42 * exp(-max(0.0, r - rH) * 5.2);
  float lightVal = acc * distAtten * graze * uIntro;
  float mistVal = bloomAcc * distAtten * uBloom * uIntro;

  // Contrast curve shapes silky, seamless unbroken smoky ink ribbons with crisp white breathing space
  float ribbon = pow(max(lightVal * 0.40 - 0.56, 0.0), max(0.85, uContrast * 0.58));
  float mist = pow(max(mistVal * 0.11 - 0.17, 0.0), 1.18);

  // Delicate gossamer 1px photon ring around the white sphere; intensifies smoothly where ribbons pass behind
  float ringHair = exp(-pow((r - rH) / max(px * 1.05, 0.0014), 2.0));
  float ringSoft = exp(-pow((r - rH) / max(px * 3.4, 0.0045), 2.0)) * 0.15;
  float behind = clamp(ribbon * 0.90 + mist * 0.50, 0.0, 1.6);
  float ringAlpha = clamp((0.14 + 0.58 * smoothstep(0.04, 0.85, behind)) * (ringHair + ringSoft) * uRingIntensity * uIntro, 0.0, 0.82);

  vec3 col;
  if (uLightMode > 0.5) {
    vec3 paper = uBgColor;
    vec3 softMist = mix(paper, uEdgeColor, 0.40);
    vec3 deepInk = mix(uEdgeColor * 0.28, uCoreColor, 0.55);

    col = paper;
    col = mix(col, softMist, clamp(mist * 0.62 * outside, 0.0, 0.72));
    col = mix(col, uEdgeColor, clamp(smoothstep(0.02, 0.58, ribbon) * 0.92 * outside, 0.0, 0.94));
    col = mix(col, deepInk, clamp(smoothstep(0.42, 1.38, ribbon) * 0.90 * outside, 0.0, 0.93));

    // Pure white inner sphere + delicate hairline photon ring
    col = mix(paper, col, outside);
    vec3 ringCol = mix(mix(paper, uEdgeColor, 0.52), deepInk, smoothstep(0.08, 0.88, behind));
    col = mix(col, ringCol, ringAlpha);
  } else {
    vec3 darkCol = uBgColor;
    darkCol += uEdgeColor * mist * 0.58 * outside;
    darkCol += mix(uEdgeColor, uCoreColor, smoothstep(0.2, 1.25, ribbon)) * ribbon * 0.92 * outside;
    darkCol = mix(uBgColor, darkCol, outside);
    darkCol += mix(uEdgeColor, uCoreColor, 0.65) * ringAlpha * 1.1;
    col = 1.0 - exp(-darkCol * 1.15);
  }

  float dither = (hash21(gl_FragCoord.xy + fract(uTime) * 19.0) - 0.5) / 255.0;
  col = clamp(col + dither, 0.0, 1.0);
  gl_FragColor = vec4(col, uOpacity);
}
`,Ce=c.forwardRef(function({width:b="100%",height:g="100%",speed:f=1,zoom:v=1.8,particleCount:j=13,orbSize:Z=.75,glow:Y=.08,contrast:$=3,mirrorSplits:X=2,warpEnabled:K=!0,distanceFade:J=.35,colors:Q=["#0f1f54","#315fde"],backgroundColor:x="#ffffff",opacity:ee=1,bloom:oe=1,ringIntensity:te=1,cursorInteraction:re=!0,cursorIntensity:ne=1,intro:H=!0,paused:ie=!1,dpr:ae=2,className:T="",style:se,children:le},ue){const ce=c.useRef(null),k=c.useRef(null),u=c.useRef({introProgress:H?.35:1,gulp:0,gulpVel:0,hoverTarget:0,hoverCur:0}),m=c.useRef({});return m.current={speed:f,zoom:v,particleCount:j,orbSize:Z,glow:Y,contrast:$,mirrorSplits:X,warpEnabled:K,distanceFade:J,colors:Q,backgroundColor:x,opacity:ee,bloom:oe,ringIntensity:te,cursorInteraction:re,cursorIntensity:ne,intro:H,paused:ie,dpr:ae},c.useImperativeHandle(ue,()=>({gulp(l=1){const e=u.current;e.gulpVel+=Math.max(.2,Math.min(2.5,Number(l)||1))*4.4},replay(){u.current.introProgress=0}}),[]),c.useEffect(()=>{var z;const l=k.current;if(!l)return;const e=l.getContext("webgl",{alpha:x==="transparent",antialias:!0,depth:!1,stencil:!1,powerPreference:"high-performance"});if(!e)return;const B=(i,a)=>{const o=e.createShader(i);if(e.shaderSource(o,a),e.compileShader(o),!e.getShaderParameter(o,e.COMPILE_STATUS)){const r=e.getShaderInfoLog(o);throw e.deleteShader(o),new Error(r||"BlackHole shader compile failed")}return o};let t,C,y,S;try{if(C=B(e.VERTEX_SHADER,be),y=B(e.FRAGMENT_SHADER,ve),t=e.createProgram(),e.attachShader(t,C),e.attachShader(t,y),e.linkProgram(t),!e.getProgramParameter(t,e.LINK_STATUS))throw new Error(e.getProgramInfoLog(t)||"BlackHole link failed");e.useProgram(t),S=e.createBuffer(),e.bindBuffer(e.ARRAY_BUFFER,S),e.bufferData(e.ARRAY_BUFFER,new Float32Array([-1,-1,1,-1,-1,1,1,1]),e.STATIC_DRAW);const i=e.getAttribLocation(t,"aPos");e.enableVertexAttribArray(i),e.vertexAttribPointer(i,2,e.FLOAT,!1,0,0)}catch{return}const n={uRes:e.getUniformLocation(t,"uRes"),uTime:e.getUniformLocation(t,"uTime"),uIntro:e.getUniformLocation(t,"uIntro"),uGulp:e.getUniformLocation(t,"uGulp"),uMouse:e.getUniformLocation(t,"uMouse"),uBgColor:e.getUniformLocation(t,"uBgColor"),uCoreColor:e.getUniformLocation(t,"uCoreColor"),uEdgeColor:e.getUniformLocation(t,"uEdgeColor"),uLightMode:e.getUniformLocation(t,"uLightMode"),uZoom:e.getUniformLocation(t,"uZoom"),uOrbSize:e.getUniformLocation(t,"uOrbSize"),uGlow:e.getUniformLocation(t,"uGlow"),uContrast:e.getUniformLocation(t,"uContrast"),uDistanceFade:e.getUniformLocation(t,"uDistanceFade"),uMirrorSplits:e.getUniformLocation(t,"uMirrorSplits"),uWarpEnabled:e.getUniformLocation(t,"uWarpEnabled"),uBloom:e.getUniformLocation(t,"uBloom"),uRingIntensity:e.getUniformLocation(t,"uRingIntensity"),uOpacity:e.getUniformLocation(t,"uOpacity"),uParticleCount:e.getUniformLocation(t,"uParticleCount")},h=typeof window<"u"&&!!((z=window.matchMedia)!=null&&z.call(window,"(prefers-reduced-motion: reduce)").matches),s={tx:.5,ty:.5,x:.5,y:.5},F=i=>{if(!m.current.cursorInteraction||!window.innerWidth||!window.innerHeight)return;s.tx=Math.min(1,Math.max(0,i.clientX/window.innerWidth)),s.ty=Math.min(1,Math.max(0,1-i.clientY/window.innerHeight));const a=s.tx-.5,o=s.ty-.5;u.current.hoverTarget=Math.hypot(a,o)<.36?1:.25},U=()=>{s.tx=.5,s.ty=.5,u.current.hoverTarget=0},O=i=>{var o,r;if(!m.current.cursorInteraction||(r=(o=i.target)==null?void 0:o.closest)!=null&&r.call(o,".app-sider, .ant-drawer, button, a"))return;const a=Math.max(.2,Math.min(3,Number(m.current.cursorIntensity)||1));u.current.gulpVel+=4.2*a},R=()=>{const i=Math.min(window.devicePixelRatio||1,Number(m.current.dpr)||2,1.75),a=l.getBoundingClientRect(),o=Math.max(1,Math.round((a.width||window.innerWidth)*i)),r=Math.max(1,Math.round((a.height||window.innerHeight)*i));(l.width!==o||l.height!==r)&&(l.width=o,l.height=r,e.viewport(0,0,o,r))};R(),window.addEventListener("resize",R,{passive:!0}),h||(window.addEventListener("pointermove",F,{passive:!0}),window.addEventListener("pointerleave",U,{passive:!0}),window.addEventListener("pointerdown",O,{passive:!0}));let d=0,M=!1,E=performance.now(),N=5.2;h&&(u.current.introProgress=1);const L=i=>{var D,G;if(M)return;const a=Math.min(.05,Math.max(0,(i-E)/1e3));E=i;const o=m.current,r=u.current;if(!h&&!o.paused){const de=1-Math.exp(-a*4);r.hoverCur+=(r.hoverTarget-r.hoverCur)*de;const pe=o.cursorInteraction?Number(o.cursorIntensity??1):0,ge=1+r.hoverCur*.72*pe;N+=a*(Number(o.speed)||1)*ge,o.intro&&r.introProgress<1?r.introProgress=Math.min(1,r.introProgress+Math.max(a,.04)*1.6):o.intro||(r.introProgress=1);const he=-28*r.gulp-6.2*r.gulpVel;r.gulpVel+=he*a,r.gulp+=r.gulpVel*a,Math.abs(r.gulp)<1e-4&&Math.abs(r.gulpVel)<1e-4&&(r.gulp=0,r.gulpVel=0);const _=1-Math.exp(-a*5);s.x+=(s.tx-s.x)*_,s.y+=(s.ty-s.y)*_}const p=o.backgroundColor==="transparent"?[1,1,1]:A(o.backgroundColor,[1,1,1]),fe=.2126*p[0]+.7152*p[1]+.0722*p[2],V=o.backgroundColor==="transparent"||fe>.5?1:0,P=A((D=o.colors)==null?void 0:D[0],V?[.06,.12,.33]:[1,1,1]),I=A((G=o.colors)==null?void 0:G[1],[.192,.373,.871]),me=1-Math.pow(1-r.introProgress,3);e.uniform2f(n.uRes,l.width,l.height),e.uniform1f(n.uTime,N),e.uniform1f(n.uIntro,me),e.uniform1f(n.uGulp,Math.max(-.25,Math.min(1,r.gulp))),e.uniform2f(n.uMouse,s.x,s.y),e.uniform3f(n.uBgColor,p[0],p[1],p[2]),e.uniform3f(n.uCoreColor,P[0],P[1],P[2]),e.uniform3f(n.uEdgeColor,I[0],I[1],I[2]),e.uniform1f(n.uLightMode,V),e.uniform1f(n.uZoom,Number(o.zoom)||1.8),e.uniform1f(n.uOrbSize,Number(o.orbSize)||.75),e.uniform1f(n.uGlow,Number(o.glow)||.08),e.uniform1f(n.uContrast,Number(o.contrast)||3),e.uniform1f(n.uDistanceFade,Number(o.distanceFade)||.35),e.uniform1f(n.uMirrorSplits,Number(o.mirrorSplits)||2),e.uniform1f(n.uWarpEnabled,o.warpEnabled?1:0),e.uniform1f(n.uBloom,Number(o.bloom)||1),e.uniform1f(n.uRingIntensity,Number(o.ringIntensity)||1),e.uniform1f(n.uOpacity,Number(o.opacity??1)),e.uniform1i(n.uParticleCount,Math.max(1,Math.min(30,Math.round(Number(o.particleCount)||13)))),e.drawArrays(e.TRIANGLE_STRIP,0,4),!h&&!document.hidden&&(d=requestAnimationFrame(L))},W=()=>{M||h||(document.hidden?(cancelAnimationFrame(d),d=0):d||(E=performance.now(),d=requestAnimationFrame(L)))};return document.addEventListener("visibilitychange",W),L(performance.now()),()=>{M=!0,cancelAnimationFrame(d),document.removeEventListener("visibilitychange",W),window.removeEventListener("resize",R),window.removeEventListener("pointermove",F),window.removeEventListener("pointerleave",U),window.removeEventListener("pointerdown",O);try{e.deleteBuffer(S),e.deleteProgram(t),e.deleteShader(C),e.deleteShader(y)}catch{}}},[x]),q.jsxs("div",{ref:ce,className:`black-hole-root${T?` ${T}`:""}`,style:{width:b,height:g,position:"relative",overflow:"hidden",...se},children:[q.jsx("canvas",{ref:k,"aria-hidden":"true",className:"black-hole-canvas"}),le]})});export{Ce as default};
