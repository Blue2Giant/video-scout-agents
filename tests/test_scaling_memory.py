"""Offline ledger migration, ranking and 12k-candidate workload tests."""
import json
import sqlite3
import time

from memory import Memory, encode, scope_id


def config(**options):
    cfg = dict(topic="游泳", scope="", must=[], exclude=[], platforms=[], min_seconds=0,
               max_seconds=0, total_seconds=360000, vision="strict", fresh=False,
               channels=["OpenCLI"], min_novelty=.2)
    return dict(cfg, **options)


def item(n, title="游泳", author="", estimate=None):
    return dict(url=f"https://youtu.be/{n:011d}", hint=title, author_hint=author,
                estimate=estimate, source="OpenCLI", query="游泳")


def add(m, turn, facet, rows, lane=1, q="游泳"):
    scheduled=m.schedule(dict(zh=q,facet_zh=facet),[])
    scheduled["OpenCLI"]["loop"]=lane
    return m.ingest(turn,scheduled,rows,[dict(source="OpenCLI",rows=len(rows),note="成功")])


def accept(m, row, author):
    m.mark(dict(row, status="入选", title=row["hint"], seconds=180, author=author))


def test_atomic_inventory_and_author_limit(tmp_path):
    cfg = config(max_per_author=1)
    m = Memory(tmp_path/"ledger", cfg, "a")
    with m.db:
        add(m,1,"蛙泳",[item(0,author="甲",estimate="1:00:00"),
                        item(1,author="甲",estimate="PT35M"),
                        item(2,author="乙",estimate="unknown")])
        assert add(m,2,"蝶泳",[item(1)])["duplicates"] == 1
    before = dict(pending=3,reserved=0,known=2,seconds=5700,facets=1,platforms={"YouTube":3})
    assert m.supply() == before
    first = m.take(1)
    m.claim(first)
    assert m.supply()["seconds"] == 2100 and m.supply()["reserved"] == 1
    m.db.rollback()
    assert m.supply() == before
    with m.db:
        m.claim(first)
        accept(m,first[0],"甲")
        other,limited = m.take(2)
        assert other["author_hint"] == "乙"
        m.claim([other,limited])
        m.release(other)
        m.mark(dict(limited,status="作者限额",author="甲",reason="超出"))
        assert m.pending() == 1 and m.supply()["reserved"] == 0
        assert m.release_limited() == 1
    later = Memory(tmp_path/"ledger",cfg,"b")
    assert later.pending() == 2
    assert later.supply()["seconds"] == 2100
    assert all("status" not in x and "reason" not in x for x in later.take(5))
    summary = later.diversity()
    assert summary == dict(accepted=1,seconds=180,authors=1,top_authors=[["甲",1]],
                           facets=1,top_facets=[["蛙泳",1]],platforms={"YouTube":1})
    assert later.queries() == []
    assert m.queries(1)[0]["id"] == first[0]["probe"]
    with later.db:
        later.db.execute("UPDATE pool SET updated=0 WHERE state='pending'")
    later.purge_expired()
    assert later.pending() == 0 and later.supply()["facets"] == 0
    assert later.diversity() == summary


def test_quality_limits_and_goal_switch(tmp_path):
    cfg = config(max_seconds=4000, exclude=["广告"], total_seconds=0)
    m=Memory(tmp_path/"ledger",cfg,"a")
    with m.db:
        add(m,1,"蛙泳",[item(0,estimate=60),item(1,estimate=3500),
                        item(2,"美食",estimate=3900),item(3,"游泳 广告",estimate=3999),
                        item(4,estimate=10000)])
    assert m.take(1)[0]["estimate"] == 60
    later=Memory(tmp_path/"ledger",dict(cfg,total_seconds=360000),"b")
    assert later.space == m.space
    assert later.take(1)[0]["estimate"] == 3500
    assert later.take(2)[1]["estimate"] == 60


def test_old_queue_and_checkpoint_upgrade(tmp_path):
    path=tmp_path/"old.sqlite"
    cfg=config()
    space=scope_id(cfg)
    db=sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE pool(space TEXT,uid TEXT,probe INTEGER,src TEXT,
            job TEXT,state TEXT,data TEXT,updated REAL,PRIMARY KEY(space,uid));
        CREATE TABLE probes(id INTEGER PRIMARY KEY,space TEXT,job TEXT,turn INTEGER,src TEXT,
            qkey TEXT,q TEXT,facet TEXT,page INTEGER,raw INTEGER,valid INTEGER,fresh INTEGER,
            checked INTEGER DEFAULT 0,won INTEGER DEFAULT 0,secs INTEGER DEFAULT 0,note TEXT,at REAL);
        CREATE TABLE jobs(job TEXT PRIMARY KEY, space TEXT, state TEXT);
    """)
    plans=[dict(round=n,focus="演示"*100) for n in range(1,201)]
    old=dict(records=[],plans=plans,phase="plan")
    with db:
        db.execute("INSERT INTO jobs VALUES(?,?,?)",("a",space,encode(old)))
        db.execute("""INSERT INTO probes VALUES(1,?,'a',1,'OpenCLI','游泳','游泳','蛙泳',
                    1,2,2,2,0,0,0,'成功',?)""",(space,time.time()))
        for n, status in enumerate(["pending","reserved"]):
            uid=f"YouTube:{n:011d}"
            data=dict(item(n,estimate="15:30"),uid=uid,platform="YouTube",origin_uid=uid,probe=1)
            db.execute("INSERT INTO pool VALUES(?,?,?,?,?,?,?,?)",
                       (space,uid,1,"OpenCLI","a",status,encode(data),time.time()))
    db.close()
    m=Memory(path,cfg,"a")
    assert m.restore() == old
    assert m.supply() == dict(pending=1,reserved=1,known=1,seconds=930,facets=1,platforms={"YouTube":1})
    assert m.take(1,1,1)[0]["origin_uid"] == "YouTube:00000000000"
    with m.db:
        m.save(old)
        before=m.db.total_changes
        old["plans"][-1]["progress"]=dict(met=False)
        m.save(old)
        assert m.db.total_changes-before == 1
        old["plans"].append(dict(round=201))
        m.save(old)
    snapshot=json.loads(m.db.execute("SELECT state FROM jobs WHERE job='a'").fetchone()[0])
    assert len(snapshot["plans"]) == 1 and snapshot["_plan_prefix"] == 200
    m.db.close()
    resumed=Memory(path,cfg,"a")
    assert resumed.restore() == old
    assert resumed.pending() == 1 and resumed.supply()["reserved"] == 1


def test_twelve_thousand_candidates(tmp_path):
    m=Memory(tmp_path/"big",config(),"a")
    start=time.perf_counter()
    with m.db:
        for page in range(600):
            rows=[item(page*20+j,author="甲",estimate=180) for j in range(20)]
            if page==0:rows[0]=item(0,author="主办方",estimate=3600)
            if page==350:rows[17]=item(7017,author="乙",estimate=180)
            facet="仰泳" if page==350 else "蛙泳"
            add(m,page//3,facet,rows,page%3+1)
    loaded=time.perf_counter()-start
    assert m.supply()==dict(pending=12000,reserved=0,known=12000,
        seconds=11999*180+3600,facets=2,platforms={"YouTube":12000})
    assert m.history()[0]["new"] == 12000
    assert len(m.queries(190)) == 3
    # The oldest page wins on quality. A rare creator buried in thousands
    # of ties also receives a slot without scanning titles for every batch.
    best=m.take(3)
    assert best[0]["estimate"] == 3600
    assert {x["author_hint"] for x in best}=={"甲","乙","主办方"}
    assert m.take(1,exclude_turn=0)[0]["probe"]>3
    assert {r["probe"] for r in m.take(12,2,105)}=={317}
    elapsed={}
    for name,fn in (("take",lambda:m.take(12)),("lane",lambda:m.take(12,2,105)),
                    ("supply",m.supply),("pending",m.pending)):
        start=time.perf_counter()
        for _ in range(100):fn()
        elapsed[name]=round((time.perf_counter()-start)*10,4)
    print(f"12000 candidates, insert {loaded:.3f}s, mean of 100 reads (ms) {elapsed}")


def test_twelve_thousand_query_summaries(tmp_path):
    m=Memory(tmp_path/"history",config(),"a")
    now=time.time()
    with m.db:
        m.db.executemany("""INSERT INTO probes(space,job,turn,src,qkey,q,facet,page,
            raw,valid,fresh,checked,won,secs,note,at)
            VALUES(?,'a',?,'OpenCLI',?,?,?,1,20,20,15,10,4,240,'成功',?)""",
            ((m.space,i//6,"词"+str(i),"查询"+str(i),"方向"+str(i%100),now) for i in range(12000)))
    start=time.perf_counter()
    hist=m.history()
    read=time.perf_counter()-start
    start=time.perf_counter()
    ctx=m.context(hist)
    summary=time.perf_counter()-start
    assert ctx["queries"]==12000 and len(encode(ctx))<=4200
    assert ctx["channels"]["OpenCLI"]["won"]==48000
    assert len(m.queries(1800))==6
    print(f"12000 queries, history {read:.3f}s, summary {summary:.3f}s, {len(encode(ctx))} chars")


def test_existing_ids_are_temporary_and_scoped(tmp_path):
    path=tmp_path/"existing.sqlite3"
    old=Memory(path,config(),"old")
    with old.db:
        add(old,1,"蝶泳",[item(1,estimate=180),item(2,estimate=180),item(3,estimate=180)])
        claimed=old.take(1)
        old.claim(claimed)
    other=Memory(path,config(topic="蛙泳"),"other")
    with other.db:
        add(other,1,"蛙泳",[item(2)])
    m=Memory(path,config(),"new")
    with m.db:
        m.db.executemany("INSERT INTO existing_ids VALUES(?,?)",
                         [(m.job,f"YouTube:{n:011d}") for n in (1,2,4)])
        assert m.hide_existing()==1
        assert m.hide_existing()==1
        assert m.supply()["reserved"]==1 and m.supply()["seconds"]==180
        assert m.take(3)[0]["uid"]=="YouTube:00000000003"
        assert m.health()=={}
        stats=add(m,1,"蛙泳",[item(n) for n in (2,3,4,5)])
        assert stats["duplicates"]==3 and stats["existing_duplicates"]==2
        assert stats["unique"]==1
        assert m.queries(1)[0]["valid"]==4 and m.queries(1)[0]["fresh"]==1
    assert other.pending()==1
    assert m.pending()==2
    with m.db:
        assert m.release_existing()==1
        assert m.release_existing()==0
    assert m.pending()==3 and m.supply()["reserved"]==1
    row=m.db.execute("SELECT job,prior_job,state FROM pool WHERE space=? AND uid=?",
                     (m.space,"YouTube:00000000002")).fetchone()
    assert tuple(row)==("old",None,"pending")
    assert m.db.execute("SELECT COUNT(*) FROM aliases").fetchone()[0]==0
    later=Memory(path,config(),"later")
    assert {r["uid"] for r in later.take(10)}=={f"YouTube:{n:011d}" for n in (2,3,5)}
    assert add(later,1,"自由泳",[item(4)])["unique"]==1


def test_recover_interrupted_exclusion_and_reserved_alias(tmp_path):
    path=tmp_path/"restart.sqlite3"
    m=Memory(path,config(),"interrupted")
    with m.db:
        add(m,1,"蝶泳",[item(1),item(2)])
        batch=m.take(1)
        m.claim(batch)
        m.db.execute("INSERT INTO existing_ids VALUES(?,?)",(m.job,"YouTube:00000000002"))
        assert m.hide_existing()==1
        m.mark(dict(batch[0],status="历史排除"))
    assert m.pending()==0
    m.db.close()
    newer=Memory(path,config(),"other")
    # A new same-scope job without any import must not need a special cleanup
    # call to see URLs masked by the crashed previous job.
    assert newer.pending()==2
    assert {r["uid"] for r in newer.take(2)}=={f"YouTube:{n:011d}" for n in (1,2)}
    with newer.db:
        assert newer.hide_existing()==0
    assert newer.pending()==2 and newer.supply()["reserved"]==0
    assert all("status" not in r for r in newer.take(2))
    resumed=Memory(path,config(),"interrupted")
    with resumed.db:
        assert resumed.hide_existing()==1
        assert resumed.pending()==1
    resumed.release_existing()
    resumed.db.rollback()
    assert resumed.pending()==1
