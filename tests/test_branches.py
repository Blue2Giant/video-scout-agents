"""Network-free planner, scheduling and stagnation tests against the SQLite ledger."""
from copy import deepcopy
import json

import pytest

import branches
from memory import Memory, encode


def ledger(tmp_path, **overrides):
    cfg = dict(topic="游泳", scope="", must=[], exclude=[], platforms=[],
               min_seconds=0, max_seconds=0, vision="strict", fresh=False,
               channels=["OpenCLI"], min_novelty=.2, loops=2, patience=2)
    cfg.update(overrides)
    return Memory(tmp_path / "memory.sqlite3", cfg, "job")


def branch(query, backup=""):
    return dict(focus=query, zh=query, alt_zh=backup, facet_zh=query,
                web="", alt_web="", facet_web="", en="", alt_en="", facet_en="")


def metric(loop, valid=20, fresh=0, checked=0, won=0, failed=False):
    return dict(loop=loop, focus=f"方向 {loop}", valid=valid, fresh=fresh,
                checked=checked, won=won, failed=failed)


def test_distinct_pages_and_platforms(tmp_path):
    m = ledger(tmp_path, loops=3, channels=["OpenCLI", "Agent Reach", "SearXNG"],
               platforms=["B站"])
    plan = branches.Plan(branches=[
        dict(branch("游泳 决赛"), en="swim", web="swimming races"),
        dict(branch("决赛　游泳", "蛙泳"), web="races swimming", alt_web="swim drills"),
        dict(branch("https://x.invalid", "--foo"), web="site:example.invalid"),
    ]).model_dump()
    st = {}
    result = branches.schedule(m.cfg, st, m, plan, m.history())
    assert [r["loop"] for r in result] == [1, 2, 3]
    assert [r["scheduled"]["OpenCLI"]["q"] for r in result[:2]] == ["游泳 决赛", "蛙泳"]
    assert [r["scheduled"]["SearXNG"]["q"] for r in result[:2]] == ["swimming races", "swim drills"]
    assert not any("Agent Reach" in r["scheduled"] for r in result)
    assert not result[2]["scheduled"]
    assert st["branch_round"] == [1, 2]


def test_force_new_direction_in_weak_loop_only(tmp_path):
    m = ledger(tmp_path)
    st = {}
    plan = dict(branches=[branch("游泳 决赛", "蛙泳"), branch("混合接力", "蝶泳")])
    for b in branches.schedule(m.cfg, st, m, plan, []):
        m.ingest(1, b["scheduled"], [], [])
    # Both have high historic yield. Expanding a stalled loop must override
    # the ordinary scheduler's preference for page 2 of that historic query.
    m.db.execute("UPDATE probes SET valid=10, fresh=10, checked=5, won=4")
    out = branches.feedback(m.cfg, st, [metric(1), metric(2, fresh=9, checked=5, won=4)], 0)
    assert out["action"] == "continue"
    assert [b["expand"] for b in st["adaptive"]["branches"]] == [True, False]
    plan["branches"][0]["zh"] = "决赛 游泳"
    a, b = branches.schedule(m.cfg, json.loads(encode(st)), m, plan, m.history())
    weak, good = [x["scheduled"]["OpenCLI"] for x in (a, b)]
    assert (weak["q"], weak["strategy"], weak["page"]) == ("蛙泳", "子类扩词", 1)
    assert (good["q"], good["page"]) == ("混合接力", 2)


def test_one_loop_legacy_plan_and_early_stop(tmp_path):
    m = ledger(tmp_path, loops=1)
    st = {}
    plan = dict(zh="游泳", alt_zh="蝶泳")
    for turn, (q, action) in enumerate([("游泳", "expand"), ("蝶泳", "stop")], 1):
        row, = branches.schedule(m.cfg, st, m, plan, m.history())
        assert row["scheduled"]["OpenCLI"]["q"] == q
        m.ingest(turn, row["scheduled"], [], [])
        assert branches.feedback(m.cfg, st, [metric(1, valid=0)], 0)["action"] == action
    assert st["adaptive"]["streak"] == 2


@pytest.mark.parametrize("patience,expected", [(0, "expand"), (1, "stop"), (3, "expand")])
def test_empty_schedule_is_not_an_outage(tmp_path, patience, expected):
    m = ledger(tmp_path, patience=patience)
    st = {}
    for action in ["expand", expected]:
        branches.schedule(m.cfg, st, m, dict(branches=[]), [])
        # Even a caller using all([]) as the failed flag cannot mistake a
        # missing allocation for a failed search.
        rows = [metric(i, valid=0, failed=True) for i in (1, 2)]
        assert branches.feedback(m.cfg, st, rows, 0)["action"] == action
        assert not any(r["failed"] for r in st["adaptive"]["branches"])


def test_outage_backlog_and_recovery(tmp_path):
    m = ledger(tmp_path, loops=1)
    st = {}
    assert branches.feedback(m.cfg, st, [metric(1, fresh=5, checked=5)], 0)["action"] == "expand"
    for _ in range(4):
        out = branches.feedback(m.cfg, st, [metric(1, valid=0, failed=True)], 0)
        assert out["action"] == "continue" and st["adaptive"]["streak"] == 1
        assert st["adaptive"]["branches"][0]["expand"]
    assert branches.feedback(m.cfg, st, [metric(1)], 7)["action"] != "stop"
    assert branches.feedback(m.cfg, st, [], 4)["action"] != "stop"
    st["reuse"] = True
    assert branches.feedback(m.cfg, st, [metric(1, valid=0, checked=4)], 0)["action"] == "expand"
    assert st["adaptive"]["streak"] == 2
    st["reuse"] = False
    assert branches.feedback(m.cfg, st, [metric(1, fresh=8, checked=3, won=1)], 0)["action"] == "continue"
    assert st["adaptive"]["streak"] == 0


def test_context_and_constraints_bounded(tmp_path):
    m = ledger(tmp_path, loops=8, topic="蛙泳", scope="只接受蛙泳比赛", must=["决赛"], exclude=["教学"])
    for n in range(90):
        plan = m.schedule({"zh": f"蛙泳 决赛 {n}"}, [])
        m.ingest(n, plan, [], [])
    base = dict(memory=m.context(m.history()), request=deepcopy(m.cfg))
    original = deepcopy(base)
    st = {}
    for _ in range(100):
        branches.feedback(m.cfg, st, [metric(i) for i in range(1, 9)], 100)
    data = branches.payload(m.cfg, st, m, base)
    assert data["request"] == m.cfg and base == original
    assert data["loops"] == 8 and data["memory"]["queries"] == 90
    assert len(encode(data["memory"])) <= 4200
    assert len(data["memory"]["adaptive"]["branches"]) == 8
    assert len(encode(st)) < 2000
