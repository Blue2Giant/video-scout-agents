"""Offline DOM checks for Codex Enterprise budgeting across the three local web pages."""
from pathlib import Path
from shutil import which
import subprocess

import pytest


pytestmark = pytest.mark.skipif(not which("node"), reason="Node required to test UI scripts")
STATIC = Path(__file__).resolve().parents[1] / "static"
DOM = r"""
const assert=require('node:assert/strict');
class Element {
  constructor(){
    this.children=[];this.nodes={};this.dataset={};this.checked=false;
    this.textContent=this.value='';this.validity={badInput:false};
    this.classList={toggle(){},remove(){}};
  }
  get childElementCount(){return this.children.length}
  get lastElementChild(){return this.children.at(-1)}
  append(...xs){for(const x of xs) if(x instanceof Element)x.parentElement=this;this.children.push(...xs)}
  remove(){this.parentElement.children=this.parentElement.children.filter(x=>x!==this)}
  replaceChildren(...xs){this.children=xs}
  checkValidity(){return true}
  querySelector(q){return this.nodes[q]??=new Element()}
  querySelectorAll(){return []}
  setAttribute(key,value){(this.attrs??={})[key]=String(value)}
  removeAttribute(){}
  addEventListener(){}
  cloneNode(){return new Element()}
}
const window=new Element(),document=new Element(),location={pathname:'/'};
document.getElementById=id=>document.querySelector(id);
document.createElement=()=>new Element();
document.createElementNS=()=>new Element();
document.getElementById('category').content={firstElementChild:new Element()};
document.body=new Element();window.scrollTo=()=>{};
const matchMedia=()=>({matches:false});
const scheduled=[];
const setTimeout=f=>scheduled.push(f),clearTimeout=()=>{};
const profile={provider:'codex-enterprise',plan_account:'test-profile',model:'test-model'};
const usage={tokens:80,reserved_tokens:10,token_budget:100,uncapped:false};
"""


def run(page, stop, checks):
    html = (STATIC / (page + ".html")).read_text(encoding="utf-8")
    assert "https://developers.openai.com/codex/enterprise/access-tokens" in html
    assert "Codex 企业额度" in html and "企业权限说明" in html
    assert "企业工作区设置和账单" in html and "不自动切回付费网关" in html
    script = html.split("<script>", 1)[1].split("</script>", 1)[0]
    assert stop in script
    result = subprocess.run(["node", "-"], input=DOM + script.rsplit(stop, 1)[0] + checks,
                            text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_enterprise_form_omits_usd_and_validates_resume_provider():
    run("studio", "update();", r"""
global.fetch=async url=>({ok:true,json:async()=>({...profile,jobs:[]})});
(async()=>{
  await update();
  assert.match($('model').textContent,/Codex 企业额度.*test-profile/);
  assert.equal($('planNotice').hidden,false);
  global.fetch=async (url,options)=>{
    assert.equal(url,'/api/plan');
    const fields=JSON.parse(options.body);
    assert(!('budget_usd' in fields));
    return {ok:true,json:async()=>({draft:'example',fields,topics:fields.topics,channels:['test']})};
  };
  fill({count:'4',topics:['甲','乙'],budget_suggestion:{token_budget:'100',budget_usd:0.5}});
  $('budget_usd').validity.badInput=true;
  await scheduled.at(-1)();
  assert.match($('warnings').textContent,/无法按美元限额/);
  assert.match($('groupBudget').textContent,/100 Token/);
  assert.doesNotMatch($('groupBudget').textContent,/\$|美元/);
  assert(!$('start').disabled);
  assert($('usdField').hidden&&$('budget_usd').disabled);
  assert.equal(readPlan().token_budget,100);
  assert(!('budget_usd' in readPlan()));
  current='old';checkpoint={...profile};restoreState={revision:'test',ledger:true,usage:{total_tokens:90}};
  budgetFields();
  assert.match($('allowance').textContent,/10 Token/);
  assert.doesNotMatch($('allowance').textContent,/\$|美元/);
  assert(!('budget_usd' in readPlan()));
  checkpoint={};
  assert.throws(()=>readPlan(),/原任务/);
  current='';checkpoint=null;planEnabled=false;
  setBudgetMode();budgetFields();
  assert(!$('usdField').hidden&&!$('budget_usd').disabled);
  assert.throws(()=>readPlan(),/预算/);
  $('budget_usd').value='0.5';$('budget_usd').validity.badInput=false;
  assert.equal(readPlan().budget_usd,0.5);
})().catch(e=>{console.error(e);process.exitCode=1});
""")


def test_enterprise_dashboard_keeps_tokens_hides_money_and_restores_demo():
    run("dashboard", "$('seek').oninput", r"""
renderLedger(usage,false,true);
renderLanes({...profile,usage});
assert.match($('usageSummary').textContent,/80 Token.*10 Token/);
assert.doesNotMatch($('usageSummary').textContent,/\$/);
assert($('costGauge').hidden&&$('laneFees').hidden&&!$('planUsage').hidden);
assert.equal($('tokenBar').value,90);
assert.equal($('roles').children[0].children[5].hidden,true);
renderLedger({...usage,usd:.5,budget_usd:1},true,false);
renderLanes({usage});
assert.match($('usageSummary').textContent,/模拟.*\$/);
assert(!$('costGauge').hidden&&!$('laneFees').hidden&&$('planUsage').hidden);
assert.equal($('roles').children[0].children[5].hidden,false);
""")


def test_enterprise_campaign_renders_without_price_fields():
    run("campaign", "poll();", r"""
const tasks=[{...usage,topic:'sample',lanes:[{loop:0,tokens:80}]}];
render({...profile,...usage,shared_budget:true,tasks});
assert.equal($('availableBudget').textContent,'扣除预留后剩余 10 Token');
assert.doesNotMatch($('budgetMode').textContent,/\$|美元/);
assert($('moneyUsage').hidden&&!$('planUsage').hidden);
assert($('categories').children[0].querySelector('.costField').hidden);
assert($('laneRows').children[0].lastElementChild.hidden);
render({provider:'other',tasks});
assert(!$('moneyUsage').hidden&&$('planUsage').hidden);
assert(!$('laneRows').children[0].lastElementChild.hidden);
""")


def test_worker_meter_uses_measured_occupancy_only():
    run("dashboard", "$('seek').oninput", r"""
const state={status:'running',mode:'live',progress:{inflight:27},loops:[{loop:1,stage:'review'}],
  queue:{active_checks:27,stage_workers:{link:{active:2,limit:3},review:{active:0,limit:4},visual:{active:4,limit:4}}}};
renderMonitor(state);
assert(!$('workerLoad').hidden);
assert.equal($('linkWorkers').textContent,'2 / 3');
assert.equal($('reviewWorkers').textContent,'0 / 4');
assert.equal($('visualWorkers').textContent,'4 / 4');
assert.equal($('linkLoad').value,2);
assert.equal($('linkLoad').max,3);
assert.equal($('reviewWorkers').dataset.busy,'false');
assert.equal($('visualWorkers').dataset.busy,'true');
assert.equal($('phase').textContent,'核验链接 · 复审');
assert.equal($('inflight').textContent,'27');
renderMonitor({...state,vision:'metadata',mode:'replay'});
assert.equal($('visualWorkers').textContent,'未启用');
assert($('visualLoad').hidden);
assert(!distributionVisible({queue:{active_checks:27}}));
assert.equal($('phase').textContent,'初审');
assert.equal($('linkWorkers').textContent,'—');
for(const update of [{mode:'demo'},{mode:'replay',provider:'offline-demo'},{status:'finished'},{mode:'archive'}])
  assert(!distributionVisible(update));
function distributionVisible(update){
  renderMonitor({...state,...update});
  return !$('workerLoad').hidden;
}
""")


def test_growth_lines_follow_rounds_and_switch_origin_and_stage():
    run("dashboard", "$('seek').oninput", r"""
const data={raw:180,valid:92,fresh:45,checked:40,page:27,initial:23,frames:19,distinct:15,visual:12,accepted:10};
latest={job:'A',round:3,loops:[{loop:1},{loop:2}],vision:'strict',funnel:{1:data,2:data}};
curveHistory={job:'A',points:[{1:[60,30,20,15,7,6,5,4,3,2]},{1:Object.values(data)}]};
const read=()=>$( 'curveStages').children.map(el=>el.children[2].textContent);
const lines=()=>$('curveLines').children.map(p=>p.attrs.d);
renderCurve(latest);
assert.deepEqual(read(),['360','184','90','80','54','46','38','30','24','20']);
assert.equal(new Set($('curveLines').children.map(p=>p.attrs.stroke)).size,10);
assert.equal(lines().length,10);
assert(lines().every(d=>d.startsWith('M0.00 300.00') && d.split('L').length===4));
assert.equal($('curveStages').children[0].children[3].textContent,'+180');
assert.equal($('curveRates').textContent,'第 3 轮 · 有效链接率 51.1% · 去重新增率 48.9%');
$('curvePlot').onkeydown({key:'ArrowLeft',preventDefault(){}});
assert.equal($('curveRound').textContent,'第 2 轮');
assert.equal($('curveRates').textContent,'第 2 轮 · 有效链接率 51.7% · 去重新增率 40.3%');
assert.equal(read()[0],'180');
assert.equal($('curveStages').children[0].children[3].textContent,'+120');
$('curveLoop').value='2';$('curveLoop').onchange();
assert.equal(read()[0],'180');
assert.deepEqual(curveModel.values[1],Array(10).fill(0));
$('curveStages').children[6].onfocus();
assert.match($('curveDetail').textContent,/预览画面/);
$('curveStages').children[0].onclick();
assert.equal(lines()[0],'');
$('curveReview').onclick();
assert.equal(lines().filter(Boolean).length,7);
$('curveVision').onclick();
assert.equal(lines().filter(Boolean).length,5);
$('curveAll').onclick();
assert.equal(lines().filter(Boolean).length,10);
renderCurve({...latest,job:'B',vision:'metadata',round:1});
assert.deepEqual(read(),['360','184','90','80','54','46','20']);
renderCurve({...latest,job:'C'});
assert($('curveRates').hidden);
assert(!lines().some(Boolean)); // missing history must not invent earlier values
renderCurve({...latest,job:'D',round:1,funnel:{}});
assert.equal($('curveRates').textContent,'第 1 轮 · 有效链接率 — · 去重新增率 —');
renderCurve({job:'legacy'});
assert($('retention').hidden);
""")
