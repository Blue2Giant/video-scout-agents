"""Resume budget tests with temporary SQLite receipts and a blocked network."""
from contextlib import closing
from decimal import Decimal
import socket
import sqlite3
from types import SimpleNamespace

import pytest

import cli_config
from memory import Memory
from meter import Meter, StopBudget, WaitBudget, committed_usage, current_loop, is_uncapped
import scout


JOB = "20260102-123456-aabbcc"


@pytest.fixture
def task(tmp_path, monkeypatch):
    def forbidden(*a, **kw):
        pytest.fail("A budget preview must never start a job or send a request")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(scout, "ROOT", tmp_path)
    monkeypatch.setattr(cli_config, "_active", dict(cli_config._DEFAULT))
    monkeypatch.setattr(scout, "prepare", forbidden)
    root = tmp_path / "runs"
    folder = root / JOB
    folder.mkdir(parents=True)
    cfg = scout.parse(["工笔", "--platform", "youtube", "--loops", "2", "--uncapped"])
    scout.dump(folder / "config.json", cfg)
    # Costs in an old checkpoint may be stale. The ledger below is authoritative.
    scout.dump(folder / "checkpoint.json", dict(tokens=1, usd=0))
    path = root / "memory.sqlite3"
    mem = Memory(path, cfg, JOB)
    with closing(mem.db) as db, db:
        mem.save(dict(turn=0, records=[], phase="plan", stats={}, plans=[], used=0))
        log = lambda *a, **kw: None
        meter = Meter(db, JOB, cfg, log)
        meter.reserve("a", "planner", "{}", 0)
        meter.receipt("a", "planner", SimpleNamespace(input_tokens=453, output_tokens=10), {"ok": True})
        token = current_loop.set(2)
        try:
            meter.reserve("b", "auditor", "{}", 0)
            meter.receipt("b", "auditor", SimpleNamespace(input_tokens=20, output_tokens=7), None)
            meter.reserve("c", "reviewer", "{}", 0)
            meter.failed("c", False, defer=True)
            meter.reserve("d", "arbitrator", "{}", 0)
            meter.failed("d", False)
        finally:
            current_loop.reset(token)
        other = Meter(db, "elsewhere", cfg, log)
        other.reserve("a", "planner", "x" * 10000, 0)
        usage = committed_usage(db, JOB)
        assert usage["tokens"] == 490 and usage["reserved_tokens"] == 3278
        assert usage["total_tokens"] == 3768
        assert usage["usd"] == .000837 and usage["reserved_usd"] == .0188025
        assert usage["total_usd"] == .0196395
        assert meter.totals() == dict(tokens=usage["total_tokens"], usd=usage["total_usd"])
    return SimpleNamespace(cfg=cfg, folder=folder, db=path, usage=usage)


def resume(*args):
    return scout.parse(["--resume", JOB, *args], form=True)


def test_change_unlimited_to_cumulative_cap_is_read_only(task):
    original = (task.folder / "config.json").read_bytes(), task.db.read_bytes()
    assert is_uncapped(resume())
    cfg = resume("--token-budget=5000", "--budget-usd", ".03")
    assert cfg["uncapped"] is False and (cfg["token_budget"], cfg["budget_usd"]) == (5000, .03)
    assert cfg["rates"] == task.cfg["rates"] and cfg["loops"] == 2
    assert original == ((task.folder / "config.json").read_bytes(), task.db.read_bytes())
    assert is_uncapped(resume())


@pytest.mark.parametrize("args", [
    ["--token-budget", "5000"], ["--budget-usd=.03"],
    ["--token-budget", "0", "--budget-usd", ".03"],
    ["--token-budget", "5000", "--budget-usd", "inf"],
    ["--token-budget", "5000", "--budget-usd", "nan"],
    ["--token-budget", "5000", "--budget-usd", "-1"],
    ["--token-budget", "3768", "--budget-usd", ".03"],
    ["--token-budget", "5000", "--budget-usd", ".0196395"],
    ["--token-budget", "3767", "--budget-usd", ".03", "--retry-unknown"],
    ["--token-budget", "5000", "--budget-usd", ".0196394999", "--retry-unknown"],
])
def test_missing_invalid_and_already_committed_caps_are_rejected(task, args):
    with pytest.raises(ValueError):
        resume(*args)


def test_existing_caps_may_be_lowered_individually_but_not_removed(task):
    saved = dict(task.cfg, uncapped=False, token_budget=20000, budget_usd=.5)
    scout.dump(task.folder / "config.json", saved)
    assert resume("--token-budget", "5000")["budget_usd"] == .5
    assert resume("--budget-usd", ".04")["token_budget"] == 20000
    both = resume("--token-budget", "5000", "--budget-usd", ".04")
    assert (both["token_budget"], both["budget_usd"]) == (5000, .04)
    with pytest.raises(ValueError):
        resume("--uncapped")
    with pytest.raises(ValueError):
        resume("--budget-usd", ".001")


def test_shared_budget_leaves_only_uncommitted_headroom(task):
    # Exactly 514 prompt + 350 output tokens fit at this cost. No rounding loss.
    amount = Decimal(".0196395") + (514 * Decimal("1.875") + 350 * Decimal("7.5")) / 10**6
    cfg = resume("--token-budget", "4632", "--budget-usd", str(amount))
    with closing(sqlite3.connect(task.db)) as db:
        meter = Meter(db, JOB, cfg, lambda *a, **kw: None)
        assert meter.reserve("next", "planner", "{}", 0) == 350
        assert meter.totals() == dict(tokens=4632, usd=float(amount))
        with pytest.raises(WaitBudget):
            meter.reserve("too-soon", "auditor", "{}", 0)
        meter.receipt("next", "planner", SimpleNamespace(input_tokens=514, output_tokens=350), {"ok": True})
        with pytest.raises(StopBudget):
            meter.reserve("too-much", "reviewer", "{}", 0)
        assert meter.snapshot()["reserved_tokens"] == task.usage["reserved_tokens"]


@pytest.mark.parametrize("corruption", [
    "DROP TABLE calls", "DELETE FROM jobs", "UPDATE calls SET usd=NULL",
    "UPDATE calls SET i=-1", "UPDATE calls SET status='missing'",
])
def test_corrupt_ledger_cannot_be_treated_as_zero(task, corruption):
    with closing(sqlite3.connect(task.db)) as db, db:
        db.execute(corruption)
    with pytest.raises(ValueError):
        resume("--token-budget", "5000", "--budget-usd", ".03")
