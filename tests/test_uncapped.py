"""Offline checks for explicit uncapped campaigns. No model requests or browser required."""
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
import json
import shutil
import sqlite3
import subprocess

import pytest

import capacity
import live
import standalone
from meter import Meter, StopBudget, current_loop, is_uncapped, price


CFG = dict(uncapped=True,token_budget=0,budget_usd=0.,loops=4,rounds=1200,topic="测试",
           platforms=["YouTube"],channels=["Agent Reach"],vision="strict",total_seconds=3600000,
           count=1,max_checks=40000,min_seconds=0,max_seconds=0)


@pytest.mark.parametrize("flag",[False, None, 1, "yes", "true"])
def test_no_implicit_opt_in(flag):
    cfg=dict(CFG,uncapped=flag)
    if flag is None:cfg.pop("uncapped")
    assert not is_uncapped(cfg)
    with closing(sqlite3.connect(":memory:")) as db:
        m=Meter(db,"bounded",cfg,lambda *a,**kw:None)
        with pytest.raises(StopBudget):m.reserve("key","planner","",0)
        assert not m.snapshot()["uncapped"] and not m.summary()["calls"]
    assert not is_uncapped(dict(CFG,token_budget=50000))
    assert not is_uncapped(dict(CFG,budget_usd=1))
    assert not is_uncapped(dict(CFG,budget_usd=False))


def test_reservations_receipts_and_recovery(tmp_path):
    events=[]
    def log(event,**kw):events.append((event,kw))
    data=tmp_path/"test.sqlite3"
    with closing(sqlite3.connect(data)) as db:
        m=Meter(db,"example",CFG,log)
        assert m.reserve("plan","planner","x"*200000,0)==1950
        token=current_loop.set(3)
        try:
            assert m.reserve("check","auditor","y",4)==650
            assert m.reserve("initial","reviewer","z",0)==1800
        finally:current_loop.reset(token)
        held=m.snapshot()
        assert held["uncapped"] and held["reserved_tokens"]>200000
        assert held["tokens"]==0 and held["reserved"]==3
        assert held["lanes"][3]["reserved"]==2
        m.receipt("plan","planner",SimpleNamespace(input_tokens=400000,output_tokens=430),{"ok":True})
        m.receipt("check","auditor",SimpleNamespace(input_tokens=12800,output_tokens=45),{"ok":True})
        m.failed("initial",False)
        snap=m.snapshot()
        assert snap["usd"]==pytest.approx(price(400000,430)+price(12800,45)) and snap["usd"]>.50
        assert snap["tokens"]==413275 and snap["lanes"][3]["tokens"]==12845
        assert snap["reserved"]==1 and snap["lanes"][3]["reserved"]==1
        assert all(e["usage"]["uncapped"] for _,e in events)
    with closing(sqlite3.connect(data)) as db:
        recovered=Meter(db,"example",CFG,log)
        assert recovered.snapshot()==snap
        assert recovered.cached("check")=={"ok":True}
        with pytest.raises(StopBudget,match="回执未知"):recovered.cached("initial")
        recovered.failed("initial",True)
        assert recovered.snapshot()["reserved_tokens"]==0
        assert recovered.reserve("repeat","arbitrator","test",2)==450
        assert recovered.totals()==recovered.used


def test_plan_keeps_work_limit_without_fake_token_cap(capsys):
    f=capacity.forecast(CFG)
    assert f["uncapped"] and f["avg_tokens_per_check"] is None
    assert f["checks_limit"]==40000 and f["expected_checks"]==26667
    capacity.explain(CFG)
    out=capsys.readouterr().out
    assert "本地不设 Token 和费用上限" in out and "平均每条可用" not in out
    capped=capacity.forecast(dict(CFG,uncapped=False,token_budget=100000,budget_usd=.5))
    assert not capped["uncapped"] and capped["avg_tokens_per_check"]==3.75


def test_live_and_offline_public_state(tmp_path):
    panel=live.Panel(dict(CFG,campaign="PRIVATE"),tmp_path)
    assert panel.snapshot()["usage"]["uncapped"]
    assert "campaign" not in live.Panel(CFG,tmp_path).snapshot()
    with closing(sqlite3.connect(":memory:")) as db:
        m=Meter(db,"example",CFG,lambda *a,**kw:None)
        m.reserve("one","planner","text",0)
        panel.apply(dict(event="ledger",usage=m.snapshot(),at="2026-01-02T08:00:00+08:00"))
    panel.apply(dict(event="history_index",at="2026-01-02T08:00:01+08:00",status="ready",
                     works=1310,work_rows=1372,aliases=3162,mms_url="PRIVATE"))
    s=panel.snapshot()
    assert s["campaign"] is True and s["usage"]["uncapped"]
    assert s["history"]["works"]==1310 and "PRIVATE" not in json.dumps(s)
    page=standalone.build([s],tmp_path/"report.html").read_text()
    assert "/campaign" not in page and "PRIVATE" not in page and "/api/" not in page
    data=json.loads(page.split('id="recording">')[1].split("</script>")[0])[0]
    assert "campaign" not in data and data["usage"]["uncapped"] and data["usage"]["reserved"]==1
    assert data["history"]["aliases"]==3162 and data["history"]["work_rows"]==1372


@pytest.mark.skipif(not shutil.which("node"),reason="No JS runtime")
def test_dashboard_budget_bars_switch_and_fixed_link():
    page=(Path(__file__).resolve().parents[1]/"static"/"dashboard.html").read_text()
    js=page.split("<script>")[1].split("</script>")[0]
    subprocess.run(["node","--check","-"],input=js,text=True,check=True)
    # Minimal local DOM fixture for the budget and navigation code only.
    script="""
const assert = require('node:assert/strict');
const nodes={}, roles={}, embedded=false, offline=false, viewing=null;
const document={getElementById:id=>nodes[id]??={classList:{toggle(){}},append(...a){this.children=a}},createElement:()=>({})};
const location={pathname:'/monitor'};
let latest={job:'1',status:'running',campaign:'https://example.invalid'}, updateService;
function rows(){}
"""
    script+=js[js.index("const $ ="):js.index("function duration")]
    script+=js[js.index("function gauge"):js.index("function loopState")]
    script+=js[js.index("// BEGIN LIVE POLLING"):js.index("function receive")]
    script+="""
renderLedger({uncapped:true,token_budget:0,budget_usd:0,tokens:21577,usd:.17,reserved_tokens:7,reserved_usd:.01},false);
assert(nodes.tokenBar.hidden && nodes.costBar.hidden);
assert.match(nodes.tokens.textContent,/21,584.*本地无上限/);
assert.match(nodes.cost.textContent,/0.180000.*本地无上限/);
renderLedger({token_budget:200,budget_usd:1,tokens:45,usd:.2,reserved_tokens:5},false);
assert(!nodes.tokenBar.hidden && !nodes.costBar.hidden);
assert.equal(nodes.tokenBar.value,50);
assert.equal(nodes.tokenBar.max,200);
const link=nodes.serviceLinks.children.find(x=>x.href==='/campaign');
assert(link && !link.hidden);
latest={job:'2',status:'running'};updateService();assert(link.hidden);
"""
    subprocess.run(["node","-"],input=script,text=True,check=True)
