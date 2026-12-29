// Node-only unit tests for the page's control handlers. No sockets, DOM or timers.
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const src = fs.readFileSync(path.join(__dirname,'web/app.js'),'utf8');
const handlers = src.slice(src.indexOf('const pads=all('),src.indexOf('const poseNames='));
const armed = {armed:true,channel:'udp',allowed:['disarm','stand'],expires_ms:120000,reason:''};

function setup(){
  const elements = new Map(), calls = [], events={};
  function el(id){
    if(!elements.has(id)){
      elements.set(id,{
        classList:{add(){},remove(){},toggle(){}}, style:{},dataset:{},
        open:false, showModal(){this.open=true}, close(){this.open=false}, click(){this.onclick()},
      });
    }
    return elements.get(id);
  }
  const window = {addEventListener(key,fn){events[key]=fn}};
  const document = {addEventListener(){},hasFocus(){return true},hidden:false,querySelector:el};
  const directions = vm.runInNewContext(src.slice(src.indexOf('const directions='),src.indexOf("el('pad').innerHTML"))+';directions');
  const pads = directions.map(([key,dir])=>Object.assign(el(key),{dataset:{key,dir}}));
  const context = {
    all:q=>q==='#pad button'?pads:[],el,window,document,performance:{now:()=>10},lastOK:8,
    poseNames:vm.runInNewContext('('+src.match(/const poseNames=(\{[^;]+\});/)[1]+')'),
    latest:{direct:true,motion:{channel:'udp',allowed:['arm'],reason:''}},
    channel:'udp',channelBusy:false,current:'overview',setInterval(){},
    set:(id,v)=>{el(id).textContent=v},toast(){},icon:()=>'',fmt:String,
    post(action,args){
      return new Promise(resolve=>{calls.push({action,args,resolve})});
    }
  };
  vm.runInNewContext(handlers,context);
  context.confirm=()=>{
    el('enable').onclick();
    el('agreed').checked=el('manualAgree').checked=true;
    el('agreed').onchange();
    return el('arm').onclick();
  };
  return {context,el,calls,events};
}

test('gas data remains in correct slots with missing channels and clears on expiry',()=>{
  const {context:c,el}=setup();
  c.badge=()=>{};c.safe=String;c.pcTime=String;
  const gas=src.slice(src.indexOf('const gasNames='),src.indexOf("el('gasSave').onclick"));
  vm.runInNewContext(gas,c);
  const frame={online:true,transport:'gas_client',pc_ms:123456,channels:[
    {name:'CO2',value:435,unit:'PPM',alarm:0,alarm_text:'无报警'}]};
  c.gasSummary(frame);
  c.gasPanel(frame);
  assert.equal(el('gasQuick').textContent,'气体 · 1/6');
  const strip=el('overviewGasValues').innerHTML.split('<div class=');
  assert.equal(strip.length,7);
  assert.doesNotMatch(strip[1],/435/);
  assert.match(strip[5],/CO₂.*435/);
  c.gasSummary({online:false,age_ms:7000,channels:[]});
  assert.doesNotMatch(el('overviewGasValues').innerHTML,/435/);
  assert.equal(el('overviewGasTime').textContent,'数据过期');
  const cards=el('gasReadings').innerHTML.split('<label>');
  assert.doesNotMatch(cards[1],/435/);
  assert.match(cards[5],/435/);
  c.gasPanel({online:false,age_ms:7000,channels:[]});
  assert.doesNotMatch(el('gasReadings').innerHTML,/435/);
  assert.match(el('gasReadings').innerHTML,/已过期/);
});

test('posture sends once after explicit confirmation and cancels on a pose change',async()=>{
  const {context:c,el,calls}=setup();
  const m={posture_only:true,channel:'udp',armed:false,pose:0,tx_count:0,allowed:['stand','estop']};
  c.latest={motion:m,direct:true,ros:{state:{age_ms:6}},session:2};
  c.controls(m);
  el('riseOnce').onclick();
  assert.equal(el('poseConfirm').open,true);
  assert.equal(calls.length,0);
  c.controls({...m,pose:2,allowed:['lie','estop']});
  assert.equal(el('poseConfirm').open,false);
  c.controls(m);
  el('riseOnce').onclick();
  const once=el('poseSend').onclick();
  await el('poseSend').onclick();
  assert.equal(calls.length,1);
  assert.equal(calls[0].action,'stand');
  assert.equal(calls[0].args.expected_pose,0);
  calls[0].resolve({ok:true});
  await once;
});

test('TCP posture uses a named action and invalidates confirmation on reconnect',async()=>{
  const {context:c,el,calls}=setup();
  c.pcTime=String;
  const m={tcp_posture:true,posture_only:true,channel:'tcp',armed:false,pose:2,tx_count:1,
    allowed:['lie','estop'],transition:{action:'stand',number:1,frame:23,result:'confirmed',sent:true,
      reply:'主机已接受',states:[{value:0},{value:2}]}};
  c.latest={motion:m,direct:true,ros:{state:{age_ms:8}},session:4};
  c.controls(m);
  assert.equal(c.channel,'tcp');
  assert.equal(el('riseOnce').disabled,true);
  assert.equal(el('lieOnce').disabled,false);
  assert.match(el('poseDetail').textContent,/#23.*主机已接受/);
  el('lieOnce').onclick();
  assert.match(el('poseAsk').textContent,/TCP 15/);
  c.latest.session=5;
  await el('poseSend').onclick();
  assert.equal(calls.length,0);
  c.controls(m);
  assert.equal(el('poseConfirm').open,false);
  el('lieOnce').onclick();
  const done=el('poseSend').onclick();
  assert.equal(calls.length,1);
  assert.equal(calls[0].action,'lie');
  assert.equal(calls[0].args.expected_session,5);
  assert.equal(calls[0].args.expected_tx,1);
  calls[0].resolve({ok:true});
  await done;
});

test('poll before arm response keeps the dialog open and grants no early control',async()=>{
  const {context:c,el,calls}=setup();
  const action=c.confirm();
  assert.equal(calls[0].action,'arm');
  c.controls(armed);
  assert.equal(el('confirm').open,true);
  assert.equal(el('lockState').textContent,'正在确认');
  calls[0].resolve({ok:true,lease:'A'});
  await action;
  c.controls(armed);
  assert.equal(el('confirm').open,false);
  assert.equal(el('reason').textContent,'可点「起立」');
  assert.deepEqual(calls.map(x=>x.action),['arm','heartbeat']);
  calls[1].resolve({ok:true});
});

test('focus loss cancels a late arm response',async()=>{
  const {context:c,calls,events}=setup();
  const action=c.confirm();
  events.blur();
  calls[0].resolve({ok:true,lease:'B'});
  await action;
  assert.deepEqual(calls.map(x=>x.action),['arm','disarm']);
  calls[1].resolve({ok:true});
});

test('ordinary command suppresses intervening ticks but never delays a stop',async()=>{
  const {context:c,calls}=setup();
  vm.runInNewContext("lease='C'",c);
  const first=c.send('step');
  await c.heartbeat();
  assert.equal(calls.length,1);
  const second=c.send('stop');
  assert.deepEqual(calls.map(x=>x.action),['step','stop']);
  for(const request of calls)request.resolve({ok:true});
  await Promise.all([first,second]);
});

test('superseded older heartbeat does not revoke a newer valid command',async()=>{
  const {context:c,calls}=setup();
  vm.runInNewContext("lease='D'",c);
  const tick=c.heartbeat();
  const command=c.send('stand');
  calls[1].resolve({ok:true});
  await command;
  calls[0].resolve({ok:false,superseded:true});
  await tick;
  assert.deepEqual(calls.map(x=>x.action),['heartbeat','stand']);
  assert.equal(vm.runInNewContext("lease",c),'D');
});

test('TCP controls follow force feedback and never post a synthetic force command',()=>{
  const {context:c,el,calls}=setup();
  c.channel='tcp';
  vm.runInNewContext("lease='E'",c);
  const m={...armed,channel:'tcp',pose:3,allowed:['disarm','step','lie','stop','estop']};
  c.latest.motion=m;
  c.controls(m);
  assert.match(el('reason').textContent,/力控站立/);
  assert.equal(el('pilotPose').textContent,'力控站立');
  assert.equal(calls.length,0);
});

test('one click soft emergency stays available without lease, even while waiting for a step',()=>{
  const {context:c,el,calls}=setup();
  const m={...armed,channel:'tcp',armed:false,pending:'step',allowed:['estop','stop']};
  c.latest.motion=m;
  c.controls(m);
  assert.equal(el('padEstop').disabled,false);
  el('padEstop').onclick();
  el('estop').onclick();
  assert.deepEqual(calls.map(x=>x.action),['estop']);
  assert.equal(calls[0].args.confirmed,true);
  calls[0].resolve({ok:true});
});

function keyboardSetup(){
  const fixture=setup();
  const {context:c,events,calls}=fixture;
  const m={...armed,keyboard:true,channel:'tcp',pose:4,pending:'',release_seq:0,
    quick:{epoch:5,allowed:[]},allowed:['disarm','move','zero','stop','estop']};
  c.latest={motion:m,direct:true,session:3};
  c.channel='tcp';
  c.post=async (action,args)=>{calls.push({action,args});return {ok:true}};
  vm.runInNewContext("lease='keys'",c);
  c.controls(m);
  const down=(code,args={})=>events.keydown({code,preventDefault(){},...args});
  const up=code=>events.keyup({code});
  return {...fixture,m,down,up};
}
const flush=()=>new Promise(resolve=>setImmediate(resolve));

test('keyboard maps WASD to translation, horizontal arrows to yaw and leaves other keys alone',async()=>{
  for(const [key,direction] of Object.entries({KeyW:'forward',KeyS:'back',KeyA:'left',KeyD:'right',
      ArrowLeft:'turn_left',ArrowRight:'turn_right'})){
    const {down,up,calls}=keyboardSetup();
    for(const unused of ['ArrowUp','ArrowDown','KeyQ','KeyE'])down(unused);
    down(key,{ctrlKey:true});down(key,{isComposing:true});
    down(key,{target:{closest:()=>true}});down(key,{repeat:true});
    assert.equal(calls.length,0);
    down(key);await flush();
    assert.equal(calls[0].args.direction,direction);
    assert.equal(calls[0].args.keyInput,true);
    up(key);
    assert.deepEqual(calls.map(o=>o.action),['move','zero']);
  }
});

test('continuous step has no idle countdown and the main stop cancels a queued turn',async()=>{
  const {context:c,m,el,calls,down}=keyboardSetup();
  Object.assign(m,{continuous_step:true,expires_ms:null});
  c.controls(m);
  assert.match(el('reason').textContent,/持续踏步/);
  assert.doesNotMatch(el('reason').textContent,/空闲|秒后/);
  assert.match(el('enable').innerHTML,/停止运动/);
  assert.equal(el('enable').disabled,false);
  down('KeyW');await flush();down('ArrowRight');await flush();
  c.controls({...m,pending:'zero',allowed:['stop','disarm','estop']});
  assert.equal(el('enable').disabled,false);
  await el('enable').onclick();
  c.controls({...m,release_seq:calls[1].args.seq});
  await c.heartbeat();
  assert.deepEqual(calls.map(o=>o.action),['move','zero','stop']);
  assert.equal(calls.at(-1).args.confirmed,true);
  assert.equal(vm.runInNewContext("lease",c),'');
});

test('a held new key takes over only after the matching zero, never resumes the old key',async()=>{
  const {context:c,m,down,up,calls}=keyboardSetup();
  down('KeyW');await flush();down('ArrowLeft');await flush();
  assert.deepEqual(calls.map(o=>o.action),['move','zero']);
  c.controls(m);
  m.release_seq=calls[1].args.seq;
  c.controls({...m,pending:'zero',allowed:['stop']});
  assert.equal(calls.length,2);
  c.controls(m);await flush();
  assert.equal(calls[2].args.direction,'turn_left');
  up('ArrowLeft');await flush();
  m.release_seq=calls[3].args.seq;
  c.controls(m);down('KeyW',{repeat:true,isTrusted:true});up('KeyW');
  assert.deepEqual(calls.map(o=>o.action),['move','zero','move','zero']);
});

test('new direction waiting for zero cannot survive keyup, blur or Space',async()=>{
  for(const cancel of ['keyup','blur','Space']){
    const {context:c,events,m,down,up,calls}=keyboardSetup();
    down('KeyA');await flush();up('KeyA');down('ArrowRight');
    if(cancel==='keyup')up('ArrowRight');
    else if(cancel==='blur')events.blur();
    else down('Space');
    await flush();
    m.release_seq=calls[1].args.seq;c.controls(m);
    assert.equal(calls.filter(o=>o.action==='move').length,1);
    assert.equal(calls.at(-1).action,{keyup:'zero',blur:'disarm',Space:'stop'}[cancel]);
  }
});

test('periodic ticks do not replace a lost keyup or renew an abandoned direction',async()=>{
  const {context:c,down,calls}=keyboardSetup();
  down('KeyW');await flush();
  await c.heartbeat();
  assert.equal(calls.at(-1).args.keyInput,undefined);
  c.lastOK=1630;c.performance.now=()=>1630;
  down('KeyW',{repeat:true,isTrusted:true});await c.heartbeat();
  assert.equal(calls.at(-1).args.keyInput,true);
  c.lastOK=3450;c.performance.now=()=>3450;
  await c.heartbeat();
  assert.equal(calls.at(-1).action,'disarm');
});

test('start is explicit and Space cancels even before its response arrives',async()=>{
  const {context:c,el,calls,events}=setup();
  const m={...armed,keyboard:true,channel:'tcp',armed:false,pose:3,
    allowed:['arm','begin','stop','estop'],quick:{epoch:8,allowed:['lie']}};
  c.latest={motion:m,direct:true,session:3};
  c.controls(m);
  el('enable').onclick();
  assert.equal(el('arm').disabled,false);
  assert.equal(calls.length,0);
  const start=el('arm').onclick();
  assert.equal(calls[0].action,'begin');
  assert.equal(calls[0].args.epoch,8);
  assert.equal(calls[0].args.session,3);
  events.keydown({code:'Space',preventDefault(){}});
  calls[0].resolve({ok:true,lease:'late'});
  await start;
  assert.deepEqual(calls.map(o=>o.action),['begin','stop','disarm']);
  assert.equal(vm.runInNewContext("lease",c),'');
});
