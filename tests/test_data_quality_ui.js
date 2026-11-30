const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const template = fs.readFileSync(path.join(__dirname, '..', 'template.html'), 'utf8');
const script = template.match(/<script>\s*([\s\S]*?)<\/script>/)[1];
new vm.Script(script);
assert(!/data-t="semi"|id="tab-semi"|nav-semi|renderSemi\(/.test(template));
const nav = [...template.matchAll(/<button data-t="([^"]+)"[^>]*>([^<]+)<\/button>/g)];
const tabs = [...template.matchAll(/<section class="tab(?: on)?" id="tab-([^"]+)"/g)];
assert.deepEqual(nav.map(x => x[1]).sort(), tabs.map(x => x[1]).sort());

function fixture() {
  return {
    analysis: {
      generated: '2026-10-01 08:12', last_daily: '20260930', usdkrw: 1380,
      data_quality: {status: 'warning', as_of: '2026-09-30', warnings: [],
        universe: {scope: 'current_snapshot', observed_at: '2026-10-01 08:10'},
        fx: {status: 'unverified_fallback', as_of: null}},
      stock_data: {'084180': {name: '수성웹툰', price_as_of: '20260930', review_ready: false,
        universe_active: false, universe_as_of: '2026-10-01 08:10'}},
      kospi200: {all: [], adds: [], dels: [], n_current: 200, data_through: '20260930',
        window: {apply: '2026-12-11', period_start: '20260501', period_end: '20261031'}},
      kosdaq150: {all: [], adds: [], dels: [], n_current: 150, window: {apply: '2026-12-11'}},
      kospi100: {adds: [], dels: []}, cap_monitor: [],
      fn_top10: {top: [], adds: [], dels: [], window: {apply: '2026-12-11'}},
      fn_semitop10: {top: [], adds: [], dels: [], window: {apply: '2027-03-12'}},
      ipo_monitor: [], events: [], msci: {availability: 'unavailable', reason: '환율 검증 필요 · MSCI 계산 보류',
        candidates: [], smallest_current: [], em_min_full_usd_bn: 3.94, n_current: 1, proxy_date: '2026-09-30'},
    },
    proxy: {kospi200: {date: '2026-09-30'}, krx_semi: {date: '2026-09-30'}},
    kb: {indexes: {krx_semi: {name: 'KRX 반도체', doc: '방법론', universe: '반도체 유니버스',
      selection: [], adhoc: [], regular: '9월 정기변경', cap: '20%'}}, etf_index_key: {'KRX 반도체': 'krx_semi'}},
    members: {krx_semi: ['005930']},
    etfs: [{code: '091160', name: 'KODEX 반도체', bm: 'KRX 반도체', provider: 'KRX',
      aum_eok: 1000, nav: 10000, cycle: '매년 9월', apply_rule: '정기변경', cap: '20%', confidence: '높음'}],
    flows: {events: [], by_stock: {'005930': {name: '삼성전자', total: 10,
      events: [{index: 'KRX 반도체', apply: '2027-09-10', flow: 10, adv_mult: 1}]}}},
    semi: {apply: '2027-09-10', scenarios: {
      current: {total_sell_eok: -4711, total_buy_eok: 4711,
        rows: [{code: '005930', name: '삼성전자', flow_total: 10, adv_mult: 1}]},
      cap10: {adds: [], dels: [], rows: []},
    }},
  };
}

// Exercise the actual page helpers, tab handlers and selected renderers without a browser or network.
function page(hash = '') {
  const elements = new Map();
  class Element {
    constructor(id, classes = []) {
      this.id = id; this.dataset = {}; this.textContent = ''; this.value = ''; this.checked = false;
      const names = new Set(classes);
      this.classList = {contains: name => names.has(name), remove: name => names.delete(name),
        toggle: (name, force) => {const on = force ?? !names.has(name); on ? names.add(name) : names.delete(name); return on;}};
    }
    set innerHTML(html) {
      this.html = html;
      for (const match of html.matchAll(/<[^>]+\bid="([^"]+)"[^>]*>/g)) {
        const el = new Element(match[1]); el.checked = /\bchecked\b/.test(match[0]); elements.set(el.id, el);
      }
    }
    get innerHTML() {return this.html || '';}
    click() {if (this.onclick) this.onclick();}
    setAttribute(name, value) {this[name] = value;}
    scrollIntoView() {}
    focus() {}
  }
  for (const match of template.slice(0, template.indexOf('<script>')).matchAll(/\bid="([^"]+)"/g)) {
    elements.set(match[1], new Element(match[1]));
  }
  const buttons = nav.map((match, i) => {
    const el = new Element('nav-' + match[1], i ? [] : ['on']); el.dataset.t = match[1]; el.textContent = match[2]; return el;
  });
  const sections = tabs.map(match => {const el = elements.get('tab-' + match[1]); if (match[1] === 'dash') el.classList.toggle('on', true); return el;});
  const location = {hash};
  const document = {
    getElementById: id => elements.get(id), addEventListener() {},
    querySelector(selector) {
      const button = selector.match(/^#nav button\[data-t="([^"]+)"\]$/);
      return button ? buttons.find(b => b.dataset.t === button[1]) : elements.get(selector.slice(1)) || null;
    },
    querySelectorAll: selector => selector === '#nav button' ? buttons : selector === 'section.tab' ? sections : [],
  };
  elements.get('data').textContent = JSON.stringify(fixture());
  const context = vm.createContext({document, location, window: {scrollTo() {}},
    history: {replaceState: (_state, _title, url) => location.hash = url},
    MutationObserver: class {observe() {} disconnect() {}}, Event: class {}});
  // Render relevant panels explicitly below, including the dashboard regression.
  const boot = script.replace(/^renderDash\(\);[^\n]+\n/m, '');
  assert.notEqual(boot, script);
  vm.runInContext(boot, context);
  return {context, elements, buttons, sections, location};
}

for (const entry of ['', '#semi', ...nav.map(x => '#' + x[1])]) {
  const ui = page(entry);
  const expected = entry === '#semi' ? 'flows' : entry.slice(1) || 'dash';
  assert.equal(ui.sections.find(s => s.classList.contains('on')).id, 'tab-' + expected);
  if (entry === '#semi') assert.equal(ui.location.hash, '#flows');
  for (const button of ui.buttons) {
    button.click();
    assert.equal(ui.sections.filter(s => s.classList.contains('on')).length, 1);
    assert.equal(ui.sections.find(s => s.classList.contains('on')).id, 'tab-' + button.dataset.t);
    assert.equal(ui.location.hash, '#' + button.dataset.t);
  }
}

const ui = page('#etf');
ui.context.renderDash();
const dashboard = ui.elements.get('tab-dash').innerHTML;
const dashboardKpis = dashboard.match(/<div class="grid g4 dashboard-kpis">([\s\S]*?)\n  <\/div>/)[1];
assert.equal((dashboardKpis.match(/class="card kpi"/g) || []).length, 3);
assert(!dashboardKpis.includes('KRX 반도체'));
assert(!dashboard.includes('패시브 매도 / 매수 (A:'));
assert.match(dashboardKpis, /코스피 200/);
assert.match(dashboardKpis, /코스닥 150/);
assert(!/semi-kpi|semiA\.total_sell_eok|semiA\.total_buy_eok/.test(template));
assert.match(template, /\.g4\{grid-template-columns:repeat\(auto-fit,minmax\(230px,1fr\)\)\}/);
assert.match(template, /\.dashboard-kpis>\.kpi:first-child\{grid-column:1\/-1\}/);
assert.match(dashboard, /KRX 반도체.*시나리오 B/);
assert.match(dashboard, /삼성전자.*KRX 반도체/);
vm.runInContext('D.semi = null', ui.context);
ui.context.renderDash();
assert.equal((ui.elements.get('tab-dash').innerHTML.match(/class="card kpi"/g) || []).length, 3);
vm.runInContext('D.semi = ' + JSON.stringify(fixture().semi), ui.context);
assert.match(ui.elements.get('hdr-sub').textContent, /미확인.*MSCI 계산 보류/);
ui.context.renderAdhoc();
assert.match(ui.elements.get('tab-adhoc').innerHTML, /환율 검증 필요.*MSCI 계산 보류/);
ui.context.renderEtf();
assert.match(ui.elements.get('etf-tbl').innerHTML, /KODEX 반도체/);
ui.context.showEtf('091160');
assert.match(ui.elements.get('etf-detail').innerHTML, /KRX 반도체/);
assert.match(ui.elements.get('etf-detail').innerHTML, /프록시 ETF 구성종목 1개/);
ui.context.renderFlows();
assert(!ui.elements.get('tab-flows').innerHTML.includes('별도 탭'));
assert.match(ui.elements.get('flow-stock').innerHTML, /KRX 반도체/);
assert.match(vm.runInContext("priceInfo(A.stock_data['084180'])", ui.context), /상장 목록 밖 · 심사 보류/);
assert.equal(vm.runInContext("priceInfo({price_as_of:A.last_daily,review_ready:true,universe_active:true})", ui.context), '');

// The banner is a collapsed warning count only; normal state shows nothing.
vm.runInContext("A.data_quality.warnings = ['검증 <경고>']; A.msci.availability='ready';", ui.context);
ui.context.renderQuality();
assert.match(ui.elements.get('data-quality').innerHTML, /데이터 경고 1건.*검증 &lt;경고&gt;/);
vm.runInContext("A.data_quality.warnings = []", ui.context);
ui.context.renderQuality();
assert.equal(ui.elements.get('data-quality').innerHTML, '');

// KRX review assumptions must survive tab changes and distinguish discretionary outputs.
const transition = {pending: true, forecast_basis: 'GICS', sector_count: 9,
  effective_date: '2026-11-02', classification_expected_date: '2026-10-26',
  sources: [{label: '공식 개정 안내', url: 'https://example.com/notice?a=1&b=2'}]};
const methodology = {name: 'KOSDAQ 150', doc: '현재 GICS 방법론', doc_url: 'https://example.com/methodology',
  universe: '코스닥 보통주', sector: 'GICS', selection: [], adhoc: [], regular: '6·12월',
  notes: '관리종목·공식 유동비율 미수집', classification_transition: transition};
const removed = {code: '352480', name: '씨앤씨<검증>', market_mcap_rank: 309,
  status: '편출(소형주 제외)', note: '코스닥 전체 일평균시총 309위 > 300위 · 재량 제외',
  is_cur: true, cur_weight: .1, avg_mcap: 4e11, avg_trdval: 1e9};
const replacement = {code: '458870', name: '시어스', market_mcap_rank: 231,
  status: '신규편입(소형주 대체)', note: '300위 초과 제외에 따른 유동성 충족 대체',
  avg_mcap: 7e11, mktcap_now: 8e11, avg_trdval: 1e10};
const reset = {code: '000880', name: '한화', status: '유지', is_cur: true,
  avg_mcap: 7e12, mktcap_now: 8e12, review_start: '20260825', review_end: '20261012', n_days: 31,
  review_events: [{type: 'split', effective_date: '20260825'}]};
const review = {name: 'KOSDAQ 150', rules: '산업군 선정 규칙', n_universe: 151,
  n_current: 150, all: [removed, replacement, reset], adds: [replacement], dels: [removed],
  watch_keep: [], watch_new: [], sectors: {}, dropped_sectors: [], excluded_current: [],
  window: {apply: '2026-12-11', ref_date: '20261030', period_start: '20260501', period_end: '20261030'},
  smallcap_rule: {applied: true, discretionary: true, threshold_rank: 300,
    base_adds: 0, base_dels: 0, removed: [removed], replacements: [replacement], unreplaced: []},
  largecap_candidates: [{code: '000001', name: '특례 후보', mcap15_rank: 49, mcap15: 1e12}]};
vm.runInContext(`A.tracking_aum={}; KB.kospi200=${JSON.stringify(methodology)};
  KB.kosdaq150=${JSON.stringify(methodology)}; A.kosdaq150=${JSON.stringify(review)};`, ui.context);
ui.context.renderKrx('kosdaq150', ui.elements.get('tab-kq150'));
const krx = ui.elements.get('tab-kq150').innerHTML;
assert.match(krx, /정기변경 예상 <span class="badge acc">기존 GICS/);
assert.match(krx, /300위 초과 재량 제외 적용<\/b> · 제외 .*씨앤씨&lt;검증&gt;.*309위.*→ 대체 .*시어스.*231위/);
assert.match(krx, /미적용 시 편입 0 · 편출 0/);
assert.match(krx, /대형주 특례 후보 1종목.*자동 편입하지 않음.*특례 후보.*49위/);
assert.match(krx, /계산 가정·한계.*공식 유동비율 미수집/);
assert.match(ui.elements.get('kosdaq150-tables').innerHTML, /코스닥 전체 일평균시총 309위 &gt; 300위 · 재량 제외/);
assert.match(ui.elements.get('kosdaq150-all').innerHTML, /data-sort="7000000000000">.*기업이벤트 반영.*2026-08-25~2026-10-12 · 31매매일 집계/);
for (const key of ['kospi200', 'kosdaq150', 'kospi100', 'kospi200_it']) {
  assert.match(ui.context.modelBadge({key}), /기존 GICS 기준/);
}
assert.doesNotMatch(ui.context.modelBadge({key: 'fn_top10'}), /KRICS/);
ui.context.renderDash();
assert.match(ui.elements.get('tab-dash').innerHTML, /코스피 200.*기존 GICS 기준/);
assert.match(ui.elements.get('tab-dash').innerHTML, /코스닥 150.*기존 GICS 기준/);
for (const button of ui.buttons) button.click();
assert.equal(ui.context.krxScenarioNotice({}), '');
assert.equal(ui.context.krxReviewInfo({review_events: []}), '');
// The engine's primary scenario drives the basis badge of KOSPI 200 and its child indices.
vm.runInContext("A.kospi200.primary_scenario='A'", ui.context);
assert.match(ui.context.krxBasisBadge('kospi200'), /KRICS-A 기준/);
assert.match(ui.context.krxBasisBadge('kospi100'), /KRICS-A 기준/);
assert.match(ui.context.krxBasisBadge('kosdaq150'), /기존 GICS 기준/);
console.log('PASS: dashboard/tabs/data quality retained; KRX discretionary scenario, review period, special candidates and primary-scenario basis badge');
module.exports = {page};
