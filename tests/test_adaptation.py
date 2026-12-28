"""Offline coverage for feedback on actual yield, access and duplicates."""
from copy import deepcopy
import json

import adaptation
import branches
from coordinator import Coordinator
from memory import encode
from test_branches import ledger, metric


YT, WEB = "Agent Reach", "SearXNG"


def history(tmp_path, wins=(8, 7, 3, 1)):
    mem = ledger(tmp_path, bulk=True, channels=[YT, WEB], loops=3, prefetch_pages=3)
    records = []
    for turn, gained in enumerate(wins, 1):
        for source in (YT, WEB):
            for lane in range(1, 4):
                fresh = 4 if source == YT else 5
                probe = mem.db.execute("""INSERT INTO probes
                    (job,turn,src,lane,raw,valid,fresh) VALUES(?,?,?,?,?,?,?)""",
                    (mem.job, turn, source, lane, 20 if source == YT else 80, 20, fresh)).lastrowid
                for j in range(fresh):
                    row = dict(round=turn, source=source, probe=probe, loop=4-lane, seconds=60)
                    if source == YT:
                        row.update(status="待核验", reason="播放器未开放 LOGIN_REQUIRED", page_passed=False)
                    else:
                        row.update(status="入选" if (lane-1)*5+j < gained else "主题不符",
                                   page_passed=True, platform="B站")
                    records.append(row)
    return mem, dict(turn=len(wins), records=records)


def test_declining_but_positive_wins_change_the_plan_not_the_goal(tmp_path):
    mem, state = history(tmp_path)
    original = deepcopy(state)
    data = branches.payload(mem.cfg, state, mem, dict(memory={}, request=dict(mem.cfg)))
    assert state == original and data["request"] == mem.cfg
    policy = data["memory"]["adaptive"]["growth"]
    assert policy["slower"] and policy["gains"] == [8, 7, 3, 1]
    assert policy["routes"][YT]["probe"]
    assert "登录受限" in policy["routes"][YT]["risks"]
    web = policy["routes"][WEB]
    assert web["target"] == "B站" and set(web["risks"]) >= {"无效链接", "重复", "偏题"}
    assert web["renew"] == [2, 3]  # shared reviewers do not steal Loop 1's credit
    assert len(encode(data["memory"])) <= 4200
    assert "LOGIN_REQUIRED" not in encode(data)
    assert "放缓" in adaptation.summary(policy)
    state["plans"] = [dict(growth=policy)]
    for _ in range(2):
        state["records"].append(dict(round=4, source=YT, status="原页通过"))
    assert not adaptation.assess(mem.cfg, state, mem)["routes"][YT].get("probe")
    assert not adaptation.assess(dict(mem.cfg,bulk=False), state, mem)


def test_ticket_control_preserves_fairness_spares_and_blocked_site_constraints(tmp_path):
    mem, state = history(tmp_path)
    policy = adaptation.assess(mem.cfg, state, mem)
    def lanes(turn):
        return [dict(loop=i,scheduled={s:dict(page=1,q=str(i)) for s in (YT,WEB)},
                     spares={s:dict(page=1,q=str(i+5)) for s in (YT,WEB)}) for i in range(1,4)]
    chosen = []
    for turn in (5, 6, 7):
        batch = lanes(turn)
        adaptation.apply(batch, policy, turn)
        probe, = [b for b in batch if YT in b["scheduled"]]
        chosen.append(probe["loop"])
        assert probe["scheduled"][YT]["probe_only"]
        assert not any(YT in b["spares"] for b in batch)
        assert all(WEB in b["scheduled"] for b in batch)
        assert sum("target" in b["spares"][WEB] for b in batch)==1
    assert len(set(chosen)) == 3
    only = lanes(8)
    for lane in only:
        del lane["scheduled"][WEB]
    adaptation.apply(only,policy,8)
    assert all(YT in lane["scheduled"] and "probe_only" not in lane["scheduled"][YT] for lane in only)
    limited = adaptation.assess(dict(mem.cfg,platforms=["YouTube"]),state,mem)
    assert "target" not in limited["routes"][WEB]
    assert not adaptation.assess(dict(mem.cfg,channels=[YT]),state,mem)["routes"][YT].get("probe")


def test_weak_queries_switch_without_replaying_stale_pages(tmp_path):
    mem, state = history(tmp_path)
    policy = adaptation.assess(mem.cfg, state, mem)
    plan = {"branches":[dict(web=q,alt_web=b,en=e) for q,b,e in
            [("泳池","蛙泳","pool"),("潜水","接力","dive"),("公开水域","长距离","distance")]]}
    past=[dict(src=WEB,key=q,q=q,facet=q,page=1,checked=2,cool=False,score=.1)
          for q in ("泳池","潜水")]
    rows = branches.schedule(mem.cfg, state, mem, plan, past, policy)
    assert rows[0]["scheduled"][WEB]["page"] == 2
    assert rows[1]["scheduled"][WEB]["q"] == "接力"
    assert rows[1]["scheduled"][WEB]["strategy"] == "低收益换词"
    co = object.__new__(Coordinator)
    co.cfg = mem.cfg
    assert co.next_ticket(rows[1],WEB,dict(raw=30,unique=3,duplicates=7),{}) is None
    row = next(r for r in rows if YT in r["scheduled"])
    assert co.next_ticket(row,YT,dict(raw=4,unique=4),{}) is None
    requests=[]
    def fetch(plan,pages,limit,channels):
        requests.append((plan["_platforms"],limit))
        return [],[]
    co.fetch=fetch
    co.st=state
    co.search(json.loads(encode(row)),YT)
    row["scheduled"][WEB]["target"]="B站"
    co.search(row,WEB)
    co.cfg=dict(mem.cfg,platforms=["YouTube"])
    co.search(row,WEB)
    assert requests==[([],4),(["B站"],20),(["YouTube"],20)]


def test_feedback_uses_committed_outcomes_and_retires_bad_trials(tmp_path):
    mem, state = history(tmp_path, wins=(5, 4, 6, 7))
    mem.db.execute("UPDATE probes SET strategy='定向试搜·B站', fresh=0 WHERE src=? AND lane=2",(WEB,))
    decision=adaptation.assess(mem.cfg,state,mem)
    assert not decision["slower"] and not decision["routes"][WEB].get("target")
    current=dict(adaptive={"streak":1})
    # An older search converted in this round. Do not advance the stop counter.
    out=branches.feedback(mem.cfg,current,[dict(metric(1,checked=9),accepted=1,executed=10)],0)
    assert out["action"]=="continue" and current["adaptive"]["streak"]==0


def test_next_real_wave_gets_growth_and_executes_one_small_probe(tmp_path):
    import scout
    from test_scout import FakeTeam, fake_check
    calls, plans, events = [], [], []
    class Team(FakeTeam):
        def decide(self, name, data):
            if name != "planner":
                return super().decide(name, data)
            plans.append(deepcopy(data))
            keywords = ["alpha", "bravo"] if data["round"] == 1 else ["charlie", "delta"]
            return dict(branches=[dict(web=k+" video", en=k) for k in keywords])
    def fetch(plan, pages, limit, channels):
        src, = channels
        term = plan["en" if src == YT else "web"].split()[0]
        calls.append((term, src, limit))
        offset = ["alpha", "bravo", "charlie", "delta"].index(term)*100
        def url(i):
            if src == YT:
                return "https://youtu.be/%011d" % (offset+i)
            return "https://www.bilibili.com/video/av%d" % (offset+i)
        return [dict(source=src, url=url(i), hint="demo", query=term) for i in range(1,min(limit,8)+1)], []
    def verify(item):
        if item["source"] == YT:
            return dict(item,status="待核验",reason="播放器未开放 LOGIN_REQUIRED")
        return dict(fake_check(item),seconds=60+10*item["n"])
    cfg = scout.parse(["体育","--count","80","--max-checks","96","--rounds","2",
                       "--loops","2","--checks-per-round","48","--prefetch-pages","1","--vision","metadata"])
    result = scout.execute(cfg,tmp_path/"adaptive",Team,fetch,verify,observer=events.append)
    assert len(plans)==2 and "growth" not in plans[0]["memory"]["adaptive"]
    feedback = plans[1]["memory"]["adaptive"]["growth"]
    assert feedback == result["plans"][1]["growth"] and feedback["gains"]==[16]
    assert sorted(n for _,src,n in calls if src==YT)==[4,20,20]
    assert len([1 for _,src,_ in calls if src==WEB])==4
    assert any(e["event"]=="assignment" and "少量试探" in e["adjustment"] for e in events)
    assert result["status"]["count"]==32
