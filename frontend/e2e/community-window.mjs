// Browser-level regression for the persistent table using loopback-only synthetic API fixtures.
// Usage: CHROME_PATH=/path/to/chrome node frontend/e2e/community-window.mjs static/app
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import http from 'node:http';
import {spawn} from 'node:child_process';
const root=path.resolve(process.argv[2]||'static/app'), counts={room:0,lobby:0,writes:0};
const user={id:43,role:'user',username:'window_fixture',avatar:null,balance_od:0,permissions:[]};
const snapshot={id:'ddz',round_id:7,phase:'playing',stage:'play',occupied:3,capacity:3,queued:0,seated:true,
  position:0,hand:[0,1,2],turn:0,landlord:0,multiplier:15,deadline:Date.now()/1000+60,valid_actions:['play'],
  players:[{seat:0,name:user.username,mine:true,count:3},{seat:1,name:'north',count:2},{seat:2,name:'east',count:3}]};
const server=http.createServer((q,res)=>{const u=new URL(q.url,'http://localhost');
 if(u.pathname.startsWith('/api/')){
  if(q.method!=='GET')counts.writes++;
  let body={};if(u.pathname==='/api/auth/me')body={user,has_users:true,auth_config:{}};
  if(u.pathname==='/api/community/lobby'){counts.lobby++;body={rooms:[snapshot],leaders:[],now:Date.now()/1000}}
  if(u.pathname==='/api/community/rooms/ddz'){counts.room++;body={...snapshot,now:Date.now()/1000}}
  res.writeHead(200,{'Content-Type':'application/json'}).end(JSON.stringify(body));return;
 }
 const asset=u.pathname.startsWith('/static/app/')?u.pathname.slice(12):'index.html', file=path.resolve(root,asset);
 if(!file.startsWith(root+path.sep)||!fs.existsSync(file)||!fs.statSync(file).isFile()){res.writeHead(404).end();return}
 res.writeHead(200,{'Content-Type':({'.html':'text/html; charset=utf-8','.js':'application/javascript','.css':'text/css','.svg':'image/svg+xml'})[path.extname(file)]||'application/octet-stream'});
 fs.createReadStream(file).pipe(res);
});
await new Promise(ok=>server.listen(0,'127.0.0.1',ok));const origin='http://127.0.0.1:'+server.address().port, sleep=ms=>new Promise(r=>setTimeout(r,ms)),dir=fs.mkdtempSync(path.join(os.tmpdir(),'odai-winqa-'));
const exe=process.env.CHROME_PATH;if(!exe)throw Error('Set CHROME_PATH to an installed Chromium or Edge binary');
const browser=spawn(exe,['--headless','--disable-gpu','--disable-background-networking','--no-first-run','--no-default-browser-check','--remote-debugging-address=127.0.0.1','--remote-debugging-port=0','--user-data-dir='+dir,'--window-size=1280,860','about:blank'],{stdio:'ignore',windowsHide:true});
let ws;
try{let port;for(let i=0;i<150;i++){try{port=fs.readFileSync(path.join(dir,'DevToolsActivePort'),'utf8').split('\n')[0];break}catch{await sleep(100)}}assert.ok(port,'browser initialized');
 const targets=await fetch('http://127.0.0.1:'+port+'/json/list').then(r=>r.json());ws=new WebSocket(targets.find(x=>x.type==='page').webSocketDebuggerUrl);await new Promise((ok,fail)=>{ws.onopen=ok;ws.onerror=fail});
 let seq=0,pending=new Map();ws.onmessage=e=>{const m=JSON.parse(e.data);if(pending.has(m.id)){const [ok,fail]=pending.get(m.id);pending.delete(m.id);if(m.error)fail(Error(m.error.message));else ok(m.result)}};
 const cdp=(method,params={})=>new Promise((ok,fail)=>{pending.set(++seq,[ok,fail]);ws.send(JSON.stringify({id:seq,method,params}))});
 const js=async expression=>{const r=await cdp('Runtime.evaluate',{expression,awaitPromise:true,returnByValue:true,userGesture:true});if(r.exceptionDetails)throw Error(r.exceptionDetails.text);return r.result.value};
 const until=async (expr,label)=>{for(let i=0;i<120;i++){if(await js('Boolean('+expr+')'))return;await sleep(80)} throw Error(label+' '+expr)};
 const tap=async s=>{await until('document.querySelector('+JSON.stringify(s)+')?.offsetWidth','button exists');await js('document.querySelector('+JSON.stringify(s)+').click()')};
 await cdp('Page.navigate',{url:origin+'/community'});await tap('.hub-primary');await until("document.querySelectorAll('[data-card]').length===3",'initial hand');
 await tap('.odc-min');await tap('nav a[href="/profile"]');await until("location.pathname==='/profile'",'route changed');
 await until("document.querySelector('.odc-pip')?.offsetWidth && !document.querySelector('.hub')",'PiP retained outside community');
 await tap('.od-bell');await until("document.querySelector('.od-inbox')?.offsetWidth",'system modal opens');await sleep(350);
 for(const sel of ['.odc-pip','nav a[href="/community"]']){
  assert.ok(await js("(()=>{const e=document.querySelector("+JSON.stringify(sel)+"),r=e.getBoundingClientRect(),h=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);return h&&!e.contains(h)})()"),'system overlay blocks '+sel);
 }
 await js("document.querySelector('.od-inbox').closest('.ant-modal-content').querySelector('.ant-modal-close').click()");await sleep(350);
 const l=counts.lobby;await tap('.odc-pip');await until("document.querySelectorAll('[data-card]').length===3 && document.querySelector('.odc-modal')?.offsetWidth",'restored same cards');
 assert.equal(counts.lobby,l,'background lobby stayed idle');assert.equal(counts.writes,0,'opening/restoring caused no join or leave');
 await tap('.odc-modal .ant-modal-close');await sleep(700);const r=counts.room;await sleep(1450);assert.equal(counts.room,r,'closing stops polling');assert.equal(counts.writes,0,'closing does not leave seat');
 console.log('PASS navigation, host-modal pointer shielding, cross-page restore, no writes, polling lifecycle',counts);
} finally{ws?.close();browser.kill();server.closeAllConnections();server.close();}
