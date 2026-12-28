"""Public state and self-contained playback never expose private request payloads."""
import json
from live import Panel,offline
from scout import execute,parse
from replay import demo

def test_panel_and_archive(monkeypatch,tmp_path):
    monkeypatch.setenv("SCOUT_DEMO_SPEED","0")
    cfg=parse(["--demo","--loops","3"])
    fixture=demo(cfg)
    cfg["gateway"]="https://private-gateway.example.invalid"
    root=tmp_path/"demo"
    panel=Panel(cfg,root)
    snapshots=[]
    def record(e):
        panel.apply(e)
        snapshots.append(panel.snapshot())
    r=execute(cfg,root,observer=record,**fixture)
    s=snapshots[-1]
    assert s["progress"]["seconds"]==r["status"]["seconds"]
    assert s["progress"]["added_seconds"]==sum(lane["seconds"] for lane in s["loops"])==r["status"]["seconds"]
    assert s["recent_win"]["seconds"]>0
    assert s["progress"]["count"]==sum(x["won"] for x in s["loops"])==3
    assert s["progress"]["checked"]==sum(x["checked"] for x in s["loops"])==len(r["records"])
    assert s["progress"]["duplicates"]==r["stats"]["duplicates"]
    assert s["funnel"]==r["funnel"]==json.loads((root/"checkpoint.json").read_text())["funnel"]
    total=lambda key:sum(row[key] for row in s["funnel"].values())
    assert total("raw")==r["stats"]["raw"]
    assert total("valid")==r["stats"]["unique"]+r["stats"]["duplicates"]
    assert total("fresh")==r["stats"]["unique"]
    assert total("checked")==total("page")==len(r["records"])
    assert total("frames")==total("distinct")==total("visual")==total("accepted")==3
    assert all(sum(x["accepted"] for x in snap.get("funnel",{}).values())==snap["progress"]["count"]
               for snap in snapshots)
    assert s["usage"]["tokens"]==r["usage"]["tokens"] and s["usage"]["reserved"]==0
    assert [row["loop"] for row in s["usage"]["lanes"]]==[0,1,2,3]
    assert sum(row["tokens"] for row in s["usage"]["lanes"])==s["usage"]["tokens"]
    assert all(sum(row["reserved_tokens"] for row in snap["usage"].get("lanes",[]))==snap["usage"]["reserved_tokens"]
               for snap in snapshots)
    assert s["status"]=="finished" and s["mode"]=="demo"
    assert any(st["usage"]["reserved"] for st in snapshots)
    assert any(st["planner"]["action"]=="expand" for st in snapshots)
    assert all(0<=tool["active"]<=tool["limit"] for st in snapshots for tool in st["tools"])
    assert any(row["loop"]>0 for row in r["usage"]["calls"] if row["role"]=="auditor")
    html=offline(root).read_text()
    points=json.loads(html.split('id="growthData">')[1].split("</script>")[0])
    assert len(points)==1 and sum(row[0] for row in points[0].values())>0
    assert all(row[-1]==0 for row in points[0].values())
    assert "/api/growth" not in html
    assert json.loads(html.split('id="recording">')[1].split("</script>")[0])[-1]["funnel"]==s["funnel"]
    for private in ("private-gateway","/api/state","/result.xlsx","api_key","data:image/jpeg"):
        assert private not in html and private not in json.dumps(snapshots)
    assert "connect-src 'none'" in html


def _small_panel(folder):
    cfg=dict(topic="游泳",rounds=5,count=1,vision="strict",loops=2,
             channels=["Agent Reach"],platforms=["YouTube"],total_seconds=360000,
             max_per_author=4,max_checks=800,budget_usd=2.5,token_budget=200000)
    panel=Panel(cfg,folder)
    panel.data["mode"]="replay"
    return panel


def _emit(panel,second,event,**kwargs):
    from datetime import datetime,timezone
    stamp=datetime.fromtimestamp(second,tz=timezone.utc).isoformat()
    panel.apply(dict(at=stamp,event=event,**kwargs))


def test_busy_time_and_resumed_clock(tmp_path):
    p=_small_panel(tmp_path)
    _emit(p,0,"start")
    _emit(p,2,"tool",loop=1,active=1,source="Agent Reach",q="游泳",page=1)
    _emit(p,5,"tool",loop=1,active=0,source="Agent Reach",waiting=2)
    _emit(p,6,"interrupted",stop="已保存")
    _emit(p,3606,"resume")
    _emit(p,3608,"tool",loop=2,active=1,source="Agent Reach",q="蝶泳",page=1)
    _emit(p,3610,"finished",stop="完成")
    s=p.snapshot()
    assert s["elapsed"]==10
    assert s["tools"][0]["busy_seconds"]==5
    assert s["tools"][0]["busy_ratio"]==.5
    assert s["tools"][0]["idle_reason"]=="检索结束"
    assert s["tools"][0]["active"]==s["tools"][0]["waiting"]==0
    assert not s["loops"][1]["searching"]


def test_worker_measurements_are_public_separate_and_never_inferred(tmp_path):
    from standalone import build
    p=_small_panel(tmp_path)
    _emit(p,0,"start")
    job=dict(loop=1,phase="link",count=27,running=True)
    workers=dict(link=dict(active=1,limit=3),review=dict(active=0,limit=2),visual=dict(active=4,limit=4))
    raw=dict(workers,link=dict(workers["link"],secret="PRIVATE"),debug=dict(active=7,limit=9))
    _emit(p,1,"queue",inflight=27,active_checks=27,jobs=[job],stage_workers=raw)
    s=p.snapshot()
    assert s["queue"]["stage_workers"]==workers and s["queue"]["active_checks"]==27
    assert s["loops"][0]["stage"]=="link" and "PRIVATE" not in json.dumps(s)
    _emit(p,2,"queue",inflight=27,active_checks=27,jobs=[job])
    old=p.snapshot()
    assert "stage_workers" not in old["queue"]
    _emit(p,3,"queue",inflight=0,jobs=[],stage_workers={"link":raw["link"],"review":None,
          "visual":dict(active=True,limit=4)})
    assert p.snapshot()["queue"]["stage_workers"]=={"link":workers["link"]}
    assert p.snapshot()["loops"][0]["stage"]=="idle"
    _emit(p,4,"round_end")
    assert p.snapshot()["queue"]["stage_workers"]["link"]==dict(active=0,limit=3)
    _emit(p,5,"queue",inflight=27,jobs=[job],stage_workers=workers)
    _emit(p,6,"interrupted",stop="已保存")
    assert "stage_workers" not in p.snapshot()["queue"]
    _emit(p,7,"resume")
    assert "stage_workers" not in p.snapshot()["queue"]
    demo=Panel(dict(p.cfg,demo=True),tmp_path)
    _emit(demo,0,"start")
    _emit(demo,1,"queue",inflight=27,jobs=[job],stage_workers=workers)
    assert "stage_workers" not in demo.snapshot()["queue"]
    # Replay must also filter an externally supplied snapshot.
    s["queue"]["stage_workers"]=raw
    page=build([s,old,dict(s,mode="demo")],tmp_path/"worker.html").read_text()
    assert "PRIVATE" not in page
    frames=json.loads(page.split('id="recording">')[1].split("</script>")[0])
    assert frames[0]["queue"]["stage_workers"]==workers
    assert all("stage_workers" not in frame["queue"] for frame in frames[1:])


def test_live_poll_is_observational(monkeypatch,tmp_path):
    p=_small_panel(tmp_path)
    p.data["mode"]="live"
    monkeypatch.setattr("live.time.monotonic",lambda:100.)
    _emit(p,0,"start")
    _emit(p,4,"tool",loop=1,active=1,source="Agent Reach")
    monkeypatch.setattr("live.time.monotonic",lambda:102.)
    first=p.snapshot()
    assert first==p.snapshot()
    assert first["elapsed"]==6 and first["tools"][0]["busy_seconds"]==2
    _emit(p,7,"tool",loop=1,active=0,source="Agent Reach")
    assert p.snapshot()["tools"][0]["busy_seconds"]==3
    # An abrupt termination can leave no interrupted marker.
    _emit(p,800,"resume")
    assert p.snapshot()["elapsed"]==7


def test_parallel_work_and_query_attribution(tmp_path):
    p=_small_panel(tmp_path)
    source="Agent Reach"
    _emit(p,0,"start")
    _emit(p,1,"tool",loop=1,source=source,active=1,waiting=2,q="蛙泳",page=2,strategy="续页")
    _emit(p,2,"queue",pending=60,inflight=4,reserved=4,known=30,seconds=3700,
          jobs=[dict(loop=1,phase="review",count=4,running=True)],high=60,low=20,
          reason="库存达到上限",platforms={"YouTube":60},
          diversity=dict(authors=3,facets=2,platforms={"YouTube":10},top_authors=[["PRIVATE",4]]))
    s=p.snapshot()
    assert s["loops"][0]["stage"]=="review"
    assert s["loops"][0]["searching"]==[source]
    assert s["progress"]["pending"]==60 and s["progress"]["inflight"]==4
    assert s["progress"]["checked"]==s["progress"]["seconds"]==0
    assert s["queue"]["seconds"]==3700 and s["limits"]["max_per_author"]==4
    assert s["limits"]["platforms"]==["YouTube"]
    assert s["diversity"]==dict(authors=3,facets=2,platforms=1)
    _emit(p,3,"retrieval",loop=1,probe=7,q="蛙泳",page=2,strategy="续页",raw=6,unique=4,duplicates=2,
          channels=[dict(source=source,q="蛙泳",rows=6,note="成功")])
    _emit(p,4,"tool",loop=1,active=0,source=source)
    s=p.snapshot()
    assert s["loops"][0]["stage"]=="review" and not s["loops"][0]["searching"]
    assert s["tools"][0]["idle_reason"]=="库存达到上限"
    _emit(p,5,"gate",loop=2,probe=7,checked=1,pending=56,n=3,won=1,result="入选",seconds=240,
          platform="YouTube",author="PRIVATE",progress=dict(count=1,seconds=240))
    s=p.snapshot()
    q=s["queries"][0]
    assert q["loop"]==1 and q["won"]==q["checked"]==1 and q["seconds"]==240
    assert q["q"]=="蛙泳" and q["strategy"]=="续页" and q["raw"]==6 and q["fresh"]==4
    assert s["loops"][1]["won"]==1 and s["loops"][0]["won"]==0
    assert "PRIVATE" not in json.dumps(s)
    _emit(p,6,"finished",stop="结束",supply=dict(pending=0,known=0,seconds=0,platforms={}))
    s=p.snapshot()
    assert s["progress"]["inflight"]==s["progress"]["pending"]==0
    assert s["queue"]["seconds"]==0


def test_replay_bounds_and_public_fields(tmp_path):
    import live
    p=_small_panel(tmp_path)
    (tmp_path/"config.json").write_text(json.dumps(p.cfg))
    with (tmp_path/"trace.jsonl").open("w") as trace:
        def record(second,event,**fields):
            from datetime import datetime,timezone
            stamp=datetime.fromtimestamp(second,tz=timezone.utc).isoformat()
            trace.write(json.dumps(dict(at=stamp,event=event,**fields))+"\n")
        record(0,"start")
        for i in range(81):
            query="</script><script>bad()</script>"
            record(i*2+1,"tool",loop=1,source="Agent Reach",active=1,q=query,page=i)
            record(i*2+2,"retrieval",loop=1,raw=1,unique=1,channels=[
                dict(q=query,source="Agent Reach",rows=1,note="成功")])
        for i in range(2*live.MAX_FRAMES):
            record(200+i,"detail_checks",checked=99,raw="SECRET")
        record(200+2*live.MAX_FRAMES,"finished",stop="结束")
    html=offline(tmp_path).read_text()
    frames=json.loads(html.split('id="recording">')[1].split("</script>")[0])
    assert len(frames)<=live.MAX_FRAMES
    assert len(frames[-1]["queries"])==live.MAX_QUERIES
    assert frames[-1]["query_count"]==81 and frames[-1]["status"]=="finished"
    assert "checked" not in frames[-1]["queries"][0]
    assert "SECRET" not in html and "<script>bad()" not in html


def test_history_baseline_is_not_an_acceptance(tmp_path):
    from standalone import build
    p=_small_panel(tmp_path)
    _emit(p,0,"start")
    _emit(p,.1,"history_index",status="building",sources=2,rows=150,indexed=144,duplicates=6,
          path="PRIVATE")
    building=p.snapshot()
    assert building["tools"][0]["idle_reason"]=="等待历史索引"
    _emit(p,.2,"history_index",status="ready",sources=2,rows=200,indexed=190,duplicates=10,hidden=7)
    _emit(p,1,"tool",loop=1,source="Agent Reach",active=1,q="游泳",page=1)
    _emit(p,2,"retrieval",loop=1,probe=1,q="游泳",page=1,unique=4,raw=9,duplicates=5,
          existing_duplicates=2,channels=[dict(source="Agent Reach",rows=9)])
    _emit(p,3,"gate",loop=1,result="历史重复",n=1,checked=1,won=0,seconds=0,probe=1)
    s=p.snapshot()
    assert s["progress"]["duplicates"]==5
    assert s["progress"]["count"]==s["progress"]["seconds"]==0
    assert s["queries"][0]["history"]==2
    assert s["history"]==dict(status="ready",sources=2,rows=200,indexed=190,
                               duplicates=10,hidden=7,retrieval=2,gate=1)
    # An absolute ledger restores counters without double counting on replay.
    _emit(p,120,"resume")
    _emit(p,121,"ledger",existing_duplicates=2,history_rejected=1)
    assert p.snapshot()["history"]==s["history"]
    html=build([building,s],tmp_path/"history.html").read_text()
    assert "PRIVATE" not in html
    frames=json.loads(html.split('id="recording">')[1].split("</script>")[0])
    assert frames[0]["history"]["status"]=="building"
    assert frames[-1]["history"]==s["history"]


def test_collection_and_lane_billing_on_resume(tmp_path):
    from standalone import build
    p=_small_panel(tmp_path)
    _emit(p,0,"resume")
    assert p.snapshot()["progress"]["restoring"]
    lanes=[dict(loop=i,tokens=t,usd=t*.00001,reserved_tokens=r,
                reserved_usd=r*.00002,reserved=int(r>0),calls=1,answer="PRIVATE")
           for i,(t,r) in enumerate([(100,0),(200,0),(300,150)])]
    _emit(p,1,"ledger",progress=dict(count=2,seconds=90061),prior=[
        dict(loop=1,won=1,seconds=90000),dict(loop=2,won=1,seconds=61)],
        usage=dict(tokens=600,usd=.006,reserved=1,reserved_tokens=150,reserved_usd=.003,lanes=lanes))
    first=p.snapshot()
    assert first["progress"]["added_seconds"]==0
    assert first["progress"]["previous_seconds"]==90061
    assert first["recent_win"]=={}
    _emit(p,2,"gate",loop=2,progress=dict(count=3,seconds=90421),n=3,won=1,seconds=360,
          result="入选",platform="YouTube",author="PRIVATE")
    _emit(p,3,"gate",loop=1,progress=dict(count=3,seconds=90421),n=4,won=0,seconds=0,
          result="重复")
    _emit(p,4,"queue",pending=1,known=1,seconds=72000,inflight=0,jobs=[])
    s=p.snapshot()
    assert s["progress"]["seconds"]==90421 and s["progress"]["added_seconds"]==360
    assert s["progress"]["added_count"]==1
    assert s["recent_win"]["seconds"]==360 and s["recent_win"]["loop"]==2
    assert [r["seconds"] for r in s["loops"]]==[90000,421]
    assert [r["added_seconds"] for r in s["loops"]]==[0,360]
    assert [r["tokens"] for r in s["usage"]["lanes"]]==[100,200,300]
    assert s["usage"]["lanes"][2]["reserved_tokens"]==150
    assert "PRIVATE" not in json.dumps(s)
    html=build([first,s],tmp_path/"resumed.html").read_text()
    frames=json.loads(html.split('id="recording">')[1].split("</script>")[0])
    assert frames[-1]["usage"]["lanes"]==s["usage"]["lanes"]
    assert frames[-1]["recent_win"]==s["recent_win"]
    assert frames[-1]["progress"]["added_seconds"]==360
    assert frames[-1]["loops"][1]["seconds"]==421
    assert all(k not in html for k in ("PRIVATE","/api/stop","scout-session","X-Scout"))
    _emit(p,5,"resume")
    _emit(p,6,"ledger",progress=dict(count=3,seconds=90421))
    assert p.snapshot()["progress"]["added_seconds"]==0
    assert not p.snapshot()["recent_win"]


def test_legacy_missing_lane_totals_do_not_inherit_global_charges(tmp_path):
    p=_small_panel(tmp_path)
    _emit(p,0,"resume")
    _emit(p,1,"ledger",progress=dict(count=5,seconds=10000),prior=[dict(loop=2,won=5)],
          usage=dict(tokens=500,usd=.003))
    _emit(p,2,"gate",loop=2,progress=dict(count=6,seconds=10100),n=6,won=1,result="入选")
    s=p.snapshot()
    assert "lanes" not in s["usage"]
    assert s["loops"][1]["seconds"] is None and s["loops"][1]["added_seconds"]==100
    assert s["recent_win"]["seconds"]==s["progress"]["added_seconds"]==100
    _emit(p,3,"gate",loop=1,n=7,won=1,seconds=50,result="入选")
    assert p.snapshot()["progress"]["seconds"]==10150
    assert p.snapshot()["loops"][0]["seconds"]==50


def test_legacy_unknown_owner_not_all_given_to_global():
    from live import _usage
    u=_usage(dict(tokens=450,roles=[dict(role="planner",tokens=150),dict(role="reviewer",tokens=300)],
                  lanes=[dict(loop=0,tokens=450),dict(loop=1,tokens=0)]))
    assert u["tokens"]==450 and "lanes" not in u


def test_same_source_finishes_one_search_while_another_keeps_running(tmp_path):
    p=_small_panel(tmp_path)
    source="Agent Reach"
    _emit(p,0,"start")
    _emit(p,1,"assignment",branches=[],search_limits={source:2})
    _emit(p,2,"tool",loop=1,source=source,active=1,q="axel",page=1)
    _emit(p,3,"tool",loop=2,source=source,active=2,q="lutz",page=1)
    _emit(p,4,"retrieval",loop=2,probe=7,channels=[dict(source=source,rows=3)])
    _emit(p,5,"tool",loop=2,source=source,active=1,finished=True)
    s=p.snapshot()
    tool,=s["tools"]
    assert (tool["active"],tool["limit"],tool["loop"],tool["q"])==(1,2,1,"axel")
    assert [row["searching"] for row in s["loops"]]==[[source],[]]
    assert [(q["q"],q["status"]) for q in s["queries"]]==[("axel","检索中"),("lutz","已返回")]
