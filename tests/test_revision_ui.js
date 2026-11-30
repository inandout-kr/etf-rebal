const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {page} = require('./test_data_quality_ui.js');

const ui = page();
// The browser may only scale the frozen engine result, including current drift and ADV20.
vm.runInContext(`D.flows.events=[{key:'kospi200',notional_total:1000,
  rows:[{code:'0009K0',w_target:2,w_cur:1,flow_total:10,adv20:5e8}]}];`,ui.context);
let values=vm.runInContext(`(()=>{const f=flowModel(A.kospi200,2000,krxFlowEvent('kospi200')),u={code:'0009K0',fif:.01,avg_trdval:1};
 return [f.weight(u),f.flowAdd(u),f.advDays(f.flowAdd(u),u)];})()`,ui.context);
assert.deepEqual(Array.from(values),[.02,20,4]);
vm.runInContext(`D.flows.events[0].availability='hold';`,ui.context);
assert.equal(vm.runInContext(`flowModel(A.kospi200,2000,krxFlowEvent('kospi200'))`,ui.context),null);
assert.equal(vm.runInContext(`flowModel({classification_scenario:'A'},2000)`,ui.context),null);

const payload=JSON.parse(fs.readFileSync(path.join(__dirname,'..','dist','data.json'),'utf8'));
vm.runInContext(`Object.assign(A,${JSON.stringify(payload.analysis)});
 Object.assign(KB,${JSON.stringify(payload.kb.indexes)});
 Object.assign(D,${JSON.stringify({...payload,analysis:undefined,kb:undefined})});`,ui.context);
for(const key of ['kospi200','kosdaq150']){
  const target=ui.elements.get(key==='kospi200'?'tab-k200':'tab-kq150');
  const result=payload.analysis[key];
  assert(['ready','HOLD'].includes(result.classification_scenarios.status));
  ui.context.renderKrx(key,target);
  assert.match(target.innerHTML,result.official?/확정 결과와 예측 비교/:/분류 기준별 결과/);
  assert.match(target.innerHTML,/KRICS-A/);
  assert.match(target.innerHTML,/KRICS-B/);
  // KOSPI 200 opens on the engine's primary scenario; KOSDAQ 150 stays on GICS.
  const primary=result.primary_scenario||'GICS';
  assert(target.innerHTML.includes('<option value="'+primary+'" selected>'));
  if(key==='kospi200')assert(!target.innerHTML.includes('300위 초과 제외는'));
  ui.context.renderKrx(key,target,'A');
  if(result.classification_scenarios.status==='ready'){
    const tables=ui.elements.get(key+'-tables').innerHTML;
    const event=payload.flows.events.find(e=>e.key===key)?.scenario_flows?.[key==='kosdaq150'?'A:applied':'A'];
    if(event&&event.availability!=='hold'){
      // Uncapped KOSPI 200 / KOSDAQ 150 flows are estimated for KRICS scenarios as well.
      assert(tables.includes('패시브 매수'));
      assert(!target.innerHTML.includes('수급 계산 보류'));
    }else{
      assert.match(target.innerHTML,/수급 계산 보류/);
      assert(!tables.includes('패시브 매수'));
    }
  }else{
    assert.match(target.innerHTML,/KRICS-A · 계산 보류/);
  }
  // The select handler must switch the full candidate and sector tables, not merely a badge.
  const select=ui.elements.get(key+'-scenario');
  select.value='B';select.onchange();
  assert.match(target.innerHTML,result.classification_scenarios.status==='ready'?/정기변경 예상 <span class="badge acc">KRICS-B/:/KRICS-B · 계산 보류/);
}
ui.context.renderFlows();
const flows=ui.elements.get('tab-flows').innerHTML;
assert.match(flows,/지수별 패시브 수급 추정/);
assert.match(flows,/종목별 수급 합계/);
assert(!flows.includes('NaN'));
ui.context.renderAdhoc();
assert.match(ui.elements.get('tab-adhoc').innerHTML,/첫 15완료거래일/);
assert(!ui.elements.get('tab-adhoc').innerHTML.includes('해당 산업군 예비종목 1순위 편입'));
ui.context.renderDash();ui.context.renderQuality();
assert.match(ui.elements.get('tab-dash').innerHTML,/계산 보류 지수 제외/);
assert(!ui.elements.get('tab-dash').innerHTML.includes('KRX 반도체는 시나리오 A 기준'));
assert.match(ui.elements.get('tab-dash').innerHTML,/KRICS-A/);

const hold=payload.flows.events.find(e=>e.availability==='hold');
assert(hold,'actual output must hold unverified CAP/sector inputs');
// Force the held event to be the detail panel initially opened by renderFlows.
vm.runInContext(`D.flows.events=[${JSON.stringify(hold)}];`,ui.context);
ui.context.renderFlows();
// A held index is listed with its reason and never opens a numeric detail table.
const heldFlows=ui.elements.get('tab-flows').innerHTML;
assert.match(heldFlows,/계산 보류 1개 지수/);
assert(!heldFlows.includes('NaN'));
assert.equal(ui.elements.get('flow-detail').innerHTML,'');
console.log('PASS: actual local build, KRICS scenarios, frozen engine scaling, HOLD and IPO UI contracts');
