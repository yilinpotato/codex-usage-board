'use strict';

const el = (id) => document.getElementById(id);
const root = el('root');
const modal = el('modal');
const state = {
  user: null, data: null, page: 'overview',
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
const dt = n => num(n) && n>0 ? new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}).format(new Date(n*1000)) : '—';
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
  state.sessionId++;state.user=null;state.data=null;state.pinnedMember=null;state.page='overview';
  modal.close();el('account').replaceChildren();renderLogin();
}
const clients=[
  {os:'Windows',zip:'./downloads/codex-usage-client.zip',installer:'安装同步.cmd'},
  {os:'macOS',zip:'./downloads/codex-usage-macos.zip',installer:'安装同步.command'},
];
const platform=navigator.platform||'';
function loginHelp() {
  if(/^Mac/.test(platform) && navigator.maxTouchPoints<2)return {
    open:'在已绑定的 Mac 上，打开「~/Applications/Codex 额度看板」里的「启动看板.command」。',
    confirm:'打开「~/Applications/Codex 额度看板」里的「确认看板登录.command」',
    code:'打开「显示登录码.command」',copy:'请按 ⌘C 复制选中的内容。',
  };
  if(/^Win/.test(platform))return {
    open:'在已绑定的电脑上，双击桌面「Codex 额度看板」即可打开。',
    confirm:'双击这台电脑桌面的「确认看板登录」',
    code:'双击桌面「Codex 看板登录码」',copy:'请按 Ctrl+C 复制选中的内容。',
  };
  return {
    open:'在已绑定的电脑上打开看板。Windows 用桌面「Codex 额度看板」，Mac 用「启动看板.command」。',
    confirm:'在已绑定的电脑上运行「确认看板登录」，Mac 请打开「确认看板登录.command」',
    code:'在电脑上打开「Codex 看板登录码」或 Mac 的「显示登录码.command」',copy:'请手动复制选中的内容。',
  };
}
const help=loginHelp();
function downloadLinks() {
  return clients.map(({os,zip})=>'<a class="btn" href="'+zip+'" download>'+icon('download')+'下载 '+os+' 采集器</a>').join('');
}
let browserLogin=null;
function cancelBrowserLogin() {
  clearTimeout(browserLogin?.timer);
  browserLogin=null;
}
function renderLogin(message='') {
  cancelBrowserLogin();
  el('nav').replaceChildren();
  root.innerHTML='<section class="signin"><h1>设备登录</h1><p>'+help.open+'</p>'+
    '<div class="browser-login"><h2>在当前浏览器登录</h2><p class="sub">复制请求后，'+help.confirm+'。</p>'+
    '<button class="btn primary" data-action="start-browser">复制登录请求</button><p class="error" role="alert" id="login-error">'+esc(message)+'</p></div>'+
    '<details class="login-help"><summary>收到成员邀请码了？</summary><p>解压采集器，Windows 双击「安装同步.cmd」，Mac 双击「安装同步.command」。按提示输入邀请码、填写看板昵称。</p><div class="actionrow">'+downloadLinks()+'</div></details>'+
    '<details class="login-help"><summary>使用旧版设备登录码</summary><form class="form" id="device-code"><label>设备登录码<input name="code" required autocomplete="off" autocapitalize="characters" spellcheck="false" maxlength="24" placeholder="XXXX-XXXX-XXXX"></label><p class="sub">'+help.code+'获取，2 分钟内有效。</p><p class="error" role="alert"></p><button class="btn">在此浏览器登录</button></form></details></section>';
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
  const data=await api('dashboard');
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

function memberChart() {
  const members=[...state.data.members].sort((a,b)=>Number(b.id===state.user.id)-Number(a.id===state.user.id) || a.name.localeCompare(b.name,'zh'));
  const sum=key=>members.reduce((total,m)=>total+(m.cycle?.tokens>0?m.cycle[key]||0:0),0);
  const quota=sum('pct'),tokens=sum('tokens');
  const useTokens=quota<=0 && tokens>0;
  const total=useTokens?tokens:quota;
  const basis=useTokens?'按已核实的成员 Token 计算':'按已核实 Token 的折算额度计算';
  const rows=members.map(m=>{
    const weight=m.cycle?.[useTokens?'tokens':'pct']||0;
    const share=total>0 && m.cycle?.tokens>0?100*weight/total:null;
    return '<div class="share-row" data-member="'+m.id+'"><button type="button" class="share-button" data-member="'+m.id+'" aria-expanded="false" aria-controls="share-detail-'+m.id+'">'+
      '<span class="share-name">'+esc(m.name)+(m.id===state.user.id?'<small class="badge">自己</small>':'')+'</span>'+
      '<span class="share-track" aria-hidden="true"><span style="width:'+(num(share)?Math.min(100,share):0)+'%"></span></span><strong>'+percent(share)+'</strong></button>'+
      '<div class="share-detail" id="share-detail-'+m.id+'" hidden></div></div>';
  }).join('');
  return '<figure class="member-chart"><figcaption class="between wrap"><h2>成员占比</h2><span class="sub">'+(total?basis:'本轮暂无可核实的成员 Token')+'</span></figcaption>'+
    '<div class="share-plot">'+rows+'</div></figure>';
}

function memberDetail(m) {
  const cycle=m.cycle||{}, models=cycle.models||[], devices=m.devices||[];
  const modelRows=models.map(item=>'<tr><td>'+esc(item.model||'未记录模型')+'</td><td>'+count(item.tokens)+'</td><td>'+percent(100*item.token_share)+'</td><td>'+percent(num(cycle.pct)&&cycle.pct>0&&num(item.pct)?100*item.pct/cycle.pct:null)+'</td></tr>').join('');
  const modelTable=models.length?'<table class="detail-table"><thead><tr><th>模型</th><th>Token</th><th>Token 占比</th><th>额度占比¹</th></tr></thead><tbody>'+modelRows+'</tbody></table><p class="sub model-note">¹ 按模型系数估算，占此成员本轮用量。</p>':'<p class="sub">本轮暂无模型用量。</p>';
  const deviceRows=devices.map(device=>'<li><span>'+esc(device.name)+'</span><span>'+(device.cycle?.tokens>0?count(device.cycle.tokens)+' Token':'暂无可核实用量')+'</span></li>').join('');
  const usage=cycle.tokens>0?'<p class="detail-total"><strong>'+count(cycle.tokens)+'</strong> Token</p>'+(num(cycle.pct)?'<p class="sub">约占账号总额度 '+percent(cycle.pct)+'</p>':'')+modelTable:'<p class="sub">本轮暂无可核实的 Token。</p>';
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
function historyView() {
  const history=state.data.history;
  if(!history.length)return '<p class="empty">暂无额度记录。</p>';
  return '<div class="tablewrap"><table class="data"><thead><tr><th>观测时间（北京时间）</th><th>本轮占用</th><th>剩余</th><th>预计重置</th><th>来源</th></tr></thead><tbody>'+
    history.map(h=>'<tr><td>'+dt(h.ts)+'</td><td>'+percent(h.used)+'</td><td>'+percent(num(h.used)?100-h.used:null)+'</td><td>'+dt(h.reset)+'</td><td>'+sourceLabel(h.source)+'</td></tr>').join('')+
    '</tbody></table></div>';
}
function deviceRow(dev,canManage) {
  const active=num(dev.last_sync)&&currentTime()-dev.last_sync<=1800;
  const status=dev.revoked?'已撤销':!dev.last_sync?'待首次同步':active?'同步正常':'同步延迟';
  const action=dev.revoked||!canManage?'':'<button class="btn" data-action="revoke" data-id="'+esc(dev.id)+'">撤销设备密钥</button>';
  const usage=dev.cycle?.tokens>0?'本轮 '+count(dev.cycle.tokens)+' Token'+(num(dev.cycle.pct)?' · 折算占用 '+percent(dev.cycle.pct):''):'本轮暂无可核实的 Token';
  const lifetime=dev.periods?.all>0?' · 累计已核实 '+count(dev.periods.all)+' Token':'';
  const accountLabel={shared:'已登录共用账号',other:'正在使用其他账号',signed_out:'未登录 ChatGPT',unavailable:'暂未识别账号'}[dev.account_status];
  const lastAccount=accountLabel&&!dev.revoked?' · <span title="账号核对时间 '+esc(dt(dev.account_checked_at))+'">'+accountLabel+'</span>':'';
  return '<div class="managed-device between wrap"><div><b>'+esc(dev.name)+'</b><p class="device-meta">'+usage+'</p><span class="sub device-meta">最近同步 '+dt(dev.last_sync)+lastAccount+lifetime+'</span></div>'+
    '<div class="row wrap"><span class="pill"><i class="dot '+(dev.revoked || !dev.last_sync?'off':active?'':'warn')+'"></i>'+status+'</span>'+action+'</div></div>';
}
function devices() {
  const admin=state.user.admin;
  const owners=state.data.members;
  const groups=owners.map(owner=>{
    const devs=owner.devices || [];
    return '<article class="devicecard"><div class="between"><h3>'+esc(owner.name)+(owner.id===state.user.id?' <span class="badge">我</span>':'')+'</h3><span class="sub">'+count(devs.length)+' 台设备</span></div>'+
      (devs.length?devs.map(dev=>deviceRow(dev,admin || owner.id===state.user.id)).join(''):'<p class="sub device-meta">尚未绑定设备</p>')+'</article>';
  }).join('');
  return '<section class="devicecard"><h2>接入电脑</h2><p class="sub">每台电脑每 15 分钟同步一次。</p><div class="actionrow">'+
    (admin?'<button class="btn primary" data-action="invite">邀请新成员</button>':'')+'<button class="btn" data-action="pair">'+icon('pair')+'添加我的电脑</button>'+
    downloadLinks()+'</div></section>'+
    '<div class="sectionhead"><h2>成员设备</h2></div>'+groups;
}
function render() {
  if(!state.user||!state.data)return;
  const d=state.data,page=state.page;
  el('account').innerHTML='<span class="account-name">'+esc(state.user.name)+'</span><button class="btn ghost" data-action="logout">退出</button>';
  let content='',head=names[page];
  if(page==='overview') {content=overview();head='本轮用量';}
  else if(page==='history') {content=historyView();}
  else {content=devices();}
  el('nav').innerHTML=Object.entries(names).map(([k,v])=>'<button class="tab" '+(k===page?'aria-current="page"':'')+' data-action="navigate" data-key="'+k+'">'+v+'</button>').join('');
  const snapshot=d.cycle;
  const updated=page==='overview'&&snapshot?'<span class="sub">'+sourceLabel(snapshot.source)+' · '+dt(snapshot.observed)+' 更新</span>':'';
  root.innerHTML='<div class="pagehead between"><h1>'+head+'</h1><div class="sync row">'+updated+'<button class="iconbtn" data-action="refresh" aria-label="刷新用量" title="刷新用量">'+icon('refresh')+'</button></div></div>'+content;
  if(page==='overview' && state.pinnedMember)showMember(state.pinnedMember);
}
function dialogHtml(title,body) {
  el('dialogInner').innerHTML='<div class="between"><h2 id="dialogTitle">'+title+'</h2><button data-action="close" class="iconbtn" aria-label="关闭">'+icon('close')+'</button></div>'+body;
  modal.setAttribute('aria-labelledby','dialogTitle');
  if(!modal.open)modal.showModal();
}
function showCode(code,kind) {
  const pair=kind==='pair';
  const downloads=clients.map(({os,installer,zip})=>os+' 采集器（'+installer+'） '+new URL(zip,location.href).href).join('\n');
  const shared=pair?code:'邀请你加入 Codex 额度看板。\n'+downloads+
    '\n下载并解压，打开对应的安装程序，输入邀请码，再填写你想在看板上显示的名字。\n邀请码：'+code+'\n24 小时内有效。';
  dialogHtml(pair?'添加我的电脑':'成员邀请码','<p class="sub">'+(pair?'在另一台电脑解压采集器，运行「安装同步」并输入配对码。':'把邀请信息发给新成员。对方在自己的电脑上输入邀请码、选好名字，就会开始同步。')+'</p>'+
    '<div class="code">'+esc(code)+'</div><p class="sub">'+(pair?'20 分钟':'24 小时')+'内有效，可用一次。</p>'+
    '<textarea id="invite-text" class="copy-fallback" aria-label="邀请信息" readonly hidden>'+esc(shared)+'</textarea>'+
    '<div class="actionrow"><button data-action="copy-code" class="btn primary">'+(pair?'复制配对码':'复制邀请信息')+'</button></div><p id="invite-status" class="sub" role="status"></p>');
}
document.addEventListener('click',async e=>{
  const btn=e.target.closest('button[data-action]');if(!btn)return;
  const act=btn.dataset.action,id=btn.dataset.id,key=btn.dataset.key;
  btn.disabled=true;
  try {
    if(act==='start-browser'){
      try{await startBrowserLogin();}catch(error){const msg=el('login-error');if(msg)msg.textContent=error.message;else throw error;}
    }
    if(act==='recopy-request' && browserLogin)await copyBrowserRequest(browserLogin);
    if(act==='cancel-browser')renderLogin();
    if(act==='logout'){await api('logout',{});signedOut();}
    if(act==='close')modal.close();
    if(act==='navigate'){state.page=key;render();}
    if(act==='refresh'){await refresh();toast('已刷新');}
    if(act==='dismiss-note'){
      const noticeKey='codex-usage.notice.'+state.user.id;
      dismissedNotices.set(noticeKey,btn.dataset.stamp);
      try {localStorage.setItem(noticeKey,btn.dataset.stamp);} catch {}
      render();
    }
    if(act==='invite'||act==='pair'){const res=await api(act==='invite'?'invites':'pair-codes',{});showCode(res.code,act);}
    if(act==='copy-code'){
      const field=el('invite-text');
      const copied=await copyWithFallback(field.value,field);
      el('invite-status').textContent=copied?'已复制。':help.copy;
    }
    if(act==='revoke'){
      const owner=state.data.members.find(m=>m.devices.some(d=>String(d.id)===id));
      const device=owner?.devices.find(d=>String(d.id)===id);
      if(!device || device.revoked || (!state.user.admin && owner.id!==state.user.id))return;
      dialogHtml('撤销设备密钥','<p class="sub">将撤销成员 <b>'+esc(owner.name)+'</b> 的设备 <b>'+esc(device.name)+'</b> 的上传密钥。此设备将停止同步，已上报的用量保留在成员统计中。</p><div class="actionrow"><button class="btn" data-action="close">取消</button><button class="btn primary" data-action="confirm-revoke" data-id="'+esc(id)+'">确认撤销</button></div>');
    }
    if(act==='confirm-revoke'){await api('revoke',{device_id:Number(id)});modal.close();await refresh();toast('已撤销设备密钥');}
    if(act==='reload')location.reload();
  } catch(error){toast(error.message||'操作失败，请稍后重试');} finally{btn.disabled=false;}
});
document.addEventListener('submit',async e=>{
  const form=e.target;if(form.id!=='device-code')return;e.preventDefault();
  const submit=form.querySelector('button'),err=form.querySelector('.error');
  if(submit.disabled)return;
  submit.disabled=true;err.textContent='';
  try {
    const code=form.elements.code.value.trim();
    if(!/^[0-9A-HJKMNP-TV-Z]{12}$/i.test(code.replace(/[\s-]/g,'')))throw new Error('请输入电脑上显示的 12 位设备登录码。');
    form.elements.code.value='';
    state.user=(await api('device-login',{code})).user;
    if(!state.user)throw new Error('登录未成功，请重新获取设备登录码。');
    await refresh();
  } catch(error){err.textContent=error.message||'操作失败，请稍后重试';} finally{submit.disabled=false;}
});
modal.addEventListener('click',e=>{
  if(e.target!==modal)return;
  const rect=modal.getBoundingClientRect();
  if(e.clientX<rect.left||e.clientX>rect.right||e.clientY<rect.top||e.clientY>rect.bottom)modal.close();
});
async function init(){
  try {
    const params=new URLSearchParams(location.hash.slice(1));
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
window.addEventListener('hashchange',()=>{if(location.hash.startsWith('#device-login='))init();});
init();
