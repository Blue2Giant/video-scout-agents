"""Exercise the SDK and smolagents with a scripted, network-free gateway."""
import json, socket, sqlite3, threading
from types import SimpleNamespace

import httpx2
from openai import OpenAI
import pytest

import agents, recovery, review
from meter import Meter, StopBudget, current_loop, price

CFG=dict(loops=4,token_budget=500000,budget_usd=2.,vision="strict",min_seconds=0,max_seconds=0,
         must=[],exclude=[],topic="工笔",scope="测试")
SECRET="NEVER_LOG_FIXTURE_SECRET"

def payload(*ids):
    return dict(spec=review.spec(CFG),rows=[dict(n=n,title="样本") for n in ids])

def good(*ids):
    return dict(results=[dict(n=n,verdict="yes",why="明确主题") for n in ids])

@pytest.fixture
def sim(monkeypatch,tmp_path):
    s=SimpleNamespace(script=[],sent=[],events=[],delays=[])
    def deny(*a,**k):pytest.fail("Unexpected network request")
    monkeypatch.setattr(socket.socket,"connect",deny)
    monkeypatch.setattr(socket,"getaddrinfo",deny)
    def log(event,**data):
        assert SECRET not in str(data)
        s.events.append(dict(event=event,**data))
    def respond(request):
        body=json.loads(request.content)
        s.sent.append(body)
        if not s.script:pytest.fail("Unexpected extra model request")
        reply=s.script.pop(0)
        if isinstance(reply,Exception):raise reply
        if isinstance(reply,int) or isinstance(reply,tuple):
            status,delay,code=(reply,"0","other") if isinstance(reply,int) else reply
            return httpx2.Response(status,headers={"Retry-After":delay},json=dict(error=dict(message=SECRET,code=code)))
        result=dict(id="r",object="response",created_at=1,status="completed",model=body["model"],
                    usage=dict(input_tokens=300,output_tokens=40,total_tokens=340),
                    output=[dict(id="fc",type="function_call",name="final_answer",call_id="call1",
                                 arguments=json.dumps(reply),status="completed")])
        if isinstance(reply,str):
            if reply=="incomplete":result.update(status="incomplete",incomplete_details=dict(reason="max_output_tokens"))
            elif reply=="mismatch":result["model"]=SECRET
            elif reply=="filtered":result.update(status="incomplete",incomplete_details=dict(reason="content_filter"))
            elif reply=="missing":result["usage"]=None
            elif reply=="notool":result["output"]=[]
            elif reply=="bad":result["output"][0]["arguments"]="{"+SECRET
            else:pytest.fail("Unknown mock case")
        return httpx2.Response(200,json=result)
    client=OpenAI(api_key=SECRET,base_url="https://example.invalid/v1",max_retries=0,
                  http_client=httpx2.Client(transport=httpx2.MockTransport(respond),trust_env=False))
    monkeypatch.setattr(agents,"connect",lambda:client)
    def restart():
        if hasattr(s,"db"):s.db.close()
        s.db=sqlite3.connect(tmp_path/"ledger.sqlite",check_same_thread=False)
        s.team=agents.Team(log)
        s.team.meter=Meter(s.db,"job",dict(CFG),log)
        s.team.meter.turn=10
        s.team.stop=SimpleNamespace(is_set=lambda:False,wait=s.delays.append)
    s.restart=restart
    s.review=lambda *ids:s.team.decide("reviewer",payload(*ids))
    s.logs=lambda event:[e for e in s.events if e["event"]==event]
    marker=current_loop.set(4)
    try:
        restart()
        yield s
        assert not s.script
        assert s.team.meter.used==s.team.meter.totals()
        assert not s.team.meter.inflight
    finally:
        current_loop.reset(marker)
        s.db.close()
        client.close()

@pytest.mark.parametrize("bad,code",[("bad","invalid_json"),("incomplete","truncated"),
                                     ("notool","tool_shape"),(good(1,1),"row_mismatch")])
def test_invalid_receipt_retried_once_and_billed(sim,bad,code):
    sim.script=[bad,good(1,2)]
    assert sim.review(1,2)==good(1,2)
    assert sim.sent[0]==sim.sent[1]
    assert len(sim.delays)==1
    retry,=sim.logs("model_retry")
    assert (retry["code"],retry["loop"],retry["round"],retry["attempt"])==(code,4,10,2)
    sim.restart()
    assert sim.review(1,2)==good(1,2)
    meter=sim.team.meter
    assert meter.snapshot()["lanes"][4]["tokens"]==680
    assert meter.snapshot()["usd"]==pytest.approx(2*price(300,40))
    assert [r["status"] for r in meter.summary()["calls"]]==["invalid","done"]

def test_split_then_resume_after_partial_paid_success(sim):
    sim.script=["bad","bad",good(1,2),401]
    with pytest.raises(agents.ModelPause) as paused:sim.review(1,2,3,4)
    assert paused.value.code=="http_401"
    assert len(sim.sent)==4
    sim.restart()
    sim.script=[good(3,4)]
    assert sim.review(1,2,3,4)==good(1,2,3,4)
    assert len(sim.sent)==5
    assert sim.team.meter.snapshot()["tokens"]==4*340
    assert [e["count"] for e in sim.logs("model_split")]==[4,4]
    assert sim.review(1,2,3,4)==good(1,2,3,4)

def test_legacy_invalid_split_reuses_sibling_and_pending_result(sim):
    meter=sim.team.meter
    key=meter.key("reviewer",payload(1,2))
    meter.reserve(key,"reviewer","{}",0)
    meter.receipt(key,"reviewer",SimpleNamespace(input_tokens=1038,output_tokens=1183),None)
    sim.restart()
    sim.script=["bad","bad","bad",good(2)]
    result=sim.review(1,2)
    assert "_pending" in result["results"][0] and result["results"][1]==good(2)["results"][0]
    sim.restart()
    assert sim.review(1,2)==result and len(sim.sent)==4
    assert sim.team.meter.snapshot()["tokens"]==2221+4*340

@pytest.mark.parametrize("failure,code",[
    (401,"http_401"),(403,"http_403"),((429,"60","insufficient_quota"),"quota"),
    ((429,"80","other"),"rate_limit"),("mismatch","model_mismatch")])
def test_configuration_failures_do_not_retry_or_leak(sim,failure,code):
    sim.script=[failure]
    with pytest.raises(agents.ModelPause) as caught:sim.review(5)
    assert caught.value.code==code and not caught.value.unknown
    assert SECRET not in str(caught.value) and "Loop 4" in str(caught.value)
    assert len(sim.sent)==1 and not sim.delays
    assert not sim.team.meter.snapshot()["reserved"]
    assert sim.team.meter.snapshot()["tokens"]==(340 if failure=="mismatch" else 0)

@pytest.mark.parametrize("failure",[408,503,httpx2.ReadTimeout(SECRET),"missing"])
def test_uncertain_review_archived_once_and_next_batch_runs(sim,failure):
    sim.script=[failure,good(6)]
    team=sim.team
    key=team.meter.key("reviewer",payload(5,3,4))
    held=sim.review(5,3,4)
    assert [r["n"] for r in held["results"]]==[5,3,4]
    assert all("回执未知" in r["_pending"] and "verdict" not in r for r in held["results"])
    event,=sim.logs("model_skip")
    assert event["unknown"] and event["ids"]==[5,3,4] and event["count"]==3
    assert not sim.logs("model_pause") and not sim.delays
    assert recovery.outstanding(sim.db,"job")==0
    archived=sim.db.execute("SELECT key,rowid,status FROM calls").fetchone()
    assert archived==(key+":"+str(archived[1]),archived[1],"reserved")
    assert team.meter.recovery(key)=="unconfirmed"
    assert team.meter.snapshot()["reserved_tokens"]>0 and team.meter.snapshot()["tokens"]==0
    assert sim.review(6)==good(6)
    before=team.meter.snapshot()
    assert before["tokens"]==340 and before["lanes"][4]["reserved"]==1
    sim.restart()
    assert sim.review(5,3,4)==held and len(sim.sent)==2
    assert sim.team.meter.snapshot()==before
    with pytest.raises(StopBudget):sim.team.meter.reserve(key,"reviewer","{}",0)

@pytest.mark.parametrize("role",["auditor","arbitrator"])
def test_uncertain_image_review_archived_across_restart(sim,role):
    sim.script=[502]
    payload=dict(n=2,evidence="digest")
    decision=sim.team.decide(role,payload,["data:image/jpeg;base64,AAAA"])
    assert "回执未知" in decision["_pending"] and "verdict" not in decision
    sim.restart()
    assert sim.team.decide(role,payload,["data:image/jpeg;base64,AAAA"])==decision
    assert recovery.outstanding(sim.db,"job")==0 and len(sim.sent)==1
    assert sim.team.meter.snapshot()["reserved"]==1

def test_visual_retry_doubles_output_reservation_without_exceeding_budget(sim):
    valid=dict(verdict="yes",hits=[1,2],why="样本")
    sim.script=["incomplete",429,valid]
    assert sim.team.decide("auditor",dict(n=1))==valid
    assert [req["max_output_tokens"] for req in sim.sent]==[650,1300,1300]
    a,b,c=[event["usage"] for event in sim.logs("reserve")]
    assert b==c and b["reserved_tokens"]==a["reserved_tokens"]+650
    assert b["reserved_usd"]==pytest.approx(a["reserved_usd"]+650*7.5/1e6)
    assert b["tokens"]==340 and sim.team.meter.snapshot()["tokens"]==680
    sim.team.meter.cfg.update(token_budget=680+340+a["reserved_tokens"]+60)
    sim.script=["incomplete",valid]
    assert sim.team.decide("auditor",dict(n=2))==valid
    assert sim.sent[-1]["max_output_tokens"]==710

def test_uncertain_planner_blocks_automatic_resend(sim):
    sim.script=[503]
    with pytest.raises(agents.ModelPause) as caught:sim.team.decide("planner",dict(loops=4))
    assert caught.value.code=="unconfirmed" and caught.value.unknown
    assert recovery.outstanding(sim.db,"job")==1
    sim.restart()
    with pytest.raises(StopBudget):sim.team.decide("planner",dict(loops=4))
    assert not sim.logs("model_skip")

def test_filtered_response_has_receipt_and_is_not_replayed(sim):
    sim.script=["filtered",good(6)]
    result=sim.review(2,4)
    assert all("_pending" in r and "verdict" not in r for r in result["results"])
    assert sim.team.meter.snapshot()["tokens"]==340 and not sim.team.meter.snapshot()["reserved"]
    assert sim.review(6)==good(6)
    sim.restart()
    assert sim.review(2,4)==result and len(sim.sent)==2

def test_systemic_uncertainty_opens_circuit_and_keeps_all_estimates(sim):
    sim.script=[503,503,503]
    assert "_pending" in sim.review(1)["results"][0]
    assert "_pending" in sim.review(2)["results"][0]
    with pytest.raises(agents.ModelPause,match="连续 3 次"):sim.review(3)
    with pytest.raises(agents.ModelPause,match="连续 3 次"):sim.review(4)
    sim.restart()
    assert all("_pending" in sim.review(i)["results"][0] for i in range(1,4))
    assert len(sim.sent)==3 and sim.team.meter.snapshot()["reserved"]==3
    assert recovery.outstanding(sim.db,"job")==0

@pytest.mark.parametrize("script,disposition",[
    (["bad","bad"],"pending"),(["filtered"],"filtered"),(["bad",503],"unconfirmed"),
])
def test_crash_before_trace_does_not_reissue_billable_review(sim,script,disposition):
    sim.script=script.copy()
    key=sim.team.meter.key("reviewer",payload(1))
    def crash(event,**data):
        if event in ("reviewer","model_failure") and not sim.script:
            raise SystemExit("simulated exit after ledger commit")
    sim.team.meter.log=crash
    with pytest.raises(SystemExit):sim.review(1)
    sim.restart()
    assert sim.team.meter.recovery(key)==disposition
    assert "_pending" in sim.review(1)["results"][0]
    assert len(sim.sent)==len(script) and recovery.outstanding(sim.db,"job")==0
    assert sim.team.meter.snapshot()["reserved"]==int(disposition=="unconfirmed")

def test_temporary_connection_and_429_backoff(sim):
    sim.script=[httpx2.ConnectTimeout(SECRET),(429,"7","limit"),good(1)]
    assert sim.review(1)==good(1)
    assert 1<=sim.delays[0]<2 and sim.delays[1]==7
    assert sim.team.meter.snapshot()["tokens"]==340
    assert [r["code"] for r in sim.logs("model_retry")]==["connect","rate_limit"]

def test_stop_and_budget_are_checked_during_backoff(sim):
    sim.team.stop.wait=lambda delay:True
    sim.script=[429]
    with pytest.raises(StopBudget,match="停止"):sim.review(1)
    sim.team.stop.wait=lambda delay:sim.team.meter.cfg.update(token_budget=1)
    sim.script=["bad"]
    with pytest.raises(StopBudget,match="预算"):sim.review(2)
    assert len(sim.sent)==2 and sim.team.meter.snapshot()["tokens"]==340

def test_backoff_does_not_hold_slot_and_attempt_count_is_bounded(sim):
    sim.team.slots=threading.BoundedSemaphore(1)
    def wait(delay):
        assert sim.team.slots.acquire(blocking=False)
        sim.team.slots.release()
    sim.team.stop.wait=wait
    sim.script=[429]*3
    with pytest.raises(agents.ModelPause,match="尝试 3 次"):sim.review(1)
    assert not sim.team.meter.summary()["calls"]

def test_invalid_items_remain_unselected_and_circuit_is_role_specific(sim,monkeypatch):
    monkeypatch.setattr(review,"matches",lambda *a:False)
    monkeypatch.setattr(review,"known",lambda *a:False)
    def classify(n):
        row=dict(n=n,status="原页通过",title="样本",description="",seconds=300)
        return review.classify(CFG,sim.team,None,[row])[0]
    sim.script=["bad"]*4+[good(3)]+["bad"]*6
    for n in (1,2,3,4,5):
        r=classify(n)
        if n==3:assert r["status"]=="原页通过" and r["initial"]=="yes"
        else:assert r["status"]=="待核验" and "initial" not in r
    with pytest.raises(agents.ModelPause,match="连续 3 次"):classify(6)
    with pytest.raises(agents.ModelPause,match="连续 3 次"):classify(7)
    assert [e["streak"] for e in sim.logs("model_skip")]==[1,2,1,2,3]
    sim.restart()
    assert classify(6)["status"]=="待核验"

@pytest.mark.parametrize("near",[False,True])
def test_invalid_image_review_and_arbitration_are_held(sim,monkeypatch,near):
    monkeypatch.setattr(review,"known",lambda *a:False)
    monkeypatch.setattr(review,"montage",lambda *a:"data:image/jpeg;base64,AAAA")
    monkeypatch.setattr(review,"check",lambda *a:dict(status="原页通过",uid="other",seconds=15))
    frames=[(n,None) for n in range(5)]
    monkeypatch.setattr(review,"sample",lambda *a:(frames,""))
    match=dict(uid="other",score=.8,matched=2,similar_title=False,high=False,url="offline",title="样本")
    index=SimpleNamespace(mem=None,encode=lambda f:([1,2,3],None),ids=[],
                          nearest=lambda *a:[match] if near else [])
    sim.script=["bad","bad"]
    for _ in range(2):
        r=dict(n=1,seconds=15,status="原页通过")
        review.visual(CFG,sim.team,index,r,frames,"",lambda *a,**kw:None)
        assert r["status"]==("疑似重复" if near else "视觉待核验")
        assert "verdict" not in r and "arbitration" not in r
        assert "待核" in r["visual"]
        sim.restart()
    assert len(sim.sent)==2

def test_unavailable_plan_pauses_without_inventing_a_branch(sim):
    sim.script=["bad","bad"]
    with pytest.raises(agents.ModelPause,match="规划"):sim.team.decide("planner",dict(loops=4))
    assert not sim.logs("model_skip")
