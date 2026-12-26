"""Network-free regressions for long histories, recovery, accounting and visual gates."""
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import json
import numpy as np
from PIL import Image
import pytest
from scout import execute,parse
from memory import Memory,scope_id,encode,norm
from meter import Meter,StopBudget,price
from fingerprints import VisualIndex,ordered
from previews import timeline,montage
from review import visual
from test_scout import FakeTeam,fake_check

def config(*opts):
    # A simulated legacy channel exercises persisted Chinese query keys on any OS.
    return dict(parse(["体操","--vision","metadata",*opts]),channels=["OpenCLI"])

def items(a,b):
    return [dict(url="https://youtu.be/%011d"%n,query="gym",source="OpenCLI",hint=str(n)) for n in range(a,b)]

def many(*args):
    return items(0,40),[dict(source="OpenCLI",rows=40,note="成功")]

def new_mem(path,**kwargs):
    return Memory(path/"mem.sqlite3",dict(config(),**kwargs),"one")

def test_scope_separation():
    assert scope_id(config())==scope_id(config("--count","18"))
    for args in [("--must","比赛"),("--min-seconds","1"),("--scope","赛后"),("--vision","strict")]:
        assert scope_id(config())!=scope_id(config(*args))

def test_queue_carries_between_runs(tmp_path):
    cfg=config("--count","2","--checks-per-round","2")
    a=execute(cfg,tmp_path/"one",FakeTeam,many,fake_check)
    b=execute(cfg,tmp_path/"two",FakeTeam,lambda *x:pytest.fail("unexpected retrieval"),fake_check)
    assert a["stats"]["unqueued"]==38 and b["stats"]["unqueued"]==36
    assert not {r["uid"] for r in a["records"]}&{r["uid"] for r in b["records"]}
    assert b["plans"][0]["backlog"]==38 and not b["channels"]

def test_paging_and_cooldown(tmp_path):
    m=new_mem(tmp_path,channels=["OpenCLI","Agent Reach"])
    main=dict(zh="体操 比赛",alt_zh="鞍马 体操",en="Gymnastics",alt_en="rings")
    plan=m.schedule(main,[])
    m.ingest(1,plan,items(0,10),[])
    main["zh"]="比赛　体操"
    main["en"]="beam"
    p=m.schedule(main,m.history())
    assert p["OpenCLI"]["page"]==2 and p["Agent Reach"]["page"]==1
    a=m.ingest(2,p,items(0,10),[])
    assert a["duplicates"]==10
    m.ingest(3,m.schedule(main,m.history()),items(0,10),[])
    p=m.schedule(main,m.history())
    assert p["OpenCLI"]["q"]=="鞍马 体操" and p["OpenCLI"]["page"]==1

def test_high_yield_and_long_memory(tmp_path):
    m=new_mem(tmp_path)
    for n in range(1000):
        schedule=m.schedule({"zh":"方向"+str(n)},[])
        m.ingest(n,schedule,items(n,n+1),[])
    m.db.execute("UPDATE probes SET won=7,checked=10,valid=10,fresh=10 WHERE id=1")
    hist=m.history()
    ctx=m.context(hist)
    assert len(encode(ctx))<4200 and ctx["queries"]==1000
    assert ctx["strong"][0]["q"]=="方向0"
    assert m.schedule({"zh":"全新方向"},hist)["OpenCLI"]["page"]==2

def test_restart_after_aborted_batch(tmp_path):
    class Crash(FakeTeam):
        def decide(self,name,data):
            if name=="reviewer":raise RuntimeError("forced interruption")
            return super().decide(name,data)
    cfg=config("--count","2","--checks-per-round","2")
    folder=tmp_path/"one"
    with pytest.raises(RuntimeError):execute(cfg,folder,Crash,many,fake_check)
    d=execute(dict(cfg,resume="one"),folder,FakeTeam,lambda *x:pytest.fail("search replayed"),fake_check)
    assert d["selected"]==[1,2] and len(d["channels"])==1

def test_budget_and_cached_response(tmp_path):
    m=new_mem(tmp_path)
    meter=Meter(m.db,"one",m.cfg,lambda *a,**kw:None)
    meter.reserve("key","reviewer","{}",0)
    with pytest.raises(StopBudget):meter.cached("key")
    meter.receipt("key","reviewer",SimpleNamespace(input_tokens=1200,output_tokens=40,
                    input_tokens_details=SimpleNamespace(cached_tokens=1000)),{"test":1})
    assert meter.cached("key")=={"test":1}
    assert meter.used["usd"]==price(1200,40,1000)
    assert price(4566,470)==.010374
    assert meter.used["tokens"]==1240
    m.cfg["budget_usd"]=.0001
    with pytest.raises(StopBudget):meter.reserve("key2","auditor","{}",1)
    assert len(meter.summary()["calls"])==1
    m.cfg.update(budget_usd=2,token_budget=1241)
    with pytest.raises(StopBudget):meter.reserve("key2","planner","{}",0)

def photos():
    gen=np.random.default_rng(42)
    return [(n*10,Image.fromarray(gen.integers(0,256,(120,160,3),dtype=np.uint8))) for n in range(6)]

def test_youtube_timeline():
    meta=dict(kind="yt",id="12345678901",spec="https://i.ytimg.com/sb/12345678901/storyboard3_L$L/$N.jpg?x=y|160#90#125#10#10#2000#M$M#rs$A")
    frames=timeline(meta,251,"test")
    assert frames[101][0]==202 and frames[101][2]==1 and "/M1.jpg" in frames[101][1]

def test_preview_sheets_parallel_order_and_isolation(monkeypatch):
    import previews,threading
    barrier=threading.Barrier(3,timeout=3)
    reads=[]
    def read(url,ref):
        reads.append(url)
        barrier.wait()
        if url=="b":raise ValueError("missing")
        return photos()[0][1]
    timeline=[(t,key,0,1,160,120) for t,key in zip((10,25,40,60,75,90),"aabbcc")]
    monkeypatch.setattr(previews,"timeline",lambda *_:timeline)
    monkeypatch.setattr(previews,"read",read)
    frames,_=previews.sample(dict(url="mock",seconds=100,_preview={"kind":"yt"}))
    assert sorted(reads)==["a","b","c"]
    assert [v[0] for v in frames]==[10,25,75,90]

def test_temporal_near_dupes_and_index_persistence(tmp_path):
    mem=new_mem(tmp_path)
    index=VisualIndex(mem)
    a=photos()
    hashes,vec=index.encode(a)
    assert len(set(hashes))==6 and np.isclose(np.linalg.norm(vec),1)
    assert ordered(hashes,hashes[::-1])<3
    row=dict(uid="original",seconds=60,title="比赛",n=1)
    with mem.db:
        mem.db.execute("INSERT INTO accepted VALUES (?,?,?,?,?,?,?)",(mem.space,"original","one",60,"比赛","auth","link"))
        index.remember(row,hashes,vec)
    idx2=VisualIndex(new_mem(tmp_path))
    n=idx2.nearest(dict(row,uid="reupload",title="换了名字"),hashes,vec)
    assert n[0]["matched"]==6 and n[0]["high"]
    assert not idx2.nearest(dict(row,seconds=95),hashes[::-1],vec)
    assert montage(a).startswith("data:image/jpeg;base64,")

def test_audit_is_blind_and_strict(tmp_path):
    mem=new_mem(tmp_path,vision="strict")
    idx=VisualIndex(mem)
    class Blind:
        def decide(self,name,payload,images):
            assert name=="auditor" and "title" not in payload and "initial" not in payload
            assert len(images)==1
            return dict(verdict="yes",hits=[1,2,3,4],why="比赛")
    row=dict(uid="u",seconds=60,n=1,title="标题")
    visual(mem.cfg,Blind(),idx,row,[],"无预览",lambda *a,**kw:None)
    assert row["status"]=="视觉待核验"
    visual(mem.cfg,Blind(),idx,row,photos(),"test",lambda *a,**kw:None)
    assert row["status"]=="入选" and row["hits"]==[0,10,20,30]


def test_channel_health_reorders_and_skips_failures(tmp_path):
    mem=new_mem(tmp_path,channels=["OpenCLI","Agent Reach"])
    plan=mem.schedule(dict(zh="体操",en="gym"),[])
    unavailable=[dict(x,source="Agent Reach",hint="gym") for x in items(20,28)]
    mem.ingest(1,plan,unavailable+[dict(x,url="https://www.bilibili.com/video/av"+x["hint"]) for x in items(1,4)],[])
    for x in list(mem.db.execute("SELECT data FROM pool WHERE src='Agent Reach' LIMIT 4")):
        row=dict(json.loads(x[0]),status="待核验")
        mem.claim([row])
        mem.mark(row)
        with pytest.raises(RuntimeError,match="领取记录"):mem.mark(row)
    assert mem.blocked()=={"YouTube"}
    assert all(r["source"]=="OpenCLI" for r in mem.take(3))
    assert "Agent Reach" not in mem.schedule(dict(zh="体操",en="gym"),mem.history())

def test_stop_before_network(monkeypatch,tmp_path):
    import agents
    monkeypatch.setattr(agents,"connect",lambda:None)
    d=execute(config("--token-budget","5"),tmp_path/"small")
    assert "预算不足" in d["stop"] and d["usage"]["tokens"]==0

def test_arbitration_and_ambiguity(tmp_path,monkeypatch):
    import review
    m=new_mem(tmp_path,vision="strict")
    pictures=photos()
    idx=VisualIndex(m)
    monkeypatch.setattr(idx,"nearest",lambda *a:[dict(uid="old",score=.98,matched=1,similar_title=False,
               high=False,url="https://example.invalid",title="old")])
    monkeypatch.setattr(review,"check",lambda r:dict(uid="old",seconds=60,status="原页通过"))
    monkeypatch.setattr(review,"sample",lambda r:(pictures,"test"))
    class Judge:
        def decide(self,name,payload,images):
            assert name=="arbitrator" and len(images)==2
            return dict(verdict="unsure",why="不确定")
    row=dict(n=3,seconds=60,uid="new")
    visual(m.cfg,Judge(),idx,row,pictures,"test",lambda *a,**k:None)
    assert row["status"]=="疑似重复" and row["duplicate_of"]=="old"

def test_checkpoint_mid_review_prevents_repeat(tmp_path,monkeypatch):
    import scout
    monkeypatch.setattr(scout,"sample",lambda r:(photos(),"测试"))
    calls=[]
    def decide(cfg,team,idx,row,*args):
        calls.append(row["n"])
        if calls==[1,2]:raise RuntimeError("断电测试")
        row["status"]="入选"
    monkeypatch.setattr(scout,"visual",decide)
    cfg=config("--count","2","--vision","strict")
    with pytest.raises(RuntimeError):
        execute(cfg,tmp_path/"one",FakeTeam,many,fake_check)
    d=execute(dict(cfg,resume="one"),tmp_path/"one",FakeTeam,lambda *args:pytest.fail("重复检索"),fake_check)
    assert d["selected"]==[1,2] and calls.count(1)==1
