"""The resume preview reads one real SQLite checkpoint without starting any worker."""
from contextlib import closing
import json
import socket
import sqlite3
from types import SimpleNamespace

import pytest

import cli_config
from fingerprints import VERSION
from memory import Memory
from meter import Meter, current_loop
import scout
from studio import Studio


JOB = "20260102-123456-abcdef"
OTHER = "20260102-111111-123456"
PRIVATE = "not-for-browser-9654"
SOURCE = "Agent Reach"


@pytest.fixture
def app(tmp_path, monkeypatch):
    def forbidden(*a, **kw):
        pytest.fail("The preview must not launch a job or request data")
    monkeypatch.setattr(scout, "ROOT", tmp_path)
    monkeypatch.setattr(cli_config, "_active", dict(cli_config._DEFAULT))
    monkeypatch.setattr(scout, "prepare", forbidden)
    monkeypatch.setattr(scout, "run_job", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    return Studio(scout, {})


def preview(app, job=JOB):
    return app.handle("/api/continuity", dict(resume=job))


def receipts(mem):
    meter = Meter(mem.db, mem.job, mem.cfg, lambda *a, **kw: None)
    meter.turn = 2
    for role, lane, status in [("planner", 0, "done"), ("reviewer", 2, "done"),
                               ("auditor", 1, "invalid"), ("auditor", 1, "held"),
                               ("reviewer", 2, "unknown")]:
        token = current_loop.set(lane)
        try:
            key = meter.key(role, [PRIVATE, status])
            meter.reserve(key, role, "{}", 0)
            if status == "held":
                meter.failed(key, False, defer=True)
            elif status != "unknown":
                meter.receipt(key, role, SimpleNamespace(input_tokens=11, output_tokens=3),
                              dict(note=PRIVATE) if status == "done" else None)
        finally:
            current_loop.reset(token)


@pytest.fixture
def snapshot(app):
    cfg = scout.parse(["工笔", "--platform", "youtube", "--channel", SOURCE,
                       "--count", "10", "--rounds", "5", "--loops", "2", "--vision", "strict"])
    cfg["scope"] = PRIVATE
    folder = app.root / JOB
    folder.mkdir(parents=True)
    scout.dump(folder / "config.json", cfg)
    # These human-readable exports can lag SQLite after a forced exit.
    scout.dump(folder / "checkpoint.json", dict(checked=0, progress=dict(count=0, seconds=0)))
    scout.dump(folder / "report.json", dict(records=[], selected=[], note=PRIVATE))
    mem = Memory(app.root / "memory.sqlite3", cfg, JOB)
    with closing(mem.db) as db, db:
        schedule = mem.schedule(dict(en="painting"), [])
        rows = [dict(source=SOURCE, query="painting", hint=PRIVATE, url=f"https://youtu.be/{n:011d}")
                for n in range(1, 7)]
        mem.ingest(1, schedule, rows, [dict(source=SOURCE, rows=6, note="成功")])
        items = [json.loads(r[0]) for r in db.execute("SELECT data FROM pool ORDER BY uid")]
        mem.claim(items[:5])
        # Both candidates came from a Loop 1 query. Loop 2 actually accepted the video.
        for n, status, seconds, lane in [(1, "主题不符", 80, 1), (2, "入选", 65, 2)]:
            row = dict(items[n-1], n=n, loop=lane, round=1, status=status,
                       seconds=seconds, title=PRIVATE, author=PRIVATE)
            mem.record(row)
            mem.mark(row)
        db.execute("INSERT INTO fingerprints VALUES(?,?,?,?,?)",
                   (mem.space, items[1]["uid"], VERSION, "[0,1,2]", bytes(2048)))
        # A second job can own accepted fingerprints in the same shared search space.
        db.execute("INSERT INTO accepted VALUES(?,?,?,?,?,?,?)",
                   (mem.space, "YouTube:abcdefghijk", OTHER, 900, PRIVATE, PRIVATE, PRIVATE))
        db.execute("INSERT INTO fingerprints VALUES(?,?,?,?,?)",
                   (mem.space, "YouTube:abcdefghijk", VERSION, "[0,1,2]", bytes(2048)))
        lanes = [dict(loop=i, focus=focus, scheduled={}) for i, focus in [(1, "山水"), (2, "花鸟")]]
        jobs = {
            "1": dict(phase="visual", items=[
                dict(items[2], n=3, round=2, loop=1, status="原页通过", initial="yes"),
                dict(items[3], n=4, round=2, loop=1, status="主题不符", initial="no")]),
            "2": dict(phase="review", pages_checked=True, items=[
                dict(items[4], n=5, round=2, loop=2, status="原页通过")]),
        }
        mem.save(dict(turn=2, phase="wave", used=0, stats={}, cap=4, next_n=6,
                      plans=[dict(round=1, checked=2, context_chars=125),
                             dict(round=2, context_chars=234, branches=lanes)],
                      lanes=lanes, jobs=jobs, completed=[], tickets={}, reuse=False))
        receipts(mem)
        # An unrelated job must not change this job's role totals.
        db.execute("""INSERT INTO calls SELECT ?,key,turn,role,status,i,o,cached,writes,usd,
                      images,answer,started,lane FROM calls WHERE job=?""", (OTHER, JOB))
    return app


def test_preview_reconciles_lanes_and_roles_without_leaking_inputs(snapshot):
    db = snapshot.root / "memory.sqlite3"
    original = db.read_bytes()
    state = preview(snapshot)
    assert state["job"] == JOB and state["turn"] == 2
    assert (state["checked"], state["won"], state["seconds"]) == (2, 1, 65)
    assert (state["plans"], state["queries"], state["prints"]) == (2, 1, 1)
    assert (state["pending"], state["inflight"], state["frames"]) == (1, 3, 1)
    assert state["commit"] == 1 and state["counts"] == {"入选": 1, "主题不符": 1}
    assert state["ledger"] and state["tokens"] == 3 * 14 and state["reserved"] > 0
    assert [lane["phase"] for lane in state["lanes"]] == ["visual", "review"]
    assert [(r["loop"], r["checked"], r["won"], r["inflight"], r["frames"], r["focus"])
            for r in state["lanes"]] == [(1, 1, 0, 2, 1, "山水"), (2, 1, 1, 1, 0, "花鸟")]
    roles = state["roles"]
    assert set(roles) == {"planner", "reviewer", "auditor", "arbitrator"}
    totals = {name: tuple(r[k] for k in ("valid", "invalid", "unknown", "held"))
              for name, r in roles.items()}
    assert totals == {"planner": (1,0,0,0), "reviewer": (1,0,1,0),
                      "auditor": (0,1,0,1), "arbitrator": (0,0,0,0)}
    raw = json.dumps(state, ensure_ascii=False)
    assert not any(v in raw for v in (PRIVATE, "youtu.be/", OTHER, str(snapshot.root), snapshot.secret))
    assert not snapshot.busy() and snapshot.panel is None and not snapshot.drafts
    assert db.read_bytes() == original


@pytest.mark.parametrize("action", [
    "DELETE FROM results WHERE n=1",
    "DELETE FROM saved_plans WHERE n=1",
    "UPDATE pool SET state='pending' WHERE state='reserved'",
    # Same number of reservations, wrong identities.
    "UPDATE pool SET probe=probe+1 WHERE state='reserved'",
    "UPDATE jobs SET state=json_remove(state,'$.lanes[1]')",
    "UPDATE jobs SET state=json_set(state,'$.history.indexed',123)",
    "UPDATE results SET n=99 WHERE n=1",
    "UPDATE jobs SET space='wrong-scope'",
])
def test_inconsistent_snapshot_is_not_advertised_as_restorable(snapshot, action):
    with closing(sqlite3.connect(snapshot.root / "memory.sqlite3")) as db, db:
        db.execute(action)
    with pytest.raises(ValueError):
        preview(snapshot)
    assert not snapshot.busy()


def test_preview_distinguishes_legacy_inline_history_from_an_empty_ledger(snapshot):
    with closing(sqlite3.connect(snapshot.root / "memory.sqlite3")) as db, db:
        state = json.loads(db.execute("SELECT state FROM jobs").fetchone()[0])
        state["records"] = [json.loads(row[0]) for row in db.execute("SELECT data FROM results")]
        db.execute("UPDATE jobs SET state=?", (json.dumps(state),))
        db.execute("DROP TABLE results")
        db.execute("DROP TABLE calls")
        db.execute("UPDATE fingerprints SET model='different-version'")
    result = preview(snapshot)
    assert result["checked"] == 2 and result["won"] == 1 and result["seconds"] == 65
    assert result["prints"] == 0 and not result["ledger"]


def test_pending_calls_require_separate_confirmation_and_changed_preview_expires(snapshot):
    state = preview(snapshot)
    request = dict(resume=JOB, revision=state["revision"])
    with pytest.raises(ValueError, match="回执未知"):
        snapshot.plan(request)
    request.update(retry_unknown=True)
    assert snapshot.plan(request)["draft"]
    # Simulate an update committed to SQLite before the JSON summary is rewritten.
    with closing(sqlite3.connect(snapshot.root / "memory.sqlite3")) as db, db:
        db.execute("UPDATE calls SET i=i+1 WHERE job=?", (JOB,))
    with pytest.raises(ValueError, match="更新"):
        snapshot.plan(request)


@pytest.mark.parametrize("job", ["", "../" + JOB, JOB + "/config.json", "latest", OTHER])
def test_only_named_persisted_task_is_accepted(snapshot, job):
    with pytest.raises(ValueError):
        preview(snapshot, job)


def test_missing_database_is_not_created_by_preview(app):
    folder = app.root / JOB
    folder.mkdir(parents=True)
    scout.dump(folder / "config.json", scout.parse(["工笔", "--platform", "youtube"]))
    with pytest.raises(ValueError):
        preview(app)
    assert not (app.root / "memory.sqlite3").exists()
