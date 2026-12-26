"""Offline capacity, backpressure, concurrency, and accounting regressions."""
import json
import math
import socket
import sqlite3
import threading
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

import capacity
import scout
import sources
import verify
from memory import Memory
from meter import Meter, StopBudget, current_loop

YT = "Agent Reach"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("Scaling tests must not contact a provider or a search service")
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(sources.subprocess, "run", blocked)
    monkeypatch.setattr(scout.cli_config, "settings", lambda: dict(provider="offline", model="fixture"))


def config(*extra):
    return scout.parse(["游泳", "--platform", "yt", "--vision", "metadata",
                        "--loops", "1", "--rounds", "1", "--channel", YT, *extra])


def candidate(i, estimate=60):
    return dict(url=f"https://youtu.be/{i:011d}", hint=f"游泳 {i}", source=YT,
                query="swimming", estimate=estimate)


def check(item):
    assert item["platform"] == "YouTube"
    i = int(item["uid"].split(":")[1])
    return dict(item, status="原页通过", title=f"测试 {i}", description="游泳",
                author=f"作者 {i}", seconds=60 + 10*i, reason="")


class Team:
    def __init__(self, log):
        pass

    def decide(self, name, payload, images=()):
        if name == "planner":
            assert payload["request"]["platforms"] == ["YouTube"]
            assert payload["request"]["channels"] == [YT]
            return dict(branches=[dict(focus=q, en=q) for q in
                                  ("breaststroke", "butterfly")[:payload["loops"]]])
        assert name == "reviewer"
        return dict(results=[dict(n=row["n"], verdict="yes", why="fixture")
                             for row in payload["rows"]])


def test_routes_and_platform_aliases(monkeypatch):
    monkeypatch.setattr(capacity,"no_opencli",lambda:False)
    assert capacity.routes([], None) == list(sources.SOURCES)
    assert capacity.routes(["YouTube"], None) == [YT, "SearXNG"]
    assert capacity.routes(["B站", "YouTube"], None) == ["OpenCLI", YT, "SearXNG"]
    assert capacity.routes(["YouTube", "央视"], None) == [YT, "SearXNG"]
    assert capacity.routes(["YouTube"], ["SearXNG"]) == ["SearXNG"]
    assert config("--platform", "yOuTuBe")["platforms"] == ["YouTube"]
    with pytest.raises(SystemExit):
        config("--channel", "OpenCLI")


def test_twenty_thousand_hours_is_a_forecast_not_a_budget_increase():
    cfg = scout.parse(["游泳", "--platform", "YouTube", "--total-hours", "20000",
                       "--max-per-author", "4", "--plan-only"])
    f = capacity.forecast(cfg)
    assert cfg["bulk"] and cfg["count"] == 1 and cfg["channels"] == [YT, "SearXNG"]
    assert cfg["token_budget"] == 100000 and cfg["budget_usd"] == .5
    assert f["target_seconds"] == 72000000
    assert f["expected_videos"] == 80000 and f["expected_checks"] == 533334
    assert f["min_authors"] == 20000
    assert f["checks_limit"] == cfg["max_checks"] < f["expected_checks"]
    assert f["single_site_pacing_hours"] == round(533333*1.25/3600, 2)
    assert f["warnings"]
    limited = capacity.forecast(dict(cfg, checks_per_round=2, rounds=3, max_seconds=600))
    assert limited["checks_limit"] == 6
    assert limited["avg_seconds"] == 600 and limited["expected_videos"] == 120000
    assert any("不可能" in text for text in limited["warnings"])


def test_plan_only_cli_never_starts_a_job(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(scout, "ROOT", tmp_path)
    monkeypatch.setattr(scout.cli_config, "main", lambda argv: argv)
    monkeypatch.setattr(scout, "execute", lambda *a, **kw: pytest.fail("Started a real job"))
    assert scout.main(["游泳", "--total-hours", "20000", "--platform", "yt", "--plan-only"]) == 0
    output = capsys.readouterr().out
    assert "20,000" in output and "80,000" in output and "533,334" in output
    assert YT in output and "OpenCLI" not in output and "SearXNG" in output
    assert not list(tmp_path.iterdir())


def test_youtube_redirect_cannot_escape_the_platform(monkeypatch):
    requests = []

    def redirect(url, **kwargs):
        requests.append(url)
        return nullcontext(SimpleNamespace(status_code=302, is_redirect=True,
            headers={"Location": "https://www.bilibili.com/video/BV1WPSsznEqc"}))

    monkeypatch.setattr(verify, "pace", lambda platform: None)
    monkeypatch.setattr(verify.requests, "get", redirect)
    row = verify.check(candidate(1))
    assert row["status"] == "待核验" and "跳转" in row["reason"]
    assert requests == ["https://www.youtube.com/watch?v=00000000001"]


def test_native_youtube_only_and_ingest_hard_filter(tmp_path, monkeypatch):
    commands = []

    def command(argv, **kwargs):
        commands.append(argv)
        items = [
            ("https://youtu.be/00000000001", "游泳"),
            ("https://www.youtube.com/shorts/00000000001", "同一条"),
            ("https://www.bilibili.com/video/BV1WPSsznEqc", "其他平台"),
            ("https://vimeo.com/987654321", "其他平台"),
            ("https://youtube.com.example.invalid/watch?v=00000000004", "无效域名"),
        ]
        return SimpleNamespace(returncode=0, stdout=json.dumps(
            dict(items=[dict(url=u, title=t) for u,t in items])))

    monkeypatch.setattr(sources.subprocess, "run", command)
    cfg = config("--max-checks", "3")
    result = scout.execute(cfg, tmp_path/"one", Team, sources.search, check)
    assert len(commands) == 1 and commands[0][0].name == "agent-reach"
    assert commands[0][1:3] == ["youtube", "search"]
    assert result["stats"]["unsupported"] == 1 and result["stats"]["filtered"] == 2
    assert result["stats"]["duplicates"] == 1 and result["stats"]["unique"] == 1
    assert result["records"][0]["uid"] == "YouTube:00000000001"
    db = sqlite3.connect(tmp_path/"memory.sqlite3")
    try:
        assert db.execute("SELECT uid FROM pool").fetchall() == [("YouTube:00000000001",)]
    finally:
        db.close()


def test_one_author_concurrent_commits_recheck_and_release(tmp_path, monkeypatch):
    cfg = config("--loops", "2", "--count", "2", "--max-checks", "2", "--max-per-author", "1")
    ready = threading.Barrier(2, timeout=5)
    original = scout.visual

    def concurrent(*args):
        # Both lanes passed the early quota check before either may commit.
        ready.wait()
        return original(*args)

    def fetch(plan, pages, limit, channels):
        return [candidate(1 if plan["en"] == "breaststroke" else 2)], []

    def same_author(row):
        author = "  ＳｗＩＭ   Team " if row["uid"].endswith("1") else "swim team"
        return dict(check(row), author=author)

    monkeypatch.setattr(scout, "visual", concurrent)
    result = scout.execute(cfg, tmp_path/"two", Team, fetch, same_author)
    assert {r["status"] for r in result["records"]} == {"入选", "作者限额"}
    assert result["status"]["count"] == 1
    assert result["supply"]["pending"] == 1 and result["supply"]["reserved"] == 0
    assert result["diversity"]["authors"] == 1


def test_prefetch_during_active_review_on_one_channel(tmp_path):
    cfg = config("--prefetch-pages", "2", "--count", "3", "--max-checks", "4")
    reviewing = threading.Event()
    second_page = threading.Event()
    calls = []
    events = []

    class SlowReview(Team):
        def decide(self, name, payload, images=()):
            if name == "reviewer" and not reviewing.is_set():
                reviewing.set()
                assert second_page.wait(5)
            return super().decide(name, payload, images)

    def fetch(plan, pages, limit, channels):
        assert channels == [YT] and plan["_platforms"] == ["YouTube"]
        calls.append(pages[YT])
        if pages[YT] == 1:
            return [candidate(1)], []
        assert reviewing.wait(5)
        second_page.set()
        return [candidate(1), candidate(2), candidate(3)], []

    result = scout.execute(cfg, tmp_path/"prefetch", SlowReview, fetch, check, observer=events.append)
    assert calls == [1, 2] and result["status"]["met"]
    assert result["stats"]["duplicates"] == 1 and result["stats"]["unique"] == 3
    assert [e["active"] for e in events if e["event"] == "tool"] == [1, 0, 1, 0]
    assert [r["fresh"] for r in result["channels"]] == [1, 2]


def test_duplicate_only_page_stops_speculative_paging(tmp_path):
    cfg = config("--prefetch-pages", "4", "--count", "5", "--max-checks", "8")
    result = scout.execute(cfg, tmp_path/"duplicates", Team, lambda *args: ([candidate(1)], []), check)
    assert [row["page"] for row in result["channels"]] == [1, 2]
    assert result["stats"]["duplicates"] == 1 and result["status"]["count"] == 1


def test_high_then_low_watermark_resumes_search(tmp_path):
    cfg = config("--queue-high", "4", "--checks-per-round", "2", "--rounds", "3",
                 "--max-checks", "6", "--count", "8")
    events = []

    def fetch(plan, pages, limit, channels):
        return [candidate(i) for i in range(1, 7)], []

    result = scout.execute(cfg, tmp_path/"buffer", Team, fetch, check, observer=events.append)
    assert [e["round"] for e in events if e["event"] == "reuse_queue"] == [2]
    assert [e["round"] for e in events if e["event"] == "planner_context"] == [1, 3]
    assert [e["round"] for e in events if e["event"] == "retrieval"] == [1, 3]
    assert [p["backlog"] for p in result["plans"]] == [0, 4, 2]
    assert len(result["records"]) == 6


@pytest.mark.parametrize("hint,expect_search", [(60, True), (None, True), (3600, False)])
def test_inventory_duration_can_trigger_new_queries_but_never_counts(tmp_path,hint,expect_search):
    cfg = config("--total-hours", "5", "--max-checks", "2", "--prefetch-pages", "1")
    mem = Memory(tmp_path/"memory.sqlite3", cfg, "previous")
    try:
        with mem.db:
            plan = mem.schedule(dict(en="training"), [])
            mem.ingest(1, plan, [candidate(i, hint) for i in range(1,7)],
                       [dict(source=YT,rows=6,note="成功")])
    finally:
        mem.db.close()
    result = scout.execute(cfg, tmp_path/"duration", Team, lambda *args: ([], []), check)
    assert result["plans"][0]["backlog"] == 6
    assert bool(result["channels"]) == expect_search
    assert not result["status"]["met"]
    assert 0 < result["status"]["seconds"] == sum(r["seconds"] for r in result["records"]) < 18000


def test_high_watermark_overrides_duration_demand():
    cfg = dict(bulk=True, queue_high=12, loops=2)
    need = dict(missing=0, short_seconds=9000)
    def window(n):
        return capacity.window(cfg,need,dict(pending=n,known=n,seconds=100),cap=2,left=50)
    assert window(12) == dict(high=12, low=6, refill=False, time_short=True)
    assert window(11)["refill"] and window(5)["refill"]


def test_parallel_ledger_cached_write_reject_unknown_and_reopen(tmp_path):
    db = sqlite3.connect(tmp_path/"calls.sqlite3", check_same_thread=False)
    cfg = dict(token_budget=100000, budget_usd=5,
               rates=dict(input=2., cached=1., write=3., output=4.))
    meter = Meter(db,"job",cfg,lambda *args,**kwargs: None)
    barrier = threading.Barrier(4,timeout=5)
    usage = SimpleNamespace(input_tokens=100,output_tokens=20,
        input_tokens_details=SimpleNamespace(cached_tokens=30,cache_write_tokens=10))

    def call(pair):
        lane, role = pair
        current_loop.set(lane)
        meter.reserve(role,role,"{}",0)
        barrier.wait()
        if lane < 3:
            answer = {"ok":True} if lane == 1 else None
            meter.receipt(role,role,usage,answer)
            meter.receipt(role,role,usage,answer)
        else:
            meter.failed(role,known_rejection=lane==3)

    try:
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(call,enumerate(("planner","reviewer","auditor","arbitrator"),1)))
        expected = 2*(60*2 + 30 + 10*3 + 20*4)/1e6
        snap = meter.snapshot()
        assert snap["tokens"] == 240 and math.isclose(snap["usd"],expected)
        assert snap["reserved"] == 1 and snap["reserved_tokens"] == 514+450
        assert meter.used == meter.totals()
        assert math.isclose(meter.used["usd"],expected+snap["reserved_usd"])
        assert {c["loop"]:c["status"] for c in meter.summary()["calls"]} == {
            1:"done", 2:"invalid", 4:"reserved"}
        restored = Meter(db,"job",cfg,lambda *args,**kwargs: None)
        assert restored.snapshot() == snap
        assert restored.cached("planner") == {"ok":True}
        with pytest.raises(StopBudget):
            restored.cached("arbitrator")
    finally:
        db.close()
