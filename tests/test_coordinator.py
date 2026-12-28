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

def test_bulk_spare_workers_one_lane_with_duplicate_race(tmp_path):
    rendezvous=threading.Barrier(2,timeout=5)
    calls=[]
    class Judges(Two):
        def decide(self,name,data,images=()):
            if name=="planner":
                return dict(branches=[dict(focus="甲",zh="甲",en="甲",web="甲")])
            if name=="auditor":
                calls.append((current_loop.get(),data["n"]))
                rendezvous.wait()
                return dict(verdict="yes",hits=[1,2,3,4],why="synthetic")
            return super().decide(name,data,images)
    def inventory(plan,pages,limit,channels):
        return [dict(url=f"https://youtu.be/{i:011d}",hint="test",query="甲",source=channels[0])
                for i in range(2)],[]
    cfg=options("--loops","1","--count","100","--vision-workers","2")
    r=execute(cfg,tmp_path/"bulk",Judges,inventory,fake_check,sampler=lambda r:(photos(),"test"))
    assert sorted(calls)==[(1,1),(1,2)]
    assert sorted(x["status"] for x in r["records"])==sorted(["入选","重复"])
    assert r["status"]["count"]==1 and len(r["records"])==2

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

@pytest.mark.parametrize("loops,borrow",[(1,False),(4,False),(4,True),(8,False),(10,False)])
def test_shared_pipeline_full_overlap_pause_and_recover(tmp_path,monkeypatch,loops,borrow):
    import scout,continuity
    from memory import Memory
    from collections import Counter
    n=18*loops
    cfg=options("--loops",str(loops),"--count","100","--max-checks",str(n),
                "--checks-per-round",str(n),"--queue-high","10","--prefetch-pages","1")
    # Preload a single shared frontier, independent of worker and planner context.
    stock=Memory(tmp_path/"memory.sqlite3",cfg,"earlier")
    inventory=[dict(url=f"https://youtu.be/{i:011d}",hint=str(i),query="sample",source="SearXNG")
               for i in range(n)]
    with stock.db:
        stock.ingest(1,stock.schedule({"web":"sample"},[]),inventory,[])
    stock.db.close()
    stop=threading.Event()
    ready=threading.Event()
    # In one case the first lane can finish its initial review before any
    # other lane. Keep its borrowed slots occupied until the pause.
    borrowed=threading.Event()
    pages,initial,frames=Counter(),Counter(),Counter()
    lane_pages,lane_batches=Counter(),Counter()
    events=[]
    lock=threading.Lock()
    def check(item):
        with lock:
            pages[item["n"]]+=1
            # A faster lane may start its third batch while another lane is
            # still finishing the second. Place the barrier per lane.
            lane_pages[item["loop"]]+=1
            block=lane_pages[item["loop"]]>12
        if block:assert ready.wait(8)
        return fake_check(item)
    class Pipeline(Two):
        def decide(self,name,data,images=()):
            assert name=="reviewer"
            with lock:
                initial.update(x["n"] for x in data["rows"])
                lane_batches[current_loop.get()]+=1
                block=lane_batches[current_loop.get()]>1
            if block:assert ready.wait(8)
            elif borrow and current_loop.get()!=1:assert borrowed.wait(8)
            return super().decide(name,data)
    def inspect(cfg,team,index,row,*args):
        assert row.get("initial")=="yes"
        with lock:frames[row["n"]]+=1
        assert ready.wait(8)
        row.update(status="画面不符")
    def observe(event):
        if event["event"]!="queue":return
        workers=event["stage_workers"]
        assert set(workers)=={"link","review","visual"}
        assert all(0<=w["active"]<=w["limit"]==loops for w in workers.values())
        if workers["visual"]["active"]==loops:borrowed.set()
        if (not events and sum(j["count"] for j in event["jobs"])==n
                and all(w["active"]==loops for w in workers.values())):
            events.append(event)
            stop.set()
            ready.set()
    def forbidden(*args):pytest.fail("Unexpected network")
    monkeypatch.setattr(scout,"visual",inspect)
    args=(tmp_path/"pipeline",Pipeline,forbidden,check,lambda _: ([],"fixture"))
    partial=execute(cfg,*args,stop=stop,observer=observe)
    assert events and sum(j["count"] for j in events[0]["jobs"])==n
    saved=continuity.inspect(tmp_path,"pipeline",cfg)
    assert saved["inflight"]+saved["checked"]==n and saved["checked"]==loops
    assert saved["inflight"]==partial["supply"]["reserved"]
    # A busy worker belongs to the candidate's lane. No fixed 1:1 mapping
    # exists between visual workers and lanes, even at full occupancy.
    peak={j["loop"]:j for j in events[0]["jobs"]}
    assert set(peak)==set(range(1,loops+1))
    assert sum(j["visual"] for j in peak.values())==loops
    if borrow:assert peak[1]["visual"]==loops
    for lane in saved["lanes"]:
        expected=peak[lane["loop"]]
        assert expected["count"]==18
        assert lane["checked"]==expected["visual"]
        assert lane["inflight"]==expected["count"]-lane["checked"]
    def restore_check(item):
        # Signed preview URLs are transient. Refreshing a URL cannot re-run 03.
        return fake_check(item)
    result=execute(dict(cfg,resume="pipeline"),args[0],Pipeline,forbidden,restore_check,args[-1])
    assert result["supply"]["reserved"]==0 and len(result["records"])==n
    assert pages==initial==frames==Counter(range(1,n+1))
    assert len({r["uid"] for r in result["records"]})==n

def test_limits_and_target():
    assert parse(["吊环","--total-hours","100"])["total_seconds"]==360000
    for args in [("--loops","0"),("--loops","11"),("--patience","-1"),("--total-hours","nan"),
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


def test_ten_loops_search_both_channels_and_resume_out_of_order(tmp_path):
    from collections import Counter
    from live import Panel

    terms = "axel spiral salchow lutz camel flip twizzle toe waltz rocker".split()
    channels = ["Agent Reach", "SearXNG"]
    cfg = parse(["skating", "--loops", "10", "--channel", channels[0], "--channel", channels[1],
                 "--rounds", "1", "--prefetch-pages", "1"])
    folder = tmp_path / "parallel"
    panel = Panel(cfg, folder)
    started = threading.Barrier(10, timeout=10)
    release = threading.Event()
    lock = threading.Lock()
    searches = Counter()

    class Planner(FakeTeam):
        def decide(self, name, payload):
            assert name == "planner"
            return dict(branches=[dict(focus=q, en=q, web=q) for q in terms])

    def query(plan, pages, limit, sources):
        src, = sources
        return src, plan["en" if src == channels[0] else "web"], pages[src]

    def search(*args):
        key = query(*args)
        with lock:
            searches[key] += 1
        started.wait()
        # Complete one non-head ticket first while both pools are full.
        if key != ("Agent Reach", "lutz", 1):
            assert release.wait(10)
        return [], []

    def interrupt_after_commit(event):
        panel.apply(event)
        if event["event"] == "tool" and event["active"] == 5:
            snapshot = panel.snapshot()
            assert all(t["active"] <= t["limit"] == 5 for t in snapshot["tools"])
        if event["event"] == "retrieval":
            snapshot = panel.snapshot()
            assert len(snapshot["queries"]) == 10
            found = [q for q in snapshot["queries"] if q["status"] == "已返回"]
            assert [(q["source"], q["q"]) for q in found] == [("Agent Reach", "lutz")]
            release.set()
            raise RuntimeError("simulated interruption")

    with pytest.raises(RuntimeError, match="simulated interruption"):
        execute(cfg, folder, Planner, search, observer=interrupt_after_commit)
    assert len(searches) == 10 and max(searches.values()) == 1
    assert {q for _, q, _ in searches} == set(terms)
    resumed = []
    def finish(*args):
        resumed.append(query(*args))
        return [], []
    result = execute(dict(cfg, resume=folder.name), folder, Planner, finish)
    expected = {(src, term, 1) for src in channels for term in terms}
    assert len(resumed) == 19 and set(resumed) == expected - {("Agent Reach", "lutz", 1)}
    assert len(result["channels"]) == 20


def test_one_productive_query_feeds_all_loops_and_visual_turn_survives_pause(tmp_path, monkeypatch):
    import scout

    cfg = options("--loops", "4", "--count", "100", "--max-checks", "24",
                  "--checks-per-round", "24", "--prefetch-pages", "1", "--vision-workers", "1")
    stop = threading.Event()
    all_waiting = threading.Event()
    calls = []

    def search(plan, pages, limit, channels):
        assert plan["web"] == "w"
        return [dict(url=f"https://youtu.be/{n:011d}", hint="sample", query="w", source=channels[0])
                for n in range(24)], []

    def inspect(cfg, team, index, row, *args):
        calls.append(row["loop"])
        assert all_waiting.wait(8)
        row.update(status="画面不符")

    def pause_when_ready(event):
        if event["event"] != "queue":
            return
        jobs = event["jobs"]
        if len(jobs) == 4 and all(j["phase"] == "visual" for j in jobs):
            stop.set()
            all_waiting.set()

    monkeypatch.setattr(scout, "visual", inspect)
    folder = tmp_path / "rotation"
    partial = execute(cfg, folder, FakeTeam, search, fake_check, lambda _: ([], "stub"),
                      stop=stop, observer=pause_when_ready)
    assert len(calls) == 1 and partial["supply"]["reserved"] == 23
    result = execute(dict(cfg, resume=folder.name), folder, FakeTeam, search, fake_check,
                     lambda _: ([], "stub"))
    assert len(calls) == 24
    for i in range(0, 24, 4):
        assert set(calls[i:i+4]) == {1, 2, 3, 4}
    assert len(result["channels"]) == 1 and result["channels"][0]["checked"] == 24
    assert len({row["uid"] for row in result["records"]}) == 24


@pytest.mark.parametrize("stage", ["link", "review", "visual"])
def test_pool_reclaims_borrowed_capacity_before_granting_more(stage):
    from collections import Counter, deque
    from coordinator import fair_slots

    ready = {n: deque(range(10)) for n in (1, 2, 3, 4)}
    occupied = Counter({1: 3, 3: 1})
    cursors = {stage: 2}
    assignments = list(fair_slots(ready, occupied, 8, cursors, stage, 4))
    assert [n for n, _ in assignments] == [4, 2, 3, 4]
    assert sum(occupied.values()) == 8 and occupied[1] == 3
    assert cursors[stage] == 4
