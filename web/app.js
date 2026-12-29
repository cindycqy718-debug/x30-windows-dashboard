'use strict';
const el = id => document.getElementById(id);
const all = q => [...document.querySelectorAll(q)];
const icon = name => '<svg class="ic" aria-hidden="true"><use href="/icons.svg#'+name+'"></use></svg>';
const set = (id, v) => { const n=el(id); if(n.textContent!==String(v)) n.textContent=v; };
const wait = ms => new Promise(resolve=>setTimeout(resolve,ms));
const fmt = (x,n=2) => x==null || x==='' || !Number.isFinite(+x) ? '—' : (Math.abs(+x)<.5*10**(-n)?0:+x).toFixed(n);
const number = x => x==null ? '—' : (+x).toLocaleString('en-US');
const pad = v => String(Math.floor(v)).padStart(2,'0');
const duration = s => s==null ? '—' : [s/3600,s/60%60,s%60].map(pad).join(':');
const safe = v => String(v??'—').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');
const colors=['#42e2d1','#659dff','#ffb366'];
const token = document.querySelector('meta[name=x30]').content;
let latest=null, current='overview', toastTimer, lastOK=0;
let channel='udp', channelBusy=false, recentSpeed=[];
const view = new CloudView(el('cloud'));
all('[data-icon]').forEach(i=>i.outerHTML=icon(i.dataset.icon));
all('button[title]').forEach(b=>b.setAttribute('aria-label',b.title));
function toast(message) {
  clearTimeout(toastTimer); set('toast',message); el('toast').hidden=false;
  toastTimer=setTimeout(()=>{el('toast').hidden=true;},3300);
}
async function post(action,args={},keepalive=false) {
  const r=await fetch('/api/control',{method:'POST',keepalive,headers:{'Content-Type':'application/json','X-X30':token},
    body:JSON.stringify({action,channel,...args}),signal:AbortSignal.timeout(1400)});
  if(r.status===403) throw Error('服务已重启，请刷新页面');
  return await r.json();
}
function download(blob,extension){
  const a=document.createElement('a');
  a.href=URL.createObjectURL(blob);
  a.download='X30-'+new Date().toISOString().replace(/[:.]/g,'-')+'.'+extension;
  a.click();
  setTimeout(()=>URL.revokeObjectURL(a.href),2000);
}
function badge(id,ok,label,fallback='未连接'){
  el(id).classList.toggle('yes',!!ok); set(id,ok?label:fallback);
}
function expand(node){
  if(lease) return toast('请先停步，再放大画面');
  all('.media').forEach(n=>{
    n.classList.toggle('wide',n===node);
    const b=n.querySelector('.expand');
    b.innerHTML=icon(n===node?'Minimize2':'Maximize2');
    b.title=n===node?'还原 · Esc':n.id==='laser'?'放大点云':'放大画面'; b.setAttribute('aria-label',b.title);
  });
  document.body.classList.toggle('widen',!!node);
  view.resize();
}
all('.expand').forEach(b=>b.onclick=()=>{
  const area=b.closest('article'); expand(area.classList.contains('wide')?null:area);
});
all('nav button').forEach(b=>b.onclick=()=>{
  if(current===b.dataset.page)return;
  endClient(); disarm(); expand(null); resetMedia();
  current=b.dataset.page;
  all('nav button').forEach(n=>{n.classList.toggle('on',n===b);el(n.dataset.page).hidden=n!==b;});
  if(latest) render(latest);
  view.resize(); window.scrollTo(0,0);
});
function tabs(id,cb){
  const buttons=all('#'+id+' button');
  for(const b of buttons) b.onclick=()=>{
    buttons.forEach(k=>k.classList.toggle('on',k===b)); cb(b.dataset.value);
    if(latest) render(latest);
  };
}

// Only the newest complete image is displayed. No background recording.
let cameraURL=null, jpeg=null, frameSeq=-1, lastImage=0;
let scan=null, cloudSeq=null, fetching=false, mediaEpoch=0, lastCloud=0;
function resetMedia(){
  mediaEpoch++; clearImage(); clearCloud(); frameSeq=-1;
}
const visibleMedia=(epoch,gen)=>epoch===mediaEpoch&&gen===latest?.session&&current==='overview'&&!document.hidden;
function clearImage(){
  if(cameraURL) URL.revokeObjectURL(cameraURL);
  el('camera').hidden=true; el('camera').removeAttribute('src');
  cameraURL=jpeg=null; el('shot').disabled=true; el('camOff').hidden=false;
}
async function cameraLoop(){
  for(;;) {
    if(current!=='overview'||document.hidden||!latest?.camera?.online) {await wait(180); continue;}
    try {
      const gen=latest.session, epoch=mediaEpoch;
      const r=await fetch('/api/frame?after='+frameSeq,{signal:AbortSignal.timeout(1400)});
      if(r.status!==200){await wait(40);continue;}
      const data=await r.blob();
      if(!data.size||!visibleMedia(epoch,gen)||!latest?.camera.online)continue;
      const url=URL.createObjectURL(data), im=new Image();
      im.src=url;
      try{await im.decode();}catch{URL.revokeObjectURL(url);continue;}
      if(!visibleMedia(epoch,gen)||!latest?.camera.online){URL.revokeObjectURL(url);continue;}
      const old=cameraURL;
      el('camera').src=cameraURL=url; jpeg=data; frameSeq=+r.headers.get('X-Frame');
      lastImage=performance.now(); el('camera').hidden=false; el('camOff').hidden=true;
      if(old) URL.revokeObjectURL(old);
      el('shot').disabled=false;
    }catch{clearImage(); await wait(420);}
  }
}
el('shot').onclick=()=>{if(jpeg&&latest?.camera.online)download(jpeg,'jpg');};
el('retry').onclick=async()=>{try{toast((await post('camera')).message);}catch(e){toast(e.message);}};
async function cloudFetch(seq,gen){
  const epoch=mediaEpoch;
  fetching=true;
  try {
    const r=await fetch('/api/cloud',{signal:AbortSignal.timeout(1200)});
    if(r.status!==200)throw Error();
    const buffer=await r.arrayBuffer();
    if(!buffer.byteLength||buffer.byteLength%16)throw Error();
    if(!visibleMedia(epoch,gen)||!latest?.ros.lidar.online)return;
    scan=new Float32Array(buffer);cloudSeq=seq;lastCloud=performance.now();
    view.set(scan); el('lidOff').hidden=true; el('pcd').disabled=false;
  } catch {clearCloud();}
  finally {fetching=false;}
}
function clearCloud(){
  if(scan) view.set(null);
  scan=cloudSeq=null; el('lidOff').hidden=false; el('pcd').disabled=true;
}
el('topDown').onclick=()=>view.top(); el('reset').onclick=()=>view.reset();
el('zin').onclick=()=>view.zoom(1.23);el('zout').onclick=()=>view.zoom(1/1.23);
el('color').onchange=e=>{
  const intensity=e.target.value==='intensity';
  view.color(e.target.value); set('lo',intensity?'0':'−0.3 m');set('hi',intensity?'255':'4.1 m');
};
el('pcd').onclick=()=>{
  if(!scan||!latest?.ros.lidar.online)return;
  const n=scan.length/4;
  const header=['# .PCD v0.7 - X30 displayed XYZI','VERSION 0.7','FIELDS x y z intensity',
    'SIZE 4 4 4 4','TYPE F F F F','COUNT 1 1 1 1','WIDTH '+n,'HEIGHT 1','VIEWPOINT 0 0 0 1 0 0 0',
    'POINTS '+n,'DATA binary',''].join('\n');
  download(new Blob([header,scan],{type:'application/octet-stream'}),'pcd');
};
el('rate').onchange=async e=>{
  try{toast((await post('lidar',{hz:Number(e.target.value)})).message);}catch(e){toast(e.message);}
};
function renderMedia(s){
  const c=s.camera, l=s.ros.lidar, points=l.data;
  if(!c.online||performance.now()-lastImage>1400) clearImage();
  if(!l.online||performance.now()-lastCloud>Math.max(850,2200/(l.target_hz||1)))clearCloud();
  if(l.online&&current==='overview'&&!document.hidden&&!fetching&&points.seq!==cloudSeq)cloudFetch(points.seq,s.session);
  if(current!=='overview')return;
  badge('camBadge',c.online&&jpeg,'实时',c.enabled===false?'已暂停':c.online||c.status==='connecting'?'连接中':'未连接');
  badge('lidBadge',l.online&&scan,'实时',!l.target_hz?'已暂停':l.online?'读取中':'未连接');
  el('camOff').querySelector('span').textContent=!s.direct?'连接 X30 后自动显示视频':c.enabled===false?'已暂停采集 · 可在传感器数据页恢复':c.error?'前摄暂时离线 · 正在重连':'等待前摄画面';
  el('lidOff').querySelector('span').textContent=!s.direct?'连接 X30 后自动显示点云':!l.target_hz?'已暂停订阅 · 可在传感器数据页恢复':l.error?'点云暂时离线 · 正在重连':'等待点云';
  el('retry').disabled=!s.direct||s.motion.armed||c.enabled===false;
  el('color').options[1].disabled=!points?.has_intensity;
  if(points&&!points.has_intensity&&el('color').value==='intensity'){
    el('color').value='height';el('color').dispatchEvent(new Event('change'));
  }
  set('camSrc',c.online?c.width+' × '+c.height+'  ·  '+c.codec:'RTSP · H.264');
  set('camFps',(c.online&&c.fps?fmt(c.fps,1):'—')+' FPS');
  set('points',number(points?.points)+' 点 / 帧');set('cloudHz',(l.online&&l.hz?fmt(l.hz,1):'—')+' Hz');
}

// Every trace uses its own measured range. Gaps in telemetry break the line.
const measures={
  rpy_deg:[['横滚','俯仰','偏航'],'°',2],
  omega_rad_s:[['X','Y','Z'],'rad/s',3],
  acc_m_s2:[['X','Y','Z'],'m/s²',3]
};
let measure='rpy_deg', historyIMU=[], jointProp='position';
tabs('imuTabs',m=>{measure=m;});tabs('jointTabs',v=>{jointProp=v;});
const legs=[['左前','fl','LeftFront'],['右前','fr','RightFront'],['左后','hl','LeftBack'],['右后','hr','RightBack']];
const bones=[['hipx','Sway'],['hipy','Hip'],['knee','Knee']];
const fields={position:['角度 °',1],velocity:['速度 rad/s',3],effort:['力矩 N·m',2],temp:['温度 °C',1]};
el('jointValues').innerHTML=legs.map(([leg,short])=>'<tr><td>'+leg+'<i>'+short.toUpperCase()+'</i></td>'+bones.map(()=>'<td><span>—</span><b></b></td>').join('')+'</tr>').join('');
const cells=all('#jointValues td span');
function joints(s){
  const d=s.ros.joints.data, temp=s.overview?.motors;
  return legs.flatMap(([,leg,key])=>bones.map(([suffix,motor])=>{
    const name=leg+'_'+suffix,i=d?.name.indexOf(name)??-1, pos=d?.position[i];
    return {name,position:pos==null?null:pos*180/Math.PI,rad:pos,velocity:d?.velocity[i],effort:d?.effort[i],temp:temp?.[name]};
  }));
}
function jointDisplay(s){
  const rows=joints(s), prop=jointProp;
  const cap=Math.max(({position:180,velocity:1,effort:1,temp:65})[prop],...rows.map(r=>Math.abs(r[prop]??0)));
  set('jointUnit',fields[prop][0]);
  cells.forEach((cell,i)=>{
    const v=rows[i][prop],bar=cell.nextElementSibling;
    cell.textContent=fmt(v,fields[prop][1]);bar.style.width=(Math.abs(v||0)*78/cap)+'%';
    bar.classList.toggle('negative',v<0);
  });
  set('jointHz',prop==='temp'?(s.overview?.sources.motors==='/motor_temperature'?hz(s.ros.motor_temp):s.overview?.sources.motors||'—'):hz(s.ros.joints));
}
function hz(link){return link?.enabled===false?'已暂停':link?.online&&link.hz?fmt(link.hz,1)+' Hz':'—';}
function chart(s){
  const [names,unit,dec]=measures[measure], latestIMU=s.ros.imu.data?.[measure];
  set('imuHz',hz(s.ros.imu));
  el('imuValues').innerHTML=names.map((name,i)=>'<div style="--axis:'+colors[i]+'">'+name+
    '<strong>'+fmt(latestIMU?.[i],dec)+'</strong><small>'+unit+'</small></div>').join('');
  const cv=el('chart'), w=cv.clientWidth,h=cv.clientHeight,scale=Math.min(devicePixelRatio||1,2);
  if(!w||!h)return;
  if(cv.width!==Math.round(w*scale)||cv.height!==Math.round(h*scale)){cv.width=Math.round(w*scale);cv.height=Math.round(h*scale);}
  const ctx=cv.getContext('2d'), now=s.pc_ms, width=w-4;
  ctx.setTransform(scale,0,0,scale,0,0);ctx.clearRect(0,0,w,h);
  ctx.font='11px Consolas,monospace';ctx.fillStyle='#8097ae';
  if(!latestIMU){
    ctx.fillStyle='#8ca2b8';ctx.textAlign='center';ctx.font='13px "Microsoft YaHei"';
    ctx.fillText(s.ros.imu.enabled===false?'已暂停 IMU 采集':'等待 IMU 数据',w/2,h/2);
    return;
  }
  const row=(h-21)/3;
  for(let i=0;i<=5;i++){
    const x=2+width*i/5;ctx.strokeStyle='#243243';ctx.beginPath();ctx.moveTo(x,0);ctx.lineTo(x,row*3);ctx.stroke();
    ctx.textAlign=i===0?'left':i===5?'right':'center';ctx.fillText(i===5?'0 s':(i*2-10)+' s',x,h-2);
  }
  names.forEach((name,i)=>{
    const center=(i+.5)*row;
    ctx.setLineDash([4,5]);ctx.beginPath();ctx.moveTo(0,center);ctx.lineTo(w,center);
    ctx.strokeStyle='#314153';ctx.stroke();ctx.setLineDash([]);
    const samples=historyIMU.filter(r=>r.data[measure]?.[i]!=null&&r.t>=now-10000);
    if(!samples.length)return;
    const values=samples.map(r=>r.data[measure][i]);
    const min=Math.min(...values),max=Math.max(...values), mid=(max+min)/2;
    const span=Math.max(max-min,measure==='omega_rad_s'?.003:.014);
    ctx.strokeStyle=colors[i];ctx.lineWidth=1.5;ctx.lineJoin='round';ctx.beginPath();
    let end=0,x,y;
    samples.forEach((r,j)=>{
      x=2+width*(1-(now-r.t)/10000); y=center-(values[j]-mid)*row*.78/span;
      if(r.t-end>400)ctx.moveTo(x,y);else ctx.lineTo(x,y);
      end=r.t;
    });
    ctx.stroke();
    if(latestIMU){ctx.fillStyle=colors[i];ctx.beginPath();ctx.arc(x,y,2.4,0,Math.PI*2);ctx.fill();}
  });
  cv.title='最近 10 秒 · 自上而下为 '+names.join(' / ')+'，各轴独立自动缩放。单位 '+unit;
}


function jointRows(s){
  return joints(s).map(r=>[r.name,fmt(r.position,2),fmt(r.rad,5),fmt(r.velocity,4),fmt(r.effort,3),fmt(r.temp,1)]);
}
function kv(id,rows){
  el(id).innerHTML=rows.map(([name,value])=>'<div><span>'+safe(name)+'</span><b>'+safe(value)+'</b></div>').join('');
}
const vector = (vs,dec=3)=>vs?.map(n=>fmt(n,dec)).join('　')||'—';
const eventCode=v=>'0x'+v.toString(16).toUpperCase().padStart(8,'0');
let directory=null, readingDirectory=false, nextCheck=0;
const pcTime=ms=>new Date(ms).toLocaleTimeString('zh-CN',{hour12:false});
const topicRows=()=>directory?.hosts.flatMap(h=>h.topics.map(t=>({...t,host:h.host})))||[];
function topicTable(){
  const filter=el('envSearch').value.trim().toLowerCase();
  const rows=topicRows().map(t=>[t.host,t.name,t.type,t.publishers.join(', ')]);
  el('envRows').innerHTML=rows.filter(cols=>cols.join(' ').toLowerCase().includes(filter))
    .map(cols=>'<tr>'+cols.map(v=>'<td>'+safe(v)+'</td>').join('')+'</tr>').join('');
}
el('envSearch').oninput=topicTable;
el('envExport').onclick=()=>{
  if(directory)download(new Blob([JSON.stringify(directory,null,2)],{type:'application/json'}),'json');
};
async function payloadRead(query=''){
  const r=await fetch('/api/payloads'+query,{headers:{'X-X30':token},signal:AbortSignal.timeout(7000)});
  if(r.status===403)throw Error('服务已更新，请刷新网页');
  if(!r.ok)throw Error('本机载荷查询失败');
  const result=await r.json();
  if(!result.ok)throw Error(result.message);
  if(!latest?.direct||latest.session!==result.session)throw Error('连接已变化，请重新检查');
  return result;
}
function clearPayloads(reason){
  directory=null;
  set('envState','待检查');set('envDescription',reason);set('envMeta','');
  el('envList').hidden=el('envResults').hidden=true;
  el('envResults').replaceChildren();el('envRows').replaceChildren();
}
async function checkPayloads(){
  if(readingDirectory||!latest?.direct||latest.motion.armed||latest.motion.pending)return;
  readingDirectory=el('envRefresh').disabled=true;
  set('envState','查询中');
  try{
    directory=await payloadRead();
    const rows=topicRows(), sensors=rows.filter(t=>t.environment);
    const failed=directory.hosts.some(h=>h.error);
    set('envState',sensors.length?'发现候选话题':failed?'检查不完整':'已检查');
    set('envDescription',sensors.length?'候选信号需核对型号、通道和单位。读取的是单帧样本。':
      failed?'部分机载目录不可用，暂时无法判断。':'气体数据由机载 UDP 服务提供。ROS 目录内没有匹配的环境话题。');
    set('envMeta',directory.hosts.map(h=>h.host+' · '+(h.error||h.topics.length+' 个发布话题')).join('　 /　')+'　 ·　检查于 '+pcTime(directory.pc_ms));
    el('envResults').replaceChildren();el('envResults').hidden=!sensors.length;
    for(const t of sensors){
      const line=document.createElement('div'),name=document.createElement('b'),btn=document.createElement('button'),value=document.createElement('span');
      name.textContent=t.host+'  '+t.name;btn.className='outline';btn.textContent='读取一帧';
      value.textContent=t.type;
      btn.onclick=async()=>{
        btn.disabled=true;value.textContent='读取中…';
        try{
          const result=await payloadRead('?'+new URLSearchParams({host:t.host,topic:t.name}));
          value.textContent=result.value+' '+result.unit+' · '+pcTime(result.pc_ms);
        }catch(e){value.textContent=e.message;}
        finally{btn.disabled=false;}
      };
      line.append(name,btn,value);el('envResults').append(line);
    }
    el('envList').hidden=!rows.length;
    set('envSummary','查看 '+rows.length+' 个 ROS 发布话题与来源');
    topicTable();
  }catch(e){clearPayloads(e.message);set('envState','未完成');}
  finally{readingDirectory=false;nextCheck=performance.now()+30000;}
}
el('envRefresh').onclick=checkPayloads;
const gasNames={CO:'一氧化碳',H2S:'硫化氢',O2:'氧气',EX:'可燃气',CO2:'二氧化碳',NOX:'二氧化氮',NO2:'二氧化氮'};
const gasSlot=['CO','H2S','O2','EX','CO2','NOX'];
const gasFormula={H2S:'H₂S',O2:'O₂',CO2:'CO₂',NOX:'NOₓ',NO2:'NO₂'};
let lastRound='',gasHistory=[];
function keepGas(g){
  if(!g?.online||!g.channels.length)return;
  const prev=gasHistory.at(-1);
  if(prev&&prev.pc_ms===g.pc_ms)return;
  if(prev&&(prev.source!==g.source||prev.pc_ms>g.pc_ms))gasHistory=[];
  gasHistory.push(g);
  gasHistory=gasHistory.filter(x=>g.pc_ms-x.pc_ms<300000).slice(-1200);
}
function gasTrend(name,time){
  const points=[];
  for(const frame of gasHistory){
    if(frame.pc_ms<time-60000)continue;
    const v=frame.channels.find(x=>x.name===name)?.value;
    if(Number.isFinite(v))points.push([frame.pc_ms,v]);
  }
  if(points.length<2)return '<div class="gasTrace"></div><small>等待趋势数据</small>';
  const y=points.map(p=>p[1]),lo=Math.min(...y),hi=Math.max(...y);
  const path=points.map(([t,v],i)=>(!i||t-points[i-1][0]>6000?'M':'L')+
    (150-(time-t)/400).toFixed(2)+' '+(lo===hi?14:26-(v-lo)/(hi-lo)*24).toFixed(1)).join(' ');
  return '<svg class="gasTrace" viewBox="0 0 150 28" preserveAspectRatio="none" aria-hidden="true"><path d="'+path+
    '" fill="none" stroke="currentColor" stroke-width="1.5" vector-effect="non-scaling-stroke"/></svg>'+
    '<small>近 60 秒　'+(lo===hi?lo:lo+' – '+hi)+'</small>';
}
el('gasQuick').onclick=()=>{
  document.querySelector('button[data-page="sensors"]').click();
  el('gasReadings').scrollIntoView({block:'center'});
};
function gasSummary(g){
  const rows=g?.online?g.channels:[];
  set('overviewGasTime',rows.length?pcTime(g.pc_ms):g?.age_ms!=null?'数据过期':'等待仪器');
  const slots=el('overviewGasValues');
  const sampleKey=rows.length?String(g.pc_ms):'empty';
  if(slots.dataset.frame!==sampleKey){
    slots.dataset.frame=sampleKey;
    slots.innerHTML=gasSlot.map((name,i)=>{
      const a=g?.transport==='gas_client'?rows.find(x=>x.name===name):rows[i];
      const key=a?.name||name;
      const warning=a&&(a.alarm!==0||a.value==null);
      return '<div class="'+(warning?'warn':'')+'"><span>'+safe(gasFormula[key]||key)+'</span><b>'+
        (a?.approximate&&a.value!=null?'≈ ':'')+safe(a?fmt(a.value,a.decimals):'—')+
        '</b><small>'+safe(a?.unit||'')+'</small></div>';
    }).join('');
  }
  const alerts=rows.filter(x=>x.alarm!==0||x.value==null);
  const names=alerts.map(x=>x.name).join(' / ');
  const recent=g?.recent_alarm?.length;
  el('gasQuick').dataset.level=names?'alert':recent||rows.length!==6?'wait':'ok';
  set('gasQuick',names?'气体异常 · '+names:recent?'气体 · 近期报警':rows.length?'气体 · '+rows.length+'/6':
    g?.age_ms!=null?'气体 · 已过期':latest?.direct?'气体 · 等待 '+(g?.waiting_s??0)+' s':'气体 · 离线');
}
function gasPanel(g){
  const on=g?.online&&g.channels?.length>0;
  const expired=!on&&g?.age_ms!=null;
  const alarm=on&&g.channels.some(x=>x.alarm!==0||x.value==null);
  const key=on?String(g.pc_ms):expired?'expired':'none';
  el('gasSave').disabled=!on;
  el('gasCsv').disabled=!gasHistory.length||gasHistory.at(-1).pc_ms<Date.now()-300000;
  set('gasFeed',on&&g.transport!=='gas_client'?'RS485 / Modbus RTU':'机载采集　/　UDP 8686');
  badge('gasState',on&&g.channels.length===6&&!alarm,'已接收 6/6',alarm?'报警或异常':on?'已收 '+g.channels.length+'/6':expired?'数据过期':'等待仪器');
  el('gasState').classList.toggle('danger',!!alarm);
  set('gasTime',(on?g.source+(g.address!=null?'　·　从站 '+g.address:'')+'　·　电脑接收 '+pcTime(g.pc_ms)+'　·　'+fmt(g.age_ms/1000,1)+' 秒前　·　第 '+g.seq+' 帧':
    expired?'超过 6 秒未收到有效数据，已清空读数。':latest?.direct?'已等待气体数据 '+(g?.waiting_s??0)+' 秒。':'等待机器狗联网。')+
    (g?.issue?'　'+g.issue:'')+(g?.retries?'　重连 '+g.retries+' 次':''));
  if(key===lastRound)return;
  lastRound=key;
  el('gasReadings').innerHTML=gasSlot.map((label,i)=>{
    const sample=on?(g.transport==='gas_client'?g.channels.find(x=>x.name===label):g.channels[i]):null;
    const name=sample?sample.name.toUpperCase()||'CH'+(i+1):label;
    const warn=sample&&(sample.alarm!==0||sample.value==null);
    const info=sample?sample.alarm_text+(sample.value==null&&sample.alarm===0?' · 数据无效':''):expired?'已过期':on?'本帧缺失':'等待数据';
    return '<div class="'+(warn?'alert':'')+'"><label><b>'+safe(gasFormula[name]||name)+'</b><small>'+
      safe(gasNames[name]||'通道 '+(i+1))+'</small></label><strong>'+(sample?.approximate&&sample.value!=null?'≈ ':'')+safe(sample?fmt(sample.value,sample.decimals):'—')+
      '</strong> <small>'+safe(sample?.unit||'')+'</small><br><small>'+safe(info)+
      (sample?.approximate?' · '+safe(sample.raw_value)+' × '+sample.factor:'')+'</small>'+
      (on?gasTrend(name,g.pc_ms):'')+'</div>';
  }).join('');
}
el('gasSave').onclick=()=>{
  if(latest?.gas?.online&&performance.now()-lastOK<1000)download(new Blob([JSON.stringify(latest.gas,null,2)],{type:'application/json'}),'json');
};
el('gasCsv').onclick=()=>{
  const data=['PC接收时间,本地帧号,气体,显示值,单位,机载原值,倍率,近似值,报警码'];
  for(const g of gasHistory.filter(x=>Date.now()-x.pc_ms<300000)){
    const d=new Date(g.pc_ms);
    const stamp=new Date(g.pc_ms-d.getTimezoneOffset()*60000).toISOString().slice(0,23).replace('T',' ');
    for(const c of g.channels){
      const raw=/^[0-9.]+$/.test(c.raw_value||'')?c.raw_value:'';
      const name=/^[A-Za-z0-9]+$/.test(c.name)?c.name:'CH'+c.channel;
      data.push([stamp,g.seq,name,c.value??'',c.unit,raw,c.factor??'',c.approximate?'是':'否',c.alarm].join(','));
    }
  }
  if(data.length>1)download(new Blob(['\ufeff'+data.join('\r\n')],{type:'text/csv;charset=utf-8'}),'csv');
};
function sensorDetail(s){
  const ros=s.ros, i=ros.imu.data, o=ros.odom.data, b=s.overview||{}, p=ros.lidar.data;
  gasPanel(s.gas);
  updateStreams(s);
  const canCheck=s.direct&&!s.motion.armed&&!s.motion.pending&&!readingDirectory;
  el('envRefresh').disabled=!canCheck;
  if(!s.direct)clearPayloads('等待机器狗连接');
  else if(canCheck&&!directory&&current==='sensors'&&performance.now()>nextCheck)checkPayloads();
  el('allJoints').innerHTML=jointRows(s).map(row=>'<tr>'+row.map(v=>'<td>'+v+'</td>').join('')+'</tr>').join('');
  el('csv').disabled=!ros.joints.online;
  kv('inertial',[
    ['姿态角 R / P / Y (°)',vector(i?.rpy_deg)],
    ['四元数 XYZW',vector(i?.xyzw,4)],
    ['角速度 (rad/s)',vector(i?.omega_rad_s,4)],
    ['加速度 (m/s²)',vector(i?.acc_m_s2)],
    ['里程计位置 (m)',vector(o?.xyz)],['里程计线速度 (m/s)',vector(o?.linear)]
  ]);
  const hand=ros.handle?.data;
  kv('feedback',[
    ['当前前向速度 (m/s)',fmt(b.forward,6)],
    ['近 60 秒前向速率峰值 (m/s)',recentSpeed.length?fmt(Math.max(...recentSpeed.map(s=>s.v)),4):'—'],
    ['机体速度 XYZ (m/s)',vector(ros.velocity?.data?.linear,5)],
    ['摇杆输入 X / Y / 偏航',hand?vector([hand.linear[0],hand.linear[1],hand.angular[2]]):'—'],
    ['本次里程 / 累计里程',(b.mileage==null?'—':fmt(b.mileage*1000,2))+' m　/　'+fmt(b.mileage_total,4)+' km'],
    ['近 10 秒序号缺口 · IMU / 关节',number(ros.imu.seq_gaps)+'　/　'+number(ros.joints.seq_gaps)]
  ]);
  el('feedback').title='前向速度取自 '+(b.sources?.forward||'—')+'。峰值为本页最近 60 秒采样的绝对值最大值。里程由实机累计。序号缺口按最近收到的 ROS 序号估算，不能直接归因于无线网络。';
  kv('power',[
    ['电量 / 电压',fmt(b.battery,0)+' %　/　'+fmt(b.voltage,1)+' V'],
    ['电池最高温度 / 循环次数',fmt(b.battery_temp,1)+' °C　/　'+fmt(b.cycles,0)],
    ['运动主机 CPU 温度',fmt(ros.cpu_temp.data?.value,1)+' °C'],
    ['驱动器最高温度',fmt(ros.driver_temp.data?Math.max(...ros.driver_temp.data.value):null,1)+' °C'],
    ['电机最高温度 / 关节',fmt(b.max_temp,1)+' °C　/　'+(b.hottest||'—')]
  ]);
  if(document.activeElement!==el('rate'))el('rate').value=ros.lidar.target_hz;
  kv('density',[['坐标系 / 帧编号',(p?.frame??'—')+'  /  '+(p?.seq??'—')],
    ['原始 / 去重 / 显示点数',[p?.points,p?.unique,p?.sent].map(number).join('  /  ')],
    ['实收频率',hz(ros.lidar)]]);
}
function diagnostics(s){
  const r=s.ros,c=s.camera;
  set('path',s.direct?s.adapter+'　 /　'+s.network+'　 /　'+s.pc_ip+' → 192.168.1.105 · 192.168.1.106':'本机服务在线 · 等待机器人热点与专用网卡就绪');
  const list=[];
  const row=(label,path,status,hz,age,desc)=>list.push('<tr><td>'+safe(label)+'</td><td>'+safe(path)+
    '</td><td class="'+(status==='在线'?'ok':'wait')+'">'+safe(status)+'</td><td>'+safe(hz)+'</td><td>'+
    (age==null?'—':safe(age)+' ms')+'</td><td>'+safe(desc)+'</td></tr>');
  row('前摄',c.source,c.online?'在线':c.enabled===false?'暂停':'未连接',c.online?fmt(c.fps,1)+' FPS':'—',c.age_ms,
    c.online?c.width+' × '+c.height+'  H.264':c.error||'等待视频');
  const names={imu:'IMU',joints:'关节',lidar:'激光点云',odom:'腿式里程计',velocity:'机体速度',state:'运动状态',
    gait:'步态',mode:'控制模式',vel_source:'速度源',brake_mode:'制动模式',motor_temp:'电机温度',driver_temp:'驱动温度',
    cpu_temp:'CPU 温度',battery:'电量',battery_state:'电池详情',handle:'摇杆输入',charge_manager:'回充状态',
    run_time:'开机时长',run_time_total:'累计开机',mileage:'本次里程',mileage_total:'累计里程',
    motion_time:'运动时长',motion_time_total:'累计运动',errors:'运动事件',lidar_errors:'雷达事件'};
  for(const [key,name] of Object.entries(names)){
    const v=r[key];if(!v)continue;
    if(key.endsWith('errors')){
      const ev=v.last_event, t=ev?new Date(ev.pc_ms).toLocaleTimeString('zh-CN',{hour12:false}):'';
      const desc=[v.publisher,ev?t+' · '+eventCode(ev.value):'',v.error].filter(Boolean).join(' · ');
      row(name,v.topic,!v.connected?'未连接':ev?(v.online?'最近事件':'历史事件'):'等待事件','—',ev?.age_ms,desc);
      continue;
    }
    const status=v.online?'在线':(key==='lidar'&&!v.target_hz)||v.enabled===false?'暂停':'无新数据';
    row(name,v.topic,status,hz(v),v.age_ms,v.error||v.publisher||v.type);
  }
  for(const [key,label,code] of [['state','机身状态',1002],['battery','电池',2001],['motors','电机温度',1008],['task','导航任务',1007],['obstacle','障碍状态',2002]]){
    const v=s.nav[key];
    const issue=s.overview?.invalid?.[key];
    row(label,'192.168.1.106:30000 · '+code+'/1',v?(issue?'反馈无效':'在线'):'无新数据',v?v.rtt_ms+' ms':'—',v?.age_ms,issue||v?.robot_time||s.problem||'等待实机');
  }
  el('channels').innerHTML=list.join('');
  if(el('rawText').parentElement.open)set('rawText',JSON.stringify(s,null,2));
}
el('csv').onclick=()=>{
  if(!latest?.ros.joints.online)return;
  let data=['name,angle_deg,position_rad,velocity_rad_s,effort_Nm,motor_C',...jointRows(latest).map(row=>row.join(','))];
  download(new Blob(['\ufeff'+data.join('\r\n')],{type:'text/csv;charset=utf-8'}),'csv');
};
el('raw').onclick=el('save').onclick=()=>{
  if(!latest)return toast('没有可用快照');
  download(new Blob([JSON.stringify(latest,null,2)],{type:'application/json'}),'json');
};

// Authorization belongs to this page only. Never restore a lease on reload.
const directions=[
  ['ArrowLeft','turn_left','左转','RotateCcw','←'],['KeyW','forward','前进','ArrowUp','W'],['ArrowRight','turn_right','右转','RotateCw','→'],
  ['KeyA','left','左移','ArrowLeft','A'],['KeyS','back','后退','ArrowDown','S'],['KeyD','right','右移','ArrowRight','D']
];
el('pad').innerHTML=directions.map(([key,dir,label,img,cap])=>'<button data-key="'+key+'" data-dir="'+dir+
  '" aria-keyshortcuts="'+(key.startsWith('Key')?cap:key)+'" disabled><kbd>'+cap+'</kbd>'+icon(img)+label+'</button>').join('')+
  '<span class="padCore" aria-hidden="true"></span>';
const pads=all('#pad button'), poses=all('[data-action]');
let lease='', seq=0, held=null, armAt=0, lastSpeed=null, editing=false, tickBusy=false, arming=false;
let commandBusy=0, braking=null, beginIntent=null;
function clearHold(){
  held=null; pads.forEach(b=>b.classList.remove('holding'));
}
function lock(){
  lease=''; braking=null;beginIntent=null;clearHold(); poses.concat(pads).forEach(b=>b.disabled=true);
}
async function send(action,args={},quiet=false){
  const mine=lease;
  // Don't let a periodic tick overtake a deliberate command. Releases,
  // stop and emergency requests always go straight through, never queued.
  const pausesTick=!!mine&&['stand','force','lie','step','speed','zero'].includes(action);
  if(pausesTick)commandBusy++;
  if(action==='stop'||action==='estop')args.confirmed=true;
  const payload=mine?{lease:mine,seq:++seq,...args}:args;
  if(['stop','estop','disarm'].includes(action))lock();
  try {
    const r=await post(action,payload,['zero','disarm','stop','estop'].includes(action));
    if(!r.ok){
      if(r.superseded&&mine===lease&&payload.seq<seq&&
          (action==='heartbeat'||(action==='move'&&(!held||payload.seq<latest?.motion?.release_seq))))return r;
      if(mine&&mine===lease&&['move','zero','heartbeat'].includes(action))disarm();
      toast(r.message);
    }else if(!quiet)toast(r.message);
    return r;
  }catch(e){
    if(mine&&lease===mine)lock();
    toast('通信异常，不能确认停步，请现场核实并按需使用机身急停'); return null;
  }finally{if(pausesTick)commandBusy--;}
}
function disarm(){
  if(lease)send('disarm',{},true);
  else clearHold();
}
function offFocus(){
  endClient();
  disarm(); if(el('confirm').open)el('confirm').close();
  if(el('poseConfirm').open)el('poseConfirm').close();
}
window.addEventListener('blur',offFocus);
window.addEventListener('pagehide',offFocus);
document.addEventListener('visibilitychange',()=>{if(document.hidden){offFocus();resetMedia();}});
function release(key){
  if(braking?.next?.key===key)braking.next=null;
  if(!held||held.key!==key)return;
  clearHold();
  if(lease){
    if(latest?.motion?.keyboard)braking={seq:seq+1,mine:lease,next:null};
    send('zero',{},true);
  }
}
function continueTurn(m,owner){
  if(!braking)return;
  if(!owner||braking.mine!==lease||m.pose!==4||!m.keyboard||
      (m.pending&&m.pending!=='zero')||current!=='overview'||document.hidden||!document.hasFocus()){
    braking=null;return;
  }
  // An older status poll cannot authorize the next direction.
  if(m.release_seq!==braking.seq||!m.allowed.includes('move')||commandBusy)return;
  const next=braking.next;
  braking=null;
  if(!next)return;
  if(performance.now()-next.at<1000)hold(next.button,next.key);
  else toast('换向等待过久，请松开方向键再按');
}
async function heartbeat(){
  if(!lease||tickBusy||commandBusy)return;
  if(document.hidden||!document.hasFocus()||performance.now()-lastOK>450){disarm();return;}
  // Keep an OS key repeat separate from our own periodic network ticks.
  if(held?.keyAt!=null&&performance.now()-held.keyAt>1800){
    disarm();toast('未检测到持续按键，已请求停步。请检查 Windows 键盘重复设置。');return;
  }
  tickBusy=true;
  try{
    if(held){
      const intent={direction:held.dir};
      if(held.newPress){intent.keyInput=true;held.newPress=false;}
      await send('move',intent,true);
    }
    else await send('heartbeat',{},true);
  } finally {tickBusy=false;}
}
setInterval(heartbeat,90);
function hold(b,key){
  if(!b||!lease||current!=='overview'||!document.hasFocus()||document.hidden||
     el('confirm').open||el('poseConfirm').open||performance.now()-lastOK>450)return;
  if(typeof key==='string'&&latest?.motion?.keyboard){
    if(held&&typeof held.key==='string'&&held.key!==key)release(held.key);
    if(braking){
      braking.next={button:b,key,at:performance.now()};
      return;
    }
  }
  if(b.disabled||held||commandBusy||braking)return;
  held={key,dir:b.dataset.dir};
  if(typeof key==='string'&&latest?.motion?.keyboard){
    held.keyAt=performance.now();held.newPress=true;
  }
  b.classList.add('holding');heartbeat();
}
for(const b of pads){
  b.onpointerdown=e=>{
    if(!e.isPrimary||e.button!==0||held)return;
    e.preventDefault();b.setPointerCapture(e.pointerId);hold(b,e.pointerId);
  };
  b.onpointerup=b.onpointercancel=b.onlostpointercapture=e=>release(e.pointerId);
  b.onpointermove=e=>{
    if(held?.key!==e.pointerId)return;
    const rect=b.getBoundingClientRect();
    if(!e.buttons||e.clientX<rect.left||e.clientX>rect.right||e.clientY<rect.top||e.clientY>rect.bottom)release(e.pointerId);
  };
  b.oncontextmenu=e=>e.preventDefault();
}
window.addEventListener('keydown',e=>{
  if(e.key==='Escape'){if(lease)disarm();if(document.body.classList.contains('widen'))expand(null);return;}
  if(e.altKey||e.metaKey||e.ctrlKey||current!=='overview')return;
  if(e.code==='Space'){
    const starting=arming&&!!beginIntent;
    const stepping=latest?.motion?.keyboard&&latest.motion.pose===4&&latest.motion.pending!=='lie';
    if(!lease&&!starting&&!stepping)return;
    e.preventDefault();
    if(e.repeat)return;
    if(el('stop').disabled)toast('当前不能发送停步，请现场确认');
    else if(starting){
      el('confirm').close();
      send('stop');
    }else el('stop').click();
    return;
  }
  if(!lease)return;
  if(e.isComposing||e.shiftKey||e.target?.closest?.('input,select,textarea,[contenteditable]'))return;
  const b=pads.find(btn=>e.code===btn.dataset.key);
  if(!b)return;
  e.preventDefault();
  if(!e.repeat)hold(b,e.code);
  else if(e.isTrusted&&braking?.next?.key===e.code){
    braking.next.at=performance.now();
  }
  else if(e.isTrusted&&held?.key===e.code&&held.keyAt!=null){
    held.keyAt=performance.now();held.newPress=true;
  }
});
window.addEventListener('keyup',e=>release(e.code));
for(const b of poses)b.onclick=()=>{
  if(b.disabled||commandBusy||held||!document.hasFocus()||performance.now()-lastOK>450)return;
  if(lease)send(b.dataset.action);
  else if(['stand','lie'].includes(b.dataset.action))askPose(b.dataset.action);
};
el('stop').onclick=()=>{
  if(lease||window.confirm('将向真实 X30 发送停止运动命令，可能切换控制模式。确认现场需要停车？'))send('stop');
};
el('armEmergency').onclick=el('poseEmergency').onclick=el('padEstop').onclick=el('estop').onclick=()=>{
  if(el('estop').disabled)return;
  if(el('confirm').open)el('confirm').close();
  if(el('poseConfirm').open)el('poseConfirm').close();
  if(!latest?.motion?.posture_only||window.confirm('软急停可能使机身失去支撑。确认发生紧急情况，并立即向 X30 发送软急停？')){
    el('padEstop').disabled=el('estop').disabled=true;
    send('estop');
  }
};
el('enable').onclick=()=>{
  if(lease){
    if(!latest?.motion?.keyboard)return disarm();
    if(el('enable').disabled)return;
    el('enable').disabled=true;
    return send('stop');
  }
  if(channelBusy||arming||poseSending||!latest?.motion)return;
  if(performance.now()-lastOK>450)return toast('看板状态更新延迟，请等待最新机身反馈');
  const m=latest.motion;
  if(m.keyboard&&!m.allowed.includes('begin'))return;
  beginIntent=m.keyboard?{epoch:m.quick.epoch,session:latest.session}:null;
  set('confirmTitle',beginIntent?'开始运动':'启用实机运动控制');
  const stepInfo='continuous_step' in m?'确认后将持续原地踏步。松开方向键会继续踏步，点「停止运动」或按空格才结束。':'确认后机器狗将原地踏步。';
  set('confirmInfo',beginIntent?stepInfo+'请保持目视，等显示「可以移动」后再按键。手动操控不保证自动避障。':'启用后，机身动作和方向键会向真实 X30 发送指令。启用本身不会让它动作。');
  set('arm',beginIntent?'确认开始运动':'确认启用');
  el('armEmergency').hidden=!beginIntent;
  el('agreement').hidden=!!beginIntent;
  el('manualLabel').hidden=channel!=='udp';el('manualAgree').checked=false;
  set('steps','W/S 前后，A/D 横移，←/→ 转向。松开方向键清零，空格停步。');
  el('agreed').checked=false;el('arm').disabled=true;el('confirm').showModal();updateConfirm(latest.motion);
};
el('cancel').onclick=el('close').onclick=()=>el('confirm').close();
function updateConfirm(m){
  if(beginIntent){
    el('armEmergency').disabled=!m.allowed.includes('estop');
    const valid=m.keyboard&&m.allowed.includes('begin')&&m.quick?.epoch===beginIntent.epoch&&latest.session===beginIntent.session;
    el('arm').disabled=arming||!valid;
    set('armStatus',arming?'正在请求开始运动':valid?'':m.reason||'机身状态已变化，请重新确认');
    if(!arming&&!valid)el('confirm').close();
    return;
  }
  const reason=m.reason||'等待机身状态更新';
  set('armStatus',arming?'正在确认本页控制权':m.allowed.includes('arm')?
      (channel==='udp'?'手动直连 192.168.1.103:43893 · 雷达事件仅提示':'TCP 192.168.1.106:30000 · 手动操控，无自动绕障保证'):'当前无法启用 · '+reason);
  el('arm').disabled=arming||!m.allowed.includes('arm')||!el('agreed').checked||(channel==='udp'&&!el('manualAgree').checked);
}
el('agreed').onchange=el('manualAgree').onchange=()=>{if(latest)updateConfirm(latest.motion);};
el('arm').onclick=async()=>{
  if(channelBusy||(!beginIntent&&!el('agreed').checked)||!el('confirm').open)return;
  if(!document.hasFocus()||performance.now()-lastOK>450)return toast('请保持本页在前台，等待最新机身反馈');
  if(el('arm').disabled||arming)return;
  arming=el('arm').disabled=true;
  const r=beginIntent?await send('begin',{confirmed:true,...beginIntent}):await send('arm',{confirmed:true,manualConfirmed:channel==='udp'&&el('manualAgree').checked});
  if(r?.ok&&r.lease){
    seq=0;lease=r.lease;armAt=performance.now();
    if(!el('confirm').open||document.hidden||!document.hasFocus())disarm();
    else heartbeat();
  }
  arming=false;beginIntent=null;el('confirm').close();
};
function limits(v){
  set('target',fmt(v));
  set('caps','横移 '+fmt(Math.min(.08,v))+' m/s　·　转向 '+fmt(v)+' rad/s');
}
el('range').oninput=e=>{editing=true;limits(e.target.value/100);};
el('range').onpointerup=e=>e.currentTarget.blur();
el('range').onchange=async e=>{
  await send('speed',{speed:e.target.value/100}); editing=false;lastSpeed=null;
};
el('range').onblur=()=>{editing=false;lastSpeed=null;};
let verifyChannelAfter=0;
el('channel').onchange=async e=>{
  const choice=e.target.value;
  e.target.value=channel;
  if(lease||channelBusy||choice===channel)return;
  channelBusy=true;verifyChannelAfter=Infinity;e.target.disabled=true;
  if(el('confirm').open)el('confirm').close();
  el('enable').disabled=el('range').disabled=el('stop').disabled=el('estop').disabled=el('padEstop').disabled=true;
  try{toast((await post('channel',{choice})).message);}catch(e){toast(e.message);}
  finally{verifyChannelAfter=performance.now();}
};
let requestedPose=null, poseSending=false;
let client='',clientBusy=false,clientSeq=0,clientEpoch=0;
function endClient(){
  ++clientEpoch;
  const id=client;
  client='';
  if(id)post('client_close',{client:id},true).catch(()=>{});
}
el('clientToggle').onclick=async()=>{
  if(client){endClient();return;}
  if(clientBusy||!latest?.motion?.client_profile||!latest.motion.ready||!document.hasFocus())return;
  if(!window.confirm('连接真实运动主机并发送前台终端心跳，暂不发送动作。请确认厂家已核实本机版本，现场安全、急停可用。切换窗口或断网会结束心跳，可能触发机身失联保护。'))return;
  const epoch=++clientEpoch;
  clientBusy=true;
  try{
    const r=await post('client_open',{confirmed:true});
    if(r.ok&&r.client){
      if(epoch!==clientEpoch||document.hidden||!document.hasFocus()){
        await post('client_close',{client:r.client});return;
      }
      client=r.client;clientSeq=0;
    }
    toast(r.message);
  }catch(e){toast('无法确认会话状态，请检查本机服务');}
  finally{clientBusy=false;}
};
async function clientTick(){
  if(!client||clientBusy)return;
  if(document.hidden||!document.hasFocus()||current!=='overview'||!latest?.direct||performance.now()-lastOK>400){
    endClient();return;
  }
  clientBusy=true;
  try{
    const r=await post('client_tick',{client,seq:++clientSeq});
    if(!r.ok){endClient();toast(r.message);}
  }catch(e){endClient();toast('心跳中断，请现场核对');}
  finally{clientBusy=false;}
}
setInterval(clientTick,180);
const poseName=value=>value===6?'急停或摔倒':poseNames[value]||'未知';
function singlePose(m){
  if(m?.posture_only)return m;
  return !m?.armed&&!m?.pending&&!lease&&!arming&&!channelBusy&&m?.channel==='tcp'?m.quick:null;
}
function askPose(action){
  const m=singlePose(latest?.motion);
  if(!m?.posture_only||!m.allowed.includes(action)||poseSending||performance.now()-lastOK>450)return;
  requestedPose={action,pose:m.pose,tx:m.tx_count,session:latest.session,epoch:m.epoch};
  const label=action==='stand'?'起立':'趴下';
  set('poseAsk','当前为'+poseName(m.pose)+'。确认让这台 X30 '+label+'？'+
    (m.tcp_posture?' 将发送一次 TCP '+(action==='stand'?'16':'15')+'，机身可能自动切换到导航模式。'+
      (action==='lie'?' 本机趴下时曾短暂踏步，请留出挪脚空间。':''):''));
  set('poseSend','确认'+label);
  el('poseSend').disabled=false;
  el('poseConfirm').showModal();
}
el('riseOnce').onclick=()=>askPose('stand');
el('lieOnce').onclick=()=>askPose('lie');
el('poseCancel').onclick=()=>el('poseConfirm').close();
function matchesPose(m,q){
  const p=singlePose(m);
  return p?.posture_only&&q&&latest.session===q.session&&p.pose===q.pose&&p.epoch===q.epoch&&p.tx_count===q.tx&&p.allowed.includes(q.action);
}
el('poseSend').onclick=async()=>{
  const q=requestedPose;
  if(!el('poseConfirm').open||!document.hasFocus()||document.hidden||poseSending||
      !matchesPose(latest?.motion,q)||performance.now()-lastOK>450)return;
  poseSending=true;
  el('poseSend').disabled=true;
  el('poseConfirm').close();
  try{
    const r=await post(q.action,{confirmed:true,expected_pose:q.pose,expected_tx:q.tx,expected_session:q.session,client,
      ...(q.epoch!=null?{quick:true,epoch:q.epoch}:{})});
    toast(r.message);
  }catch(e){toast(e.message==='服务已重启，请刷新页面'?e.message:'未收到看板应答，请先核实机身状态，勿重复点击');}
  finally{poseSending=false;}
};
function postureDisplay(m){
  const panel=el('posturePanel');
  panel.hidden=!m.posture_only;
  document.querySelector('#control .drive').hidden=!!m.posture_only;
  el('poseEmergency').hidden=!m.quick;
  el('poseEmergency').disabled=el('estop').disabled;
  el('quickHistory').hidden=!m.quick?.transition;
  if(m.quick?.transition)showPostureTrace(m.quick,'quick');
  if(el('poseConfirm').open&&!matchesPose(m,requestedPose))el('poseConfirm').close();
  if(!m.posture_only)return;
  set('poseTitle',m.tcp_posture?'电脑起卧　·　TCP 106':'手动直连　·　UDP 103');
  set('posePath',m.tcp_posture?'控制 192.168.1.106:30000 · 姿态复核 .105 + .106':'控制 192.168.1.103:43893 · 姿态反馈 .105');
  const age=latest.ros.state?.age_ms;
  el('clientBox').hidden=!m.client_profile;
  const other=m.client_profile&&m.client_active&&!client;
  set('clientToggle',client?'结束终端会话':'连接电脑终端');
  el('clientToggle').disabled=!!other||(!client&&(!m.ready||clientBusy));
  set('clientInfo',other?'另一页面正在连接':client?'心跳 '+m.client_count+' 包 · '+(m.client_count>=2?'已发送连接确认，待实机验证':'准备确认连接'):'尚未连接。请保持本页在前台。');
  set('poseLive',poseName(m.pose));
  set('poseAge',age==null?'等待状态反馈':'状态更新于 '+age+' ms 前');
  set('lockState',m.pending?'等待反馈':m.reason?'暂不可操作':'仅起卧');
  el('lockState').classList.toggle('yes',!m.reason);
  el('riseOnce').disabled=!!other||poseSending||!m.allowed.includes('stand');
  el('lieOnce').disabled=!!other||poseSending||!m.allowed.includes('lie');
  set('poseReason',m.reason||(m.client_profile&&!client?'等待本页终端连接':m.client_profile&&m.client_count<5?'正在发送心跳':
    (m.tcp_posture&&m.allowed.includes('lie')?'站稳后再点趴下。机身可能短暂踏步或挪脚。':'点击目标姿态，现场确认后发送一次。')));
  const hist=latest.controller_history;
  el('hostReport').hidden=!hist?.received;
  if(hist?.received){
    set('hostTime','快照时间 '+hist.checked);
    set('hostEvent',hist.received+' 机端收到起卧指令，来源可能是手柄。'+(hist.wifi_error_near_request?
      '当时控制器报 wifi connect: 0。':'')+(hist.client_cleanup?' '+hist.client_cleanup+' 清理了未激活的电脑地址。':''));
  }
  showPostureTrace(m,'pose');
}
function showPostureTrace(m,prefix){
  const t=m.transition;
  set(prefix+'Result',t?({stand:'起立',lie:'趴下',estop:'软急停'})[t.action]+' · '+({
    waiting:'等待机身反馈',timeout:'未确认稳定姿态',observed:'两路姿态已达目标',
    confirmed:m.tcp_posture?'主机应答和姿态一致':'已读到目标状态',interrupted:'本次跟踪中断'
  })[t.result]:'尚未发送');
  set(prefix+'Trace',t?t.states.map(x=>poseName(x.value)).join(' → '):'');
  set(prefix+'Detail',t?pcTime(t.pc_ms)+' · 第 '+t.number+' 次'+(t.elapsed_ms?' · '+fmt(t.elapsed_ms/1000,2)+' 秒':'')+
      (t.reply?' · '+(t.sent?'已发出':'发送未确认')+' #'+t.frame+' · '+t.reply:'')+
      (t.stepping_seen?' · 曾上报踏步，可能挪脚':'')+
      (t.warning?' · '+t.warning:'')+(t.result==='timeout'?' · 请核对机身，不自动重发。':''):'');
}
function walkHint(m,pose,owner,other){
  if(other)return '另一窗口正在操作';
  if(m.pending==='estop')return '软急停已请求，请现场确认';
  if(m.pending==='stop')return '正在停步，等待机身站稳';
  if(m.pending==='stand')return pose===3?'已进入力控，正在确认站稳':pose===2?'已起立，等待进入力控':'正在起立，请等候站稳';
  if(m.pending==='lie')return '正在趴下，可能短暂踏步';
  if(m.pending==='step')return pose===4?'已踏步，正在确认机身没有持续偏移':'已请求开始运动，等待踏步反馈';
  if(m.pending==='zero'||braking)return braking?.next?'等待速度清零，继续按住新方向':'正在清零，机身仍会踏步';
  if(!latest?.direct)return '等待'+(latest?.adapter?' '+latest.adapter+' ':'专用网卡')+'连接机器狗热点';
  if(!('continuous_step' in m)&&!owner&&m.keyboard)return '请停稳后重启看板，加载持续踏步更新';
  if(m.reason)return m.reason;
  if(pose===0)return m.quick?.reason||'点「起立」，站稳后自动进入力控';
  if(pose===1||pose===2)return '等待机身进入力控站立';
  if(pose===3&&m.last?.includes('已锁定')&&m.allowed.includes('begin'))return m.last.split('，已锁定')[0]+' · 可重新开始运动';
  if(pose===3)return m.allowed.includes('begin')?'可保持站立，点「开始运动」进入踏步':m.quick?.reason||'正在确认站稳';
  if(pose===4&&owner&&m.allowed.includes('move')){
    if(m.continuous_step)return m.direction?'松键回到原地踏步，空格停止运动':'持续踏步中 · 可以移动，空格停止运动';
    if(!m.direction&&m.expires_ms!=null&&m.expires_ms<=30000)return '空闲 '+Math.ceil(m.expires_ms/1000)+' 秒后将请求停步';
    return '可以移动 · 松开清零，空格停步';
  }
  return m.last||'等待机身反馈';
}
function controls(m){
  const selected=m.channel||'udp';
  if(channel!==selected){
    lock();channel=selected;
    if(el('confirm').open)el('confirm').close();
  }
  const direct=channel==='udp';
  if(!channelBusy)el('channel').value=channel;
  el('channel').disabled=!!(m.read_only||!latest?.direct||m.armed||m.pending||channelBusy);
  const pose=m.pose??latest?.overview?.pose;
  const walking=!!m.keyboard;
  el('control').classList.toggle('walk',walking);
  el('walkStages').hidden=!walking;
  el('channel').hidden=walking&&!!m.direction;
  el('pilotSource').hidden=walking&&!m.direction;
  el('walkStages').dataset.stage=m.pending==='lie'?'':pose===3?'force':pose===4?'moving':[1,2].includes(pose)?'rise':'';
  el('force').hidden=el('stepButton').hidden=walking;
  set('pilotPose',pose==null?'等待机身':poseName(pose));
  set('pilotSource',walking&&!m.direction?'TCP 106':m.read_only?'只读监测':m.direction?({forward:'前进',back:'后退',left:'左移',right:'右移',turn_left:'左转',turn_right:'右转'})[m.direction]+' · 请求中':direct?'手动直连':'电脑手柄');
  el('force').classList.toggle('engaged',pose===3);
  el('force').title=direct?'从初始站立切入力控站立':'TCP 起立后根据机身反馈点亮，不能单独切换';
  el('control').classList.toggle('manual',direct);
  set('caution',(walking&&'continuous_step' in m?'松键继续踏步，空格停止运动。':'松键仍可能踏步，空格停步。')+'软急停可能使机身趴落。断网请用机身急停。');
  const od=latest?.ros?.odom;
  const body=od?.online&&od.data?.child_frame==='base_link'?od.data:null;
  const net=walking&&pose===4&&!m.direction&&od?.online?od.step_velocity:null;
  set('bodySpeed',net?'净侧移 '+fmt(net[1])+' m/s · 净转向 '+fmt(net[2])+' rad/s':
    body?'实测侧移 '+fmt(body.linear?.[1])+' m/s · 转向 '+fmt(body.angular?.[2])+' rad/s':'等待机身速度');
  if(lease&&!m.armed&&performance.now()-armAt>350)lock();
  const allow=a=>m.allowed.includes(a);
  // A status poll may observe a lease before the initiating POST returns.
  const owner=!!lease&&m.armed, other=m.armed&&!lease&&!arming;
  const label=walking?(arming?'正在启动':other?'其他窗口控制':owner?'键盘已连接':m.pending?'等待反馈':
    allow('begin')?'可以开始':pose===3?'等待站稳':allow('arm')?'待命':'等待机身'):(arming?'正在确认':owner?'已启用 '+Math.ceil(m.expires_ms/1000)+' s':other?'其他窗口控制':allow('arm')?'未启用':'已锁定');
  set('lockState',label);
  el('lockState').classList.toggle('yes',allow('arm'));
  el('lockState').classList.toggle('danger',m.armed);
  // This button only opens a live status dialog when there is no lease.
  // Confirmation still requires current permission from the selected controller.
  const inspect=!walking&&!m.read_only&&!owner&&!other&&!allow('arm')&&!!latest?.direct;
  const entry=walking?(owner?'停止运动':m.pending==='stop'?'正在停步':'开始运动'):
    m.read_only?'只读监测':owner?'解除使能':inspect?'查看启用条件':'启用实机控制';
  el('enable').disabled=walking?(owner?!allow('stop'):(!allow('begin')||other||!latest?.direct||arming||channelBusy||poseSending)):
    !!(m.read_only||channelBusy||(owner?!allow('disarm'):(other||!latest?.direct||m.pending||arming)));
  el('enable').classList.toggle('armed',owner);
  el('enable').classList.toggle('inspect',inspect);
  if(el('enable').textContent!==entry){
    el('enable').innerHTML=icon(walking?(owner?'CircleStop':'Footprints'):(owner?'LockKeyholeOpen':'LockKeyhole'))+'<span>'+entry+'</span>';
  }
  const next=allow('stand')?'可点「起立」':allow('force')?'初始站立 · 可点「力控」':
    allow('step')?'力控站立 · 可点「开始运动」或「趴下」':allow('move')?'踏步中 · 按住方向移动，空格停步':
    pose===2?'初始站立 · 等待力控，暂不能踏步':'';
  const quick=singlePose(m);
  const once=a=>['stand','lie'].includes(a)&&quick?.allowed.includes(a)&&!poseSending;
  const hint=once('stand')?'可单次起立 · 行走需启用控制':once('lie')?'可单次趴下 · 行走需启用控制':'';
  set('reason',walking?walkHint(m,pose,owner,other):m.quick&&!owner&&!m.pending?'旧版服务运行中，停稳后重启看板以使用新版按键':other?'此页面只读，另一窗口已启用控制':m.pending==='estop'?'软急停请求中 · 请现场确认':m.reason||hint||
      (owner&&next?next:allow('arm')&&direct?'直连 .103:43893 · 等待现场确认':m.last));
  el('reason').style.color=m.reason?'var(--amber)':'';
  for(const b of poses)b.disabled=owner?!allow(b.dataset.action):!m.quick||!once(b.dataset.action);
  for(const b of pads)b.disabled=!owner||!allow('move');
  if(held&&(!owner||!allow('move')))release(held.key);
  continueTurn(m,owner);
  el('range').disabled=channelBusy||other||!allow('speed');
  if(!editing&&lastSpeed!==m.speed){el('range').value=Math.round(m.speed*100);limits(m.speed);lastSpeed=m.speed;}
  el('stop').disabled=channelBusy||!allow('stop')||(direct&&!owner);
  el('padEstop').disabled=el('estop').disabled=channelBusy||!allow('estop');
  postureDisplay(m);
  if(el('confirm').open){
    if(!latest?.direct||other)el('confirm').close();
    else updateConfirm(m);
  }
}


const poseNames={0:'趴下',1:'起立中',2:'初始站立',3:'力控站立',4:'踏步',5:'趴下中',6:'软急停',7:'摔倒',16:'RL'};
function metrics(s){
  const st=s.nav.state, d=s.overview||{}, level=d.battery, src=d.sources||{};
  set('pose',d.pose===6&&src.pose==='/robot_basic_state'?'急停或摔倒':poseNames[d.pose]||'—');set('speed',fmt(d.forward,3));
  for(const [id,field] of Object.entries({pose:'pose',speed:'forward',battery:'battery',temp:'motors',uptime:'runtime'})){
    el(id).closest('.kpis>div').title='来源 '+(src[field]||'未收到有效读数')+(id==='speed'&&d.forward!=null?' · '+fmt(d.forward,6)+' m/s':'');
  }
  set('battery',fmt(level,0));el('fill').style.width=(Number(level)||0)+'%';
  el('fill').style.background=level<=20?'var(--red)':'var(--green)';
  set('temp',fmt(d.max_temp,1));
  set('uptime',duration(d.runtime));set('latency',fmt(st?.rtt_ms,0));
  set('mode',s.motion.keyboard?({'0':'速度源 · 手动','1':'速度源 · 非手动'})[d.mode]||'—':
    ({'0':'手动模式','1':'非手动模式'})[d.mode]||'—');
}
function render(s){
  const st=s.nav.state;
  gasSummary(s.gas);
  const live=s.ros.imu.online&&s.ros.joints.online&&s.camera.online&&s.ros.lidar.online&&s.gas?.online&&s.gas.channels.length===6&&s.gas.channels.every(x=>x.value!=null&&x.alarm===0);
  const bad=Object.keys(s.overview?.invalid||{}).length>0;
  el('link').className='link '+(live?'good':'warn');
  set('linkText',live?'传感器在线':s.direct?(st?'部分在线':'等待应答'):'等待连接');
  const msg=!s.direct?s.network:s.problem?'导航通信中断 · '+s.problem:bad?
    '导航主机 .106 本体反馈无效'+(s.overview.location===1?'，定位丢失':'')+'。TCP 导航不可用，手动直连单独判断。':s.overview?.location===1?
      (s.motion.tcp_posture?'地图未定位 · 本页仅控制原地起卧，不执行导航任务。':'地图未定位 · 不可自主导航，电脑手动操控单独判断。'):'';
  const banners=[msg];
  if(s.gas?.online&&s.gas.channels.some(x=>x.alarm!==0||x.value==null)){
    banners.push('气体检测仪有报警或异常，请查看仪器及传感器数据页。');
  } else if(s.gas?.recent_alarm?.length||gasHistory.some(g=>s.pc_ms-g.pc_ms<60000&&g.channels.some(x=>x.alarm!==0))) {
    banners.push('近 60 秒有气体报警或异常记录，请核对现场仪器。');
  } else if(!s.gas?.online&&s.gas?.age_ms!=null) {
    banners.push('气体数据已过期，请查看检测仪。');
  }
  for(const [key,label] of [['errors','运动'],['lidar_errors','雷达']]){
    const ev=s.ros[key]?.last_event;
    if(ev?.value)banners.push(key==='lidar_errors'&&s.motion.channel==='udp'?
      '雷达曾上报 '+eventCode(ev.value)+'，仅提示，不锁定手动直连。':
      label+'曾上报 '+eventCode(ev.value)+'，请在试动前核查。');
  }
  const text=banners.filter(Boolean).join('　');
  el('banner').hidden=!text;set('banner',text);
  set('device',s.direct?s.adapter+'　 /　'+s.network+'　 /　'+s.pc_ip:s.adapter+'　 /　等待直连');
  const tx=s.motion.tcp_posture?'电脑请求 '+s.motion.tx_count+' 次　·　':!s.motion.read_only&&s.motion.tx_count!=null?'运动指令已发 '+s.motion.tx_count+' 包　·　':
    st?'机端时间 '+String(st.robot_time).split(' ').pop()+'　 ·　':'';
  const last=s.motion.keyboard&&s.motion.last==='只读监测，未使能'?'尚未发送动作':
    s.motion.posture_only&&s.motion.last==='直连手动 · 未使能'?'仅起卧 · 尚未发送':s.motion.last;
  set('last',tx+last);
  controls(s.motion);renderMedia(s);metrics(s);
  if(current==='overview'){jointDisplay(s);chart(s);}
  else if(current==='sensors')sensorDetail(s);
  else diagnostics(s);
}
function offline(message){
  endClient();
  disarm();resetMedia();latest=null;historyIMU=[];recentSpeed=[];
  gasSummary(null);
  el('banner').hidden=false;set('banner',message);
  el('link').className='link warn';set('linkText','服务离线');
  const empty={online:false,data:null};
  const s={nav:{},ros:{battery:empty,imu:empty,joints:empty,lidar:empty,odom:empty,cpu_temp:empty,driver_temp:empty},camera:{},motion:{},pc_ms:Date.now()};
  controls({armed:false,allowed:[],reason:'本机服务未连接',speed:0});
  metrics(s);jointDisplay(s);chart(s);sensorDetail(s);
  set('last','未连接');set('reason','本机服务未连接');set('device','—');set('target','—');set('caps','—'); lastSpeed=null;
  set('path','服务离线');el('channels').replaceChildren();set('rawText','—');
  badge('camBadge',false);badge('lidBadge',false);set('camFps','— FPS');set('cloudHz','— Hz');set('points','— 点');
  el('retry').disabled=true;
}
async function statusLoop(){
  for(;;){
    const t=performance.now();
    try {
      const r=await fetch('/api/status',{signal:AbortSignal.timeout(950)});
      if(!r.ok)throw Error('HTTP '+r.status);
      // ROS nanoseconds need more than the 53 significant bits in JS numbers.
      const s=JSON.parse((await r.text()).replace(/("stamp_ns"\s*:\s*)(\d{16,})/g,'$1"$2"'));
      if(performance.now()-t>850)throw Error('状态请求超时');
      if(channelBusy&&t>=verifyChannelAfter)channelBusy=false;
      if(s.session!==latest?.session){historyIMU=[];recentSpeed=[];gasHistory=[];lastRound='';delete el('overviewGasValues').dataset.frame;resetMedia();clearPayloads('等待检查');nextCheck=0;}
      keepGas(s.gas);
      if(s.overview?.forward!=null)recentSpeed.push({t:s.pc_ms,v:Math.abs(s.overview.forward)});
      recentSpeed=recentSpeed.filter(p=>p.t<=s.pc_ms&&s.pc_ms-p.t<60000);
      latest=s;lastOK=performance.now();
      if(!s.ros.imu.online)historyIMU=[];
      const imu=s.ros.imu.data;
      if(imu&&historyIMU.at(-1)?.data.seq!==imu.seq)historyIMU.push({t:s.pc_ms,data:imu});
      historyIMU=historyIMU.filter(r=>s.pc_ms>=r.t&&s.pc_ms-r.t<=10000);
      render(s);
    }catch(e){
      console.error(e);offline('无法更新实机数据，请确认本机看板服务正在运行。'+e.message);
      await wait(700);
    }
    await wait(Math.max(10,(document.hidden?1100:100)-(performance.now()-t)));
  }
}
const clock=()=>set('clock',new Date().toTimeString().slice(0,8));
let lastRate=2.5, streamBusy=false, exporting=false;
const streams=all('[data-stream]');
function updateStreams(s){
  const busy=!s.direct||s.motion.armed||s.motion.pending;
  el('rate').disabled=!!busy;
  el('history').disabled=!!(busy||exporting||(!s.ros.imu.online&&!s.ros.joints.online));
  for(const b of streams){
    const key=b.dataset.stream,link=key==='camera'?s.camera:s.ros[key];
    const on=key==='lidar'?!!link.target_hz:link.enabled!==false;
    if(key==='lidar'&&on)lastRate=link.target_hz;
    b.disabled=!!(busy||streamBusy);
    b.classList.toggle('receiving',!!link.online);
    b.setAttribute('aria-pressed',String(on));
    b.querySelector('span').textContent=!s.direct?'未连接':on?'暂停':'恢复';
    b.title=on?'关闭电脑端的这条连接，不关机载传感器':'重新接收这一路实机数据';
  }
}
for(const b of streams)b.onclick=async()=>{
  if(b.disabled||streamBusy)return;
  streamBusy=true;
  const key=b.dataset.stream,enable=b.getAttribute('aria-pressed')!=='true';
  try{
    const result=key==='lidar'?await post('lidar',{hz:enable?lastRate:0}):await post('stream',{key,enabled:enable});
    toast(result.message);
  }catch(e){toast(e.message);}
  finally{streamBusy=false;}
};
el('history').onclick=async()=>{
  exporting=true;el('history').disabled=true;
  try{
    const r=await fetch('/api/history',{signal:AbortSignal.timeout(5000)});
    if(r.status===409)return toast('运动控制或导出正在进行中');
    if(r.status!==200)return toast('当前没有可导出的样本');
    download(await r.blob(),'zip');
  }catch{toast('导出失败，请核对本机服务');}
  finally{exporting=false;}
};
clock();setInterval(clock,1000);statusLoop();cameraLoop();
