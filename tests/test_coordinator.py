"""Exercise source contention, concurrent commitments and the global ledger offline."""
import json, sqlite3, threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from meter import Meter, StopBudget, current_loop
from scout import execute,parse
from test_scout import FakeTeam,fake_check
from test_memory import photos

class Two(FakeTeam):
    def decide(self,name,data,images=()):
        if name=="planner":
            return dict(branches=[dict(focus=q,zh=q,en=q,web=q) for q in ("甲","乙")])
        return super().decide(name,data)

def options(*args):
    return parse(["测试","--count","2","--loops","2","--max-checks","2","--rounds","1","--channel","SearXNG",*args])

def parcel(plan,pages,limit,channels):
    src,=channels
    return [dict(url="https://youtu.be/0000000000"+("1" if plan["web"]=="甲" else "2"),
        hint="test",query=plan["web"],source=src)],[]

def test_tool_limits_and_overlap(tmp_path):
    first=threading.Barrier(2,timeout=4)
    started=threading.Event()
    calls=[]
    running=set()
    lock=threading.Lock()
    def source(plan,pages,limit,channels):
        src,=channels
        with lock:
            assert src not in running
            running.add(src)
            n=sum(x[0]==src for x in calls)
            calls.append((src,plan["web"]))
        if n==0:first.wait()
        if src=="Agent Reach":assert started.wait(4)
        result=parcel(plan,pages,limit,channels)
        with lock:running.remove(src)
        return result
    def verify(item):
        started.set()
        return fake_check(item)
    cfg=options("--channel","Agent Reach","--vision","metadata","--max-checks","4","--count","3")
    result=execute(cfg,tmp_path/"a",Two,source,verify)
    assert len(set(calls))==len(calls)==4
    assert result["stats"]["duplicates"]==2 and len(result["selected"])==2
    assert len({x["origin_uid"] for x in result["records"]})==2

def test_commit_race_latest_visual_index(tmp_path):
    b=threading.Barrier(2,timeout=6)
    class Judges(Two):
        def decide(self,name,data,images=()):
            if name=="auditor":
                b.wait()
                return dict(verdict="yes",hits=[1,2,3,4],why="synthetic")
            return super().decide(name,data,images)
    result=execute(options(),tmp_path/"a",Judges,parcel,fake_check,sampler=lambda r:(photos(),"test"))
    assert sorted(r["status"] for r in result["records"])==sorted(["入选","重复"])
    db=sqlite3.connect(tmp_path/"memory.sqlite3")
    assert db.execute("SELECT count(*) FROM fingerprints").fetchone()==(1,)
    assert db.execute("SELECT count(*) FROM pool WHERE state='reserved'").fetchone()==(0,)
    db.close()

def test_single_remaining_budget(tmp_path):
    cfg=options("--token-budget","1300")
    cfg["rates"]={"input":3,"output":4,"cached":1,"write":0}
    db=sqlite3.connect(tmp_path/"ledger",check_same_thread=False)
    meter=Meter(db,"case",cfg,lambda *a,**kw:None)
    b=threading.Barrier(2,timeout=3)
    def reserve(lane):
        current_loop.set(lane)
        b.wait()
        try:meter.reserve(str(lane),"auditor","{}",0)
        except StopBudget:return False
        return True
    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(reserve,(1,2)))==1
    snap=meter.snapshot()
    assert snap["reserved"]==1 and snap["tokens"]==0
    assert snap["reserved_usd"]==round((514*3+650*4)/1e6,10)
    key=str(meter.summary()["calls"][0]["loop"])
    receipt=SimpleNamespace(input_tokens=100,output_tokens=10)
    meter.receipt(key,"auditor",receipt,{"test":1})
    meter.receipt(key,"auditor",receipt,{"test":1})
    assert meter.snapshot()["usd"]==.00034 and meter.snapshot()["tokens"]==110
    assert meter.snapshot()["reserved"]==0
    db.close()

def test_limits_and_target():
    assert parse(["吊环","--total-hours","100"])["total_seconds"]==360000
    for args in [("--loops","0"),("--loops","9"),("--patience","-1"),("--total-hours","nan"),
                 ("--total-hours","1","--total-seconds","2")]:
        with pytest.raises(SystemExit):parse(["游泳",*args])

def test_real_early_stop_without_inventory(tmp_path):
    class Empty(Two):
        def decide(self,name,data,images=()):
            assert name=="planner"
            word="游泳" if data["round"]==1 else "蝶泳"
            return dict(branches=[dict(focus=word,zh=word,web=word)])
    cfg=options("--rounds","8","--loops","1")
    d=execute(cfg,tmp_path/"early",Empty,lambda *args:([],[]),fake_check)
    assert d["rounds"]==2 and "提前停止" in d["stop"]
    assert d["channels"][-1]["q"]=="蝶泳" and d["channels"][-1]["strategy"]=="子类扩词"

def test_wait_for_inflight_reservation(tmp_path):
    release=threading.Event()
    first=threading.Event()
    from meter import WaitBudget
    class Competing(Two):
        def decide(self,name,data,images=()):
            if name!="reviewer":return super().decide(name,data,images)
            num=current_loop.get()
            if num==2:assert first.wait(5)
            key=self.meter.key(name,data)
            try:self.meter.reserve(key,name,"{}",0)
            except WaitBudget:
                release.set()
                raise
            if num==1:
                first.set()
                assert release.wait(5)
            result=super().decide(name,data,images)
            self.meter.receipt(key,name,SimpleNamespace(input_tokens=300,output_tokens=50),result)
            return result
    r=execute(options("--vision","metadata","--token-budget","2500"),tmp_path/"wait",Competing,parcel,fake_check)
    assert r["status"]["met"] and r["usage"]["tokens"]==700 and r["usage"]["reserved"]==0

def test_resume_unknown_does_not_create_replacement_call(tmp_path):
    class Offline(Two):
        def decide(self,name,data,images=()):
            self.meter.reserve(self.meter.key(name,data),name,"{}",0)
            raise RuntimeError("unknown")
    cfg=options("--vision","metadata")
    root=tmp_path/"aborted"
    with pytest.raises(RuntimeError):
        execute(cfg,root,Offline,parcel,fake_check)
    r=execute(dict(cfg,resume="aborted",max_checks=90,rounds=30),root,Offline,parcel,fake_check)
    assert "回执未知" in r["stop"] and r["usage"]["reserved"]==1
    assert r["usage"]["confirmed"]["tokens"]==0
