"""Read-only campaign rendering checks without a web server or browser."""
from pathlib import Path
import shutil
import subprocess

import pytest

PAGE = (Path(__file__).resolve().parents[1]/"static"/"campaign.html").read_text(encoding="utf-8")
SCRIPT = PAGE.split("<script>", 1)[1].split("</script>", 1)[0]


def test_campaign_has_only_status_and_confirmed_pause_requests():
    assert SCRIPT.count("fetch(")==2
    assert "fetch('/api/campaign'" in SCRIPT
    assert "setTimeout(poll,1000)" in SCRIPT
    assert "'/history/'+t.job+'.xlsx'" in SCRIPT
    assert 'href="/monitor"' in PAGE
    assert SCRIPT.count("method:'POST'")==1 and "fetch('/api/stop'" in SCRIPT
    assert "JSON.stringify({job,launch})" in SCRIPT and "if(!confirm(" in SCRIPT
    for bad in ("innerHTML","localStorage","eval(","document.write(","action="):
        assert bad not in PAGE


@pytest.mark.skipif(not shutil.which("node"),reason="Optional DOM smoke test needs Node.js")
def test_campaign_independent_quotas_and_rendering():
    dom=r"""
const assert=require('node:assert/strict');
class Element{
  constructor(){this.children=[];this.dataset={};this.attrs={};this.nodes={};
    this.classList={toggle:(key,value)=>this.attrs[key]=value};}
  get lastElementChild(){return this.children.at(-1)}
  append(e){e.parent=this;this.children.push(e)}
  remove(){this.parent.children.splice(this.parent.children.indexOf(this),1)}
  querySelector(q){return this.nodes[q]??=new Element()}
  setAttribute(k,v){this.attrs[k]=v}
  removeAttribute(k){delete this.attrs[k];delete this[k]}
  cloneNode(){return new Element()}
  scrollIntoView(){}
}
const root=new Element(),document={getElementById:id=>root.querySelector(id),createElement:()=>new Element()};
document.getElementById('category').content={firstElementChild:new Element()};
"""
    checks=r"""
assert.equal(hms(0),'00:00:00');
assert.equal(hms(20000*3600+119),'20000:01:59');
assert.equal(hms(null),'—');
assert.equal(pct(1-1/3600000),'>99.99%');
assert.equal(pct(1/3600000),'<0.01%');
assert.equal(pct(1),'100.00%');
assert.equal(aggregate([]).gap,null);
assert.equal(aggregate([{target_seconds:3600,seconds:null}]).gap,null);
assert.equal(aggregate([{target_seconds:0,seconds:3600}]).gap,null);
render({tasks:[]});
assert.equal($('content').hidden,true);
const tasks=['甲','乙','丙','丁'].map((topic,i)=>({topic,job:'20261201-12340'+i+'-a1b2c3',
 status:['finished','running','waiting','waiting'][i],seconds:[3960000,1800000,0,0][i],
 count:i,checked:3*i,target_seconds:3600000,tokens:40*i,usd:.03*i,reserved_tokens:500*i,xlsx:i===0,
 lanes:[{loop:0,stage:'done',tokens:10,seconds:0,usd:.01,reserved_tokens:0},
 {loop:1,stage:'visual',won:1,seconds:1800000,tokens:30,usd:.02,reserved_tokens:500}]}));
const data={title:'<img>',model:'model',provider:'provider',platform:'YouTube',active:tasks[1].job,baseline:{work_rows:100,works:98,aliases:200,indexed:3},tasks};
render(data);
assert.equal($('title').textContent,'<img>');
assert.equal($('content').hidden,false);
assert.equal($('duration').textContent,'1600:00:00');
assert.equal($('gap').textContent,'2500:00:00');
assert.equal($('percent').textContent,'37.50%');
assert.equal($('met').textContent,'1 / 4 个分类达标');
assert.equal($('spent').textContent,'240');
render({...data,shared_budget:true,uncapped:false,token_budget:4000,budget_usd:.6,
  tasks:tasks.map(t=>({...t,reserved_usd:.01}))});
assert.equal($('reservedUsd').textContent,'预留 $0.040000');
assert.equal($('availableBudget').textContent,'扣除预留后剩余 760 Token · $0.380000');
render(data);
assert.equal($('availableBudget').textContent,'');
assert.equal($('works').textContent,'98');
assert.equal($('monitor').hidden,false);
const cards=$('categories').children;
assert.equal(cards.length,4);
assert.equal(cards[0].querySelector('a').href,'/history/'+tasks[0].job+'.xlsx');
assert.equal(cards[1].querySelector('a').hidden,true);
assert.equal($('laneTitle').textContent,'乙 · 执行明细');
assert.deepEqual($('laneRows').children[1].children.map(c=>c.textContent),
 ['Loop 1','画面复审','1','500:00:00','100.00%','30','75.00%','500','$0.020000']);
cards[0].querySelector('button').onclick();
assert.equal($('laneTitle').textContent,'甲 · 执行明细');
data.active=tasks[2].job;
tasks[2].lanes=[];
tasks[0].job='../../untrusted';
render(data);
assert.equal(cards[0].querySelector('a').hidden,true);
assert.equal(cards[0].querySelector('a').href,undefined);
assert.equal($('laneTitle').textContent,'甲 · 执行明细');
$('follow').onclick();
assert.equal($('laneTitle').textContent,'丙 · 执行明细');
assert.equal($('laneRows').children.length,0);
assert.equal($('laneEmpty').hidden,false);
const timeouts=[];
global.fetch=async()=>{throw Error('disconnected')};
global.setTimeout=(fn,ms)=>timeouts.push(ms);
global.clearTimeout=()=>{};
(async()=>{
  await poll();
  assert.equal($('alert').hidden,false);
  assert.equal($('monitor').hidden,true);
  assert.equal(timeouts.at(-1),1000);
  global.fetch=async()=>({ok:true,json:async()=>data});
  await poll();
  assert.equal($('alert').hidden,true);
  assert.equal($('monitor').hidden,false);
  assert.equal(timeouts.at(-1),1000);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    result=subprocess.run(["node","-"],input=dom+SCRIPT.rsplit("poll();",1)[0]+checks,
                          text=True,capture_output=True,timeout=8)
    assert result.returncode==0,result.stderr
