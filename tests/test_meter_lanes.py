"""Offline reconciliation of per-loop reservations and realized model charges."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace
import sqlite3

import pytest

from meter import Meter, StopBudget, current_loop, price


CFG = dict(loops=3, token_budget=1_000_000, budget_usd=10,
           rates=dict(input=1.7, cached=.43, write=2.1, output=6.3))
USAGE = SimpleNamespace(input_tokens=307, output_tokens=47,
                        input_tokens_details=SimpleNamespace(cached_tokens=52,cache_write_tokens=17))
AMOUNT = price(307,47,52,17,CFG["rates"])


@pytest.fixture
def db(tmp_path):
    connection = sqlite3.connect(tmp_path/"test.sqlite",check_same_thread=False)
    try:
        yield connection
    finally:
        connection.close()


@contextmanager
def context(lane):
    marker = current_loop.set(lane)
    try:
        yield
    finally:
        current_loop.reset(marker)


def setup_meter(db,events,job="test"):
    return Meter(db, job, CFG, lambda event,**data:events.append((event,data)))


def empty(i):
    return dict(loop=i,tokens=0,usd=0.,reserved_tokens=0,reserved_usd=0.,reserved=0,calls=0)


def reconcile(meter):
    snap = meter.snapshot()
    lanes = snap["lanes"]
    assert [l["loop"] for l in lanes] == list(range(CFG["loops"]+1))
    assert all(v>=0 for row in lanes for v in row.values())
    for key in ("tokens","usd","reserved_tokens","reserved_usd","reserved"):
        assert round(sum(row[key] for row in lanes),10) == snap[key]
    assert sum(row["calls"] for row in lanes) == sum(row["calls"] for row in snap["roles"])
    assert meter.used == meter.totals() == {
        "tokens":snap["tokens"]+snap["reserved_tokens"],"usd":round(snap["usd"]+snap["reserved_usd"],10)}
    assert meter.summary()["confirmed"] == snap
    return lanes


def test_receipt_owner_survives_different_lane_role_turn_and_duplicate_callbacks(db):
    events = []
    meter = setup_meter(db,events)
    assert reconcile(meter) == [empty(i) for i in range(4)]
    meter.turn=4
    with context(2):
        output = meter.reserve("id","reviewer","{}",0)
    before = events[-1][1]["usage"]["lanes"][2]
    assert before == dict(empty(2),reserved=1,reserved_tokens=514+output,reserved_usd=meter.used["usd"])
    snapshot = meter.snapshot()
    snapshot["lanes"][2]["reserved"] = 99
    assert reconcile(meter)[2] == before
    meter.turn=5
    with context(1):
        meter.receipt("id","auditor",USAGE,{"ok":True})
        meter.receipt("id","reviewer",USAGE,{"ok":True})
        meter.failed("id",True)
    assert len(events)==2
    event,receipt = events[-1]
    assert event=="reviewer" and receipt["loop"]==2 and receipt["round"]==4
    assert reconcile(meter) == [empty(0),empty(1),dict(empty(2),calls=1,tokens=354,usd=AMOUNT),empty(3)]
    assert before["reserved"]==1 and before["tokens"]==0
    assert meter.cached("id")=={"ok":True}


def test_recover_invalid_retry_and_unknown(db):
    events=[]
    first=setup_meter(db,events)
    first.reserve("shared","planner","plan",0)
    first.receipt("shared","planner",USAGE,None)
    assert first.cached("shared") is None
    with context(2):
        first.reserve("shared","planner","plan",0)
    with context(1):
        first.reserve("dropped","auditor","{}",4)
    with context(3):
        first.failed("shared",False)
        first.failed("dropped",True)
        first.failed("dropped",True)
    assert events[-2][1]["loop"]==2 and events[-1][1]["loop"]==1
    lanes=reconcile(first)
    assert lanes[0]==dict(empty(0),tokens=354,usd=AMOUNT,calls=1)
    assert lanes[1]==empty(1) and lanes[2]["reserved"]==1 and lanes[3]==empty(3)
    assert lanes[2]["calls"]==0 and lanes[2]["tokens"]==0
    other=setup_meter(db,[],job="different")
    assert reconcile(other)==[empty(i) for i in range(4)]
    other.reserve("shared","reviewer","{}",1)
    second=setup_meter(db,events)
    assert second.snapshot()==first.snapshot() and not second.inflight
    with pytest.raises(StopBudget):
        second.cached("shared")
    with context(1):
        second.receipt("shared","planner",USAGE,{"ok":True})
    assert reconcile(second)[2]==dict(empty(2),tokens=354,usd=AMOUNT,calls=1)
    assert [e["status"] for e in second.summary()["calls"]]==["invalid","done"]
    assert setup_meter(db,events).snapshot()==second.snapshot()


def test_legacy_calls_without_lane_and_unknown_rejection(db):
    db.execute("""CREATE TABLE calls(job TEXT,key TEXT,turn INTEGER,role TEXT,status TEXT,
        i INTEGER,o INTEGER,cached INTEGER,writes INTEGER,usd REAL,images INTEGER,answer TEXT,
        started REAL,PRIMARY KEY(job,key))""")
    with db:
        db.executemany("INSERT INTO calls VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [("test","done",1,"planner","done",307,47,52,17,AMOUNT,0,"{}",1),
             ("test","pending",2,"auditor","reserved",100,20,0,0,.001,0,None,2)])
    meter=setup_meter(db,[])
    assert reconcile(meter)[0]==dict(empty(0),tokens=354,calls=1,usd=AMOUNT,
                                     reserved_tokens=120,reserved_usd=.001,reserved=1)
    with context(2):
        meter.failed("pending",False)
        assert reconcile(meter)[0]["reserved"]==1
        meter.failed("pending",True)
        meter.reserve("new","auditor","{}",2)
        meter.receipt("new","auditor",USAGE,{"ok":True})
    assert [row["loop"] for row in meter.summary()["calls"]]==[0,2]
    assert reconcile(meter)[0]==dict(empty(0),calls=1,tokens=354,usd=AMOUNT)


def test_parallel_real_time_ledger_and_reopen_without_snapshot_queries(db):
    meter=setup_meter(db,[])
    def reserve(i):
        with context(i%4):
            meter.reserve(str(i),"reviewer","{}",0)
    def settle(i):
        with context((i+1)%4):
            if i%4==2:
                meter.failed(str(i),True)
            elif i%4==3:
                meter.failed(str(i),False)
            else:
                meter.receipt(str(i),"reviewer",USAGE,None if i%4 else {"ok":True})
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(reserve,range(200)))
        assert [r["reserved"] for r in reconcile(meter)]==[50]*4
        list(pool.map(settle,range(200)))
    lanes=reconcile(meter)
    assert [r["calls"] for r in lanes]==[50,50,0,0]
    assert [r["reserved"] for r in lanes]==[0,0,0,50]
    assert setup_meter(db,[]).snapshot()==meter.snapshot()
    sql=[]
    db.set_trace_callback(sql.append)
    try:
        for _ in range(200):
            assert meter.snapshot()["lanes"]==lanes
    finally:
        db.set_trace_callback(None)
    assert not sql
