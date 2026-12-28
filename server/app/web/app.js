'use strict';
const $ = id=>document.getElementById(id);
const names={home:'服务概览',sources:'音源管理',users:'用户管理',settings:'系统设置'};
const providers={netease:'网易云音乐',qishui:'汽水音乐'};
const state={tab:'home',initialized:false,data:null,people:null,sources:null,page:1,query:'',task:0,repoAddress:'https://github.com/pdone/lx-music-source',repoItems:null,repoEnabled:true,createEnabled:true,importEnabled:true,repoOlderOpen:false,repoRawOpen:false,importMode:'repo',repoProbeLogs:{},repoProbeRun:null,sourceProbeLogs:{},ownedProbeRun:null,scrollPlatform:false,settingsOpen:{},accountStatus:{},librarySummary:'',playbackSummary:'',songCacheSummary:''};
// UI state that survives a page reload (tab, repo list, probe verdicts,
// expand/checkbox choices). Metadata only: probe tokens and script bodies
// are never persisted; a restored verdict re-probes before importing.
const UI_KEY='imun-admin-ui';
function saveUI(){
 try{
  const logs={};
  for(const [url,log] of Object.entries(state.repoProbeLogs))
   if(log.status!=='probing')logs[url]={status:log.status,message:log.message,at:log.at,durationMs:log.durationMs||0,capabilities:log.capabilities||null};
  const run=state.repoProbeRun,ownedRun=state.ownedProbeRun;
  sessionStorage.setItem(UI_KEY,JSON.stringify({tab:state.tab,repoAddress:state.repoAddress,
   repoItems:state.repoItems,repoProbeLogs:logs,
   repoProbeRun:run&&!run.running?{total:run.total,done:run.done,ok:run.ok,failed:run.failed,skipped:run.skipped,stopped:!!run.stopped,running:false}:null,
   ownedProbeRun:ownedRun&&!ownedRun.running?{total:ownedRun.total,done:ownedRun.done,ok:ownedRun.ok,failed:ownedRun.failed,skipped:ownedRun.skipped,stopped:!!ownedRun.stopped,running:false}:null,
   sourceProbeLogs:Object.fromEntries(Object.entries(state.sourceProbeLogs).filter(([,log])=>log.status!=='probing')),
   repoEnabled:state.repoEnabled,createEnabled:state.createEnabled,importEnabled:state.importEnabled,
   repoOlderOpen:state.repoOlderOpen,repoRawOpen:state.repoRawOpen,importMode:state.importMode,settingsOpen:state.settingsOpen}));
 }catch(e){/* storage full/blocked: UI state is best-effort */}
}
function restoreUI(){
 try{
  const saved=JSON.parse(sessionStorage.getItem(UI_KEY)||'null');
  if(!saved)return;
  // The old platform tab moved into settings; a saved platform tab
  // lands on the platform-accounts section there instead of nowhere.
  if(saved.tab==='music'){state.tab='settings';state.scrollPlatform=true}
  else if(names[saved.tab])state.tab=saved.tab;
  if(typeof saved.repoAddress==='string'&&saved.repoAddress)state.repoAddress=saved.repoAddress;
  if(Array.isArray(saved.repoItems))state.repoItems=saved.repoItems.filter(item=>
   item&&typeof item==='object'&&typeof item.name==='string'&&typeof item.url==='string')
   .map(item=>({...item,
     version:typeof item.version==='string'?item.version:'',
     path:typeof item.path==='string'?item.path:item.url,
     sha:typeof item.sha==='string'?item.sha:'',
     existing_version:typeof item.existing_version==='string'?item.existing_version:'',
     warning:typeof item.warning==='string'?item.warning:'',
     // A persisted "false" string is truthy: the row read
     // 已导入/更新 with no way to import it.
     imported:item.imported===true,update:item.update===true,
     latest:item.latest===true,direct:item.direct===true,
     ambiguous:item.ambiguous===true,
     existing_enabled:typeof item.existing_enabled==='boolean'?item.existing_enabled:null,
     version_downgrade:item.version_downgrade===true}));
  // Persisted logs/runs are untrusted shapes (older build,
  // hand-edited storage): a non-string status/message or a
  // NaN count used to render "undefined"/"NaN%" into the
  // probe bars instead of starting fresh for that entry.
  const cleanLogs=logs=>{
   if(!logs||typeof logs!=='object')return {};
   const out={};
   for(const [key,log] of Object.entries(logs)){
    if(!log||typeof log!=='object')continue;
    if(!['ok','failed','skipped'].includes(log.status))continue;
    out[key]={status:log.status,
     message:typeof log.message==='string'?log.message:'',
     at:Number.isFinite(log.at)?log.at:Date.now(),
     durationMs:Number.isFinite(log.durationMs)?log.durationMs:0,
     capabilities:log.capabilities&&typeof log.capabilities==='object'?log.capabilities:null};
   }
   return out;
  };
  const cleanRun=run=>{
   if(!run||typeof run!=='object')return null;
   const num=v=>Number.isFinite(v)&&v>=0?Math.floor(v):0;
   return {total:num(run.total),done:num(run.done),ok:num(run.ok),
    failed:num(run.failed),skipped:num(run.skipped),
    stopped:!!run.stopped,running:false};
  };
  state.repoProbeLogs=cleanLogs(saved.repoProbeLogs);
  state.repoProbeRun=cleanRun(saved.repoProbeRun);
  state.ownedProbeRun=cleanRun(saved.ownedProbeRun);
  state.sourceProbeLogs=cleanLogs(saved.sourceProbeLogs);
  for(const key of ['repoEnabled','createEnabled','importEnabled','repoOlderOpen','repoRawOpen'])
   if(typeof saved[key]==='boolean')state[key]=saved[key];
  if(['repo','paste','raw'].includes(saved.importMode))state.importMode=saved.importMode;
  if(saved.settingsOpen&&typeof saved.settingsOpen==='object')
   for(const key of ['accounts','config','maintenance','library','playback','errors','events'])
    if(typeof saved.settingsOpen[key]==='boolean')state.settingsOpen[key]=saved.settingsOpen[key];
 }catch(e){/* corrupted storage: start fresh */}
}
restoreUI();
// Legacy platform deep links land on the settings platform section.
if(['#music','#platform','#platform-accounts'].includes(location.hash)){
 state.tab='settings';state.scrollPlatform=true;
}
const esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmt=n=>Number(n||0).toLocaleString('zh-CN');
const fmtBytes=n=>{
 if(n==null||!Number.isFinite(Number(n)))return '—';
 let v=Number(n);const units=['B','KB','MB','GB','TB'];
 let u=0;while(v>=1024&&u<units.length-1){v/=1024;u++}
 return (u===0?fmt(v):v.toFixed(v>=100?0:v>=10?1:2))+' '+units[u];
};
const fmtMs=ms=>ms==null?'—':ms<1000?fmt(ms)+' 毫秒':(ms/1000).toFixed(1)+' 秒';
// The console CSP is style-src 'self', which blocks style attributes
// in markup (verified in a real browser: grids silently collapsed).
// Per-element styles therefore ride in data-css and are applied via
// CSSOM, which CSP does not block. One observer covers every render
// path (refresh, async panels, modal) with no call-site bookkeeping.
const applyCss=root=>{
 if(root.nodeType!==1)return;
 if(root.dataset?.css){root.style.cssText=root.dataset.css;delete root.dataset.css}
 root.querySelectorAll?.('[data-css]').forEach(el=>{
  el.style.cssText=el.dataset.css;delete el.dataset.css});
};
new MutationObserver(mutations=>{
 for(const m of mutations)for(const node of m.addedNodes)applyCss(node);
}).observe(document.body,{childList:true,subtree:true});
const stamp=t=>new Date(typeof t==='number'?t*1000:t).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false});
const icon=key=>`<svg aria-hidden="true"><use href="#${key}"/></svg>`;
const chip=(s,cls='')=>`<span class="chip ${cls}">${esc(s)}</span>`;
const button=(action,label,cls='',id='',disabled=false)=>`<button type="button" data-action="${action}" data-id="${esc(id)}" class="${cls}"${disabled?' disabled':''}>${esc(label)}</button>`;
// Script headers variously declare @version 1.2.3 or @version v1.2.3;
// display exactly one leading v either way.
const versionLabel=v=>v?(/^v/i.test(v)?v:'v'+v):'';
const row=(title,text,value='')=>`<div class="row"><div><b>${esc(title)}</b><small>${esc(text)}</small></div>${value}</div>`;
const wave=document.querySelector('.wave');
for(let i=0;i<88;i++){
 const x=i*7,y=103+25*Math.sin(i*.108+1),height=8+Math.pow(Math.sin(i*.087+.5),2)*113+31*Math.pow(Math.sin(i*.47),2);
 const bar=document.createElementNS('http://www.w3.org/2000/svg','rect');
 for(const [attr,value] of Object.entries({x,y:y-height/2,width:3.8,height,rx:2,opacity:.52+.44*Math.sin(i*.049)**2}))bar.setAttribute(attr,value);
 wave.appendChild(bar);
}
let timer;
function notify(text){$('notice').textContent=text;$('notice').hidden=false;clearTimeout(timer);timer=setTimeout(()=>$('notice').hidden=true,3300)}
async function api(path,body,signal){
 const options={credentials:'same-origin',cache:'no-store',redirect:'error'};
 if(body!==undefined)Object.assign(options,{method:'POST',headers:{'Content-Type':'application/json','X-Imun-Console':'1'},body:JSON.stringify(body)});
 const controller=new AbortController();options.signal=controller.signal;
 const onAbort=()=>controller.abort();
 if(signal){if(signal.aborted)controller.abort();else signal.addEventListener('abort',onAbort,{once:true})}
 // Abort margins must clear the server's own budgets, or a
 // slow-but-live operation is misjudged as dead: probe-request
 // forwards a script-chosen timeout up to the 30s server cap
 // (plus DNS/redirect overhead before that budget starts);
 // repo-list can wait out a single-flight listing (20s) and then
 // run its own (20s); provider check runs 18s server-side;
 // script import/probe fetches allow 15s; backup of a grown
 // database outruns a minute. Default 30s, slow paths more.
 const abortMs=path==='backup'?120000
  :path==='audio-sources/probe-request'?45000
  :path==='audio-sources/repo-list'?50000
    :path.startsWith('song-cache')?120000
  :path.startsWith('providers/')?30000
  :30000;
 const timer=setTimeout(()=>controller.abort(),abortMs);
 let r,data;
 try{
  r=await fetch('./api/'+path,options);
  data=await r.json().catch(()=>null);
 }catch(e){
  if(signal?.aborted)throw Object.assign(Error('已停止'),{name:'AbortError',aborted:true});
  throw Object.assign(Error((controller.signal.aborted?'请求超时':'网络连接失败')+(body===undefined?'，请重试':'，请刷新核实操作结果')),{retryable:true})}
 finally{clearTimeout(timer);if(signal)signal.removeEventListener('abort',onAbort)}
 if(!r.ok){
  if(r.status===401 && !$('shell').hidden){showLogin(true,true);$('authError').textContent='登录已过期，请重新登录。'}
  const retryAfter=r.headers.get('Retry-After');
  const detail=typeof data?.detail==='string'?data.detail:r.status===422?'输入有误或页面已过期，请检查或刷新页面':r.status===429?'操作频繁，请稍后再试':[502,503].includes(r.status)?'服务暂时不可用，请稍后重试':r.status===504?'服务响应超时，请稍后重试':'';
  throw Object.assign(Error(detail+(r.status===429&&retryAfter?`（约 ${retryAfter} 秒后可重试）`:'') || `请求失败（${r.status}）`),{status:r.status,retryable:[502,503,504].includes(r.status)&&!data?.detail});
 }
 if(!data)throw Error("未收到有效响应，请刷新后核实");
 return data;
}
function showLogin(initialized,clearUI=false){
 clearAccountTimers();
 state.initialized=initialized;state.task++;state.people=state.data=state.sources=null;state.query='';state.page=1;
 if(state.repoProbeRun){state.repoProbeRun.stop=true;state.repoProbeRun.controller?.abort()}
 if(state.ownedProbeRun){state.ownedProbeRun.stop=true;state.ownedProbeRun.controller?.abort()}
 if(clearUI){state.tab='home';state.repoItems=null;state.repoProbeLogs={};state.repoProbeRun=null;state.ownedProbeRun=null;state.sourceProbeLogs={};state.settingsOpen={};
  try{sessionStorage.removeItem(UI_KEY)}catch(e){}}
 // A plain reload while signed out keeps the saved tab/repo state so it
 // is still there after signing back in; logout/expiry clears it.
 pendingModals=[];
 if($('modal').open)$('modal').close();
 $('content').replaceChildren();$('starting').hidden=$('shell').hidden=true;$('auth').hidden=false;$('login').reset();
 $('codeLabel').hidden=$('confirmLabel').hidden=initialized;$('code').required=$('confirm').required=!initialized;
 $('password').maxLength=initialized?256:128; $('password').minLength=initialized?1:10; $('password').placeholder=initialized?'请输入管理员密码':'10 到 128 位';
 $('password').autocomplete=initialized?'current-password':'new-password';
 $('authTitle').textContent=initialized?'管理员登录':'设置管理员密码';
 $('pwLabel').textContent=initialized?'管理员密码':'新密码';
 $('authHelp').textContent=initialized?'此入口仅供服务管理员使用。':'首次使用需要一次性激活码。激活后，使用你设置的密码登录。';
 $('enter').textContent=initialized?'登录管理中心':'激活并进入管理中心';$('authError').textContent='';
}
let loginBusy=false;
$('login').onsubmit=async e=>{
 e.preventDefault();if(loginBusy)return;loginBusy=true;
 const password=$('password').value;
 if(!state.initialized && password!==$('confirm').value){$('authError').textContent='两次输入的密码不一致';loginBusy=false;return}
 $('enter').disabled=true;$('authError').textContent='';
 try{await api(state.initialized?'login':'activate',state.initialized?{password}:{code:$('code').value.trim(),password});$('login').reset();await enter()}
 catch(err){$('authError').textContent=err.message}
 finally{loginBusy=false;$('enter').disabled=false}
};
$('logout').onclick=async()=>{try{await api('logout',{});showLogin(true,true)}catch(err){notify(err.message)}};
async function enter(){$('auth').hidden=$('starting').hidden=true;$('shell').hidden=false;await refresh()}
let confirmAction,modalBusy=false,pendingModals=[],modalHooks=null;
function modal(title,description,action,fields='',label='确认',hooks=null){
 // An async completion (force-import prompt) landing while
 // another dialog is open used to throw InvalidStateError
 // from showModal and lose the prompt entirely; queue it.
 // The queue is a list: a third prompt used to overwrite
 // the second. hooks.onOpen runs once the dialog is
 // actually shown (callers filling fields must not touch
 // the previous dialog's), hooks.onClose on close.
 if($('modal').open){pendingModals.push([title,description,action,fields,label,hooks]);return false}
 $('opTitle').textContent=title;$('opDescription').textContent=description;$('fields').innerHTML=fields;
 $('opError').textContent='';$('confirmOp').textContent=label;confirmAction=action;modalHooks=hooks;$('modal').showModal();
 if(hooks?.onOpen)hooks.onOpen();
 return true;
}
$('modal').onclose=()=>{$('fields').replaceChildren();$('modal').classList.remove('wide');confirmAction=null;
 const hooks=modalHooks;modalHooks=null;
 if(hooks?.onClose)hooks.onClose();
 if(pendingModals.length)modal(...pendingModals.shift())};
// Esc during an in-flight operation used to close the dialog
// and clear the form while the action still applied -- the
// admin believed it was cancelled. Refuse to close until it
// settles (the buttons are already disabled the same way).
$('modal').oncancel=e=>{if(modalBusy)e.preventDefault()};
$('cancel').onclick=()=>{if(!modalBusy)$('modal').close()};
$('operation').onsubmit=async e=>{
 e.preventDefault();if(!confirmAction||modalBusy)return;
 modalBusy=true;
 $('confirmOp').disabled=$('cancel').disabled=true;
 try{const done=await confirmAction();$('modal').close();notify(typeof done==='string'&&done?done:'操作已完成');await refresh()}
 catch(err){$('opError').textContent=err.message}finally{modalBusy=false;$('confirmOp').disabled=$('cancel').disabled=false}
};
const passwordField=(id,text,min=10,current=false,max=128)=>`<label>${text}<input type="password" autocomplete="${current?'current-password':'new-password'}" id="${id}" required minlength="${min}" maxlength="${max}" placeholder="${current?'请输入原密码':'至少 10 位'}"></label>`;
const pair=min=>passwordField('newPass','新密码',min)+passwordField('repeat','确认新密码',min);
function checkedPassword(){if($('newPass').value!==$('repeat').value)throw Error('两次密码不一致');return $('newPass').value}
function savePatch(changes,label='设置已保存'){
 const expected=Object.fromEntries(Object.keys(changes).map(k=>[k,state.data.settings[k]]));
 return async()=>{await api('settings',{changes,expected});return label};
}
function metric(title,value,sub){return `<article class="metric"><p>${title}</p><strong>${fmt(value)}</strong><small>${esc(sub)}</small></article>`}
function home(d){
 const last=d.traffic.at(-1),peak=Math.max(1,...d.traffic.map(x=>x.requests));
 const total=Object.values(d.favorites).reduce((a,b)=>a+b,0);
 const bars=d.traffic.map(x=>{const h=128*x.requests/peak;return `<div><b>${fmt(x.requests)}</b><svg viewBox="0 0 25 128" aria-hidden="true"><rect fill="#f4f3f1" width="25" height="128" rx="6"/><rect fill="${x===last?'#ec4c3d':'#f59885'}" y="${128-h}" width="25" height="${h}" rx="5"/></svg><small>${x===last?'今天':x.day.slice(5).replace('-','/')}</small></div>`}).join('');
 const breakdown=(d.today_error_breakdown||[]).slice(0,4)
  .map(e=>`${e.code}×${fmt(e.count)}`).join('、');
 return `<article class="panel platform-panel"><div class="panel-head"><h2>平台状态</h2>${button('platform','平台管理')}</div>${Object.entries(providers).map(([k,name])=>`<div class="row platform-row" data-platform="${k}"><div class="service"><span class="mark ${k}">${icon('music')}</span><div class="platform-title"><b>${esc(name)}</b><small class="platform-sub">正在查询…</small></div></div><span class="badge gray platform-badge">查询中</span></div>`).join('')}</article>
 <div class="metrics">${metric('注册用户',d.users,'已禁用 '+fmt(d.disabled)+' 人')}${metric('今日新增',d.new,'北京时间 0 点起')}${metric('收藏总量',total,'歌曲、歌单等 5 类')}${metric('今日请求',last.requests,'失败 '+fmt(last.errors)+' 次'+(breakdown?'（'+breakdown+'）':''))}</div>
 <article class="panel"><div class="between"><h2>近 7 天请求量</h2>${chip('运行中')}</div><p>只统计 App 接口（/v1），不含管理后台与探活请求；失败含未登录 401 与上游错误，构成见今日请求下方与设置页异常接口</p><div class="chart">${bars}</div><small>服务启动于 ${stamp(d.started)}</small></article>`;
}
function users(){const {items,page,total}=state.people;return `<article class="panel">
 <form id="filter"><input type="search" maxlength="120" value="${esc(state.query)}" placeholder="按邮箱或名字查找用户" aria-label="查找用户"><button>搜索</button></form>
 <small>共 ${fmt(total)} 个用户</small>
 ${items.map(u=>`<div class="row user"><div><b>${esc(u.display_name||u.email)}</b> ${u.active?chip('正常'):chip('已禁用','warn')}<small>${u.display_name?esc(u.email)+' · ':''}#${u.id} · 注册于 ${u.since?stamp(u.since):'未知'} · ${fmt(u.favorites)} 项收藏</small></div><div class="actions">${button('reset','重置密码','',u.id)}${button('toggle',u.active?'禁用':'启用',u.active?'danger':'',u.id)}</div></div>`).join('') || `<div class="empty">${icon('users')}${state.query?'没有匹配的用户':'还没有注册用户'}</div>`}
 <div class="between pager"><button data-action="prev" ${page<=1?'disabled':''}>上一页</button><small>${page} / ${Math.max(1,Math.ceil(total/20))}</small><button data-action="next" ${page*20>=total?'disabled':''}>下一页</button></div></article>`}
// Settings sections are fold cards: collapsed by default, the whole
// title row toggles, open state survives reload via sessionStorage.
const foldOpen=key=>!!state.settingsOpen[key];
function accountsSummary(){
 const short={netease:'网易云',qishui:'汽水'};
 return Object.keys(providers).map(k=>{
  const st=state.accountStatus[k];
  return short[k]+(st==null?'查询中':st);
 }).join(' · ');
}
function fold(key,title,summary,body,attrs=''){
 const open=foldOpen(key);
 return `<article class="panel fold${open?' open':''}" data-fold="${key}" ${attrs}>
 <button type="button" class="fold-head" data-fold-toggle="${key}" aria-expanded="${open}" aria-controls="fold-${key}">
 <span class="fold-title"><span class="fold-name">${esc(title)}</span><small class="fold-summary"${key==='accounts'?' id="accountsSummary"':''}>${esc(summary)||'&nbsp;'}</small></span>
 <svg class="fold-chevron" viewBox="0 0 24 24" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg></button>
 <div class="fold-body" id="fold-${key}"><div class="fold-inner">${body}</div></div></article>`;
}
function settings(d){
 const s=d.settings;
 const number=(key,name,min,max)=>`<label class="row"><div>${name}<small>${min} 到 ${max}</small></div><input type="number" required step="1" min="${min}" max="${max}" name="${key}" value="${s[key]}"></label>`;
 return fold('accounts','平台账户',accountsSummary(),'<div class="account-grid"></div>','id="platformAccounts"')
 +fold('config','服务设置',s.registration?'开放注册':'关闭注册',`<form id="config">
 <label class="row"><div>开放注册<small>${d.registration_locked?'已在服务器锁定':'关闭后已注册用户仍可登录'}</small></div><input type="checkbox" name="registration" ${s.registration?'checked':''} ${d.registration_locked?'disabled':''}></label>
 ${Object.entries(providers).map(([k,name])=>{const info=d.providers?.[k]||{};const probe=info.probe?`上次目录测试：${esc(info.probe.detail||'')}（${stamp(info.probe.at)}）`:'尚未做目录测试';return `<label class="row"><div>${name}目录<small>${s[k]?'开放中':'已暂停，App 端该平台不可用'} · ${probe}</small></div><input type="checkbox" name="${k}" ${s[k]?'checked':''}></label>
 <label class="row"><div>${name}授权目录<small>${info.available?'已配置有效的合作目录':'未配置有效的合作目录，不能开启'}</small></div><input type="checkbox" name="${k}_licensed" ${s[k+'_licensed']?'checked':''} ${!info.available&&!s[k+'_licensed']?'disabled':''}></label>
 <div class="row"><div>${name}目录测试<small>抽查推荐歌单能否打开，暂停期间也可测</small></div>${button('providerCheck','测试目录','',k)}</div>`}).join('')}
 ${number('shelf_seconds','推荐缓存（秒）',30,3600)}${number('detail_seconds','歌单详情缓存（秒）',30,7200)}${number('per_minute','每个来源 IP 每分钟 App 接口请求数（不含登录、后台与健康检查）',30,600)}<div class="actions"><button class="primary">保存设置</button></div></form>`)
 +fold('maintenance','维护',state.songCacheSummary||`缓存 ${fmt(d.cache_size)}/${fmt(d.cache_limit)} 条 · 备份 ${fmt(d.backups.length)} 份`,
  row('管理员密码','修改后其他设备将退出登录',button('password','修改'))
 +row('目录响应缓存',`${d.cache_size} / ${d.cache_limit} 条`,button('cache','清空缓存'))
 +'<div id="songCachePanel"></div>'
 +row('数据库备份',d.backup_supported?'保存在服务器，保留最近 10 份；含音源与设置，不含网易/汽水平台登录态（恢复到新机器后需重新扫码）':'请使用数据库托管服务提供的备份功能',d.backup_supported?button('backup','立即备份'):'')
 +d.backups.map(b=>row(stamp(b.at)+' · '+Math.ceil(b.bytes/1024)+' KB',b.name)).join(''))
 +fold('library','本地歌单',state.librarySummary,'<div id="libraryPanel"></div>')
 +fold('playback','播放日志',state.playbackSummary,'<div id="playbackPanel"></div>')
 +historyPanel('errors','异常接口')+historyPanel('events','操作日志');
}
function historyPanel(kind,title){
 return fold(kind,title,state[kind+'Summary']||'',`<div data-history="${kind}">
 <div class="controls"><input type="date" aria-label="${title}日期">${button('day','筛选')}${button('allDays','全部')}</div>
 <div class="entries" aria-live="polite">加载中…</div></div>`);
}
async function loadHistory(panel,page,day){
 const kind=panel.dataset.history, box=panel.querySelector('.entries');
 const token=String(Number(panel.dataset.request||0)+1);panel.dataset.request=token;
 box.textContent='加载中…';
 try{
  const result=await api(`logs?kind=${kind}&page=${page}`+(day?'&day='+encodeURIComponent(day):''));
  if(!panel.isConnected||panel.dataset.request!==token)return;
  panel.dataset.day=day;
  if(typeof result.total==='number'){state[kind+'Summary']='共 '+fmt(result.total)+' 条';
   const sum=panel.closest('.fold')?.querySelector('.fold-summary');
   if(sum)sum.textContent=state[kind+'Summary']}
  const rows=result.items.map(e=>kind==='errors'?row(e.route,stamp(e.at),`<b>${fmt(e.count)} 次</b>`):row(e.action,e.target,`<small>${stamp(e.at)}</small>`)).join('');
  box.innerHTML=(rows||'<div class="empty">暂无记录</div>')+`<div class="between">${result.page>1?button('logPage','上一页','',result.page-1):'<span></span>'}<small>${result.page} / ${result.pages}</small>${result.page<result.pages?button('logPage','下一页','',result.page+1):'<span></span>'}</div>`;
 }catch(err){if(panel.dataset.request===token)box.textContent=err.message+'，点击筛选重试'}
}
function captureSourceForm(){
 const create=$('srcCreate'),imp=$('srcImport'),repo=$('srcRepo');
 if(create)state.createEnabled=create.elements.enabled.checked;
 if(imp)state.importEnabled=imp.elements.enabled.checked;
 if(repo){state.repoEnabled=repo.elements.enabled.checked;
  const address=repo.elements.repo.value.trim();if(address)state.repoAddress=address}
 const older=document.querySelector('.repo-older');
 if(older)state.repoOlderOpen=older.open;
}
function toggleFold(head){
 const key=head.dataset.foldToggle,card=head.closest('.fold');
 const open=!card.classList.contains('open');
 card.classList.toggle('open',open);
 head.setAttribute('aria-expanded',String(open));
 state.settingsOpen[key]=open;saveUI();
 if(key==='accounts'){
  // QR/status polling runs only while the section is expanded.
  if(open)accountControllers.forEach(c=>c.resume());
  else clearAccountTimers();
 }
 if(open&&(key==='errors'||key==='events')){
  const panel=card.querySelector('[data-history]');
  if(panel&&!panel.dataset.loaded){panel.dataset.loaded='1';loadHistory(panel,1,'')}
 }
 if(open&&key==='library')loadLibraryOnce();
 if(open&&key==='playback')loadPlaybackOnce();
}
async function refresh(){
 captureSourceForm();
 const n=++state.task, tab=state.tab;
 $('title').textContent=names[tab];$('updated').textContent='正在更新…';$('refreshButton').disabled=true;
 for(const el of document.querySelectorAll('nav button'))el.setAttribute('aria-current',el.dataset.tab===tab?'page':'false');
 try{
   const d=await api(tab==='users'?`users?page=${state.page}&q=${encodeURIComponent(state.query)}`:tab==='sources'?'audio-sources':'overview');
   if(n!==state.task)return;
   if(tab==='users'){state.people=d;state.page=d.page;}else if(tab==='sources')state.sources=d;else state.data=d;
   clearAccountTimers();
   if(tab==='settings'&&state.scrollPlatform)state.settingsOpen.accounts=true;
   $('content').innerHTML=tab==='users'?users():tab==='sources'?sourcesView():tab==='settings'?settings(d):home(d);
   if(tab==='home')mountPlatformStatus();
   if(tab==='settings'){mountAccounts();mountLibrary();mountPlayback();mountSongCache();
    document.querySelectorAll('[data-history]').forEach(p=>{
     if(foldOpen(p.dataset.history)){p.dataset.loaded='1';loadHistory(p,1,'')}});
    if(state.scrollPlatform){state.scrollPlatform=false;saveUI();
     $('platformAccounts')?.scrollIntoView({behavior:'smooth',block:'start'})}}
   $('updated').textContent='更新于 '+stamp(Date.now()/1000);
   if(tab==='sources')resumeSourceUpdatePoll();
 }catch(err){if(n===state.task){$('updated').textContent='暂时无法更新';if(tab==='users'){
    state.people={items:[],page:1,total:0};state.page=1;
    $('content').innerHTML=users();document.querySelector('#content .empty').textContent=err.message;
   }else $('content').innerHTML=`<div class="panel">${esc(err.message)}</div>`}}
 finally{if(n===state.task)$('refreshButton').disabled=false}
}
function jump(tab){
 if(tab==='music'){tab='settings';state.scrollPlatform=true}
 state.tab=tab;saveUI();clearAccountTimers();$('content').replaceChildren();
 if(!state.scrollPlatform)window.scrollTo(0,0);
 refresh();
}
document.querySelector('nav').onclick=e=>{const t=e.target.closest('[data-tab]');if(t)jump(t.dataset.tab)};
$('refreshButton').onclick=refresh;
$('content').onsubmit=e=>{
 e.preventDefault();const form=e.target;
 if(form.id==='filter'){const query=form.querySelector('input').value.trim();if(query.length>120)return notify('搜索内容最多 120 个字符');state.query=query;state.page=1;refresh()}
 if(form.id==='config'){
  const s={};for(const el of form.querySelectorAll('input')){
    const next=el.type==='checkbox'?el.checked:el.valueAsNumber;
    if(!el.disabled&&state.data.settings[el.name]!==next)s[el.name]=next;
  }
  if(!Object.keys(s).length)return notify('设置未更改');
  // The server requires a platform's state and catalog mode in
  // one submission; carry the unchanged partner along.
  for(const k of Object.keys(providers)){
   if((k in s)!==((k+'_licensed') in s)){
    const partner=(k in s)?k+'_licensed':k;
    s[partner]=state.data.settings[partner];
   }
  }
  modal('保存服务设置','新配置将立即生效，并刷新目录响应缓存。',savePatch(s,'服务设置已保存'));
 }
 if(form.id==='srcCreate'||form.id==='srcImport'||form.id==='srcRepo')submitSourceForm(form);
};
$('content').onclick=async e=>{
 const head=e.target.closest('[data-fold-toggle]');
 if(head){toggleFold(head);return}
 const el=e.target.closest('[data-action]');if(!el)return;
 const {action,id}=el.dataset;const user=state.people?.items.find(u=>u.id===Number(id));
 if(['day','allDays','logPage'].includes(action)){
  const panel=el.closest('[data-history]'),input=panel.querySelector('input');
  if(action==='allDays')input.value='';
  if(action==='logPage')input.value=panel.dataset.day||'';
  return loadHistory(panel,Number(id)||1,input.value);
 }
 if(action==='platform'){state.scrollPlatform=true;jump('settings')}
 if(action==='providerCheck'){
  el.disabled=true;const label=el.textContent;el.textContent='测试中…';
  try{const r=await api(`providers/${id}/check`,{});
   notify(`${providers[id]||id}目录测试：${r.detail||(r.ok?'通过':'未通过')}`);await refresh();
  }catch(err){notify(err.message);el.disabled=false;el.textContent=label}
  return;
 }
 if(action==='prev'||action==='next'){if($('refreshButton').disabled)return;
  const next=state.people.page+(action==='next'?1:-1);
  if(next<1||next>Math.ceil(state.people.total/20))return;
  document.querySelectorAll('.pager button').forEach(b=>b.disabled=true);state.page=next;await refresh()}
 if(action==='toggle'&&user)modal(user.active?'禁用用户':'启用用户',user.email+(user.active?' 将立即退出登录，收藏数据会保留。':' 可以重新登录。'),async()=>{await api(`users/${id}/state`,{active:!user.active,expected_active:user.active});return (user.active?'已禁用用户 ':'已启用用户 ')+user.email});
 if(action==='reset'&&user)modal('重置用户密码',user.email+' 的旧密码和已登录会话会失效。请通过私密渠道交付新密码。',async()=>{await api(`users/${id}/password`,{password:checkedPassword(),expected_password_version:user.password_version});return '已重置 '+user.email+' 的密码'},pair(10),'重置密码');
 if(action==='password')modal('修改管理员密码','其他管理设备会退出登录。',async()=>{await api('password',{current:$('original').value,password:checkedPassword()});return '管理员密码已修改'},passwordField('original','原密码',1,true,256)+pair(10),'保存');
 if(action.startsWith('src-'))sourceAction(action,id,el);
 if(action==='cache')modal('清空目录缓存','下次打开歌单会重新请求数据，个人收藏不会变化。',async()=>{await api('cache',{});return '目录缓存已清空'});
 if(action==='backup')modal('备份数据库','将立即创建服务器本地备份。超过 10 份时会轮换最早的备份。',async()=>{await api('backup',{});return '数据库备份已创建'});
};
async function start(){try{const s=await api('session');if(s.authenticated)await enter();else showLogin(s.initialized)}catch(e){$('starting').textContent='无法连接管理服务，请刷新页面重试。'}}
start();

// Overview platform rows: read-only login state from the existing account
// check endpoint (same one the platform page polls). No login action here.
function mountPlatformStatus(){
 for(const el of document.querySelectorAll('.platform-row')){
  const badge=el.querySelector('.platform-badge'),sub=el.querySelector('.platform-sub');
  api(`accounts/${el.dataset.platform}/check`,{}).then(r=>{
   if(!el.isConnected)return;
   if(r.connected){badge.className='badge green platform-badge';badge.textContent='已登录';sub.textContent=r.nickname||'已登录'}
   else{badge.className='badge gray platform-badge';badge.textContent='未登录';sub.textContent='未登录'}
  }).catch(()=>{if(el.isConnected){badge.className='badge gray platform-badge';badge.textContent='查询失败';sub.textContent='状态查询失败'}});
 }
}
let libraryLoader=null;
function loadLibraryOnce(){if(libraryLoader)libraryLoader()}
function mountLibrary(){
 const panel=$('libraryPanel');if(!panel)return;
 panel.innerHTML=`<strong></strong><form><label>来源<select name="provider"><option value="">全部平台</option><option value="netease">网易云音乐</option><option value="qishui">汽水音乐</option></select></label>
 <label>类型<select name="kind"><option value="song">歌曲</option><option value="playlist">歌单</option></select></label>
 <label>关键词<input name="q" maxlength="100" placeholder="歌名、歌手、专辑或歌单名"></label><button type="submit">搜索歌单</button></form><section></section>`;
 const form=panel.querySelector('form'),results=panel.querySelector('section');let task=0;
 async function load(page){
  const ticket=++task;results.textContent='正在查询…';
  try{
   const d=await api('library?page='+page+'&'+new URLSearchParams(new FormData(form)));
   if(ticket!==task)return;
   state.librarySummary=`歌曲 ${fmt(d.totals.song||0)} · 歌单 ${fmt(d.totals.playlist||0)}`;
   const sum=panel.closest('.fold')?.querySelector('.fold-summary');
   if(sum)sum.textContent=state.librarySummary;
   panel.querySelector('strong').textContent=`已收录 ${fmt(d.totals.song||0)} 首歌曲 · ${fmt(d.totals.playlist||0)} 张歌单`;
   results.innerHTML=(d.items.map(i=>row(i.title,i.subtitle,chip(providers[i.provider],'gray'))).join('')||'<p>没有匹配记录</p>')+`<div class="between pager"><button ${page<=1?'disabled':''}>上一页</button><small>${page} / ${Math.max(1,Math.ceil(d.total/15))}</small><button ${page*15>=d.total?'disabled':''}>下一页</button></div>`;
   const [prev,next]=results.querySelectorAll('button');prev.onclick=()=>load(page-1);next.onclick=()=>load(page+1);
  }catch(e){if(ticket===task)results.textContent=e.message}
 }
 form.onsubmit=e=>{e.preventDefault();load(1)};form.onchange=e=>{if(e.target.tagName==='SELECT')load(1)};
 let loaded=false;
 libraryLoader=()=>{if(!loaded){loaded=true;load(1)}};
 if(foldOpen('library'))loadLibraryOnce();
}

// Song cache usage: local disk + NAS archive file counts and sizes.
// Loaded in the background when settings render (the server caches
// the NAS scan for 60s) so the maintenance summary can show counts
// while collapsed; the refresh button forces a rescan.
function mountSongCache(){
 const panel=$('songCachePanel');if(!panel)return;
 let task=0;
 const tier=(title,u,sub,bar)=>{
  const value=!u.configured?'未配置':!u.available?'—':`${fmt(u.files)} 首 · ${fmtBytes(u.bytes)}`;
  return `<div data-css="padding:11px 0;border-bottom:1px solid #eeeeec">
   <div data-css="display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:baseline;gap:12px">
    <b data-css="font-size:14px;white-space:nowrap">${title}</b>
    <span data-css="font-size:14px;font-weight:600;white-space:nowrap;font-variant-numeric:tabular-nums">${value}</span></div>
   ${bar||''}<small data-css="display:block;margin-top:5px;font-variant-numeric:tabular-nums">${sub}</small></div>`;
 };
 async function load(force){
  const ticket=++task;
  panel.innerHTML=`<div data-css="padding:13px 0 2px">
   <div class="between"><b data-css="font-size:14px">歌曲缓存占用</b>${button('songCacheRefresh','刷新')}</div>
   <div class="song-cache-body" aria-live="polite"><small data-css="display:block;padding:10px 0">正在统计…</small></div></div>`;
  panel.querySelector('[data-action="songCacheRefresh"]').onclick=()=>load(true);
  const body=panel.querySelector('.song-cache-body');
  try{
   const d=await api('song-cache'+(force?'?refresh=1':''));
   if(ticket!==task||!panel.isConnected)return;
   const {local,nas}=d;
   const partial=u=>u.partial_files?` · 临时文件 ${fmt(u.partial_files)} 个`:'';
   const pct=local.used_percent;
   const bar=local.available&&pct!=null
    ?`<div data-css="height:6px;border-radius:3px;background:#f0f0ee;margin-top:9px;overflow:hidden"><div data-css="height:100%;width:${Math.min(100,Math.max(0,pct))}%;border-radius:3px;background:${pct>=95?'#c93125':pct>=80?'#d9930d':'#15855c'}"></div></div>`:'';
   const localSub=!local.configured?'未配置本地缓存目录'
    :!local.available?'本地缓存目录不可达，占用未知'
    :`上限 ${fmtBytes(local.cap_bytes)}${pct!=null?' · 已用 '+pct.toFixed(1)+'%':''}${partial(local)}`;
   const nasSub=!nas.configured?'未配置 NAS 归档目录'
    :!nas.available?'NAS 目录不可达（未挂载或无权限），占用未知，不是 0 首'
    :`NAS 归档，不自动清理${partial(nas)}`;
   body.innerHTML=tier('本地缓存',local,localSub,bar)+tier('NAS 归档',nas,nasSub)
    +`<small data-css="display:block;padding-top:9px">仅统计 imun 缓存的歌曲文件 · 统计于 ${stamp(d.at)}</small>`;
   state.songCacheSummary='歌曲缓存 本地 '+(local.available?fmt(local.files)+' 首':'不可达')
    +(nas.configured?' · NAS '+(nas.available?fmt(nas.files)+' 首':'不可达'):'');
   const sum=panel.closest('.fold')?.querySelector('.fold-summary');
   if(sum)sum.textContent=state.songCacheSummary;
  }catch(e){
   if(ticket===task&&panel.isConnected)
    body.innerHTML=`<small data-css="display:block;padding:10px 0">${esc(e.message)}，点刷新重试</small>`;
  }
 }
 load(false);
}

// Playback logs: reported by the phone after each resolve (which
// source served the song, which failed). Loaded on first expand.
let playbackLoader=null;
function loadPlaybackOnce(){if(playbackLoader)playbackLoader()}
function mountPlayback(){
 const panel=$('playbackPanel');if(!panel)return;
 const platformNames={wy:'网易云',tx:'QQ音乐',kg:'酷狗',kw:'酷我',mg:'咪咕',qs:'汽水'};
 panel.innerHTML=`<div class="between playback-head"><small class="playback-note">源健康 · 成功率与平均耗时（只计真正问过源且验活有结论的尝试，繁忙/缓存命中/验活未确认不计）</small>${button('playbackRefresh','刷新')}</div>
 <div class="playback-summary"></div><div class="playback-list" aria-live="polite">加载中…</div>`;
 const summaryBox=panel.querySelector('.playback-summary');
 const listBox=panel.querySelector('.playback-list');
 let task=0,page=1;
 async function load(nextPage){
  const ticket=++task;page=nextPage;
  listBox.textContent='加载中…';
  try{
   const d=await api('playback-logs?page='+page);
   if(ticket!==task||!panel.isConnected)return;
   state.playbackSummary=d.total?`近 ${fmt(d.total)} 条 · 成功 ${fmt(d.success)} · 失败 ${fmt(d.fail)}`:'暂无记录';
   const sum=panel.closest('.fold')?.querySelector('.fold-summary');
   if(sum)sum.textContent=state.playbackSummary;
   // Source health: success/fail/rate/average latency per source,
   // dead sources first with a disable suggestion. The four stat
   // columns share one grid template so numbers line up across rows
   // even at phone width; the name row ellipsizes instead.
   const health=d.source_health||(d.by_source||[]).map(s=>({...s,total:s.success+s.fail,
    success_rate:s.success+s.fail?s.success/(s.success+s.fail):0,
    avg_ms:s.success_p50_ms,success_avg_ms:s.success_p50_ms,level:'insufficient'}));
   const levelBadge=s=>{
    // Deleted from the library: enabled is null, so the dead
    // branch below used to badge it 疑似失效 with nothing to act on.
    if(s.in_library===false)return '<span class="badge gray">已删除</span>';
    if(s.suggest_disable)return '<span class="badge red">建议停用</span>';
    if(s.level==='dead'&&s.enabled===false)return '<span class="badge gray">已停用</span>';
    if(s.level==='dead')return '<span class="badge red">疑似失效</span>';
    if(s.level==='poor')return '<span class="badge amber">成功率低</span>';
    if(s.level==='insufficient')return '<span class="badge gray">样本少</span>';
    return '<span class="badge green">正常</span>';
   };
   const stat=(label,value,cls='')=>`<div data-css="min-width:0"><small data-css="display:block;font-size:11.5px;line-height:1.35">${label}</small><span class="${cls}" data-css="display:block;font-size:14px;font-weight:600;line-height:1.4;white-space:nowrap;font-variant-numeric:tabular-nums">${value}</span></div>`;
   summaryBox.innerHTML=health.map(s=>{
    const avg=s.success_avg_ms??s.avg_ms;
    const renamed=s.current_name&&s.current_name!==s.source_name;
    const dead=s.suggest_disable
     ?`<div data-css="display:flex;align-items:center;gap:10px;margin-top:9px;padding:10px 12px;border-radius:10px;background:#fdecea">
        <small data-css="flex:1;min-width:0;color:#a52a20">${esc(s.suggest_reason)}，建议停用此源</small>
        <button type="button" data-disable-source="${s.source_managed_id}" data-source-name="${esc(s.current_name||s.source_name)}" data-css="flex:none;min-height:38px;padding:7px 13px;border-radius:10px;font-size:13.5px">停用此源</button></div>`:'';
    return `<div data-css="padding:11px 0;border-bottom:1px solid #eeeeec">
     <div data-css="display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:12px">
      <b data-css="font-size:14.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(s.source_name)}${renamed?`<small data-css="font-weight:400">（现名 ${esc(s.current_name)}）</small>`:''}</b>
      ${levelBadge(s)}</div>
     <div data-css="display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px;margin-top:7px">
      ${stat('成功',fmt(s.success),'playback-ok')}${stat('失败',fmt(s.fail),'playback-bad')}
      ${stat('成功率',s.total?Math.round(s.success_rate*100)+'%':'—')}
      ${stat('平均耗时',fmtMs(avg))}</div>${dead}</div>`;
   }).join('');
   summaryBox.querySelectorAll('[data-disable-source]').forEach(btn=>{
    btn.onclick=()=>{
     const id=btn.dataset.disableSource,name=btn.dataset.sourceName;
     modal('停用音源',`确定停用「${name}」吗？停用后 App 下次同步将不再使用此源，可在音源管理里重新启用。`,
      async()=>{await api(`audio-sources/${id}/state`,{enabled:false,expected_enabled:true});return `已停用音源「${name}」`},'','停用');
    };
   });
   listBox.innerHTML=(d.items.map(e=>{
    const meta=[stamp(e.at),e.source_name,platformNames[e.platform]||e.platform,e.quality,
      e.result==='fail'?e.reason:''].filter(Boolean).join(' · ');
    return `<div class="row playback-row"><div><b>${esc(e.title)}</b>${e.artist?`<small>${esc(e.artist)}</small>`:''}<small class="playback-meta">${esc(meta)}</small></div>${
      e.result==='success'?'<span class="badge green">成功</span>':'<span class="badge red">失败</span>'}</div>`;
   }).join('')||'<div class="empty">暂无播放日志，手机播一首歌后这里会出现记录</div>')
    +`<div class="between pager"><button ${d.page<=1?'disabled':''}>上一页</button><small>${d.page} / ${d.pages}</small><button ${d.page>=d.pages?'disabled':''}>下一页</button></div>`;
   const [prev,next]=listBox.querySelectorAll('.pager button');
   prev.onclick=()=>load(d.page-1);next.onclick=()=>load(d.page+1);
  }catch(e){if(ticket===task&&panel.isConnected)listBox.textContent=e.message+'，点刷新重试'}
 }
 panel.querySelector('[data-action="playbackRefresh"]').onclick=()=>load(page);
 let loaded=false;
 playbackLoader=()=>{if(!loaded){loaded=true;load(1)}};
 if(foldOpen('playback'))loadPlaybackOnce();
}

// QR/status polling timers for the platform account cards; cleared when
// leaving the page or re-rendering so polling never outlives its card.
const accountTimers=new Set();
let accountControllers=[];
function clearAccountTimers(){
 // Suspend first: each card's shotTimer variable must reset too, or a
 // stale (already cleared) timer id stays truthy and showVerify()
 // believes screenshot polling is still running when the section is
 // re-expanded — the verification image froze forever.
 for(const c of accountControllers)c.suspend?.();
 for(const id of accountTimers)clearTimeout(id);
 accountTimers.clear();
}
function mountAccounts(){
 const grid=document.querySelector('#platformAccounts .account-grid');
 accountControllers=[];
 if(!grid)return;
 for(const [p,name] of Object.entries(providers)){
  const card=document.createElement('section');card.className='account-card';card.dataset.provider=p;grid.append(card);
  card.innerHTML=`<div class="account-head"><span class="mark ${p}">${icon('music')}</span><div class="account-title"><h3>${esc(name)}</h3><small class="account-sub">正在查询…</small></div><span class="badge gray">查询中</span></div><div class="account-body"></div><p class="account-msg" aria-live="polite"></p><div class="account-ops"></div><p class="account-test" aria-live="polite" hidden></p>`;
  const sub=card.querySelector('.account-sub'),badge=card.querySelector('.badge'),body=card.querySelector('.account-body'),msg=card.querySelector('.account-msg'),ops=card.querySelector('.account-ops'),testOut=card.querySelector('.account-test');
  const labels={waiting:'等待扫码',scanned:'已扫码，请在手机确认',processing:'正在确认登录',expired:'二维码已过期',verification_required:'需要本人完成安全验证',failed:'登录未完成',unverified:'账号暂未通过校验',idle:'未登录'};
  const badgeCls={connected:'green',waiting:'amber',scanned:'amber',processing:'amber',expired:'red',failed:'red',verification_required:'red',unverified:'red',idle:'gray'};
  const active=new Set(['waiting','scanned','processing','verification_required']);
  let seq=0,until=0,errors=0,connected=false;
  function setBadge(status,text){badge.className='badge '+(badgeCls[status]||'gray');badge.textContent=text}
  function buttons(){
   const test=document.createElement('button');test.type='button';test.className='btn-test';test.textContent='测试';
   test.onclick=runTest;
   const main=document.createElement('button');main.type='button';main.className=connected?'btn-ghost danger':'primary';
   main.textContent=connected?'退出账号':'扫码登录';
   main.onclick=()=>run(connected?'logout':'start');
   ops.replaceChildren(test,main);
  }
  // Remote view of the official verification component running in the
  // server browser: screenshot polling + pointer relay. The user solves
  // the challenge themselves; nothing is automated.
  let shotTimer=0,shotInFlight=false,verifyOpen=false,pendingEvents=[],flushTimer=0;
  function stopShot(){if(shotTimer){clearTimeout(shotTimer);accountTimers.delete(shotTimer);shotTimer=0}}
  let flushErrorAt=0;
  function flushEvents(){
   flushTimer=0;
   if(!pendingEvents.length)return;
   const events=pendingEvents;pendingEvents=[];
   // Dropped pointer events used to vanish silently: the slider
   // simply did not move and nothing said why. Notify at most
   // once per 5s so a dead connection does not spam.
   api(`accounts/${p}/verify_input`,{events}).catch(err=>{
    if(Date.now()-flushErrorAt>5000){flushErrorAt=Date.now();
     notify('验证操作没送进去（'+err.message+'），请重试')}});
  }
  function queueEvent(e){
   pendingEvents.push(e);
   if(e.t==='up'||pendingEvents.length>=20)flushEvents();
   else if(!flushTimer)flushTimer=setTimeout(flushEvents,120);
  }
  function showVerify(){
   if(verifyOpen){if(!shotTimer)startShot();return}
   verifyOpen=true;
   const wrap=document.createElement('div');wrap.className='verify-wrap';
   const hint=document.createElement('p');hint.className='verify-hint';
   hint.textContent='在下面画面里完成官方安全验证，验证方式在画面里选（滑块/点选直接拖动点击）；选了短信验证时，验证码填下方输入框，满 6 位自动送入';
   const image=new Image();image.alt='汽水安全验证';image.draggable=false;
   image.className='verify-shot';
   const cancel=document.createElement('button');cancel.type='button';
   cancel.className='btn-ghost verify-cancel';cancel.textContent='取消验证';
   cancel.onclick=()=>{api(`accounts/${p}/verify_cancel`,{}).catch(()=>{})};
   // SMS-code path: one native field on the phone (numeric keyboard,
   // one-time-code autofill). Six digits auto-send into the official
   // component and the server reads the field back; the button is the
   // manual fallback. No tapping the screenshot field first.
   const textRow=document.createElement('div');textRow.className='verify-text';
   const input=document.createElement('input');
   input.placeholder='短信验证码（选短信时填）';
   input.type='text';input.inputMode='numeric';
   input.autocomplete='one-time-code';input.maxLength=6;
   input.setAttribute('aria-label','短信验证码');
   const send=document.createElement('button');send.type='button';
   send.className='primary';send.textContent='输入';
   let sending=false,lastSent='';
   async function sendCode(){
    const text=input.value.replace(/\D/g,'');
    if(!text||sending||text===lastSent)return;
    sending=true;send.disabled=true;send.textContent='填入中…';
    try{
     const r=await api(`accounts/${p}/verify_input`,{events:[{t:'text',text}]});
     if(r.filled){lastSent=text;input.blur();
      msg.textContent='验证码已填入，请点画面里的「验证」。'}
     else msg.textContent=r.message||'没能把验证码填进输入框，请再点一次「输入」。';
    }catch(e){msg.textContent='验证码没送进去（'+e.message+'），请再点一次「输入」。'}
    sending=false;send.disabled=false;send.textContent='输入';
   }
   send.onclick=()=>{lastSent='';sendCode()};
   input.addEventListener('input',()=>{
    input.value=input.value.replace(/\D/g,'').slice(0,6);
    if(input.value.length===6)sendCode();
   });
   textRow.append(input,send);
   wrap.append(hint,image,textRow,cancel);body.replaceChildren(wrap);
   const pos=e=>{const r=image.getBoundingClientRect();
    return {x:Math.min(1,Math.max(0,(e.clientX-r.left)/r.width)),
            y:Math.min(1,Math.max(0,(e.clientY-r.top)/r.height))}};
   let down=false;
   image.addEventListener('pointerdown',e=>{e.preventDefault();
    image.setPointerCapture(e.pointerId);down=true;
    queueEvent({t:'down',...pos(e)})});
   image.addEventListener('pointermove',e=>{if(down)queueEvent({t:'move',...pos(e)})});
   const release=e=>{if(!down)return;down=false;queueEvent({t:'up',...pos(e)})};
   image.addEventListener('pointerup',release);
   image.addEventListener('pointercancel',release);
   image.addEventListener('wheel',e=>{e.preventDefault();
    queueEvent({t:'wheel',...pos(e),dy:e.deltaY})},{passive:false});
   verifyImage=image;
   startShot();
  }
  let verifyImage=null;
  async function startShot(){
   // One polling loop only: collapsing the section resets shotTimer
   // via suspend while a shot may still be in flight, and re-expanding
   // calls startShot again — the in-flight loop reschedules itself
   // below if the section is open again by then.
   if(shotInFlight||!verifyOpen||!card.isConnected||!verifyImage)return;
   shotInFlight=true;
   try{
    const r=await api(`accounts/${p}/verify_shot`,{});
    if(r.image&&verifyOpen)verifyImage.src='data:image/jpeg;base64,'+r.image;
   }catch(_){}
   shotInFlight=false;
   if(verifyOpen&&card.isConnected&&foldOpen('accounts')){
    shotTimer=setTimeout(startShot,700);accountTimers.add(shotTimer);
   }else shotTimer=0;
  }
  function hideVerify(){verifyOpen=false;stopShot()}
  async function runTest(){
   const btn=ops.querySelector('.btn-test');if(!btn||btn.disabled)return;
   btn.disabled=true;btn.classList.add('loading');btn.textContent='测试中…';
   testOut.hidden=false;testOut.className='account-test';testOut.textContent='正在验证账号与推荐接口…';
   try{
    const r=await api(`accounts/${p}/test`,{});
    if(!card.isConnected)return;
    if(r.ok){testOut.classList.add('ok');testOut.textContent=`测试通过 · ${r.nickname||name} · 推荐 ${fmt(r.recommendations)} 项 · ${fmt(r.ms)} ms`}
    else{testOut.classList.add('bad');testOut.textContent='测试未通过 · '+(r.message||'账号未登录')}
   }catch(e){if(card.isConnected){testOut.classList.add('bad');testOut.textContent='测试失败 · '+e.message}}
   finally{if(btn.isConnected){btn.disabled=false;btn.classList.remove('loading');btn.textContent='测试'}}
  }
  function later(current,delay){
   if(!foldOpen('accounts'))return;
   const id=setTimeout(()=>{accountTimers.delete(id);if(current===seq)run('check')},delay);
   accountTimers.add(id);
  }
  async function run(action){
   const current=++seq,live=()=>card.isConnected&&current===seq&&!$('shell').hidden;
   if(!live())return;
   if(action!=='check'){until=errors=0;msg.textContent='';testOut.hidden=true;body.replaceChildren();
    sub.textContent=action==='start'?'正在生成二维码…':'正在退出…';setBadge('processing',action==='start'?'生成中':'退出中')}
   ops.querySelectorAll('button').forEach(b=>b.disabled=true);
   try{
    const r=await api(`accounts/${p}/${action}`,{});
    if(!live())return;
    errors=0;msg.textContent=r.message||'';
    connected=!!r.connected;
    if(r.qr){
     hideVerify();
     const wrap=document.createElement('div');wrap.className='qr-wrap';
     const image=new Image(196,196);image.alt=name+'登录二维码';image.src='data:image/png;base64,'+r.qr;
     wrap.append(image);body.replaceChildren(wrap);
    }else if(r.verify&&r.status==='verification_required'){
     showVerify();
    }else if(connected||!active.has(r.status)){hideVerify();body.replaceChildren()}
    // An active status always keeps polling: a page reload mid-QR
    // gets waiting/scanned with no qr and no expires_in, which
    // used to leave the card stuck on 等待扫码 forever (until stayed
    // 0, so no poll was scheduled and the scan never landed).
    // expires_in also extends the deadline -- verification grants
    // more time server-side, and the old set-once deadline called
    // 确认超时 while the server flow was still alive.
    if(active.has(r.status)){
     if(r.expires_in>0)until=Math.max(until,Date.now()+Math.min(600,Number(r.expires_in))*1000);
     else if(!until)until=Date.now()+180*1000;
    }
    const label=connected?'已登录':(labels[r.status]||'未登录');
    state.accountStatus[p]=label;
    const sum=$('accountsSummary');if(sum)sum.textContent=accountsSummary();
    setBadge(connected?'connected':r.status,label);
    sub.textContent=connected?(r.nickname||'已登录'):(r.status==='verification_required'?'完成安全验证':active.has(r.status)?'扫码确认':label);
    if(!connected&&active.has(r.status)&&until){
     if(Date.now()<until){later(current,Math.min(10,Math.max(2,Number(r.retry_after)||3.5))*1000);return}
     setBadge('failed','确认超时');sub.textContent='未能及时确认登录，请刷新核实';
    }else if(until&&r.status==='idle'){setBadge('idle','未登录');sub.textContent='本次扫码已结束'}
    until=0;buttons();
   }catch(e){
    if(!live())return;
    if(action==='check'&&until>Date.now()&&e.retryable&&++errors<=3){
     msg.textContent='连接暂时中断，正在重试（'+errors+'/3）';later(current,4000);return
    }
    until=0;connected=false;msg.textContent=e.message;setBadge('failed','操作未完成');sub.textContent='登录操作未完成';buttons();
    state.accountStatus[p]='查询失败';
    const sum=$('accountsSummary');if(sum)sum.textContent=accountsSummary();
   }
  }
  accountControllers.push({resume:()=>run('check'),suspend:stopShot});
  run('check');
 }
}


function repoItemDone(item){
 if(item.imported)return true;
 // A direct link is done only when the exact script is stored; a
 // same-name older version must stay actionable as 更新. The
 // list no longer carries source_url (panel keys, dig round 8):
 // exact-script sha and name+version are the local signals,
 // the server preview's imported flag is the URL signal.
 if(item.direct)return !!(item.sha&&(state.sources||[]).some(
  s=>s.git_blob_sha===item.sha));
 return (state.sources||[]).some(s=>(item.sha&&s.git_blob_sha===item.sha)
  ||(item.version&&s.version===item.version
     &&(s.name.toLowerCase()===item.name.toLowerCase()
        // Separator boundary, like the server preview: item
        // "fish" must not read as imported because "fish_music"
        // at the same version is in the library. Index into
        // the lowercased name: lowercasing can change length
        // (İ), so the raw-name index read the wrong character.
        ||(s.name.toLowerCase().startsWith(item.name.toLowerCase())
           &&'_-. '.includes(s.name.toLowerCase()[item.name.toLowerCase().length]||'')))));
}
function probeClock(at){
 return new Date(at).toLocaleTimeString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});
}
function capabilityChip(capabilities){
 const summary=window.ImunProbe?.capabilitySummary(capabilities);
 if(!summary)return chip('能力未知','gray');
 return chip(summary.text,summary.searchable?'cap-search':'gray');
}
function probeLogText(log){
 const mark={probing:'… 探活中',ok:'✓ 正常',failed:'✗ 失败',skipped:'? 未检测'}[log.status]||log.status;
 if(log.status==='probing')return mark;
 const took=log.durationMs!=null?` · 耗时 ${(log.durationMs/1000).toFixed(1)} 秒`:'';
 const summary=window.ImunProbe?.capabilitySummary(log.capabilities);
 const cap=summary?` · ${summary.text}`:'';
 return `${mark} · ${log.message}${cap}${took} · ${probeClock(log.at)}`;
}
function probeLogView(item){
 const log=state.repoProbeLogs[item.url];
 if(!log)return '';
 return `<small class="probe-log ${esc(log.status)}">${esc(probeLogText(log))}</small>`;
}
function repoItemView(item,index){
 const done=repoItemDone(item);
 const probing=state.repoProbeLogs[item.url]?.status==='probing';
 const action=item.update?'更新':'导入';
 const meta=item.update
  ?(item.ambiguous?'库中已有多个同类音源，导入将覆盖其中一个'
   :item.existing_version?`已有 ${versionLabel(item.existing_version)}，更新将覆盖`:'已有同名音源，更新将覆盖')
   +(item.existing_enabled===false?'（保持停用）':'')
   +(item.warning?'；'+item.warning:'')
  :item.path;
 return `<div class="src-item" data-repo-index="${index}">
  <div class="src-main">
   <div class="src-title"><b>${esc(item.name)}</b>${item.latest?chip('最新'):chip(item.version?versionLabel(item.version):'直链','gray')}</div>
   <small class="src-meta">${esc(meta)}</small>
   ${probeLogView(item)}
  </div>
  <div class="src-side">${done?'<button type="button" class="src-import" disabled>已导入</button>':probing?'<button type="button" class="src-import" disabled>探活中…</button>':button('src-repo-import',action,'primary src-import',index)}</div>
 </div>`;
}
function repoProbeBarView(){
 const run=state.repoProbeRun;
 const pending=(state.repoItems||[]).filter(item=>!repoItemDone(item)).length;
 if(run?.running){
  const pct=run.total?Math.round(run.done/run.total*100):0;
  return `<div class="src-probe-bar"><div class="src-probe-info"><small>${run.stop?'正在停止…':'探活中'} ${fmt(run.done)}/${fmt(run.total)} · 正常 ${fmt(run.ok)} · 失败 ${fmt(run.failed)} · 未检测 ${fmt(run.skipped)}</small>
  <div class="src-progress" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100"><span data-css="width:${pct}%"></span></div></div>
  <button type="button" data-action="src-probe-all" ${run.stop?'disabled':''}>${run.stop?'正在停止…':'停止探活'}</button></div>`;
 }
 const summary=run?`正常 ${fmt(run.ok)} · 失败 ${fmt(run.failed)} · 未检测 ${fmt(run.skipped)}${run.stopped?'（已停止）':''}`
  :pending?`未导入 ${fmt(pending)} 个`:'全部已导入';
 return `<div class="src-probe-bar"><small>${summary}</small>
 <button type="button" data-action="src-probe-all" class="primary" ${pending?'':'disabled'}>一键探活</button></div>`;
}
function updateRepoProbeBar(){
 const bar=$('repoProbeBar');if(bar)bar.innerHTML=repoProbeBarView();
}
function ownedProbeBarView(){
 const run=state.ownedProbeRun;
 const total=(state.sources||[]).length;
 if(run?.running){
  const pct=run.total?Math.round(run.done/run.total*100):0;
  return `<div class="src-probe-bar"><div class="src-probe-info"><small>${run.stop?'正在停止…':'探活中'} ${fmt(run.done)}/${fmt(run.total)} · 正常 ${fmt(run.ok)} · 失败 ${fmt(run.failed)} · 未检测 ${fmt(run.skipped)}</small>
  <div class="src-progress" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100"><span data-css="width:${pct}%"></span></div></div>
  <button type="button" data-action="src-probe-owned" ${run.stop?'disabled':''}>${run.stop?'正在停止…':'停止探活'}</button></div>`;
 }
 const summary=state.sourceUpdateSummary||(run?`上次探活：正常 ${fmt(run.ok)} · 失败 ${fmt(run.failed)} · 未检测 ${fmt(run.skipped)}${run.stopped?'（已停止）':''}`
  :total?`共 ${fmt(total)} 个音源 · 每 6 小时自动检查更新`:'');
 return `<div class="src-probe-bar"><small>${esc(summary)}</small>
 <span><button type="button" data-action="src-check-updates" ${total&&!state.sourceUpdateRun?'':'disabled'}>${state.sourceUpdateRun?'检查中…':'立即检查更新'}</button>
 <button type="button" data-action="src-probe-owned" class="primary" ${total?'':'disabled'}>一键探活</button></span></div>`;
}
function updateOwnedProbeBar(){
 const bar=$('ownedProbeBar');if(bar)bar.innerHTML=ownedProbeBarView();
}
function updateOwnedRow(id){
 const rowEl=document.querySelector(`[data-source-id="${id}"]`);
 const source=(state.sources||[]).find(s=>s.id===id);
 if(rowEl&&source)rowEl.outerHTML=sourceItemView(source);
}
function updateRepoRow(index){
 const rowEl=document.querySelector(`[data-repo-index="${index}"]`);
 const item=(state.repoItems||[])[index];
 if(rowEl&&item)rowEl.outerHTML=repoItemView(item,index);
}
function repoListView(){
 const items=state.repoItems;
 if(!items)return '';
 if(!items.length)return '<div class="empty">没有可导入的音源。</div>';
 if(items.some(item=>item.direct))return `<div id="repoProbeBar">${repoProbeBarView()}</div>
 <div class="src-list">${items.map((item,index)=>repoItemView(item,index)).join('')}</div>`;
 const latest=items.map((item,index)=>[item,index]).filter(([item])=>item.latest);
 const older=items.map((item,index)=>[item,index]).filter(([item])=>!item.latest);
 return `<div id="repoProbeBar">${repoProbeBarView()}</div>
 ${latest.length?`<h3 class="src-group">最新版 <span>${fmt(latest.length)}</span></h3><div class="src-list">${latest.map(([item,index])=>repoItemView(item,index)).join('')}</div>`:''}
 ${older.length?`<details class="repo-older" ${state.repoOlderOpen?'open':''}><summary>历史版本 <span>${fmt(older.length)}</span></summary><div class="src-list">${older.map(([item,index])=>repoItemView(item,index)).join('')}</div></details>`:''}`;
}
function sourceOrigin(source){
 // Host/panel label only (dig round 8): the list row carries
 // source_origin from the server; a raw URL (detail/write
 // responses) is reduced to host[:port] here. Path and query
 // can carry a panel key and never render.
 if(source&&typeof source==='object')
  return source.source_origin||(source.has_source_url?'直链':'手动添加');
 if(!source)return '手动添加';
 try{
  const u=new URL(source);
  if(u.hostname==='raw.githubusercontent.com')return 'GitHub';
  return u.port?u.hostname+':'+u.port:u.hostname;
 }catch(e){return '直链'}
}
function sourceItemView(s){
 const log=state.sourceProbeLogs[s.id];
 const probing=log?.status==='probing';
 // While this source is probing every action on it is disabled (an
 // edit/delete mid-probe voids or orphans the verdict); while a batch
 // probe runs, other rows' 重新探活 is disabled too — the batch owns
 // probing until it stops.
 const reprobeDisabled=probing||!!state.ownedProbeRun?.running;
 // Edit/toggle/delete on a queued (not yet probing) row
 // raced the batch: delete 404'd its probe, edit changed
 // the script under the verdict being collected.
 const batchDisabled=reprobeDisabled;
 const meta=[versionLabel(s.version),sourceOrigin(s),'更新于 '+stamp(s.updated_at)]
  .filter(Boolean).join(' · ');
 // Last auto-update verdict (admin-only field): status, failure
 // streak, next due and reason, so a source silently sitting in
 // backoff is visible without opening anything. The full
 // source_url never goes in a title attribute -- panel links
 // carry a key in the query and a hover/screenshot would leak it.
 const uc=s.update_check;
 const ucLabel=uc?({updated:'已更新',unchanged:'无更新',failed:'更新失败',skipped:'已跳过'}[uc.status]||uc.status):'';
 const ucText=uc?`更新检查：${ucLabel}${uc.checked_at?' · '+stamp(uc.checked_at):''}`
  +(uc.consecutive_failures?` · 连续失败 ${fmt(uc.consecutive_failures)} 次`:'')
  +(uc.next_due_at?' · 下次 '+stamp(uc.next_due_at):'')
  +(uc.message?' · '+uc.message:''):'';
 return `<div class="src-item src-owned${s.enabled?'':' is-off'}" data-source-id="${s.id}">
  <div class="src-main">
   <div class="src-title"><span class="src-dot" aria-hidden="true"></span><b>${esc(s.name)}</b>
    <span class="src-state">${s.enabled?'已启用':'已停用'}</span>${capabilityChip(s.capabilities)}</div>
   <small class="src-meta">${esc(meta)}</small>
   ${ucText?`<small class="src-meta">${esc(ucText)}</small>`:''}
   ${log?`<small class="probe-log ${esc(log.status)}">${esc(probeLogText(log))}</small>`:''}
  </div>
  <div class="src-actions">${button('src-reprobe',probing?'探活中…':'重新探活','',s.id,reprobeDisabled)}${button('src-edit','编辑','',s.id,batchDisabled)}${button('src-toggle',s.enabled?'停用':'启用','',s.id,batchDisabled)}${button('src-delete','删除','danger',s.id,batchDisabled)}</div>
 </div>`;
}
function sourcesView(){
 const items=state.sources||[];
 const enabled=items.filter(s=>s.enabled).length;
 const mode=state.importMode;
 const seg=(key,label)=>`<button type="button" role="tab" data-action="src-mode" data-id="${key}" aria-selected="${mode===key}">${label}</button>`;
 const switchRow=(checked)=>`<label class="src-switch"><span>导入后立即启用</span><input type="checkbox" name="enabled" ${checked?'checked':''}></label>`;
 return `<article class="panel src-panel">
  <div class="panel-head"><h2>已导入音源</h2>${items.length?`<small>${fmt(items.length)} 个 · ${fmt(enabled)} 个启用</small>`:''}</div>
  ${items.length?`<div id="ownedProbeBar">${ownedProbeBarView()}</div>
  <div class="src-list">${items.map(sourceItemView).join('')}</div>`
   :'<div class="empty">还没有音源，在下方添加。</div>'}
 </article>
 <article class="panel src-panel">
  <div class="panel-head"><h2>添加音源</h2></div>
  <div class="src-seg" role="tablist" aria-label="添加方式">${seg('repo','仓库导入')}${seg('paste','粘贴脚本')}${seg('raw','脚本直链')}</div>

  <form id="srcRepo" class="src-form" ${mode==='repo'?'':'hidden'}>
   <label>仓库地址或脚本直链</label>
   <div class="src-inline"><input name="repo" required maxlength="2048" inputmode="url" value="${esc(state.repoAddress)}" placeholder="https://github.com/仓库主/仓库 或 https://…/xx.js 脚本直链">
   <button class="primary">列出音源</button></div>
   ${switchRow(state.repoEnabled)}
   <p class="src-result" aria-live="polite"></p>
  </form>
  <div id="repoList" ${mode==='repo'?'':'hidden'}>${repoListView()}</div>

  <form id="srcCreate" class="src-form" ${mode==='paste'?'':'hidden'}>
   <label>名称<input name="name" maxlength="200" placeholder="可空，默认取脚本头部 @name"></label>
   <label>脚本内容<textarea name="script" rows="9" spellcheck="false" placeholder="粘贴 LX 音源 .js 全文（最大 5 MB）"></textarea></label>
   ${switchRow(state.createEnabled)}
   <p class="src-result" aria-live="polite"></p>
   <div class="actions"><button type="button" data-action="src-test">测试</button><button class="primary">创建音源</button></div>
  </form>

  <form id="srcImport" class="src-form" ${mode==='raw'?'':'hidden'}>
   <label>脚本直链 / Raw 地址<input name="url" required maxlength="2048" inputmode="url" placeholder="https://…/xx.js（任意 https 公网直链，如 raw.githubusercontent.com/仓库主/仓库/分支/xx.js）"></label>
   ${switchRow(state.importEnabled)}
   <p class="src-result" aria-live="polite"></p>
   <div class="actions"><button class="primary">导入音源</button></div>
  </form>
 </article>`;
}

function probeDeps(signal){
 const call=async(path,body)=>{
  try{return await api(path,body,signal)}
  catch(err){
   if(err.status!==429||signal?.aborted)throw err;
   await new Promise(resolve=>setTimeout(resolve,2000));
   return api(path,body,signal);
  }
 };
 return {
  proxy:req=>call('audio-sources/probe-request',{url:String(req.url||'').slice(0,4096),method:String(req.method||'GET').slice(0,16),headers:req.headers&&typeof req.headers==='object'&&!Array.isArray(req.headers)?req.headers:{},body:req.body,body_base64:req.bodyBase64||null,form:req.form,form_data:req.formData,binary:!!req.binary,
   // A script timeout past the schema cap 422'd the whole
   // forward instead of being capped like the server worker.
   timeout_ms:Math.max(0,Math.min(120000,Math.floor(Number(req.timeout)||0)))}),
  media:(url,durationMs)=>call('audio-sources/probe-media',{url,duration_ms:durationMs||0}),
  catalog:async(keyword)=>{
   const r=await fetch('../v1/catalog/search/songs?q='+encodeURIComponent(keyword||'晴天')+'&provider=netease&limit=5',{credentials:'same-origin',cache:'no-store',signal});
   if(!r.ok)return null;
   const raw=await r.json().catch(()=>[]);
   const items=Array.isArray(raw)?raw:[];
   const hit=items.find(i=>i&&String(i.title||'').includes(keyword||'晴天'))||items[0];
   return hit?{id:hit.id,name:hit.title,singer:hit.subtitle||'',duration_ms:hit.duration_ms||0}:null;
  },
 };
}
async function prepareAndProbe(prepareBody,signal){
 const prepared=await api('audio-sources/probe',prepareBody,signal);
 const info={name:prepared.name,description:prepared.description||'',version:prepared.version,author:prepared.author||'',homepage:prepared.homepage||'',rawScript:prepared.script};
 const verdict=await window.ImunProbe.probeScript(prepared.script,probeDeps(signal),info,{signal});
 return {prepared,verdict};
}
async function probeAndImport(prepareBody,enabled,out){
 const say=text=>{if(out&&out.isConnected)out.textContent=text};
 say('正在抓取并探活…');
 const started=Date.now();
 let prepared,verdict;
 try{
  ({prepared,verdict}=await prepareAndProbe(prepareBody));
 }catch(err){
  // Never leave the busy status behind on failure.
  say('未入库 · '+err.message);
  throw err;
 }
 const took=`（耗时 ${((Date.now()-started)/1000).toFixed(1)} 秒）`;
 if(verdict.status==='ok'){
  let saved;
  try{
   saved=await api('audio-sources/probe-confirm',{token:prepared.token,enabled,status:'ok',force:false,capabilities:verdict.capabilities||null});
  }catch(err){say('未入库 · '+err.message);throw err}
  const warn=saved.warning?'；'+saved.warning:'';
  const kept=saved.updated&&saved.enabled===false?'（原为停用状态，保持停用）':'';
  say('检测正常 · '+verdict.message+took+(saved.updated?'，已更新已有音源':'，已入库')+kept+warn);
  notify((saved.updated?`已更新音源「${prepared.name}」（检测正常）`:`已导入音源「${prepared.name}」（检测正常）`)+kept+warn);
  await refresh();
  return true;
 }
 const label=verdict.status==='skipped'?'未检测':'检测失败';
 say(label+' · '+verdict.message+took+'（未入库）');
 modal('探活'+(verdict.status==='skipped'?'未完成':'未通过'),
  label+'：'+verdict.message+'。音源尚未入库；探活可能受区域或临时网络影响，确认无误可仍要导入。',
  async()=>{
   let saved;
   try{
    saved=await api('audio-sources/probe-confirm',{token:prepared.token,enabled,status:verdict.status,force:true,capabilities:verdict.capabilities||null});
   }catch(err){
    // The one-time token lives 10 minutes; a modal left open
    // past that used to fail with a bare 探活已过期 and no
    // next step.
    if(err.status===404)throw Error('探活结果已过期（超过 10 分钟），请重新点导入探活');
    throw err;
   }
   return (saved.updated?`已强制更新音源「${prepared.name}」`:`已强制导入音源「${prepared.name}」`)
    +(saved.updated&&saved.enabled===false?'（原为停用状态，保持停用）':'')
    +(saved.warning?'；'+saved.warning:'');
  },'','仍要导入');
 return false;
}
async function probeRepoItem(item,index,signal){
 state.repoProbeLogs[item.url]={status:'probing',message:'',at:Date.now(),token:null,expiresAt:0};
 updateRepoRow(index);
 const started=Date.now();
 let log;
 try{
  const {prepared,verdict}=await prepareAndProbe({url:item.url},signal);
  log={status:verdict.status,message:verdict.message,at:Date.now(),
       durationMs:Date.now()-started,capabilities:verdict.capabilities||null,
       token:prepared.token,expiresAt:Date.now()+570000};
 }catch(err){
  log=err.aborted||signal?.aborted
   ? {status:'skipped',message:'已停止探活，未能确认',at:Date.now(),
      durationMs:Date.now()-started,token:null,expiresAt:0}
   : {status:'failed',message:err.message,at:Date.now(),
      durationMs:Date.now()-started,token:null,expiresAt:0};
 }
 state.repoProbeLogs[item.url]=log;
 updateRepoRow(index);
 saveUI();
 return log;
}
async function probeAllRepoItems(){
 if(state.repoProbeRun?.running){
  const run=state.repoProbeRun;
  run.stop=true;
  run.controller?.abort();
  updateRepoProbeBar();
  return;
 }
 const queue=(state.repoItems||[]).map((item,index)=>[item,index])
  .filter(([item])=>!repoItemDone(item));
 if(!queue.length)return notify('没有未导入的音源可探活');
 const run={total:queue.length,done:0,ok:0,failed:0,skipped:0,stop:false,running:true,stopped:false,controller:new AbortController()};
 state.repoProbeRun=run;
 updateRepoProbeBar();
 // Concurrency 2 with a small stagger: three at once hammered the same
 // upstream backends and produced 521s a single import did not see.
 const summary=await window.ImunProbe.runBatch(queue,async([item,index])=>{
  if(repoItemDone(item))return {status:'skipped'};
  return probeRepoItem(item,index,run.controller.signal);
 },{concurrency:2,startDelayMs:400,shouldStop:()=>run.stop,onProgress:progress=>{
  Object.assign(run,progress);updateRepoProbeBar();saveUI();
 }});
 Object.assign(run,summary,{running:false,stopped:summary.stopped||run.stop});
 updateRepoProbeBar();
 saveUI();
 notify(`探活${summary.stopped?'已停止':'完成'}：正常 ${summary.ok} · 失败 ${summary.failed} · 未检测 ${summary.skipped}，点「导入」选择性入库`);
}
async function confirmRepoImport(item,index,enabled,log,force){
 let saved=null;
 try{
  saved=await api('audio-sources/probe-confirm',{token:log.token,enabled,status:log.status,force,capabilities:log.capabilities||null});
 }catch(err){
  if(err.status!==404)throw err;
  notify('探活结果已过期，正在重新探活…');
  const fresh=await probeRepoItem(item,index);
  if(!fresh.token)throw Error(fresh.message||'重新探活失败，未入库');
  if(fresh.status!=='ok'&&!force)
   throw Error('重新探活未通过：'+fresh.message+'（未入库，可再点导入确认）');
  saved=await api('audio-sources/probe-confirm',
   {token:fresh.token,enabled,status:fresh.status,force,capabilities:fresh.capabilities||null});
  log=fresh;
 }
 item.imported=true;
 const storedLog=state.repoProbeLogs[item.url];
 if(storedLog)storedLog.token=null;
 const verb=(saved?.updated||item.update)?'更新':'导入';
 const kept=saved?.updated&&saved.enabled===false?'（原为停用状态，保持停用）':'';
 const warn=saved?.warning?'；'+saved.warning:'';
 notify((log.status==='ok'?`已${verb}音源「${item.name}」（检测正常）`:`已强制${verb}音源「${item.name}」`)+kept+warn);
 await refresh();
}
async function importRepoItem(item,index,el){
 const form=$('srcRepo');
 state.repoEnabled=form?form.elements.enabled.checked:state.repoEnabled;
 let log=state.repoProbeLogs[item.url];
 if(log?.status==='probing')return;
 el.disabled=true;el.textContent=item.update?'更新中…':'导入中…';
 try{
  if(!log?.token||log.expiresAt<=Date.now()){
   if(log?.token)notify('探活结果已过期，正在重新探活…');
   el.textContent='探活中…';
   log=await probeRepoItem(item,index);
   if(!log.token)throw Error(log.message||'探活失败，未入库');
  }
  if(log.status==='ok'){
   await confirmRepoImport(item,index,state.repoEnabled,log,false);
   return;
  }
  const label=log.status==='skipped'?'未检测':'检测失败';
  // The button stays disabled while the prompt is open:
  // re-enabling it at once let a second click queue a
  // duplicate force-import behind the first.
  modal('探活'+(log.status==='skipped'?'未完成':'未通过'),
   label+'：'+log.message+'。音源尚未入库；探活可能受区域或临时网络影响，确认无误可仍要导入。',
   ()=>confirmRepoImport(item,index,state.repoEnabled,log,true),'',item.update?'仍要更新':'仍要导入',
   {onClose:()=>{if(el.isConnected){el.disabled=false;el.textContent=item.update?'更新':'导入'}}});
 }catch(err){
  notify(err.message);
  updateRepoRow(index);
 }
}
async function submitSourceForm(form){
 // Enter in a text field resubmits even with the button
 // disabled: a second submit probed/imported twice.
 if(form.dataset.submitting)return;
 form.dataset.submitting='1';
 const submit=form.querySelector('button.primary');submit.disabled=true;
 const out=form.querySelector('.src-result');
 try{
  captureSourceForm();saveUI();
  if(form.id==='srcRepo'){
   if(state.repoProbeRun?.running){out.textContent='探活进行中，先停止探活再重新列出';return notify('探活进行中，先停止探活再重新列出')}
   state.repoAddress=form.elements.repo.value.trim();
   state.repoEnabled=form.elements.enabled.checked;
   out.textContent='正在读取音源列表…';
   try{
    const r=await api('audio-sources/repo-list',{repo:state.repoAddress});
    state.repoItems=r.items;state.repoProbeRun=null;
    out.textContent='';
    $('repoList').innerHTML=repoListView();
    saveUI();
   }catch(err){out.textContent=err.message;notify(err.message)}
   return;
  }
  if(form.id==='srcCreate'){
   if(!form.elements.script.value.trim()){
    out.textContent='请先粘贴脚本内容，再点创建音源。';
    notify('脚本为空，请先粘贴脚本内容');
    form.elements.script.focus();
    return;
   }
   const name=form.elements.name.value.trim();
   await probeAndImport({...(name?{name}:{}),script:form.elements.script.value},form.elements.enabled.checked,out);
  }else{
   if(!form.elements.url.value.trim()){
    out.textContent='请先填写脚本直链，再点导入音源。';
    notify('脚本直链为空');
    form.elements.url.focus();
    return;
   }
   await probeAndImport({url:form.elements.url.value.trim()},form.elements.enabled.checked,out);
  }
 }catch(err){
  // probeAndImport already wrote the failure into the status line; make
  // sure no busy text survives any other failure path either.
  if(out&&out.isConnected&&out.textContent.includes('正在'))out.textContent='未入库 · '+err.message;
  notify(err.message);
 }finally{delete form.dataset.submitting;
  if(submit.isConnected)submit.disabled=false}
}
async function probeOwnedSource(source,signal){
 if(state.sourceProbeLogs[source.id]?.status==='probing')
  return state.sourceProbeLogs[source.id];
 state.sourceProbeLogs[source.id]={status:'probing',message:'',at:Date.now()};
 updateOwnedRow(source.id);
 const started=Date.now();
 let log;
 try{
  const prepared=await api(`audio-sources/${source.id}/reprobe`,{},signal);
  const info={name:prepared.name,description:prepared.description||'',version:prepared.version,author:prepared.author||'',homepage:prepared.homepage||'',rawScript:prepared.script};
  const verdict=await window.ImunProbe.probeScript(prepared.script,probeDeps(signal),info,{signal});
  await api('audio-sources/probe-confirm',{token:prepared.token,enabled:source.enabled,status:verdict.status,force:true,capabilities:verdict.capabilities||null},signal);
  // Write the verdict back locally too, so the capability chip updates
  // in place without waiting for the end-of-batch refresh. Only
  // a passed probe stores the label server-side; mirroring a
  // failed run's declaration showed a chip the server never kept.
  if(verdict.status==='ok'&&verdict.capabilities)source.capabilities=verdict.capabilities;
  log={status:verdict.status,message:verdict.message,at:Date.now(),durationMs:Date.now()-started,capabilities:verdict.capabilities||null};
 }catch(err){
  log=err.aborted||signal?.aborted
   ? {status:'skipped',message:'已停止探活，未能确认',at:Date.now(),durationMs:Date.now()-started,capabilities:null}
   : {status:'failed',message:err.message,at:Date.now(),durationMs:Date.now()-started,capabilities:null};
 }
 state.sourceProbeLogs[source.id]=log;
 updateOwnedRow(source.id);
 saveUI();
 return log;
}
async function reprobeSource(source,el){
 if(state.sourceProbeLogs[source.id]?.status==='probing')return;
 if(state.ownedProbeRun?.running)return notify('一键探活进行中，先停止再单独探活');
 el.disabled=true;el.textContent='探活中…';
 const log=await probeOwnedSource(source);
 notify(log.status==='ok'?`「${source.name}」重新探活正常，能力标签已更新`:`「${source.name}」重新探活${log.status==='skipped'?'未检测':'失败'}：${log.message}`);
 await refresh();
}
async function probeAllOwnedSources(){
 if(state.ownedProbeRun?.running){
  const run=state.ownedProbeRun;
  run.stop=true;
  run.controller?.abort();
  updateOwnedProbeBar();
  return;
 }
 if(state.repoProbeRun?.running)return notify('未导入音源探活进行中，先停止再探活已导入音源');
 const queue=[...(state.sources||[])];
 if(!queue.length)return notify('没有已导入的音源可探活');
 const run={total:queue.length,done:0,ok:0,failed:0,skipped:0,stop:false,running:true,stopped:false,controller:new AbortController()};
 state.ownedProbeRun=run;
 updateOwnedProbeBar();
 // Re-render rows so every 重新探活 button disables for the batch;
 // the refresh() at the end re-enables them.
 for(const source of queue)updateOwnedRow(source.id);
 // Same shape as the not-yet-imported batch: concurrency 2 with a
 // stagger, so probes do not hammer the same upstream backends.
 const summary=await window.ImunProbe.runBatch(queue,
  source=>probeOwnedSource(source,run.controller.signal),
  {concurrency:2,startDelayMs:400,shouldStop:()=>run.stop,onProgress:progress=>{
   Object.assign(run,progress);updateOwnedProbeBar();saveUI();
  }});
 Object.assign(run,summary,{running:false,stopped:summary.stopped||run.stop});
 updateOwnedProbeBar();
 saveUI();
 notify(`已导入音源探活${summary.stopped?'已停止':'完成'}：正常 ${summary.ok} · 失败 ${summary.failed} · 未检测 ${summary.skipped}，能力标签已更新`);
 await refresh();
}
function sourceUpdateProgressText(r){
 const done=fmt(r.done||0),total=fmt(r.total||0);
 return `正在检查音源更新… ${done}/${total}`
  +(r.current?` · 当前「${r.current}」`:'');
}
async function pollSourceUpdates(r){
 // Poll the background round to settlement, showing
 // done/total/current and the incremental ledger (dig
 // round 8). Cap matches the server's round-stale bound;
 // a still-running round resumes on the next refresh.
 for(let i=0;r.running&&i<900;i++){
  state.sourceUpdateSummary=sourceUpdateProgressText(r);
  updateOwnedProbeBar();
  await new Promise(resolve=>setTimeout(resolve,2000));
  r=await api('audio-sources/check-updates/status');
 }
 if(r.results_stale||(r.running&&r.round_kind==='timer'))
  state.sourceUpdateSummary='定时更新检查正在后台进行中，稍后刷新查看各音源状态';
 else if(r.error&&!r.results?.length)state.sourceUpdateSummary=r.error;
 else if(r.running)
  state.sourceUpdateSummary='更新检查仍在后台进行中，稍后刷新查看';
 else{
  const updated=r.results.filter(x=>x.status==='updated');
  const failed=r.results.filter(x=>x.status==='failed');
  const unchanged=r.results.filter(x=>x.status==='unchanged');
  const skipped=r.results.filter(x=>x.status==='skipped');
  state.sourceUpdateSummary=`更新检查完成：已更新 ${fmt(updated.length)} · 无更新 ${fmt(unchanged.length)} · 失败保留旧版 ${fmt(failed.length)} · 跳过 ${fmt(skipped.length)}`
   +(updated.length?'；'+updated.map(x=>`「${x.name}」${x.message}`).join('；'):'')
   +(failed.length?'；'+failed.map(x=>`「${x.name}」${x.message}`).join('；'):'');
 }
 notify(state.sourceUpdateSummary);
}
async function resumeSourceUpdatePoll(){
 // Page reload / tab return during a round: pick the
 // polling back up instead of showing a dead button
 // state until the next manual click (dig round 8).
 if(state.sourceUpdateRun)return;
 let r;
 try{r=await api('audio-sources/check-updates/status')}
 catch(e){return}
 if(!r.running)return;
 state.sourceUpdateRun=true;
 updateOwnedProbeBar();
 try{await pollSourceUpdates(r)}
 catch(err){state.sourceUpdateSummary='更新检查失败：'+err.message}
 finally{state.sourceUpdateRun=false;await refresh()}
}
async function sourceAction(action,id,el){
 if(action==='src-mode'){
  if(state.importMode===id)return;
  captureSourceForm();state.importMode=id;saveUI();
  for(const b of document.querySelectorAll('.src-seg [data-action="src-mode"]'))
   b.setAttribute('aria-selected',String(b.dataset.id===id));
  $('srcRepo').hidden=$('repoList').hidden=id!=='repo';
  $('srcCreate').hidden=id!=='paste';
  $('srcImport').hidden=id!=='raw';
  return;
 }
 const source=(state.sources||[]).find(s=>s.id===Number(id));
 if(action==='src-test'){
  const form=el.closest('form'),out=form.querySelector('.src-result');
  if(!form.elements.script.value.trim()){
   out.textContent='请先粘贴脚本内容，再点测试。';
   notify('脚本为空，请先粘贴脚本内容');
   form.elements.script.focus();
   return;
  }
  el.disabled=true;out.textContent='正在校验…';
  try{
   const r=await api('audio-sources/test',{script:form.elements.script.value});
   out.textContent=`校验通过 · ${r.name} · 版本 ${r.version||'未标注'} · ${fmt(r.bytes)} 字节（未执行脚本）`;
  }catch(err){out.textContent='校验未通过 · '+err.message}
  finally{if(el.isConnected)el.disabled=false}
  return;
 }
 if(action==='src-probe-all'){
  if(state.ownedProbeRun?.running)return notify('已导入音源探活进行中，先停止再探活未导入音源');
  await probeAllRepoItems();
  return;
 }
 if(action==='src-probe-owned'){
  await probeAllOwnedSources();
  return;
 }
 if(action==='src-check-updates'){
  if(state.sourceUpdateRun)return;
  state.sourceUpdateRun=true;state.sourceUpdateSummary='正在检查音源更新…';
  updateOwnedProbeBar();
  try{
   const r=await api('audio-sources/check-updates',{});
   // started=false: another round already holds the lock.
   // Poll its progress anyway (results stay the server's
   // to summarise: a timer round's ledger is not ours).
   await pollSourceUpdates(r);
  }catch(err){
   state.sourceUpdateSummary='更新检查失败：'+err.message;
   notify(state.sourceUpdateSummary);
  }finally{
   state.sourceUpdateRun=false;
   await refresh();
  }
  return;
 }
 if(action==='src-repo-import'){
  const index=Number(id),item=(state.repoItems||[])[index];
  if(!item||el.disabled)return;
  await importRepoItem(item,index,el);
  return;
 }
 if(!source)return;
 if(action==='src-reprobe'){await reprobeSource(source,el);return}
 if(action==='src-toggle'){
  el.disabled=true;
  try{await api(`audio-sources/${id}/state`,{enabled:!source.enabled,expected_enabled:source.enabled});notify(source.enabled?`已停用音源「${source.name}」`:`已启用音源「${source.name}」`);await refresh()}
  catch(err){notify(err.message);if(el.isConnected)el.disabled=false}
 }
 if(action==='src-delete'){
  modal('删除音源',`确定删除「${source.name}」吗？已同步到 App 的副本将在下次同步时移除。`,
   async()=>{await api(`audio-sources/${id}/delete`,{expected_updated_at:source.updated_at});return `已删除音源「${source.name}」`},'','删除');
 }
 if(action==='src-edit'){
  // The list row is lightweight (no script); fetch the
  // detail row on demand (dig round 8).
  el.disabled=true;
  let detail;
  try{detail=await api(`audio-sources/${id}`)}
  catch(err){notify(err.message);if(el.isConnected)el.disabled=false;return}
  if(el.isConnected)el.disabled=false;
  modal('编辑音源','保存后，启用的音源将在 App 下次同步时更新。',async()=>{
   if(!$('srcScript').value.trim())throw Error('脚本为空，请粘贴脚本内容');
   const saved=await api(`audio-sources/${id}`,{name:$('srcName').value.trim(),script:$('srcScript').value,enabled:$('srcEnabled').checked,expected_updated_at:detail.updated_at});
   return `已保存音源「${saved.name||source.name}」`;
  },`<label>名称<input id="srcName" maxlength="200" placeholder="可空，默认取脚本头部 @name"></label>
     <label>脚本内容<textarea id="srcScript" required rows="14" spellcheck="false"></textarea></label>
     <label class="row"><div>启用此音源</div><input type="checkbox" id="srcEnabled"></label>
     <div class="actions"><button type="button" id="srcEditTest">测试（静态校验）</button></div>
     <p class="src-result" id="srcEditResult" aria-live="polite"></p>`,'保存',{onOpen:()=>{
  $('modal').classList.add('wide');
  // Script/name go in via value properties, never innerHTML.
  // In onOpen: when another dialog was open this modal was
  // queued, and filling fields immediately wrote into (or
  // crashed on) the previous dialog's elements.
  $('srcName').value=detail.name;$('srcScript').value=detail.script||'';$('srcEnabled').checked=detail.enabled;
  $('srcEditTest').onclick=async e=>{
   if(!$('srcScript').value.trim()){$('srcEditResult').textContent='请先粘贴脚本内容，再点测试。';notify('脚本为空，请先粘贴脚本内容');return}
   e.target.disabled=true;$('srcEditResult').textContent='正在校验…';
   try{
    const r=await api('audio-sources/test',{script:$('srcScript').value});
    $('srcEditResult').textContent=`校验通过 · ${r.name} · 版本 ${r.version||'未标注'} · ${fmt(r.bytes)} 字节（未执行脚本）`;
   }catch(err){$('srcEditResult').textContent='校验未通过 · '+err.message}
   finally{e.target.disabled=false}
  };
  }});
 }
}

// Persist expand + checkbox choices as they change (refresh/reload safe).
$('content').addEventListener('toggle',e=>{
 if(e.target.classList?.contains('repo-older')){state.repoOlderOpen=e.target.open;saveUI()}
 if(e.target.classList?.contains('repo-raw')){state.repoRawOpen=e.target.open;saveUI()}
},true);
$('content').addEventListener('change',e=>{
 const form=e.target.closest('form');
 if(!form||e.target.name!=='enabled')return;
 if(form.id==='srcCreate')state.createEnabled=e.target.checked;
 if(form.id==='srcImport')state.importEnabled=e.target.checked;
 if(form.id==='srcRepo')state.repoEnabled=e.target.checked;
 saveUI();
});
