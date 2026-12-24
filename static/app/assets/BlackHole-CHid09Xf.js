import{r as R,j as Z}from"./react-vendor-BT541a82.js";function Y(u,p=[.192,.373,.871]){if(typeof u!="string")return p;const m=u.trim().replace(/^#/,""),l=m.length===3?m.split("").map(d=>d+d).join(""):m;return/^[0-9a-fA-F]{6}$/.test(l)?[parseInt(l.slice(0,2),16)/255,parseInt(l.slice(2,4),16)/255,parseInt(l.slice(4,6),16)/255]:p}const $=`
attribute vec2 aPos;
varying vec2 vUv;
void main() {
  vUv = aPos * 0.5 + 0.5;
  gl_Position = vec4(aPos, 0.0, 1.0);
}
`,X=`
precision highp float;

varying vec2 vUv;

uniform vec2 uRes;
uniform float uTime;
uniform vec2 uMouse;
uniform vec3 uEdgeColor;
uniform vec2 uCenter;
uniform float uSpeed;
uniform float uZoom;
uniform float uPhotonRing;
uniform float uBloom;
uniform float uContrast;
uniform float uGlow;
uniform float uOrbSize;
uniform float uDistanceFade;
uniform float uMirrorSplits;
uniform float uWarpEnabled;
uniform float uCursorIntensity;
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

float noise(vec2 p) {
  vec2 i = floor(p);
  vec2 f = fract(p);
  f = f * f * (3.0 - 2.0 * f);
  float a = hash21(i);
  float b = hash21(i + vec2(1.0, 0.0));
  float c = hash21(i + vec2(0.0, 1.0));
  float d = hash21(i + vec2(1.0, 1.0));
  return mix(mix(a, b, f.x), mix(c, d, f.x), f.y);
}

float fbm3(vec2 p) {
  float v = 0.0;
  float amp = 0.54;
  mat2 m = mat2(0.80, 0.60, -0.60, 0.80);
  for (int i = 0; i < 3; i++) {
    v += amp * noise(p);
    p = m * p * 2.05 + vec2(11.3, 6.7);
    amp *= 0.48;
  }
  return v;
}

// Fast silky domain-warped smoke (3x fbm3 = 9 noise ops, buttery 60fps)
float smokeField(vec2 p, float t) {
  vec2 q = vec2(
    fbm3(p + vec2(t * 0.14, -t * 0.08)),
    fbm3(p + vec2(-t * 0.10 + 4.7, t * 0.12 + 1.9))
  );
  return fbm3(p + 2.15 * q + vec2(t * 0.06, -t * 0.05));
}

void main() {
  float minDim = min(uRes.x, uRes.y);
  vec2 frag = (gl_FragCoord.xy - uRes * uCenter) / minDim;

  vec2 mouseShift = (uMouse - 0.5) * 0.085 * uCursorIntensity;
  vec2 p = (frag - mouseShift * 0.42) * (uZoom / 1.8);

  float t = uTime * uSpeed;
  float tilt = -0.26 + mouseShift.y * 0.75;
  vec2 pt = rot2(tilt) * p;

  float r = length(p);
  float ang = atan(p.y, p.x);

  // Event horizon & sharp photon sphere
  float rH = 0.255;
  float rPhoton = rH * 1.028;

  // Gravitational deflection warp
  float safeR = max(r, 0.065);
  float deflect = uWarpEnabled * (rH * rH * 0.78) / (safeR * safeR + 0.015);
  vec2 pLensed = p * (1.0 - min(deflect, 0.84));

  // Mirrored Einstein lensing angle
  float splitAng = ang;
  if (uMirrorSplits > 0.5) {
    float sector = TAU / max(1.0, uMirrorSplits);
    splitAng = abs(mod(ang + PI, sector) - sector * 0.5);
  }

  // Relativistic Doppler beaming (bright left-upper crescent, deeper cobalt receding rim)
  float beamDir = 2.38 + mouseShift.x * 1.9;
  float doppler = 0.46 + 0.68 * pow(0.5 + 0.5 * cos(ang - beamDir), 1.65);
  float counter = 0.22 * pow(0.5 + 0.5 * cos(ang - beamDir + PI), 2.2);
  float asym = doppler + counter;

  // Swirling polar smoke + stretched lensing ribbons
  float logR = log(max(r - rH * 0.58, 0.02));
  float swirlAng = ang + 1.08 / (r + 0.20) - t * 0.28;
  vec2 swirlUv = vec2(cos(swirlAng), sin(swirlAng)) * (1.35 + logR * 0.52);
  float smkA = smokeField(swirlUv * 1.45 + vec2(t * 0.04, -t * 0.03), t * 0.6);
  float smkB = fbm3(vec2(splitAng * 2.8 - t * 0.24, logR * 3.4 - t * 0.14) + vec2(smkA * 1.45, -smkA * 0.95));
  float smkStreak = fbm3(rot2(t * 0.06) * pLensed * 3.8 + vec2(smkA * 1.7));

  // 1) Wide sweeping equatorial accretion veil (reaches boldly behind the left glass sidebar!)
  float diskTightness = 4.6 - 1.75 * smoothstep(0.25, 1.35, abs(pt.x));
  float planeBand = exp(-pow(pt.y * diskTightness, 2.0));
  float radialDisk = smoothstep(rH * 0.86, rH * 1.12, r) * exp(-max(0.0, r - rH * 1.05) * (1.28 + uDistanceFade * 1.05));
  float diskRibbons = pow(max(0.0, smkA * 0.72 + smkStreak * 0.48 - 0.14), 1.35);
  float diskSmoke = planeBand * radialDisk * (0.30 + 1.55 * diskRibbons);

  // 2) Gravitationally bent top & bottom smoky lensing arches wrapping over the sphere
  float poleWeight = pow(abs(sin(atan(pt.y, pt.x))), 1.15);
  float lensedArcDist = abs(r - rH * (1.11 + 0.14 * abs(cos(atan(pt.y, pt.x)))));
  float archShell = exp(-pow(lensedArcDist / (0.095 + 0.05 * smkA), 2.0));
  float archSmoke = archShell * (0.38 + 0.85 * poleWeight) * smoothstep(rH * 0.94, rH * 1.02, r) * pow(max(0.0, smkB + 0.15), 1.35);

  // 3) Outer silky smoky corona (deep rich edgeColor wisps, NOT washed-out white fog)
  float outerEnv = smoothstep(rH * 0.96, rH * 1.24, r) * exp(-max(0.0, r - rH * 1.08) * (1.05 + uDistanceFade * 0.95));
  float outerWisps = outerEnv * pow(max(0.0, smkA * 0.65 + smkB * 0.55 - 0.24), 1.65) * 1.15;

  float smokeMass = (diskSmoke * 1.18 + archSmoke * 0.82 + outerWisps * 0.72) * asym;
  smokeMass = pow(max(smokeMass, 0.0), mix(1.0, 1.32, clamp((uContrast - 1.0) / 4.0, 0.0, 1.0)));

  // 4) Razor-thin glowing photon ring (crisp & jewel-like, not blown-out thick donut)
  float dP = r - rPhoton;
  float ringRazor = exp(-pow(dP / 0.0046, 2.0)) * (0.85 + 0.40 * smkStreak);
  float ringEdge = exp(-pow((r - rH * 1.005) / 0.0024, 2.0)) * 0.62;
  float ringRim = exp(-pow(max(0.0, dP) / 0.026, 1.35)) * smoothstep(rH * 0.97, rPhoton, r) * (0.55 + 0.50 * smkB);
  float ringAura = exp(-pow(max(0.0, dP) / 0.145, 1.25)) * smoothstep(rH * 0.94, rPhoton * 1.01, r) * 0.42;
  float photonIntensity = (ringRazor * 1.15 + ringEdge * 0.78 + ringRim * 0.64) * uPhotonRing * (0.62 + 0.58 * asym);

  // 5) Orbiting lensed light embers / streaks
  float particles = 0.0;
  for (int i = 0; i < 20; i++) {
    if (i >= uParticleCount) break;
    float fi = float(i);
    float seed = fract(sin(fi * 91.73 + 17.13) * 43758.5453);
    float seed2 = fract(sin(fi * 37.19 + 53.71) * 29431.2317);
    float orbitR = rH * (1.07 + uOrbSize * (0.24 + seed * 1.48));
    float omega = (0.34 + (1.0 - seed) * 0.48) / sqrt(orbitR);
    float phase = seed * TAU + t * omega * (seed2 > 0.22 ? 1.0 : -0.72);
    float inc = (seed2 - 0.5) * 0.68;

    vec2 orbFlat = vec2(cos(phase) * orbitR, sin(phase) * orbitR * (0.22 + abs(inc) * 0.52));
    vec2 orbPos = rot2(-tilt + inc * 0.52) * orbFlat;
    float zDepth = sin(phase);
    float behindLift = smoothstep(0.0, -0.8, zDepth) * exp(-abs(orbPos.x) * 3.6) * rH * 0.62;
    orbPos.y += (inc >= 0.0 ? 1.0 : -1.0) * behindLift;

    vec2 tangent = normalize(vec2(-sin(phase), cos(phase) * (0.22 + abs(inc) * 0.52)) + vec2(0.001));
    tangent = rot2(-tilt + inc * 0.52) * tangent;
    vec2 delta = p - orbPos;
    float along = dot(delta, tangent);
    float across = dot(delta, vec2(-tangent.y, tangent.x));
    float distSq = (along * along) * 0.16 + (across * across) * 3.8;

    float occ = (zDepth < 0.0 && length(orbPos) < rH * 0.96) ? 0.0 : 1.0;
    float twinkle = 0.62 + 0.38 * sin(t * 2.0 + fi * 4.9);
    particles += occ * twinkle * (uGlow * 0.0058) / (distSq + 0.0005);
  }
  particles = min(particles, 1.15) * smoothstep(rH * 0.97, rH * 1.05, r);

  // 6) Deep obsidian & vivid ODAI #315fde edgeColor palette
  vec3 edge = uEdgeColor;
  vec3 deepVoid = vec3(0.006, 0.010, 0.022);
  vec3 deepCobalt = edge * 0.26 + vec3(0.008, 0.016, 0.044);
  vec3 vividEdge = mix(edge, vec3(0.28, 0.52, 1.0), 0.24);
  vec3 electricRim = mix(edge, vec3(0.70, 0.85, 1.0), 0.48);
  vec3 hotCore = vec3(0.95, 0.98, 1.0);

  // Luminous smoky blue wing sweeping behind the left glass sidebar so refraction shines!
  float leftSmokeWing = exp(-length((frag - vec2(-0.62, 0.06)) * vec2(0.78, 1.15)) * 1.55)
    * pow(max(0.0, smkA * 0.85 + 0.22), 1.35);
  vec3 col = mix(deepVoid, deepCobalt, smoothstep(1.25, 0.24, r) * 0.42);
  col += edge * leftSmokeWing * 0.36;

  // Smoke color stays rich saturated ODAI blue, only kissing ice-white at highest peaks
  vec3 smokeCol = mix(edge * 0.62, vividEdge, smoothstep(0.06, 0.55, smokeMass));
  smokeCol = mix(smokeCol, electricRim, smoothstep(0.62, 1.45, smokeMass));
  col += smokeCol * smokeMass * (0.92 * uBloom);
  col += edge * ringAura * (1.24 * uBloom) * (0.65 + 0.45 * asym);

  // Photon ring: sharp saturated edgeColor glow with razor-thin ice-white caustic filament
  vec3 ringCol = mix(edge * 1.35, electricRim, smoothstep(0.08, 0.58, photonIntensity));
  ringCol = mix(ringCol, hotCore, smoothstep(0.68, 1.45, photonIntensity));
  col += ringCol * photonIntensity * (0.82 + 0.18 * uBloom);

  // Orbiting light particles
  col += mix(electricRim, hotCore, 0.40) * particles * uBloom;

  // 7) Event-horizon shadow core (pitch black sphere with subtle foreground smoke crossing lower lip)
  float horizonMask = smoothstep(rH * 0.978, rH * 1.008, r);
  vec3 shadowCore = vec3(0.003, 0.005, 0.012);
  float frontLip = exp(-pow((pt.y + rH * 0.19) * 16.0, 2.0))
    * smoothstep(rH * 1.04, rH * 0.22, abs(pt.x))
    * (0.28 + 0.72 * smkStreak);
  col = mix(shadowCore, col, horizonMask);
  col += mix(edge, electricRim, 0.35) * frontLip * 0.28 * asym * uBloom;

  // Filmic tone-mapping preserving vivid #315fde saturation
  col = 1.0 - exp(-col * 1.15);
  float vig = smoothstep(1.70, 0.34, length(frag * vec2(0.76, 1.0)));
  col *= (0.72 + 0.28 * vig);

  // Anti-banding dither
  float dither = (hash21(gl_FragCoord.xy + fract(uTime) * 37.0) - 0.5) / 255.0;
  col = clamp(col + dither, 0.0, 1.0);

  gl_FragColor = vec4(col, uOpacity);
}
`;function J({edgeColor:u="#315fde",speed:p=.85,zoom:m=1.82,particleCount:l=13,orbSize:d=.78,glow:S=.09,contrast:C=2.8,mirrorSplits:A=2,warpEnabled:P=!0,distanceFade:E=.32,bloom:L=1.05,photonRing:M=1.08,opacity:H=1,cursorIntensity:U=.75,center:F=[.53,.54],className:D="",style:j}){const B=R.useRef(null),T=R.useRef({edgeColor:u,speed:p,zoom:m,particleCount:l,orbSize:d,glow:S,contrast:C,mirrorSplits:A,warpEnabled:P,distanceFade:E,bloom:L,photonRing:M,opacity:H,cursorIntensity:U,center:F});return T.current={edgeColor:u,speed:p,zoom:m,particleCount:l,orbSize:d,glow:S,contrast:C,mirrorSplits:A,warpEnabled:P,distanceFade:E,bloom:L,photonRing:M,opacity:H,cursorIntensity:U,center:F},R.useEffect(()=>{var _;const n=B.current;if(!n)return;const e=n.getContext("webgl",{alpha:!1,antialias:!1,depth:!1,stencil:!1,powerPreference:"high-performance",preserveDrawingBuffer:!1});if(!e)return;const I=(i,c)=>{const t=e.createShader(i);if(e.shaderSource(t,c),e.compileShader(t),!e.getShaderParameter(t,e.COMPILE_STATUS)){const s=e.getShaderInfoLog(t);throw e.deleteShader(t),new Error(s||"BlackHole shader compile failed")}return t};let o,g,v,b;try{if(g=I(e.VERTEX_SHADER,$),v=I(e.FRAGMENT_SHADER,X),o=e.createProgram(),e.attachShader(o,g),e.attachShader(o,v),e.linkProgram(o),!e.getProgramParameter(o,e.LINK_STATUS))throw new Error(e.getProgramInfoLog(o)||"BlackHole program link failed");e.useProgram(o),b=e.createBuffer(),e.bindBuffer(e.ARRAY_BUFFER,b),e.bufferData(e.ARRAY_BUFFER,new Float32Array([-1,-1,1,-1,-1,1,1,1]),e.STATIC_DRAW);const i=e.getAttribLocation(o,"aPos");e.enableVertexAttribArray(i),e.vertexAttribPointer(i,2,e.FLOAT,!1,0,0)}catch{return}const r={uRes:e.getUniformLocation(o,"uRes"),uTime:e.getUniformLocation(o,"uTime"),uMouse:e.getUniformLocation(o,"uMouse"),uEdgeColor:e.getUniformLocation(o,"uEdgeColor"),uCenter:e.getUniformLocation(o,"uCenter"),uSpeed:e.getUniformLocation(o,"uSpeed"),uZoom:e.getUniformLocation(o,"uZoom"),uPhotonRing:e.getUniformLocation(o,"uPhotonRing"),uBloom:e.getUniformLocation(o,"uBloom"),uContrast:e.getUniformLocation(o,"uContrast"),uGlow:e.getUniformLocation(o,"uGlow"),uOrbSize:e.getUniformLocation(o,"uOrbSize"),uDistanceFade:e.getUniformLocation(o,"uDistanceFade"),uMirrorSplits:e.getUniformLocation(o,"uMirrorSplits"),uWarpEnabled:e.getUniformLocation(o,"uWarpEnabled"),uCursorIntensity:e.getUniformLocation(o,"uCursorIntensity"),uOpacity:e.getUniformLocation(o,"uOpacity"),uParticleCount:e.getUniformLocation(o,"uParticleCount")},h=typeof window<"u"&&!!((_=window.matchMedia)!=null&&_.call(window,"(prefers-reduced-motion: reduce)").matches),a={tx:.5,ty:.5,x:.5,y:.5},z=i=>{!window.innerWidth||!window.innerHeight||(a.tx=Math.min(1,Math.max(0,i.clientX/window.innerWidth)),a.ty=Math.min(1,Math.max(0,1-i.clientY/window.innerHeight)))},O=()=>{a.tx=.5,a.ty=.5},w=()=>{const i=Math.min(window.devicePixelRatio||1,1.5),c=n.getBoundingClientRect(),t=Math.max(1,Math.round((c.width||window.innerWidth)*i)),s=Math.max(1,Math.round((c.height||window.innerHeight)*i));(n.width!==t||n.height!==s)&&(n.width=t,n.height=s,e.viewport(0,0,t,s))};w(),window.addEventListener("resize",w,{passive:!0}),h||(window.addEventListener("pointermove",z,{passive:!0}),window.addEventListener("pointerleave",O,{passive:!0}));let f=0,x=!1,k=performance.now(),N=4.2;const y=i=>{var G,q;if(x)return;const c=Math.min(.05,Math.max(0,(i-k)/1e3));if(k=i,!h){N+=c;const V=1-Math.exp(-c*4.5);a.x+=(a.tx-a.x)*V,a.y+=(a.ty-a.y)*V}const t=T.current,s=Y(t.edgeColor);e.uniform2f(r.uRes,n.width,n.height),e.uniform1f(r.uTime,N),e.uniform2f(r.uMouse,a.x,a.y),e.uniform3f(r.uEdgeColor,s[0],s[1],s[2]),e.uniform2f(r.uCenter,((G=t.center)==null?void 0:G[0])??.53,((q=t.center)==null?void 0:q[1])??.54),e.uniform1f(r.uSpeed,Number(t.speed)||.85),e.uniform1f(r.uZoom,Number(t.zoom)||1.82),e.uniform1f(r.uPhotonRing,Number(t.photonRing)||1.08),e.uniform1f(r.uBloom,Number(t.bloom)||1.05),e.uniform1f(r.uContrast,Number(t.contrast)||2.8),e.uniform1f(r.uGlow,Number(t.glow)||.09),e.uniform1f(r.uOrbSize,Number(t.orbSize)||.78),e.uniform1f(r.uDistanceFade,Number(t.distanceFade)||.32),e.uniform1f(r.uMirrorSplits,Number(t.mirrorSplits)||2),e.uniform1f(r.uWarpEnabled,t.warpEnabled?1:0),e.uniform1f(r.uCursorIntensity,Number(t.cursorIntensity)||.75),e.uniform1f(r.uOpacity,Number(t.opacity??1)),e.uniform1i(r.uParticleCount,Math.max(0,Math.min(20,Math.round(Number(t.particleCount)||13)))),e.drawArrays(e.TRIANGLE_STRIP,0,4),!h&&!document.hidden&&(f=requestAnimationFrame(y))},W=()=>{x||h||(document.hidden?(cancelAnimationFrame(f),f=0):f||(k=performance.now(),f=requestAnimationFrame(y)))};return document.addEventListener("visibilitychange",W),y(performance.now()),()=>{x=!0,cancelAnimationFrame(f),document.removeEventListener("visibilitychange",W),window.removeEventListener("resize",w),window.removeEventListener("pointermove",z),window.removeEventListener("pointerleave",O);try{e.deleteBuffer(b),e.deleteProgram(o),e.deleteShader(g),e.deleteShader(v)}catch{}}},[]),Z.jsx("canvas",{ref:B,"aria-hidden":"true",className:`black-hole-canvas${D?` ${D}`:""}`,style:j})}export{J as default};
