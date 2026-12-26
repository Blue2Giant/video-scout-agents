"""Offline, per-source and per-candidate failure injection. No real jobs or providers."""
import json
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest
from smolagents.utils import AgentGenerationError

import review
from agents import ModelPause
from coordinator import Coordinator
from import_rows import InputError
from meter import StopBudget
from scout import execute, parse
from test_memory import items,photos
from test_scout import FakeTeam,fake_check

YT="Agent Reach"
WEB="SearXNG"
SECRET="signed-preview?key=SECRET"

def options(checks=3,vision="metadata"):
    return parse(["体操","--platform","YouTube","--channel",YT,"--rounds","1","--loops","1",
                  "--count",str(checks),"--max-checks",str(checks),"--vision",vision])

def search(plan,pages,limit,channels):
    src,=channels
    return [dict(r,source=src) for r in items(1,8)],[]

def errors(folder):
    raw=(folder/"trace.jsonl").read_text()
    assert SECRET not in raw and SECRET not in (folder/"report.json").read_text()
    return [e for e in map(json.loads,raw.splitlines()) if e["event"]=="item_error"]

def generation_error():
    return AgentGenerationError(SECRET,SimpleNamespace(log_error=lambda *a:None))

def test_failed_channel_does_not_drop_other_engines_or_leave_tickets(tmp_path):
    folder=tmp_path/"job"
    calls=[]
    def source(plan,pages,limit,channels):
        src,=channels
        calls.append(src)
        if src==YT:raise subprocess.TimeoutExpired(SECRET,55)
        raw,_=search(plan,pages,limit,channels)
        return [None,{"url":SECRET},dict(source=src,url=123),*raw[:2]],[
            dict(source=src,note="部分异常 Bing 超时",failures=[dict(engine="Bing",reason="超时")],fallback=True)]
    result=execute(dict(options(),channels=[YT,WEB]),folder,FakeTeam,source,fake_check)
    assert sorted(calls)==sorted([YT,WEB])
    assert result["selected"]==[1,2] and result["status"]["seconds"]==130
    assert {r["source"]:r["rows"] for r in result["channels"]}=={YT:0,WEB:2}
    events={e["code"]:e for e in errors(folder)}
    assert events["search_partial"]["fallback"] and events["search_partial"]["source"]==WEB
    assert events["search_error"]["source"]==YT and events["search_invalid"]["count"]==3
    assert all(e["loop"]==e["round"]==1 for e in events.values())

def test_detail_failure_isolated_and_never_sent_to_model(tmp_path):
    folder=tmp_path/"job"
    def verify(row):
        if row["n"]==1:raise TimeoutError(SECRET)
        if row["n"]==2:return dict(fake_check(row),seconds="3600")
        if row["n"]==3:return dict(fake_check(row),n=123)
        if row["n"]==4:return dict(fake_check(row),status="入选")
        return fake_check(row)
    class Team(FakeTeam):
        def decide(self,name,data):
            if name=="reviewer":assert [r["n"] for r in data["rows"]]==[5]
            return super().decide(name,data)
    result=execute(options(5),folder,Team,search,verify)
    assert result["selected"]==[5] and result["status"]["seconds"]==65
    assert {e["n"] for e in errors(folder) if e["role"]=="verify"}=={1,2,3,4}
    assert result["supply"]["reserved"]==0

def test_partial_decisions_keep_other_candidates_and_skip_already_logged_pending(tmp_path):
    folder=tmp_path/"job"
    class Team(FakeTeam):
        def decide(self,name,data):
            result=super().decide(name,data)
            if name=="reviewer":
                responses=result["results"]
                responses[0]=dict(n=1,_pending="模型层已记录，保留待核")
                responses[1]["verdict"]="maybe"
                responses.extend([None,dict(responses[2])])
            return result
    result=execute(options(4),folder,Team,search,fake_check)
    assert result["selected"]==[4] and result["status"]["seconds"]==65
    assert all(r["model_pending"] for r in result["records"][:3])
    assert [e["n"] for e in errors(folder)]==[2,3]

def test_model_failure_does_not_stop_next_batch(tmp_path):
    folder=tmp_path/"job"
    class Team(FakeTeam):
        def decide(self,name,data):
            if name=="reviewer" and data["rows"][0]["n"]==1:raise generation_error()
            return super().decide(name,data)
    result=execute(dict(options(13),checks_per_round=13),folder,Team,
                   lambda *a:([dict(r,source=YT) for r in items(0,13)],[]),fake_check)
    assert result["selected"]==[13] and result["status"]["seconds"]==65
    assert result["supply"]["reserved"]==0
    event,=errors(folder)
    assert event["role"]=="reviewer" and event["count"]==12

def test_preview_and_visual_errors_are_local(tmp_path,monkeypatch):
    folder=tmp_path/"job"
    class Team(FakeTeam):
        def decide(self,name,data,images=()):
            if name!="auditor":return super().decide(name,data)
            if data["n"]==2:raise generation_error()
            hits=[1,2,3,True] if data["n"]==3 else [1,2,3,4]
            return dict(verdict="yes",why="test",hits=hits)
    def sample(row):
        if row["n"]==1:raise OSError(SECRET)
        return photos(),"test"
    result=execute(options(4,"strict"),folder,Team,search,fake_check,sample)
    assert result["selected"]==[4] and result["status"]["seconds"]==65
    assert [r["status"] for r in result["records"][:3]]==["视觉待核验"]*3
    assert [e["code"] for e in errors(folder)]==["preview_error","model_error","decision_invalid"]

def test_arbitration_failure_never_clears_a_duplicate(monkeypatch):
    events=[]
    monkeypatch.setattr(review,"known",lambda *a:False)
    monkeypatch.setattr(review,"check",lambda *a:dict(status="原页通过",uid="other",seconds=65))
    monkeypatch.setattr(review,"sample",lambda *a:(photos(),"test"))
    other=dict(uid="other",score=.9,matched=2,similar_title=True,high=False,url="offline",title="title")
    index=SimpleNamespace(mem=None,ids=[],encode=lambda *a:([1,2,3],None),nearest=lambda *a:[other])
    def fail(role,*args):
        assert role=="arbitrator"
        raise generation_error()
    row=dict(n=1,seconds=65,status="原页通过")
    review.visual(options(1,"strict"),SimpleNamespace(decide=fail),index,row,photos(),"test",
                  lambda evt,**data:events.append((evt,data)))
    assert row["status"]=="疑似重复" and row["duplicate_of"]=="other"
    assert events[-1][1]["role"]=="arbitrator" and SECRET not in str(events)

@pytest.mark.parametrize("exc",[StopBudget("stop"),ModelPause("pause","auth",False),
                               sqlite3.OperationalError("write"),InputError("bad config")])
def test_wrapped_critical_failures_still_pause(exc):
    def fail(*args):raise generation_error() from exc
    with pytest.raises(type(exc)) as caught:
        review.decide(SimpleNamespace(decide=fail),"auditor",{},dict(n=1),None,[])
    assert caught.value is exc

def test_resume_active_wave_drops_disabled_tool_before_dispatch(tmp_path,monkeypatch):
    folder=tmp_path/"job"
    cfg=options(1)
    with monkeypatch.context() as patch:
        original=Coordinator.restrict_routes
        def stop(self):
            lane=self.st["lanes"][0]
            lane["scheduled"]["OpenCLI"]=dict(lane["scheduled"][YT],q="old-keyword")
            lane["spares"]=dict(lane["scheduled"])
            self.st["tickets"]={src:[lane] for src in (YT,"OpenCLI")}
            self.save()
            raise RuntimeError("synthetic stop")
        patch.setattr(Coordinator,"restrict_routes",stop)
        with pytest.raises(RuntimeError,match="synthetic stop"):execute(cfg,folder,FakeTeam,search,fake_check)
    assert Coordinator.restrict_routes is original
    def allowed(plan,pages,limit,channels):
        assert channels==[YT] and set(pages)=={YT} and "zh" not in plan
        return search(plan,pages,limit,channels)
    result=execute(dict(cfg,resume="job"),folder,FakeTeam,allowed,fake_check)
    assert result["status"]["met"] and len(result["channels"])==1

@pytest.mark.parametrize("billed",[False,True])
def test_old_plan_input_uses_saved_receipt_or_new_routes(tmp_path,billed):
    folder=tmp_path/"job"
    cfg=options(1)
    class Stop(FakeTeam):
        def decide(self,name,data):
            data["request"]["channels"]=["OpenCLI",YT]
            raise RuntimeError("synthetic stop")
    with pytest.raises(RuntimeError,match="synthetic stop"):execute(cfg,folder,Stop,search,fake_check)
    from meter import Meter
    from contextlib import closing
    with closing(sqlite3.connect(tmp_path/"memory.sqlite3")) as db,db:
        state=json.loads(db.execute("SELECT state FROM jobs").fetchone()[0])
        data=state["plan_input"]
        data["request"]["channels"]=["OpenCLI",YT]
        db.execute("UPDATE jobs SET state=?",(json.dumps(state),))
        if billed:
            meter=Meter(db,"job",cfg,lambda *a,**kw:None)
            meter.turn=1
            key=meter.key("planner",data)
            meter.reserve(key,"planner","{}",0)
            meter.receipt(key,"planner",SimpleNamespace(input_tokens=20,output_tokens=10),dict(zh="old",en="test"))
    class Resume(FakeTeam):
        def decide(self,name,data):
            if name=="planner":assert not billed and data["request"]["channels"]==[YT]
            return super().decide(name,data)
    result=execute(dict(cfg,resume="job"),folder,Resume,search,fake_check)
    assert result["status"]["met"] and result["usage"]["tokens"]==30*int(billed)
