{
/* ===== cloud adapter: GitHub (encrypted) storage + direct TDX polling ===== */
const STATIONS=[["0990","南港"],["1000","台北"],["1010","板橋"],["1020","桃園"],["1030","新竹"],["1035","苗栗"],["1040","台中"],["1043","彰化"],["1047","雲林"],["1050","嘉義"],["1060","台南"],["1070","左營"]];
const NAME=Object.fromEntries(STATIONS), ORDER=Object.fromEntries(STATIONS.map(([s],i)=>[s,i]));
const BOOK='https://irs.thsrc.com.tw/IMINT/?locale=tw', OPEN_DAYS=28, TDX='https://tdx.transportdata.tw';
const LVT={2:'尚有座位',1:'座位有限',0:'已售完'};
const LS={get(k,d){try{const v=localStorage.getItem('c.'+k);return v==null?d:JSON.parse(v)}catch(e){return d}},set(k,v){try{v==null?localStorage.removeItem('c.'+k):localStorage.setItem('c.'+k,JSON.stringify(v))}catch(e){}}};
const $=s=>document.querySelector(s);
const escH=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let conf=LS.get('conf',null);
let tasks={watches:[],prefs:{}}, cloud={}, loaded=false, runInfo=null, lastErr=null, tdxTok=null, tdxExp=0, calls=0;
const live={groups:{},wstate:{},events:[]};
let lseq=0;const seen=new Map(), announced={};
let unlockResolve;const unlocked=new Promise(r=>unlockResolve=r);

/* ---------- time helpers (Taiwan) ---------- */
const tw=()=>new Date(Date.now()+(new Date().getTimezoneOffset()+480)*60000);
const p2=n=>String(n).padStart(2,'0');
const ymd=d=>d.getFullYear()+'-'+p2(d.getMonth()+1)+'-'+p2(d.getDate());
const isoNow=()=>{const d=tw();return `${ymd(d)}T${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}+08:00`};
const todayStr=()=>ymd(tw());
function openDate(date){const d=new Date(date+'T00:00:00');d.setDate(d.getDate()-OPEN_DAYS);return ymd(d)}
const isOpen=date=>openDate(date)<=todayStr();
function departed(date,dep){if(!dep)return false;const n=tw();return `${date} ${dep}`<=`${ymd(n)} ${p2(n.getHours())}:${p2(n.getMinutes())}`}
const norm=n=>{const s=String(n??'').trim();return s.replace(/^0+/,'')||s};
const lvl=v=>{if(v==null)return null;const s=String(v).trim().toLowerCase();if(s==='available'||s==='o')return 2;if(s==='limited'||s==='l')return 1;if(s==='full'||s==='x')return 0;return null};
function matches(w,t){if(w.mode==='trains')return (w.trains||[]).map(norm).includes(t.train);return t.dep>=(w.time_from||'00:00')&&t.dep<=(w.time_to||'23:59')}
function good(w,s){if(!s)return false;const need=w.min_level==='available'?2:1,a=s.std,b=s.biz;
  if(w.seat==='biz')return b!=null&&b>=need;if(w.seat==='any')return (a!=null&&a>=need)||(b!=null&&b>=need);return a!=null&&a>=need}

/* ---------- crypto (AES-GCM, PBKDF2) ---------- */
const b64e=u=>btoa(String.fromCharCode(...new Uint8Array(u))), b64d=s=>Uint8Array.from(atob(s),c=>c.charCodeAt(0));
async function dkey(pw,salt){const base=await crypto.subtle.importKey('raw',new TextEncoder().encode(pw),'PBKDF2',false,['deriveKey']);
  return crypto.subtle.deriveKey({name:'PBKDF2',salt,iterations:150000,hash:'SHA-256'},base,{name:'AES-GCM',length:256},false,['encrypt','decrypt'])}
async function enc(obj,pw){const s=crypto.getRandomValues(new Uint8Array(16)),n=crypto.getRandomValues(new Uint8Array(12));
  const c=await crypto.subtle.encrypt({name:'AES-GCM',iv:n},await dkey(pw,s),new TextEncoder().encode(JSON.stringify(obj)));
  return JSON.stringify({v:1,s:b64e(s),n:b64e(n),c:b64e(c)})}
async function dec(text,pw){const j=JSON.parse(text);
  const pt=await crypto.subtle.decrypt({name:'AES-GCM',iv:b64d(j.n)},await dkey(pw,b64d(j.s)),b64d(j.c));return JSON.parse(new TextDecoder().decode(pt))}

/* ---------- GitHub ---------- */
async function gh(method,path,body,c=conf){
  const r=await fetch(`https://api.github.com/repos/${c.repo}${path}`,{method,cache:'no-store',
    headers:{authorization:'Bearer '+c.token,accept:'application/vnd.github+json','x-github-api-version':'2022-11-28',...(body?{'content-type':'application/json'}:{})},
    body:body?JSON.stringify(body):undefined});
  if(r.status===404||r.status===409||r.status===422&&method==='PATCH')return null;
  if(!r.ok)throw new Error('GitHub '+r.status+(r.status===401?'：權杖無效或已過期':r.status===403?'：權杖權限不足':''));
  const t=await r.text();return t?JSON.parse(t):{};
}
async function readBranch(c=conf){
  const ref=await gh('GET','/git/ref/heads/data',null,c);if(!ref)return{ref:null,files:{}};
  const cm=await gh('GET','/git/commits/'+ref.object.sha,null,c), tr=await gh('GET','/git/trees/'+cm.tree.sha,null,c);
  const files={};
  for(const it of tr.tree||[])if(it.path==='a.bin'||it.path==='b.bin'){const b=await gh('GET','/git/blobs/'+it.sha,null,c);files[it.path]={sha:it.sha,text:atob(b.content.replace(/\s/g,''))}}
  return{ref:ref.object.sha,files};
}
async function writeTasks(c=conf){
  const text=await enc(tasks,c.key);
  for(let i=0;i<3;i++){
    const ref=await gh('GET','/git/ref/heads/data',null,c);let st=null;
    if(ref){const cm=await gh('GET','/git/commits/'+ref.object.sha,null,c),tr=await gh('GET','/git/trees/'+cm.tree.sha,null,c);st=(tr.tree||[]).find(x=>x.path==='b.bin')}
    const blob=await gh('POST','/git/blobs',{content:text,encoding:'utf-8'},c);
    const items=[{path:'a.bin',mode:'100644',type:'blob',sha:blob.sha}];if(st)items.push({path:'b.bin',mode:'100644',type:'blob',sha:st.sha});
    const tree=await gh('POST','/git/trees',{tree:items},c), cm=await gh('POST','/git/commits',{message:'sync',tree:tree.sha,parents:[]},c);
    if(ref){const again=await gh('GET','/git/ref/heads/data',null,c);if(again&&again.object.sha!==ref.object.sha)continue;
      if(await gh('PATCH','/git/refs/heads/data',{sha:cm.sha,force:true},c))return true}
    else if(await gh('POST','/git/refs',{ref:'refs/heads/data',sha:cm.sha},c))return true;
    await new Promise(r=>setTimeout(r,800));
  }
  throw new Error('儲存失敗（雲端同時在更新），請再試一次');
}
async function dispatch(mode=''){
  try{await gh('POST','/actions/workflows/sync.yml/dispatches',{ref:'main',inputs:{mode}});fastUntil=Date.now()+180000;return true}
  catch(e){lastErr='無法觸發雲端檢查：'+e.message+'（權杖需要 Actions 讀寫權限）';return false}
}
async function loadRuns(){try{const j=await gh('GET','/actions/workflows/sync.yml/runs?per_page=5');const r=(j&&j.workflow_runs)||[];
  runInfo={latest:r[0]||null,lastOk:r.find(x=>x.conclusion==='success')||null,running:r.some(x=>x.status!=='completed')}}catch(e){}}
let fastUntil=0, loading=null;
async function loadCloud(){
  if(loading)return loading;
  loading=(async()=>{try{
    const{files}=await readBranch();
    if(files['a.bin'])tasks=await dec(files['a.bin'].text,conf.key);
    tasks.watches=tasks.watches||[];tasks.prefs=tasks.prefs||{};
    if(files['b.bin'])cloud=await dec(files['b.bin'].text,conf.key);
    loaded=true;lastErr=null;
  }catch(e){lastErr=e.name==='OperationError'?'密語不對，無法解開資料':e.message;loaded=true}
  await loadRuns();loading=null})();
  return loading;
}

/* ---------- TDX (direct from this browser) ---------- */
async function tdxGet(path,params={}){
  const q=new URLSearchParams({$format:'JSON',...params});const h={accept:'application/json'};
  if(conf.tdxId&&conf.tdxSecret){
    if(!tdxTok||Date.now()>tdxExp){const r=await fetch(TDX+'/auth/realms/TDXConnect/protocol/openid-connect/token',{method:'POST',headers:{'content-type':'application/x-www-form-urlencoded'},
      body:new URLSearchParams({grant_type:'client_credentials',client_id:conf.tdxId,client_secret:conf.tdxSecret})});
      if(!r.ok)throw new Error('TDX 金鑰驗證失敗');const j=await r.json();tdxTok=j.access_token;tdxExp=Date.now()+(j.expires_in-300)*1000}
    h.authorization='Bearer '+tdxTok}
  calls++;const r=await fetch(TDX+'/api/basic'+path+'?'+q,{headers:h,cache:'no-store'});
  if(r.status===404)return null;if(r.status===429)throw new Error('TDX 查詢太頻繁，稍後再試');if(!r.ok)throw new Error('TDX 回應 '+r.status);
  return r.json();
}
const meta=d=>d&&!Array.isArray(d)?{update:d.UpdateTime,src_update:d.SrcUpdateTime||d.UpdateTime}:{};
async function timetable(date,o,d){const rows=await tdxGet(`/v2/Rail/THSR/DailyTimetable/OD/${o}/to/${d}/${date}`)||[];
  return rows.map(r=>{const i=r.DailyTrainInfo||{};return{train:norm(i.TrainNo),dep:(r.OriginStopTime?.DepartureTime||'').slice(0,5),arr:(r.DestinationStopTime?.ArrivalTime||'').slice(0,5),
    dir:i.Direction,ending:i.EndingStationName?.Zh_tw||'',note:''}}).filter(t=>t.train).sort((a,b)=>a.dep.localeCompare(b.dep))}
async function seats(date,o,d){
  const data=await tdxGet(`/v2/Rail/THSR/AvailableSeatStatus/Train/OD/${o}/to/${d}/TrainDate/${date}`);let out={},m=meta(data);
  for(const r of (data&&data.AvailableSeats)||[]){if(r.OriginStationID&&(r.OriginStationID!==o||r.DestinationStationID!==d))continue;out[norm(r.TrainNo)]={std:lvl(r.StandardSeatStatus),biz:lvl(r.BusinessSeatStatus)}}
  if(date===todayStr()){try{const b=await tdxGet(`/v2/Rail/THSR/AvailableSeatStatusList/${o}`);const bm=meta(b),bo={};
    for(const r of (b&&b.AvailableSeats)||[])for(const s of r.StopStations||[])if(s.StationID===d)bo[norm(r.TrainNo)]={std:lvl(s.StandardSeatStatus),biz:lvl(s.BusinessSeatStatus)};
    if(Object.keys(bo).length&&(bm.src_update||'')>=(m.src_update||'')){out={...out,...bo};m={...bm,source:'車站看板'}}else for(const k in bo)if(!(k in out))out[k]=bo[k]}catch(e){}}
  return[out,m];
}

/* ---------- live polling while the page is open ---------- */
function addLive(type,msg,w,train,extra){live.events.push({id:'L'+(live.events.length+1),ts:isoNow(),type,msg,...(w?{watch:w.id,date:w.date,o:w.origin,d:w.dest}:{}),...(train?{train}:{}),...(extra||{})})}
const tno=n=>String(n).padStart(4,'0');
let polling=false,lastPoll=0;
async function livePoll(force){
  if(polling||!conf||(!force&&document.hidden))return;polling=true;
  try{
    const ws=tasks.watches.filter(w=>w.active!==false&&!(cloud.expired||[]).includes(w.id)&&isOpen(w.date));
    const keys=[...new Set(ws.map(w=>`${w.date}|${w.origin}|${w.dest}`))];
    for(const key of keys){
      const[date,o,d]=key.split('|');const lg=live.groups[key]||{},cg=(cloud.groups||{})[key]||{};
      try{
        const trains=lg.trains||(cg.trains&&cg.trains.length?cg.trains:await timetable(date,o,d));
        const[st,m]=await seats(date,o,d);
        live.groups[key]={trains,seats:st,meta:m,checked:isoNow(),checked_ts:Date.now()/1000,error:null};
      }catch(e){live.groups[key]={...lg,error:e.message,checked:isoNow(),checked_ts:Date.now()/1000};continue}
      const g=live.groups[key];
      for(const w of ws.filter(x=>`${x.date}|${x.origin}|${x.dest}`===key)){
        const lw=live.wstate[w.id]||(live.wstate[w.id]={}),cw=(cloud.wstate||{})[w.id]||{};
        for(const t of g.trains){if(!matches(w,t))continue;const s=g.seats[t.train];if(!s)continue;
          const prev=lw[t.train]||cw[t.train];const ok=good(w,s);
          const hist=((prev&&prev.hist)||[]).slice();if(!prev||prev.std!==s.std||prev.biz!==s.biz)hist.push({t:isoNow(),std:s.std,biz:s.biz});
          lw[t.train]={std:s.std,biz:s.biz,good:ok,since:prev&&prev.good===ok?prev.since:isoNow(),hist:hist.slice(-40)};
          if(departed(w.date,t.dep))continue;
          if(ok&&(!prev||!prev.good)){announced[w.id+'|'+t.train]=Date.now();
            addLive('release',`${tno(t.train)}次 ${t.dep} 出發 ${prev?'釋出座位':'目前有位'}（標準 ${LVT[s.std]??'—'}／商務 ${LVT[s.biz]??'—'}）`,w,t.train,{first:!prev,live:true})}
          else if(!ok&&prev&&prev.good)addLive('soldout',`${tno(t.train)}次 ${t.dep} 出發 又售完了`,w,t.train,{live:true});
        }
      }
    }
    lastPoll=Date.now();
  }finally{polling=false}
}

/* ---------- snapshot in the shape the UI expects ---------- */
function stamp(e,src){const k=src+':'+e.id;if(!seen.has(k))seen.set(k,++lseq);return{...e,id:seen.get(k)}}
function snapshot(since){
  const exp=new Set(cloud.expired||[]);
  const watches=tasks.watches.map(w0=>{
    const w={...w0,active:w0.active!==false&&!exp.has(w0.id),expired:exp.has(w0.id)};
    const key=`${w.date}|${w.origin}|${w.dest}`,cg=(cloud.groups||{})[key]||{},lg=live.groups[key]||{};
    const useLive=(lg.checked_ts||0)>=(cg.checked_ts||0);const g=useLive&&lg.checked?lg:cg;
    const trainsSrc=(g.trains&&g.trains.length?g.trains:(cg.trains||lg.trains||[]));
    const ws=useLive&&live.wstate[w.id]?{...((cloud.wstate||{})[w.id]||{}),...live.wstate[w.id]}:((cloud.wstate||{})[w.id]||{});
    const trains=trainsSrc.filter(t=>matches(w,t)).map(t=>{const s=ws[t.train]||(g.seats||{})[t.train]||{};
      return{...t,std:s.std??null,biz:s.biz??null,good:s.std!==undefined||s.biz!==undefined?good(w,s):false,since:s.since,hist:(s.hist||[]).slice(-12),departed:departed(w.date,t.dep)}});
    return{...w,trains,checked:g.checked,error:g.error||null,meta:g.meta||{},not_open:!isOpen(w.date),open_date:openDate(w.date),
      next_in:Math.max(0,Math.round(((conf.live||60)*1000-(Date.now()-lastPoll))/1000))};
  });
  const cleared=LS.get('cleared','');
  const now=Date.now();
  const evs=[...(cloud.events||[]).map(e=>{const x=stamp(e,'c');const a=announced[(e.watch||'')+'|'+(e.train||'')];
      if(a&&Math.abs(new Date(e.ts).getTime()-a)<20*60000)x.quiet=true;return x}),
    ...live.events.map(e=>stamp(e,'l'))].filter(e=>!cleared||e.ts>cleared).sort((a,b)=>a.id-b.id);
  const lr=runInfo&&runInfo.lastOk;
  return{version:'cloud',now:isoNow(),demo:false,config:{},watches,events:evs.filter(e=>e.id>since),seq:lseq,
    last_tick:lastPoll?new Date(lastPoll).toISOString():(cloud.last_run||null),last_error:lastErr||cloud.last_error||null,calls,
    notify_log:cloud.notify_log||[],stations:STATIONS,booking_url:BOOK,open_days:OPEN_DAYS,
    cloud_run:lr?lr.updated_at:null,cloud_running:!!(runInfo&&runInfo.running)};
}

/* ---------- API router used by the UI ---------- */
function validate(b){
  if(!NAME[b.origin]||!NAME[b.dest]||b.origin===b.dest)throw new Error('起訖站不正確');
  if(!/^\d{4}-\d{2}-\d{2}$/.test(b.date||''))throw new Error('日期格式不正確');
  const trains=(b.trains||[]).map(norm).filter(Boolean);
  if(b.mode==='trains'&&!trains.length)throw new Error('請至少選一個車次');
  return{id:b.id||Math.random().toString(36).slice(2,10),date:b.date,origin:b.origin,dest:b.dest,mode:b.mode==='trains'?'trains':'window',trains,
    time_from:b.time_from||'00:00',time_to:b.time_to||'23:59',seat:['std','biz','any'].includes(b.seat)?b.seat:'std',
    min_level:b.min_level==='available'?'available':'limited',split:!!b.split,passengers:Math.max(1,Math.min(10,+b.passengers||1)),note:String(b.note||'').slice(0,40),active:true,created:isoNow()};
}
window.CloudAPI=async function(path,body){
  const u=new URL(path,location.href),q=Object.fromEntries(u.searchParams),p=u.pathname.replace(/^.*\/api\//,'/api/');
  if(p==='/api/state'){if(!conf)throw new Error('locked');await unlocked;if(!loaded)await loadCloud();return snapshot(+q.since||0)}
  await unlocked;
  if(p==='/api/browse'){
    if(!NAME[q.o]||!NAME[q.d]||q.o===q.d)throw new Error('起訖站不正確');
    const trains=await timetable(q.date,q.o,q.d);let st={},m={},note=null;
    if(isOpen(q.date))[st,m]=await seats(q.date,q.o,q.d);else note=`這天的車票 ${openDate(q.date)} 00:00 才開放訂位，可以先加入追蹤，開賣後自動幫你盯。`;
    return{trains:trains.map(t=>({...t,...(st[t.train]||{std:null,biz:null}),departed:departed(q.date,t.dep)})),meta:m,note,demo:false};
  }
  if(p==='/api/watch'){const w=validate(body);await loadCloud();
    const i=tasks.watches.findIndex(x=>x.id===w.id);if(i>=0)tasks.watches[i]=w;else tasks.watches.push(w);
    await writeTasks();addLive('info',`開始追蹤 ${w.date} ${NAME[w.origin]}→${NAME[w.dest]}`,w);
    dispatch('');livePoll(true);return{ok:true,watch:w}}
  if(p==='/api/watch/delete'){await loadCloud();tasks.watches=tasks.watches.filter(w=>w.id!==body.id);await writeTasks();return{ok:true}}
  if(p==='/api/watch/booked'){await loadCloud();const w=tasks.watches.find(x=>x.id===body.id);if(w){w.active=false;w.booked=true;await writeTasks();addLive('info','已訂到票，停止追蹤 🎉',w)}return{ok:true}}
  if(p==='/api/watch/toggle'){await loadCloud();const w=tasks.watches.find(x=>x.id===body.id);
    if(w){const exp=(cloud.expired||[]).includes(w.id);const nowActive=w.active!==false&&!exp;
      if(nowActive)w.active=false;else{w.active=true;delete w.booked;if(exp)w.id=Math.random().toString(36).slice(2,10)}
      await writeTasks();if(w.active){dispatch('');livePoll(true)}}
    return{ok:true}}
  if(p==='/api/check-now'){dispatch('');livePoll(true);return{ok:true}}
  if(p==='/api/events/clear'){LS.set('cleared',isoNow());return{ok:true}}
  throw new Error('不支援的操作');
};

/* ---------- unlock screen ---------- */
function guessRepo(){const h=location.hostname.match(/^([^.]+)\.github\.io$/i);const seg=location.pathname.split('/').filter(Boolean)[0];return h&&seg?`${h[1]}/${seg}`:''}
function showLock(msg){
  const el=$('#lock');el.hidden=false;
  $('#lkRepo').value=(conf&&conf.repo)||guessRepo();$('#lkMsg').textContent=msg||'';
}
$('#lkForm').addEventListener('submit',async e=>{e.preventDefault();
  const c={repo:$('#lkRepo').value.trim().replace(/^https?:\/\/github\.com\//,'').replace(/\/$/,''),token:$('#lkTok').value.trim(),key:$('#lkKey').value,
    tdxId:$('#lkTid').value.trim(),tdxSecret:$('#lkTsec').value.trim(),live:60};
  const m=$('#lkMsg'),b=$('#lkBtn');
  if(!/^[\w.-]+\/[\w.-]+$/.test(c.repo)){m.textContent='Repo 格式應為「帳號/名稱」';return}
  if(!c.token||!c.key){m.textContent='請填 GitHub 權杖和通行密語';return}
  b.disabled=true;b.textContent='驗證中…';m.textContent='';
  try{
    const{files}=await readBranch(c);
    if(files['a.bin']){try{tasks=await dec(files['a.bin'].text,c.key)}catch(x){throw new Error('通行密語不對（和雲端資料不符）')}}
    else{tasks={watches:[],prefs:{}};await writeTasks(c)}
    conf=c;LS.set('conf',c);$('#lock').hidden=true;$('#lkTok').value='';$('#lkKey').value='';$('#lkTsec').value='';
    unlockResolve();loadCloud().then(()=>livePoll(true));
  }catch(x){m.textContent=x.message}
  finally{b.disabled=false;b.textContent='解鎖'}
});

/* ---------- settings (cloud) ---------- */
function fmt(iso){if(!iso)return'—';const d=new Date(iso);return `${d.getMonth()+1}/${d.getDate()} ${p2(d.getHours())}:${p2(d.getMinutes())}`}
function renderCloudInfo(){
  const r=runInfo||{},tr=cloud.test_result;
  $('#cInfo').innerHTML=`雲端最近一次成功檢查：<b>${escH(fmt(r.lastOk&&r.lastOk.updated_at))}</b>${r.running?'（正在執行）':''}
    ${r.latest&&r.latest.conclusion==='failure'?'<br><span style="color:var(--err)">最近一次執行失敗，請到 Actions 查看</span>':''}
    ${tr?`<br>測試通知（${escH(fmt(tr.ts))}）：${escH((tr.result||[]).join('、'))}`:''}
    <br>網頁即時檢查：每 ${escH((conf&&conf.live)||60)} 秒（只在畫面開著時）`;
  const base=`https://github.com/${conf.repo}`;
  $('#cLinks').innerHTML=`<a href="${escH(base)}/actions" target="_blank" rel="noopener">Actions 執行紀錄</a>　<a href="${escH(base)}/settings/secrets/actions" target="_blank" rel="noopener">通知與金鑰設定（Secrets）</a>`;
}
function openSettings(){
  if(!conf)return showLock();
  const pf=tasks.prefs||{};
  $('#sRepo').value=conf.repo;$('#sLive').value=conf.live||60;$('#sTid').value=conf.tdxId||'';$('#sTsec').value='';$('#sTsec').placeholder=conf.tdxSecret?'已設定（留空表示不變）':'選填';
  $('#nCool').value=pf.cooldown_min??10;$('#qS').value=pf.quiet_start||'';$('#qE').value=pf.quiet_end||'';
  $('#nSold').checked=!!pf.notify_soldout;$('#nOpen').checked=pf.opening_reminder!==false;
  renderCloudInfo();loadRuns().then(renderCloudInfo);$('#dlg').showModal();
}
$('#settingsBtn').addEventListener('click',openSettings);
$('#setCancel').addEventListener('click',()=>$('#dlg').close());
$('#setForm').addEventListener('submit',async e=>{e.preventDefault();
  try{
    conf={...conf,live:Math.max(30,+$('#sLive').value||60),tdxId:$('#sTid').value.trim(),tdxSecret:$('#sTsec').value.trim()||conf.tdxSecret};tdxTok=null;LS.set('conf',conf);
    await loadCloud();
    tasks.prefs={cooldown_min:+$('#nCool').value||0,quiet_start:$('#qS').value,quiet_end:$('#qE').value,notify_soldout:$('#nSold').checked,opening_reminder:$('#nOpen').checked};
    await writeTasks();$('#dlg').close();toastC('已儲存')}catch(x){toastC(x.message)}
});
$('#cRun').addEventListener('click',async()=>{if(await dispatch(''))toastC('已請雲端立刻檢查，約 1 分鐘內完成');else toastC(lastErr)});
$('#cTest').addEventListener('click',async()=>{if(await dispatch('test')){toastC('已送出，約 1 分鐘後檢查信箱／手機');const t0=(cloud.test_result||{}).ts;
  for(let i=0;i<12;i++){await new Promise(r=>setTimeout(r,10000));await loadCloud();if((cloud.test_result||{}).ts!==t0){renderCloudInfo();toastC('測試結果：'+cloud.test_result.result.join('、'));break}}}else toastC(lastErr)});
$('#cLogout').addEventListener('click',()=>{if(!confirmBtn($('#cLogout')))return;LS.set('conf',null);location.reload()});
function confirmBtn(b){if(b.dataset.sure==='1')return true;b.dataset.sure='1';const t=b.textContent;b.textContent='再按一次確認';setTimeout(()=>{b.dataset.sure='';b.textContent=t},3000);return false}
function toastC(m){const t=$('#toast');t.textContent=m;t.classList.add('show');clearTimeout(t._h);t._h=setTimeout(()=>t.classList.remove('show'),3600)}

/* ---------- timers ---------- */
setInterval(()=>{if(conf&&loaded)livePoll()},15000);
let lastCloud=0;
setInterval(()=>{if(!conf||document.hidden)return;const iv=Date.now()<fastUntil?20000:60000;if(Date.now()-lastCloud>=iv){lastCloud=Date.now();loadCloud()}},5000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden&&conf){loadCloud();livePoll(true)}});
const _lp=livePoll;livePoll=async function(force){if(!force&&Date.now()-lastPoll<((conf&&conf.live)||60)*1000)return;return _lp(force)};
if(conf){$('#lock').hidden=true;unlockResolve()}else showLock();
}
