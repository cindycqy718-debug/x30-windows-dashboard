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
        open:false, showModal(){this.open=true}, close(){this.open=false},
      });
    }
    return elements.get(id);
  }
  const window = {addEventListener(key,fn){events[key]=fn}};
  const document = {addEventListener(){},hasFocus(){return true},hidden:false,querySelector:el};
  const context = {
    all:()=>[],el,window,document,performance:{now:()=>10},lastOK:8,poseNames:{0:'趴下',2:'初始站立'},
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
  assert.equal(el('reason').textContent,'可点「站立」');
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
