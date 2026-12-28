"""Offline replay reaches the real scheduler, CLIP, FAISS, and budget ledger."""
from itertools import combinations
import socket

import pytest

from fingerprints import ordered, phash
import replay
import review
from scout import execute


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("离线演示不得请求网络或读取真实旧片")
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(review, "check", blocked)
    monkeypatch.setattr(review, "sample", blocked)
    monkeypatch.setenv("SCOUT_DEMO_SPEED", "0")


def test_no_arbitration_candidates():
    cfg = dict(loops=8)
    io = replay.demo(cfg)
    samples = {}
    for stage in (0, 1):
        for branch in replay._plan(stage, 8)["branches"]:
            rows, _ = io["fetch"](branch, 1, 20)
            for r in rows:
                item = io["verify"](r)
                frames, _ = io["sampler"](item)
                hashes = [phash(frame) for _, frame in frames]
                assert len(set(hashes)) == 4
                assert all(0 <= t < item["seconds"] for t, _ in frames)
                samples[item["demo_id"]] = (item, hashes)
    assert len(samples) == 32
    for (a, ah), (b, bh) in combinations(samples.values(), 2):
        assert a["title"] != b["title"]
        assert abs(a["seconds"] - b["seconds"]) > max(3, .03*max(a["seconds"], b["seconds"]))
        assert ordered(ah, bh) == 0


@pytest.mark.parametrize("loops", [1, 3, 8, 10])
def test_two_offline_waves(tmp_path, loops):
    cfg = dict(loops=loops, fresh=False, vision="metadata", topic="覆盖", resume="existing")
    io = replay.demo(cfg)
    assert cfg["demo"] and cfg["fresh"] and cfg["vision"] == "strict" and not cfg["resume"]
    assert cfg["loops"] == loops and cfg["topic"] == "游泳"
    events = []
    folder = tmp_path / "demos" / "example"
    result = execute(cfg, folder, observer=events.append, **io)
    assert result["status"]["met"] and result["rounds"] == 2
    assert result["plans"][0]["feedback"]["action"] == "expand"
    assert result["plans"][0]["progress"]["count"] == 0
    assert result["plans"][1]["branches"][0]["focus"] == "蛙泳"
    if loops > 1:
        assert result["plans"][1]["branches"][1]["focus"] == "蝶泳"
    assert len(result["selected"]) == loops
    assert result["stats"]["duplicates"] >= loops
    assert not any(x.get("neighbors") for x in result["records"])
    assert not list(folder.glob("*.xlsx"))
    bill = result["usage"]
    assert bill["tokens"] > 0 and bill["usd"] > 0 and bill["reserved"] == 0
    assert {x["role"] for x in bill["calls"]} == {"planner", "reviewer", "auditor"}
    assert sum(x["role"] == "planner" for x in bill["calls"]) == 2
    assert sum(x["event"] == "reserve" for x in events) == len(bill["calls"])
    assert sum(x["event"] == "index" for x in events) == loops
    assert events[-1]["event"] == "finished"
