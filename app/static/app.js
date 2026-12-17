'use strict';

const el = (id) => document.getElementById(id);
const root = el('root');
const modal = el('modal');
const state = {
  archives: [], user: null, data: null, page: 'overview',
  pinnedMember: null, sessionId: 0, requestId: 0, loadedAt: 0,
};
const icons = {
  overview: '<rect x="3" y="3" width="8" height="8" rx="2"/><rect x="14" y="3" width="7" height="5" rx="1.7"/><rect x="3" y="14" width="8" height="7" rx="2"/><rect x="14" y="11" width="7" height="10" rx="2"/>',
  members: '<circle cx="9" cy="8" r="3"/><path d="M3 20v-2a6 6 0 0 1 12 0v2M15 5a3 3 0 0 1 0 6m2 3a5 5 0 0 1 4 5"/>',
  history: '<circle cx="12" cy="12" r="9"/><path d="M12 7v6l4 2"/>',
  devices: '<rect x="2" y="4" width="16" height="12" rx="2"/><path d="M10 16v3m-3 1h6"/><rect x="16" y="10" width="6" height="11" rx="1.3"/>',
  refresh: '<path d="M20 7v5h-5M4 17v-5h5"/><path d="M5 8a8 8 0 0 1 13-2l2 3M4 15l2 3a8 8 0 0 0 13-2"/>',
  right: '<path d="m9 5 7 7-7 7"/>', close: '<path d="m6 6 12 12M6 18 18 6"/>',
  pair: '<path d="M10 13a4 4 0 0 0 6 0l3-3a4 4 0 0 0-6-6l-2 2M14 11a4 4 0 0 0-6 0l-3 3a4 4 0 0 0 6 6l2-2"/>',
  download: '<path d="M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4"/>',
};
const icon = (name) => '<svg class="icon" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">'+icons[name]+'</svg>';
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const num = n => Number.isFinite(n);
const percent = n => num(n) ? n.toLocaleString('zh-CN', {maximumFractionDigits:2})+'%' : '—';
const count = n => num(n) ? n.toLocaleString('zh-CN') : '—';
const dateFormat = new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false});
const dt = n => num(n) && n>0 ? dateFormat.format(new Date(n*1000)) : '—';
const names = {overview:'额度总览',history:'额度记录',devices:'设备接入'};
const player = () => state.data.members.find(m=>m.id === state.user.id);
const dismissedNotices = new Map();
const currentTime = () => state.data ? state.data.now + Math.max(0,(Date.now()-state.loadedAt)/1000) : Date.now()/1000;
let toastTimer;
function toast(message) {
  el('toast').textContent=message;
  clearTimeout(toastTimer);toastTimer=setTimeout(()=>{el('toast').textContent='';},4500);
}
async function api(path,payload) {
  const options = {credentials:'same-origin',cache:'no-store',headers:{'Accept':'application/json'}};
  if (payload!==undefined) Object.assign(options,{method:'POST',headers:{...options.headers,'Content-Type':'application/json'},body:JSON.stringify(payload)});
  const response = await fetch('./api/'+path,options);
  const data = await response.json().catch(()=>({}));
  if (!response.ok) {
    if(response.status===401 && state.user) signedOut();
    if(path==='device-login' && response.status===400)throw new Error('登录码无效或已过期，请在已绑定的电脑上重新获取。');
    const error=new Error(data.error||'请求失败（'+response.status+'）');
    error.status=response.status;
    throw error;
  }
  return data;
}
function signedOut() {
  cancelBrowserLogin();
  state.archives=[];state.sessionId++;state.user=null;state.data=null;state.pinnedMember=null;state.page='overview';
  modal.close();el('account').replaceChildren();renderLogin();
}
const clients=[
  {os:'Windows',zip:'./downloads/codex-usage-client.zip?v=6'},
  {os:'macOS',zip:'./downloads/codex-usage-macos.zip?v=6'},
];
const platform=navigator.platform||'';
const help={
  open:'在已绑定的电脑上双击「安装同步」，选 2 打开看板。',
  confirm:'重新打开「安装同步」，选 3 确认浏览器登录',
  code:'在「安装同步」里选 4 ',
  copy:/^Mac/.test(platform)?'请按 ⌘C 复制选中的内容。':'请按 Ctrl+C 复制选中的内容。',
};
function downloadLinks() {
  return clients.map(({os,zip})=>'<a class="btn" href="'+zip+'" download>'+icon('download')+'下载 '+os+' 采集器</a>').join('');
}
let browserLogin=null;
function cancelBrowserLogin() {
  clearTimeout(browserLogin?.timer);
  browserLogin=null;
}
function browserName() {
  const ua=navigator.userAgent;
  if(/iPhone/i.test(ua) || platform==='iPhone')return 'iPhone';
  if(/iPad/i.test(ua) || (platform==='MacIntel' && navigator.maxTouchPoints>1))return 'iPad';
  if(/Android/i.test(ua))return 'Android 设备';
  if(/^Win/.test(platform))return 'Windows 浏览器';
  if(/^Mac/.test(platform))return 'Mac 浏览器';
  return '网页浏览器';
}
function renderLogin(message='',mode='invite',code='') {
  cancelBrowserLogin();
  el('nav').replaceChildren();
  const pair=mode==='pair';
  const switcher=[['invite','新成员'],['pair','已有成员']].map(([key,label])=>
    '<button type="button" data-action="login-mode" data-key="'+key+'" aria-pressed="'+(mode===key)+'">'+label+'</button>').join('');
  root.innerHTML='<section class="signin entry"><h1>'+(pair?'登录新设备':'用邀请码加入')+'</h1>'+
    '<div class="join-switch" role="group" aria-label="选择登录方式">'+switcher+'</div>'+
    '<form class="form" id="join-form" data-mode="'+mode+'">'+
      (pair?'<p class="sub">'+(code?'确认后，这台设备会登录生成配对码的成员账号。':'在已登录的看板打开「设备接入 → 添加我的设备」，获取配对码。')+'</p>':'')+
      '<label>'+(pair?'配对码':'邀请码')+'<input name="code" required maxlength="128" autocomplete="off" autocapitalize="none" spellcheck="false" '+
        (pair?'inputmode="numeric" placeholder="10 位数字"':'placeholder="粘贴管理员发来的邀请码"')+' value="'+esc(code)+'"></label>'+
      (pair?'':'<label>昵称<input name="name" required maxlength="64" autocomplete="nickname" placeholder="大家怎么称呼你？"></label>')+
      '<p class="error" role="alert">'+esc(message)+'</p>'+
      '<button class="btn primary" type="submit">'+(pair?'登录并绑定':'加入看板')+icon('right')+'</button>'+
    '</form>'+
    '<details class="login-help"><summary>已安装采集器</summary><div class="browser-login">'+
      '<p class="sub">'+help.open+'</p><p class="sub">想在这里登录，复制请求后，'+help.confirm+'。</p>'+
      '<button class="btn" data-action="start-browser">复制登录请求</button><p class="error" role="alert" id="login-error"></p></div>'+
      '<form class="form" id="device-code"><label>设备登录码<input name="code" required autocomplete="off" autocapitalize="characters" spellcheck="false" maxlength="24" placeholder="XXXX-XXXX-XXXX"></label><p class="sub">'+help.code+'获取，2 分钟内有效。</p><p class="error" role="alert"></p><button class="btn">在此浏览器登录</button></form></details>'+
    '<div class="sync-help"><p class="sub">浏览器可以直接查看。同步电脑用量需安装采集器。</p><div class="actionrow">'+downloadLinks()+'</div></div></section>';
}
async function copyWithFallback(text,field) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    field.hidden=false;
    field.value=text;
    field.focus();
    field.select();
    try {if(document.execCommand('copy')) {field.hidden=true;return true;}} catch {}
    return false;
  }
}
async function copyBrowserRequest(flow) {
  const copied=await copyWithFallback(flow.message,el('request-text'));
  if(browserLogin===flow)
    el('copy-status').textContent=copied?'请求已复制。':help.copy;
}
async function startBrowserLogin() {
  const generation=state.sessionId;
  const reply=await api('browser-start',{});
  if(generation!==state.sessionId || state.user)return;
  const flow={
    ticket:reply.ticket,
    message:JSON.stringify({type:'codex-usage-login',server:new URL('./',location.href).href,challenge:reply.challenge,compare:reply.compare}),
    deadline:performance.now()+120000,
  };
  cancelBrowserLogin();
  browserLogin=flow;
  root.innerHTML='<section class="signin"><h1>等待设备确认</h1><p>'+help.confirm+'，核对两边显示的数字，确认后这里会自动打开。</p>'+
    '<p class="compare-number" aria-label="核对数字">'+esc(reply.compare)+'</p><p class="sub" id="copy-status" role="status"></p>'+
    '<textarea id="request-text" class="copy-fallback" aria-label="登录请求" readonly hidden></textarea>'+
    '<div class="actionrow"><button class="btn" data-action="recopy-request">重新复制请求</button><button class="textbtn" data-action="cancel-browser">返回</button></div>'+
    '<p class="sub" id="poll-status" role="status">请在 2 分钟内确认。</p></section>';
  root.querySelector('h1').setAttribute('tabindex','-1');
  root.querySelector('h1').focus();
  flow.timer=setTimeout(()=>pollBrowserLogin(flow),2500);
  await copyBrowserRequest(flow);
}
async function pollBrowserLogin(flow) {
  if(browserLogin!==flow)return;
  try {
    const reply=await api('browser-finish',{ticket:flow.ticket});
    if(browserLogin!==flow)return;
    if(reply.user){
      cancelBrowserLogin();state.user=reply.user;
      await init();
      return;
    }
    if(!reply.pending)throw new Error('设备确认未完成，请重新复制登录请求。');
    el('poll-status').textContent='请在 2 分钟内确认。';
  } catch(error) {
    if(browserLogin!==flow)return;
    if(error.status>=400 && error.status<500){
      renderLogin(error.message);return;
    }
    el('poll-status').textContent='连接中断，正在重试…';
  }
  if(performance.now()>=flow.deadline)renderLogin('登录请求已过期，请重新复制。');
  else flow.timer=setTimeout(()=>pollBrowserLogin(flow),2500);
}
async function refresh() {
  const generation=state.sessionId, id=++state.requestId;
  const data=await api('dashboard?interval=15&days=30');
  if(generation!==state.sessionId || id!==state.requestId) return;
  state.data=data;state.user=data.user;state.loadedAt=Date.now();render();
}
function bar(value,cls='') {
  const missing=!num(value);
  return '<div aria-hidden="true" class="track '+(missing?'unknown':cls)+'"><span style="--fill:'+(missing?0:Math.max(0,Math.min(100,value)))+'%"></span></div>';
}

function clockText(t) {
  if(!num(t))return '重置时间未知';
  const left=Math.ceil((t-currentTime())/60);
  if(left<=0)return '已到重置时间，等待确认';
  const days=Math.floor(left/1440),hours=Math.floor((left%1440)/60),min=left%60;
  return '距重置 '+(days?days+' 天 ':'')+(hours?hours+' 小时 ':'')+(days?'':min+' 分钟');
}
function countdown(target) {
  return '<span data-countdown="'+(num(target)?target:'')+'" title="'+esc(dt(target))+'">'+clockText(target)+'</span>';
}
function sourceLabel(source) {
  if(source==='live')return '上游查询';
  if(source==='log')return '会话快照';
  return '来源未知';
}
function personalNotice() {
  const cycle=state.data.cycle, me=player(), used=me?.cycle?.pct, limit=me?.limit;
  if(!cycle || cycle.stale || state.data.pending_reset || !(me?.cycle?.tokens>0) || !num(limit) || limit<=0 ||
     !num(cycle.start) || !num(cycle.observed) || !num(cycle.reset) ||
     !num(used) || used+1e-10<limit*.9) return '';
  const expires=Math.min(cycle.reset,cycle.observed+1800);
  if(currentTime()>=expires)return '';
  const reached=used+1e-10>=limit;
  const legacyStamp=[cycle.start,limit].join('/');
  const period=cycle.minutes+'/'+legacyStamp;
  const stamp=period+(reached?'/reached':'/near');
  const key='codex-usage.notice.'+me.id;
  const dismissed=[dismissedNotices.get(key)];
  try {dismissed.push(localStorage.getItem(key));} catch {}
  // Older versions saved a single dismissal for both stages. Keep the soft reminder quiet.
  if(dismissed.includes(stamp) || dismissed.includes(period+'/reached') || (!reached && dismissed.includes(legacyStamp)))return '';
  const message=reached?'你本轮已用到自己的平均份额，仍可照常使用。':'你本轮的用量快到自己的平均份额了，手头的任务可以继续。';
  return '<aside class="personal-note '+(reached?'reached':'')+'" data-expires="'+expires+'"><p>'+message+'</p><button class="textbtn" data-action="dismiss-note" data-stamp="'+esc(stamp)+'">知道了</button></aside>';
}
function overview() {
  const w=state.data.cycle;
  const missing=state.data.pending_reset?'等待新周期快照':'等待设备同步';
  const when=w ? dt(w.reset).split(' ') : [];
  const account='<section class="stat yellow"><h2>'+ (w?.stale?'共享账号上次已用':'共享账号本轮已用')+'</h2><strong class="number">'+percent(w?.used)+'</strong>'+bar(w?.used)+'<span class="stat-note">'+(w?'剩余 '+percent(w.remaining):missing)+'</span></section>';
  const reset='<section class="stat"><h2>下次重置</h2><strong class="number date">'+(when[0]||'—')+' <small>'+(when[1]||'')+'</small></strong><p class="stat-note">'+(w?countdown(w.reset):missing)+'</p></section>';
  return '<div class="stats">'+account+reset+'</div>'+personalNotice()+memberChart();
}

const attributionHelp='Token 数量来自实际记录。请求没写明扣费账号时，只有会话创建账号、相邻用量和重置时间都吻合，才会估算账号归属。';
function attributionNote(tokens,estimated) {
  if(!num(estimated) || estimated<=0)return '';
  const part=estimated===tokens?'全部':'其中 '+count(estimated)+' Token ';
  return '<span class="sub" title="'+attributionHelp+'">（'+part+'按记录估算归属）</span>';
}
function memberChart() {
  const members=[...state.data.members].sort((a,b)=>Number(b.id===state.user.id)-Number(a.id===state.user.id) || a.name.localeCompare(b.name,'zh'));
  const sum=key=>members.reduce((total,m)=>total+(m.cycle?.tokens>0?m.cycle[key]||0:0),0);
  const quota=sum('pct'),tokens=sum('tokens');
  const useTokens=quota<=0 && tokens>0;
  const total=useTokens?tokens:quota;
  const basis=(useTokens?'按成员 Token 计算':'按折算额度计算')+
    (sum('estimated_tokens')>0?'<span title="'+attributionHelp+'"> · 含估算归属</span>':'');
  const rows=members.map(m=>{
    const weight=m.cycle?.[useTokens?'tokens':'pct']||0;
    const share=total>0 && m.cycle?.tokens>0?100*weight/total:null;
    return '<div class="share-row" data-member="'+m.id+'"><button type="button" class="share-button" data-member="'+m.id+'" aria-expanded="false" aria-controls="share-detail-'+m.id+'">'+
      '<span class="share-name">'+esc(m.name)+(m.id===state.user.id?'<small class="badge">自己</small>':'')+'</span>'+
      '<span class="share-track" aria-hidden="true"><span style="width:'+(num(share)?Math.min(100,share):0)+'%"></span></span><strong>'+percent(share)+'</strong></button>'+
      '<div class="share-detail" id="share-detail-'+m.id+'" hidden></div></div>';
  }).join('');
  return '<figure class="member-chart"><figcaption class="between wrap"><h2>成员占比</h2><span class="sub">'+(total?basis:'本轮还没有可分摊的用量')+'</span></figcaption>'+
    '<div class="share-plot">'+rows+'</div></figure>';
}

function memberDetail(m) {
  const cycle=m.cycle||{}, models=cycle.models||[], devices=(m.devices||[]).filter(d=>d.kind!=='browser');
  const modelRows=models.map(item=>'<tr><td>'+esc(item.model||'未记录模型')+'</td><td>'+count(item.tokens)+'</td><td>'+percent(100*item.token_share)+'</td><td>'+percent(num(cycle.pct)&&cycle.pct>0&&num(item.pct)?100*item.pct/cycle.pct:null)+'</td></tr>').join('');
  const modelTable=models.length?'<table class="detail-table"><thead><tr><th>模型</th><th>Token</th><th>Token 占比</th><th>额度占比¹</th></tr></thead><tbody>'+modelRows+'</tbody></table><p class="sub model-note">¹ 按模型系数估算，占此成员本轮用量。</p>':'<p class="sub">本轮暂无模型用量。</p>';
  const deviceRows=devices.map(device=>'<li><span>'+esc(device.name)+'</span><span>'+(device.cycle?.tokens>0?count(device.cycle.tokens)+' Token'+attributionNote(device.cycle.tokens,device.cycle.estimated_tokens):'暂无可归属用量')+'</span></li>').join('');
  const usage=cycle.tokens>0?'<p class="detail-total"><strong>'+count(cycle.tokens)+'</strong> Token'+attributionNote(cycle.tokens,cycle.estimated_tokens)+'</p>'+(num(cycle.pct)?'<p class="sub">约占账号总额度 '+percent(cycle.pct)+'</p>':'')+modelTable:'<p class="sub">'+(devices.length?'本轮还没有能归到共用账号的用量。':'还没有绑定同步用量的电脑。')+'</p>';
  return '<h3>'+esc(m.name)+'</h3>'+usage+
    (devices.length?'<details class="device-list"><summary>设备明细 · '+count(devices.length)+'</summary><ul>'+deviceRows+'</ul></details>':'');
}
function showMember(id) {
  document.querySelectorAll('.share-row').forEach(row=>{
    const active=row.dataset.member===id,button=row.querySelector('button'),detail=row.querySelector('.share-detail');
    if(active && !detail.hasChildNodes()){
      const m=state.data.members.find(person=>String(person.id)===id);
      if(m)detail.innerHTML=memberDetail(m);
    }
    button.setAttribute('aria-expanded',String(active));
    detail.hidden=!active;
  });
}
function memberAt(target){return target instanceof Element?target.closest('.share-row')?.dataset.member:null;}
root.addEventListener('pointerover',e=>{
  if(e.pointerType==='touch')return;
  const id=memberAt(e.target);
  if(id && id!==memberAt(e.relatedTarget))showMember(id);
});
root.addEventListener('pointerout',e=>{
  if(e.pointerType==='touch')return;
  if(memberAt(e.target) && !memberAt(e.relatedTarget))showMember(state.pinnedMember);
});
root.addEventListener('focusin',e=>{const id=memberAt(e.target);if(id)showMember(id);});
root.addEventListener('focusout',e=>{if(memberAt(e.target)&&!memberAt(e.relatedTarget))showMember(state.pinnedMember);});
document.addEventListener('click',e=>{
  const button=e.target.closest('.share-button');
  if(button){const id=button.dataset.member;state.pinnedMember=state.pinnedMember===id?null:id;showMember(state.pinnedMember);}
  else if(state.pinnedMember && !memberAt(e.target)){state.pinnedMember=null;showMember(null);}
});
document.addEventListener('keydown',e=>{
  if(e.key==='Escape' && memberAt(e.target)){
    const row=e.target.closest('.share-row');
    if(row && !e.target.matches('.share-button'))row.querySelector('.share-button').focus();
    state.pinnedMember=null;showMember(null);
  }
});
function historyPage(){return state.archives.at(-1)||state.data;}

function historyView() {
  const page=historyPage(),old=state.archives.length;
  const pager=page.history_older||old?'<div class="row wrap history-pages">'+
    (page.history_older?'<button class="textbtn" data-action="older">← 更早记录</button>':'')+
    (old?'<span class="sub">'+dt(page.now-30*86400+1).slice(0,5)+' – '+dt(page.now).slice(0,5)+'</span>'+
      '<button class="textbtn" data-action="newer">较新记录 →</button>'+
      (old>1?'<button class="textbtn" data-action="present">回到近 30 天</button>':''):'')+'</div>':'';
  if(!page.history.length)return pager+'<p class="empty">近 30 天暂无额度记录。</p>';
  return pager+'<figure class="history-chart" aria-labelledby="history-title">'+
    '<figcaption class="between wrap"><div class="row wrap"><h2 id="history-title">剩余额度</h2>'+
    '<span class="sub">每小时一柱 · 北京时间</span></div>'+
    '<div class="history-range" role="group" aria-label="记录范围">'+
    '<button type="button" data-range="all">近 30 天</button><button type="button" data-range="latest">最近一轮</button></div></figcaption>'+
    '<div class="history-graph"></div><div class="history-readout"></div>'+
    '<div class="history-popover" id="history-tip" role="tooltip" hidden></div></figure>';
}

function historyPie(h) {
  const shares=(h.shares||[]).filter(m=>num(m.share) && m.share>0 && m.share<=1);
  const start=dt(h.share_start),end=dt(h.share_end);
  const period=start+' – '+(start.slice(0,5)===end.slice(0,5)?end.slice(6):end)+(h.ongoing?' · 进行中':'');
  if(h.idle)return '<strong>本段消耗 0%</strong><div class="history-period">'+period+'</div>';
  const header='<strong>本段消耗占比 · 估算</strong><div class="history-period">'+period+'</div>';
  if(!shares.length)return header+'<p class="sub">这段时间没有可归属用量</p>';
  // Keep each member's colour stable when their rank changes between columns.
  const palette=['var(--blue)','#d43b2d','var(--yellow)','#067b68','#82529c','#dc7637','#5294ad'];
  const colors=shares.map((m,i)=>{
    const key=Number.isSafeInteger(m.id) && m.id>0?m.id-1:i;
    return palette[key]||'hsl('+Math.round(key*137.508%360)+' 55% 41%)';
  });
  let offset=0;
  const sectors=shares.map((m,i)=>{
    const next=i===shares.length-1?100:Math.min(100,offset+m.share*100);
    const segment=colors[i]+' '+offset+'% '+next+'%';
    offset=next;
    return segment;
  });
  const legend=shares.map((m,i)=>
    '<li><i aria-hidden="true" style="background:'+colors[i]+'"></i><span>'+esc(m.name)+
    '</span><b>'+(m.share<.0001?'&lt;0.01%':percent(m.share*100))+'</b></li>').join('');
  const fill=shares.length===1?colors[0]:'conic-gradient('+sectors.join(',')+')';
  return header+'<div class="history-split"><span class="history-pie" aria-hidden="true" style="background:'+fill+'"></span>'+
    '<ul class="history-legend">'+legend+'</ul></div>';
}

function historyDelta(h,prev) {
  if(h.rollover)return '新一轮';
  if(!prev)return '最早记录';
  const change=h.remaining-prev.remaining;
  return change===0?'与上次持平':(change>0?'+':'−')+Math.abs(change).toLocaleString('zh-CN',{maximumFractionDigits:2})+' 个百分点';
}

// Align longer buckets to Beijing midnight rather than UTC midnight.
function historyFloor(ts,step){return Math.floor((ts+28800)/step)*step-28800;}

function historyInterval(samples,now,width){
  const last=samples.at(-1);
  const end=Math.max(last.ts,Math.min(now,last.reset-1));
  for(const step of [900,1800,3600,7200,10800,14400]){
    const count=(historyFloor(end,step)-historyFloor(samples[0].ts,step))/step+1;
    if(count*(step<3600?18:12)<=width)return step;
  }
  return 21600;
}

function historyTimeline(samples,now,step){
  const floor=t=>historyFloor(t,step);
  const groups=new Map();
  for(const sample of samples){
    const slot=floor(sample.ts);
    let group=groups.get(slot);
    if(!group){
      group={last:sample,members:new Map(),total:0};
      groups.set(slot,group);
    }
    group.last=sample;
    // Recombine weighted consumption, not the percentages of unequal intervals.
    for(const m of sample.shares||[]){
      const weight=m.share*sample.weight_total;
      const member=group.members.get(m.id)||{id:m.id,name:m.name,share:0};
      member.share+=weight;
      group.total+=weight;
      group.members.set(m.id,member);
    }
  }
  const rows=[];
  function add(slot,used,reset,group){
    const rollover=rows.length>0 && Math.abs(reset-rows.at(-1).reset)>120;
    const shares=group?.total?Array.from(group.members.values(),m=>({...m,share:m.share/group.total}))
      .sort((a,b)=>b.share-a.share):[];
    rows.push({slot,ts:group?.last.ts??slot,reset,used,remaining:100-used,rollover,shares,
      idle:!group,share_start:slot,share_end:slot+step,ongoing:slot+step>now});
  }
  for(const [slot,group] of groups){
    const prev=rows.at(-1),h=group.last;
    if(prev){
      for(let t=prev.slot+step;t<slot;t+=step){
        const renewed=Math.abs(h.reset-prev.reset)>120 && t+step>prev.reset;
        add(t,renewed?0:prev.used,renewed?h.reset:prev.reset);
      }
    }
    add(slot,h.used,h.reset,group);
  }
  const last=rows.at(-1);
  for(let t=last.slot+step;t<=now && t<last.reset;t+=step)add(t,last.used,last.reset);
  return rows;
}

function drawHistory(chart,restore={}) {
  const page=historyPage(),all=page.history.slice().reverse();
  let latest=0;
  for(let i=1;i<all.length;i++)if(Math.abs(all[i].reset-all[i-1].reset)>120)latest=i;
  const recent=!!latest && !state.archives.length && restore.range==='latest';
  const samples=recent?all.slice(latest):all;
  const width=()=>Math.max(1,chart.clientWidth-(matchMedia('(max-width: 640px)').matches?36:46));
  const choose=()=>historyInterval(samples,page.now,width());
  const step=choose();
  chart.querySelector('figcaption .sub').textContent=(step===3600?'每小时':step>3600?'每 '+step/3600+' 小时':'每 '+step/60+' 分钟')+'一柱 · 北京时间';
  const rows=historyTimeline(samples,page.now,step);
  const end=rows.length-1;
  const stride=Math.max(1,Math.ceil(68*rows.length/width()));
  let lastDate='';
  function tick(slot){
    if((slot-rows[0].slot)%(step*stride))return '';
    const [date,time]=dt(slot).split(' ');
    const text=step*stride%86400===0?date:time+(date===lastDate?'':'<br>'+date);
    lastDate=date;
    return '<span class="history-tick" aria-hidden="true">'+text+'</span>';
  }
  const graph=chart.querySelector('.history-graph');
  const readout=chart.querySelector('.history-readout');
  const tip=chart.querySelector('.history-popover');
  tip.hidden=true;
  const range=chart.querySelector('.history-range');
  range.hidden=!latest || !!state.archives.length;
  for(const btn of range.children){
    btn.setAttribute('aria-pressed',String(btn.dataset.range===(recent?'latest':'all')));
    btn.onclick=()=>drawHistory(chart,{range:btn.dataset.range});
  }
  // Keep a fixed scale so the same balance has the same height in both views.
  const levels=[100,80,60,40,20,0];
  let lastMark=-Infinity;
  const columns=rows.map((h,i)=>{
    const delta=historyDelta(h,rows[i-1]);
    const label=dt(h.ts)+'，剩余 '+percent(h.remaining)+'，已用 '+percent(h.used)+'，'+delta+'，预计重置 '+dt(h.reset);
    const mark=h.rollover && i>0;
    const showLabel=mark && i-lastMark>=Math.max(3,Math.ceil(stride/2));
    if(showLabel)lastMark=i;
    return '<button type="button" class="history-bar" data-ts="'+h.ts+'" tabindex="-1" aria-label="'+esc(label)+'" style="--level:'+h.remaining+'%">'+
      (mark?'<span aria-hidden="true" class="history-reset">'+(showLabel?'<b>重置</b>':'')+'</span>':'')+
      '<span class="history-fill" aria-hidden="true"></span>'+
      '<span class="history-value" aria-hidden="true">'+percent(h.remaining)+'</span>'+
      tick(h.slot)+'</button>';
  }).join('');
  graph.innerHTML='<div class="history-axis" aria-hidden="true">'+levels.map(n=>'<span>'+n+'%</span>').join('')+'</div>'+
    '<div class="history-scroll"><div class="history-plot">'+
    '<div class="history-lines" aria-hidden="true">'+levels.map(()=>'<i></i>').join('')+'</div>'+
    '<div class="history-bars" role="group" aria-label="剩余额度，左右方向键切换记录">'+columns+'</div></div></div>';
  const scroll=graph.querySelector('.history-scroll');
  const plot=scroll.querySelector('.history-plot');
  const bars=Array.from(graph.querySelectorAll('.history-bar'));
  let selected=rows.findIndex(h=>restore.selected>=h.slot && restore.selected<h.slot+step),active=-1;
  if(selected<0)selected=end;
  // Keep ticks whole when the graph scrolls. Pin the value inside the viewport
  // only while its column is visible, so it never points at a different bar.
  const labels=plot.querySelectorAll('.history-tick,.history-reset b');
  function placeLabels(){
    const box=scroll.getBoundingClientRect();
    const tag=bars[active].querySelector('.history-value');
    const rect=bars[active].getBoundingClientRect();
    const x=(rect.left+rect.right)/2;
    const width=tag.offsetWidth;
    const shift=Math.max(box.left,Math.min(x-width/2,box.right-width))-x;
    const inside=Array.from(labels,node=>{
      const r=node.getBoundingClientRect();
      return r.left>=box.left-0.5 && r.right<=box.right+0.5;
    });
    labels.forEach((node,i)=>node.style.visibility=inside[i]?'visible':'hidden');
    tag.style.visibility=rect.right>box.left && rect.left<box.right?'visible':'hidden';
    tag.style.transform='translateX('+shift+'px)';
    if(!tip.hidden && getComputedStyle(tip).position==='absolute'){
      const frame=chart.getBoundingClientRect();
      const gap=30,w=tip.offsetWidth,h=tip.offsetHeight;
      const left=x+w+gap<=box.right?x+gap:x-w-gap;
      const y=bars[active].querySelector('.history-fill').getBoundingClientRect().top;
      tip.style.left=Math.max(0,Math.min(frame.width-w,left-frame.left))+'px';
      tip.style.top=Math.max(box.top,Math.min(box.bottom-h,y-h/2))-frame.top+'px';
      tip.style.visibility=tag.style.visibility;
    }else tip.style.visibility='';
  }
  function show(i,reveal=false){
    if(i===active && reveal===!tip.hidden)return;
    if(active>=0){
      bars[active].classList.remove('active');
      bars[active].removeAttribute('aria-describedby');
    }
    bars[i].classList.add('active');
    active=i;
    const h=rows[i];
    tip.hidden=!reveal;
    tip.classList.remove('pinned');
    if(reveal){
      tip.innerHTML=historyPie(h);
      bars[i].setAttribute('aria-describedby',tip.id);
    }
    placeLabels();
    readout.innerHTML='<span>'+dt(h.ts)+'</span><span>剩余 <strong>'+percent(h.remaining)+'</strong></span>'+
      '<span>已用 <strong>'+percent(h.used)+'</strong></span><span class="history-delta">'+historyDelta(h,rows[i-1])+'</span>'+
      '<span class="sub">预计重置 '+dt(h.reset)+'</span>';
  }
  function select(i,reveal=true){
    bars[selected].tabIndex=-1;
    selected=i;
    bars[i].tabIndex=0;
    show(i,reveal);
  }
  bars.forEach((bar,i)=>{
    bar.onpointerenter=e=>{if(e.pointerType==='mouse' && !tip.classList.contains('pinned'))show(i,true);};
    bar.onfocus=()=>select(i);
    bar.onclick=()=>{
      select(i);
      // A long legend must stay put while the pointer crosses other columns to scroll it.
      const list=tip.querySelector('.history-legend');
      if(list && list.scrollHeight>list.clientHeight)tip.classList.add('pinned');
    };
    bar.onkeydown=e=>{
      const next={ArrowLeft:i-1,ArrowRight:i+1,Home:0,End:end}[e.key];
      if(!num(next))return;
      e.preventDefault();
      bars[Math.max(0,Math.min(end,next))].focus();
    };
  });
  scroll.onpointerleave=e=>{
    if(e.pointerType==='mouse' && !tip.contains(e.relatedTarget))show(selected);
  };
  chart.onpointerleave=e=>{if(e.pointerType==='mouse')show(selected);};
  chart.onfocusout=e=>{if(!tip.contains(e.relatedTarget))show(selected);};
  chart.onkeydown=e=>{if(e.key==='Escape')show(selected);};
  let followLatest=restore.left==null;
  function fit(){
    const plotWidth=Math.max(scroll.clientWidth,rows.length*2);
    plot.style.width=plotWidth+'px';
    plot.style.setProperty('--gap',Math.max(1,Math.min(4,Math.round(plotWidth/rows.length*.22)))+'px');
    if(followLatest)scroll.scrollLeft=scroll.scrollWidth;
  }
  fit();
  if(!followLatest)scroll.scrollLeft=restore.left;
  select(selected,false);
  scroll.onscroll=()=>{
    followLatest=scroll.scrollWidth-scroll.scrollLeft-scroll.clientWidth<2;
    placeLabels();
  };
  new ResizeObserver((entries,observer)=>{
    if(!scroll.isConnected)return observer.disconnect();
    if(choose()!==step || Math.ceil(68*rows.length/width())!==stride){
      observer.disconnect();
      drawHistory(chart,{...historyPosition(),range:recent?'latest':'all'});
      return;
    }
    fit();
    placeLabels();
  }).observe(scroll);
  if(restore.focus)bars[selected].focus({preventScroll:true});
}

function historyPosition() {
  const scroller=root.querySelector('.history-scroll');
  if(!scroller)return {};
  const bar=scroller.querySelector('[tabindex="0"]');
  const focus=bar===document.activeElement;
  const atEnd=scroller.scrollLeft+scroller.clientWidth>=scroller.scrollWidth-2;
  return {range:root.querySelector('[data-range][aria-pressed="true"]').dataset.range,
    selected:focus||bar.nextElementSibling?Number(bar.dataset.ts):null,focus,
    left:atEnd?null:scroller.scrollLeft};
}
function deviceRow(dev,canManage) {
  const current=state.data.current_device_id===dev.id;
  const browser=dev.kind==='browser';
  const heading='<b>'+esc(dev.name)+'</b>'+(current?'<span class="badge current-device">'+(browser?'当前浏览器':'登录来源')+'</span>':'');
  const edit=canManage&&!dev.revoked;
  const rename=edit?'<button class="btn" data-action="rename" data-id="'+dev.id+'">改名</button>':'';
  const remove=edit&&!(current&&browser)?'<button class="textbtn" data-action="revoke" data-id="'+dev.id+'">'+(browser?'移除':'撤销设备密钥')+'</button>':'';
  if(browser) {
    return '<div class="managed-device between wrap"><div>'+heading+'<p class="device-meta">浏览器登录</p></div>'+
      '<div class="row wrap">'+rename+remove+'</div></div>';
  }
  const active=num(dev.last_sync)&&currentTime()-dev.last_sync<=1800;
  const status=dev.revoked?'已撤销':!dev.last_sync?'待首次同步':active?'同步正常':'同步延迟';
  const usage=dev.cycle?.tokens>0?'本轮 '+count(dev.cycle.tokens)+' Token'+attributionNote(dev.cycle.tokens,dev.cycle.estimated_tokens)+(num(dev.cycle.pct)?' · 折算占用 '+percent(dev.cycle.pct):''):'本轮还没有能归到共用账号的用量';
  const lifetime=dev.periods?.all>0?'<p class="device-meta">累计 '+count(dev.periods.all)+' Token'+attributionNote(dev.periods.all,dev.estimated_tokens_all)+'</p>':'';
  const accountLabel={shared:'已登录共用账号',other:'正在使用其他账号',signed_out:'未登录 ChatGPT',unavailable:'暂未识别账号'}[dev.account_status];
  const lastAccount=accountLabel&&!dev.revoked?' · <span title="账号核对时间 '+esc(dt(dev.account_checked_at))+'">同步时'+accountLabel+'</span>':'';
  const version=num(dev.collector_version)?'采集器 v'+dev.collector_version+(dev.collector_version>=3?' · 自动更新':''):'版本暂未上报';
  const updateHint=edit && dev.collector_version===1?
    '<p class="device-meta">这个版本需要更新。请在这台电脑下载新版，解压后双击「安装同步」，无需重新配对。</p>':
    edit && !num(dev.collector_version) && dev.last_sync && currentTime()-dev.last_sync>6*3600?
    '<p class="device-meta">若旧版不支持自动更新，下载新版安装一次即可，原绑定会保留。</p>':'';
  return '<div class="managed-device between wrap"><div>'+heading+'<p class="device-meta">'+usage+'</p>'+lifetime+
    '<span class="sub device-meta">最近同步 '+dt(dev.last_sync)+lastAccount+(edit?' · '+version:'')+'</span>'+updateHint+'</div>'+
    '<div class="row wrap"><span class="pill"><i class="dot '+(dev.revoked || !dev.last_sync?'off':active?'':'warn')+'"></i>'+status+'</span>'+rename+remove+'</div></div>';
}
function devices() {
  const admin=state.user.admin;
  const owners=[...state.data.members].sort((a,b)=>Number(b.id===state.user.id)-Number(a.id===state.user.id));
  const groups=owners.map(owner=>{
    const devs=owner.devices || [];
    return '<article class="devicecard"><div class="between"><h3>'+esc(owner.name)+(owner.id===state.user.id?' <span class="badge">我</span>':'')+'</h3><span class="sub">'+count(devs.length)+' 台设备</span></div>'+
      (devs.length?devs.map(dev=>deviceRow(dev,admin || owner.id===state.user.id)).join(''):'<p class="sub device-meta">尚未绑定设备</p>')+'</article>';
  }).join('');
  return '<section class="devicecard device-actions"><div class="actionrow">'+
    '<button class="btn primary" data-action="pair">'+icon('pair')+'添加我的设备</button>'+
    (admin?'<button class="btn" data-action="invite">邀请新成员</button>':'')+'</div>'+
    '<p class="sub">只看用量可用登录链接。同步用量请完整解压，双击「安装同步」。双击「关闭同步」可暂停，绑定会保留。</p>'+
    '<div class="actionrow">'+downloadLinks()+'<button class="textbtn" data-action="manage-sync">暂停或卸载同步</button></div></section>'+
    '<div class="sectionhead"><h2>成员设备</h2></div>'+groups;
}
function render() {
  if(!state.user||!state.data)return;
  const d=state.data,page=state.page;
  const previous=page==='history'?historyPosition():null;
  el('account').innerHTML='<span class="account-name">'+esc(state.user.name)+'</span><button class="btn ghost" data-action="logout">退出</button>';
  let content='',head=names[page];
  if(page==='overview') {content=overview();head='本轮用量';}
  else if(page==='history') {content=historyView();}
  else {content=devices();}
  el('nav').innerHTML=Object.entries(names).map(([k,v])=>'<button class="tab" '+(k===page?'aria-current="page"':'')+' data-action="navigate" data-key="'+k+'">'+v+'</button>').join('');
  const snapshot=d.cycle;
  const updated=page==='overview'&&snapshot?'<span class="sub">'+sourceLabel(snapshot.source)+' · '+dt(snapshot.observed)+' 更新</span>':'';
  root.innerHTML='<div class="pagehead between"><h1>'+head+'</h1><div class="sync row">'+updated+'<button class="iconbtn" data-action="refresh" aria-label="刷新用量" title="刷新用量">'+icon('refresh')+'</button></div></div>'+content;
  if(previous && historyPage().history.length)drawHistory(root.querySelector('.history-chart'),previous);
  if(page==='overview' && state.pinnedMember)showMember(state.pinnedMember);
}
function dialogHtml(title,body) {
  el('dialogInner').innerHTML='<div class="between"><h2 id="dialogTitle">'+title+'</h2><button data-action="close" class="iconbtn" aria-label="关闭">'+icon('close')+'</button></div>'+body;
  modal.setAttribute('aria-labelledby','dialogTitle');
  if(!modal.open)modal.showModal();
}
function showCode(code,kind) {
  const pair=kind==='pair';
  const url=new URL('./',location.href);
  url.hash=new URLSearchParams({[kind]:code}).toString();
  const shared=pair?code:'邀请你加入 Codex 额度看板。打开链接，填写昵称就能查看。\n'+url.href+
    '\n邀请码：'+code+'（24 小时内可用一次）\n想直接同步电脑用量，也可以在安装采集器时使用这个邀请码。';
  const tip=pair?'在另一台电脑上打开登录链接，或在登录页选「已有成员」输入配对码。':'将邀请信息发给新成员，由对方填写昵称。';
  dialogHtml(pair?'添加我的设备':'邀请新成员','<p class="sub">'+tip+'</p>'+
    '<div class="code'+(pair?' pair-digits':'')+'">'+esc(code)+'</div>'+
    '<p class="sub">'+(pair?'20 分钟内可用一次，仅供本人使用。同步电脑用量时，在采集器安装窗口输入此码即可。':'24 小时内可用一次。')+'</p>'+
    '<div class="actionrow"><button data-action="copy-code" class="btn primary">'+(pair?'复制配对码':'复制邀请信息')+'</button>'+
    (pair?'<button class="btn" data-action="copy-link">复制登录链接</button>':'')+'</div>'+
    '<textarea id="invite-text" class="copy-fallback" aria-label="复制内容" readonly hidden>'+esc(shared)+'</textarea>'+
    '<p id="invite-status" class="sub" role="status"></p>');
  const field=el('invite-text');
  field.dataset.code=shared;
  field.dataset.link=url.href;
}
function editDevice(id,action) {
  const owner=state.data.members.find(m=>m.devices.some(d=>d.id===id));
  const device=owner?.devices.find(d=>d.id===id);
  if(!device || device.revoked || (!state.user.admin && owner.id!==state.user.id))return;
  if(action==='rename'){
    dialogHtml('修改设备名称','<form id="rename-device" class="form" data-id="'+id+'">'+
      '<label>设备名称<input name="name" maxlength="64" value="'+esc(device.name)+'" autocomplete="off" required></label>'+
      '<p class="error" role="alert"></p><div class="row"><button type="submit" class="btn primary">保存</button>'+
      '<button type="button" class="btn" data-action="close">取消</button></div></form>');
    const input=el('rename-device').elements.name;
    input.focus();
    input.select();
    return;
  }
  const browser=device.kind==='browser';
  const prompt=browser?'移除后，这个浏览器将退出看板。':'撤销后，看板不再接收这台电脑的用量，已上传的记录会保留。本机定时任务仍会运行。只想暂停时，请双击「关闭同步」。';
  dialogHtml(browser?'移除浏览器':'撤销设备密钥','<p class="sub">设备 <b>'+esc(device.name)+'</b> 属于 '+esc(owner.name)+'。'+prompt+'</p>'+
    '<div class="actionrow"><button class="btn" data-action="close">取消</button>'+
    '<button class="btn primary" data-action="confirm-revoke" data-id="'+id+'">'+(browser?'确认移除':'确认撤销')+'</button></div>');
}
function onlyBrowser() {
  const active=player()?.devices?.filter(d=>!d.revoked)||[];
  return active.length===1 && active[0].kind==='browser' && active[0].id===state.data.current_device_id;
}
document.addEventListener('click',async e=>{
  const btn=e.target.closest('button[data-action]');if(!btn)return;
  const act=btn.dataset.action,id=btn.dataset.id,key=btn.dataset.key;
  btn.disabled=true;
  try {
    if(act==='login-mode' && el('join-form')?.dataset.mode!==key) {
      renderLogin('',key);
      el('join-form').elements.code.focus();
    }
    if(act==='start-browser'){
      try{await startBrowserLogin();}catch(error){const msg=el('login-error');if(msg)msg.textContent=error.message;else throw error;}
    }
    if(act==='recopy-request' && browserLogin)await copyBrowserRequest(browserLogin);
    if(act==='cancel-browser')renderLogin();
    if(act==='logout' && onlyBrowser()){
      dialogHtml('退出看板？','<p class="sub">这是你唯一登录的设备。建议先绑定另一台设备，否则退出后将无法自行登录。</p>'+
        '<div class="actionrow"><button class="btn primary" data-action="pair">添加我的设备</button>'+
        '<button class="textbtn" data-action="confirm-logout">仍然退出</button></div>');
    } else if(act==='logout'||act==='confirm-logout'){await api('logout',{});signedOut();}
    if(act==='close')modal.close();
    if(act==='manage-sync') {
      dialogHtml('暂停或卸载同步',
        '<p class="sub">在要停用的电脑上完整解压新版，保留 src 文件夹。</p>'+
        '<div class="form"><p><b>暂停</b><br>双击「关闭同步」即可。绑定会保留，打开「安装同步」选 1 恢复。</p>'+
        '<p><b>卸载</b><br>打开「安装同步」选 6。确认后清除本机绑定和未上传记录，保留看板历史。</p></div>'+
        '<div class="actionrow">'+downloadLinks()+'</div>');
    }
    if(act==='navigate'){state.archives=[];state.page=key;render();}
    if(act==='older'){
      const current=historyPage(),before=current.history_older,generation=state.sessionId;
      const data=await api('dashboard?interval=15&days=30&before='+before);
      if(generation!==state.sessionId || state.page!=='history' || historyPage().history_older!==before)return;
      state.archives.push({history:data.history,history_older:data.history_older,now:before-1});
      render();
    }
    if(act==='newer'||act==='present'){
      if(act==='newer')state.archives.pop();else state.archives=[];
      render();
    }
    if(act==='refresh'){await refresh();toast('已刷新');}
    if(act==='dismiss-note'){
      const noticeKey='codex-usage.notice.'+state.user.id;
      dismissedNotices.set(noticeKey,btn.dataset.stamp);
      try {localStorage.setItem(noticeKey,btn.dataset.stamp);} catch {}
      render();
    }
    if(act==='invite'||act==='pair'){
      const generation=state.sessionId;
      const res=await api(act==='invite'?'invites':'pair-codes',{});
      if(generation===state.sessionId && state.user)showCode(res.code,act);
    }
    if(act==='copy-code'||act==='copy-link'){
      const field=el('invite-text');
      const value=act==='copy-link'?field.dataset.link:field.dataset.code;
      field.hidden=true;
      const copied=await copyWithFallback(value,field);
      if(field.isConnected)el('invite-status').textContent=copied?'已复制。':help.copy;
    }
    if(act==='rename'||act==='revoke')editDevice(Number(id),act);
    if(act==='confirm-revoke'){
      await api('revoke',{device_id:Number(id)});
      modal.close();
      if(state.data.current_device_id===Number(id))signedOut();
      else {await refresh();toast('设备已移除');}
    }
    if(act==='reload')location.reload();
  } catch(error){toast(error.message||'操作失败，请稍后重试');} finally{btn.disabled=false;}
});
document.addEventListener('submit',async e=>{
  const form=e.target;
  if(!['device-code','join-form','rename-device'].includes(form.id))return;
  e.preventDefault();
  const submit=form.querySelector('button'),err=form.querySelector('.error');
  if(submit.disabled)return;
  submit.disabled=true;err.textContent='';
  try {
    if(form.id==='rename-device'){
      const name=form.elements.name.value.trim();
      if(!name)throw new Error('请填写设备名称。');
      await api('rename-device',{device_id:Number(form.dataset.id),name});
      modal.close();
      await refresh();
      toast('设备名称已更新');
      return;
    }
    const code=form.elements.code.value.trim();
    if(form.id==='join-form'){
      const kind=form.dataset.mode;
      if(!code)throw new Error(kind==='pair'?'请输入配对码。':'请输入邀请码。');
      const payload={kind,code,device_name:browserName()};
      if(kind==='invite'){
        payload.name=form.elements.name.value.trim();
        if(!payload.name)throw new Error('请填写昵称。');
      }
      state.user=(await api('join-browser',payload)).user;
    }else{
      if(!/^[0-9A-HJKMNP-TV-Z]{12}$/i.test(code.replace(/[\s-]/g,'')))throw new Error('请输入电脑上显示的 12 位设备登录码。');
      state.user=(await api('device-login',{code})).user;
    }
    if(!state.user)throw new Error('登录未成功，请重试。');
    cancelBrowserLogin();
    state.page='overview';
    await refresh();
  } catch(error){
    if(state.user && form.id!=='rename-device')await init();
    else if(form.isConnected && (form.id!=='rename-device'||modal.open))err.textContent=error.message||'操作失败，请稍后重试';
    else toast(error.message);
  } finally{submit.disabled=false;}
});
modal.addEventListener('close',()=>{
  if(modal.open)return;
  const paired=modal.querySelector('[data-action="copy-link"]');
  el('dialogInner').replaceChildren();
  if(paired && state.user)refresh().catch(error=>toast(error.message));
});
modal.addEventListener('click',e=>{
  if(e.target!==modal)return;
  const rect=modal.getBoundingClientRect();
  if(e.clientX<rect.left||e.clientX>rect.right||e.clientY<rect.top||e.clientY>rect.bottom)modal.close();
});
async function init(){
  try {
    const params=new URLSearchParams(location.hash.slice(1));
    const mode=params.has('pair')?'pair':params.has('invite')?'invite':null;
    if(mode){
      window.history.replaceState(null,'',location.pathname+location.search);
      state.user=(await api('me')).user;
      if(!state.user){
        renderLogin('',mode,params.get(mode).slice(0,128));
        return;
      }
      await refresh();
      toast('这台设备已登录，链接仍可在其他设备使用。');
      return;
    }
    if(params.has('device-login')){
      const code=params.get('device-login');
      window.history.replaceState(null,'',location.pathname+location.search);
      try{state.user=(await api('device-login',{code})).user;}
      catch(error){
        state.user=(await api('me')).user;
        if(state.user)await refresh();else renderLogin();
        toast('设备登录链接已失效或暂时不可用，请从本机重新打开。');
        return;
      }
    }else{state.user=(await api('me')).user;}
    if(state.user)await refresh();else renderLogin();
  } catch(error){
    root.innerHTML='<section class="signin"><h1>暂时无法加载</h1><p class="sub">'+esc(error.message)+'</p><button class="btn" data-action="reload">重试</button></section>';
  }
}
setInterval(()=>{
  const notice=root.querySelector('.personal-note');
  if(notice && currentTime()>=Number(notice.dataset.expires))notice.remove();
  document.querySelectorAll('[data-countdown]').forEach(item=>{
    const t=item.dataset.countdown?Number(item.dataset.countdown):null;
    item.textContent=clockText(t);
    if(t && t<=currentTime()){
      const label=item.closest('.quota-row')?.querySelector('.metric small');
      if(label)label.textContent='上次观测占用';
    }
  });
},1000);
setInterval(()=>{if(state.user && !document.hidden && !modal.open)refresh().catch(e=>toast(e.message));},60000);
document.addEventListener('visibilitychange',()=>{
  if(!document.hidden && state.user && !modal.open && Date.now()-state.loadedAt>60000)refresh().catch(e=>toast(e.message));
});
window.addEventListener('hashchange',()=>{if(/^#(device-login|pair|invite)=/.test(location.hash))init();});
init();
