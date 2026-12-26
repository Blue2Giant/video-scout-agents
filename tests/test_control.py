"""Offline integration checks for local task ownership, archives and pause requests."""
from io import BytesIO
import json
import threading
import time
from types import SimpleNamespace

import pytest

import control
import live
import scout
import studio
from test_interim import get_client
from test_studio import app, finish, install_offline, request, source


JOB = "20261201-154200-000001"
OTHER = "20261201-154200-000002"


def post_stop(app, payload, *, secret=None, origin=None):
    # get_client has already installed the byte-stream-only HTTP server.
    server, url = app.server(8978)
    body = json.dumps(payload).encode()
    headers = {"Host": "127.0.0.1:8978", "Origin": origin or url.rstrip("/"),
               "Content-Type": "application/json", "Content-Length": len(body),
               "X-Scout": secret or app.secret}
    raw = "POST /api/stop HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    stream, reply = BytesIO((raw + "\r\n").encode() + body), BytesIO()
    conn = SimpleNamespace(settimeout=lambda t: None, makefile=lambda *a: stream, sendall=reply.write)
    server.handler(conn, ("127.0.0.1", 55555), server)
    head, response = reply.getvalue().split(b"\r\n\r\n", 1)
    return int(head.split()[1]), json.loads(response)


def read(get, path):
    status, headers, body = get(path)
    assert status == 200 and b"Cache-Control: no-store" in headers
    return json.loads(body)


def wait_current(app, **wanted):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        state = app.running()
        if state and all(state.get(k) == v for k, v in wanted.items()):
            return state
        time.sleep(.02)
    pytest.fail("The other window did not receive the expected task state")


@pytest.mark.parametrize("batch", [False, True])
def test_pause_from_another_window_preserves_checkpoint_and_stops_dispatch(app, monkeypatch, batch):
    started, release = threading.Event(), threading.Event()

    def blocked(*args, **kwargs):
        started.set()
        assert release.wait(12)
        return source(*args, **kwargs)

    install_offline(monkeypatch, blocked)
    peer = studio.Studio(scout, {})
    get = get_client(peer, monkeypatch)
    body = dict(request(app), scope="PRIVATE_INSTRUCTIONS")
    if batch:
        body["topics"] = [body["topic"], "下一个分类"]
    job = app.submit(app.plan(body)["draft"])["job"]
    try:
        assert started.wait(5)
        original = app.running()
        observed = wait_current(peer, job=job, status="running")
        assert original["launch"] == observed["launch"] == app.panel.launch
        assert not observed["campaign"] and not peer.busy()
        ticket = {"job": job, "launch": observed["launch"]}
        assert read(get, "/api/activity") == ticket
        assert read(get, "/api/state")["job"] == job
        assert read(get, "/api/archive/" + job)["mode"] == "live"
        assert peer.task_state(job)["launch"] == ticket["launch"]
        home = read(get, "/api/home")
        assert home["active"] and home["monitor"] and home["active_job"] == job
        assert home["jobs"][0]["lifecycle"] == "running"
        assert home["jobs"][0]["launch"] == ticket["launch"]
        for path in ("/monitor", "/history/" + job):
            code, _, page = get(path)
            assert code == 200 and peer.secret.encode() in page and app.secret.encode() not in page
        for secret in [app.secret, peer.secret, "private-api-key", "PRIVATE_INSTRUCTIONS", '"gateway"']:
            assert secret not in json.dumps([home, observed])
            assert secret not in (app.root / control.STATE).read_text()
        with pytest.raises(ValueError, match="已有任务"):
            peer.submit(demo=True)
        assert post_stop(peer, ticket, secret=app.secret)[0] == 403
        assert post_stop(peer, ticket, origin="https://other.invalid")[0] == 403
        for invalid in ({"job": job}, dict(ticket, job=OTHER), dict(ticket, launch="expired")):
            assert post_stop(peer, invalid)[0] == 400
        assert not app.stop.is_set()
        assert post_stop(peer, ticket) == (200, {"ok": True})
        assert app.stop.is_set()
        assert wait_current(peer, job=job, pausing=True)
        assert read(get, "/api/home")["jobs"][0]["lifecycle"] == "pausing"
    finally:
        release.set()
        app.worker.join(8)
    stopped = finish(app)
    assert "停止" in stopped["stop"] and not peer.running()
    if batch:
        later = app.campaign.snapshot()["tasks"][1]
        assert later["status"] == "waiting" and not later["job"]
    cp = json.loads((app.root / job / "checkpoint.json").read_text())
    archive = read(get, "/api/archive/" + job)
    assert archive["lifecycle"] == "paused" and archive["can_resume"]
    assert archive["progress"]["seconds"] == cp["progress"]["seconds"]
    assert archive["round"] == cp["round"]
    assert read(get, "/api/activity") == {"job": "", "launch": ""}
    assert post_stop(peer, ticket)[0] == 400
    assert "launch" not in archive
    # The second window can restore the same checkpoint rather than creating a new job.
    assert peer.submit(peer.plan({"resume": job})["draft"])["job"] == job
    assert finish(peer)["progress"]["seconds"] == 65
    assert app.task_state(job)["lifecycle"] == "completed"
    assert not app.running() and not peer.running()


def panel(root, job):
    cfg = dict(topic="离线模拟", count=1, rounds=2, channels=["Agent Reach"],
               scope="HIDDEN_SCOPE", gateway="PRIVATE_GATEWAY", api_key="PRIVATE_KEY")
    return live.Panel(cfg, root / job)


def test_launch_scoped_lock_ignores_stale_state_and_rejects_late_clicks(tmp_path):
    first, again = panel(tmp_path, JOB), panel(tmp_path, JOB)
    stop = threading.Event()
    with control.publish(first, stop):
        stale = (tmp_path / control.STATE).read_bytes()
        assert control.current(tmp_path)["launch"] == first.launch
        assert b"PRIVATE" not in stale and b"HIDDEN" not in stale
        with pytest.raises(RuntimeError, match="已有任务"):
            with control.publish(again, threading.Event()):
                pytest.fail("Two writers acquired the same directory")
        assert control.current(tmp_path)["launch"] == first.launch
        assert control.current(tmp_path / "other") is None
    # Simulate a killed process: lock file and snapshot still exist but no owner.
    (tmp_path / control.STATE).write_bytes(stale)
    (tmp_path / control.LOCK).write_text(first.launch)
    assert control.current(tmp_path) is None
    with pytest.raises(ValueError):
        control.request(tmp_path, JOB, first.launch)
    with control.publish(again, stop):
        assert again.launch != first.launch
        assert control.current(tmp_path)["launch"] == again.launch
        with pytest.raises(ValueError):
            control.request(tmp_path, JOB, first.launch)
        assert not stop.is_set()
        assert control.request(tmp_path, JOB, again.launch)["ok"] and stop.is_set()
    assert not control.current(tmp_path)
    assert not list(tmp_path.glob(".scout-pause-*"))


def test_archive_is_bound_to_requested_id_not_the_running_job(app, monkeypatch):
    install_offline(monkeypatch)
    old = app.submit(app.plan(request(app))["draft"])["job"]
    finish(app)
    peer = studio.Studio(scout, {})
    get = get_client(peer, monkeypatch)
    current = panel(app.root, OTHER)
    with control.publish(current, threading.Event()):
        assert read(get, "/api/activity")["job"] == OTHER
        assert peer.task_state(OTHER)["launch"] == current.launch
        historical = read(get, "/api/archive/" + old)
        assert historical["job"] == old and historical["lifecycle"] == "completed"
        assert historical["progress"]["seconds"] == 65 and historical["other_active"]
        assert current.launch not in json.dumps(historical)
        assert post_stop(peer, {"job": old, "launch": current.launch})[0] == 400


def test_every_saved_id_is_accessible_past_the_first_hundred(app, monkeypatch):
    get = get_client(app, monkeypatch)
    for i in range(1, 108):
        folder = app.root / ("20261201-154200-%06x" % i)
        folder.mkdir(parents=True)
        report = dict(config=dict(topic="主题" + str(i), count=1, gateway="PRIVATE_GATEWAY"),
                      status=dict(count=1, seconds=i, met=True), stats=dict(checked=i))
        (folder / "report.json").write_text(json.dumps(report))
    home = read(get, "/api/home")
    assert len(home["jobs"]) == 107 and home["jobs"][-1]["id"] == JOB
    assert home["jobs"][-1]["won"]==1 and home["jobs"][-1]["collected"]==1
    assert "PRIVATE_GATEWAY" not in json.dumps(home)
    assert get("/history/" + JOB)[0] == 200
    oldest = read(get, "/api/archive/" + JOB)
    assert oldest["job"] == JOB and oldest["progress"]["seconds"] == 1
    assert not oldest["can_resume"] and oldest["mode"] == "archive"
    assert "PRIVATE_GATEWAY" not in json.dumps(oldest)
    alias = app.root / "20261201-154200-ffffff"
    alias.symlink_to(app.root / JOB, target_is_directory=True)
    for prefix in ("/history/", "/api/archive/"):
        assert get(prefix + JOB, "cross-site")[0] == 403
        for bad in ("latest", "../" + JOB, alias.name, "20261201-154200-000000"):
            assert get(prefix + bad)[0] == 404


def test_checkpoint_only_in_list_and_saved_work_is_not_active(app):
    path=app.root/JOB
    path.mkdir(parents=True)
    cp=dict(config=dict(topic="档案",count=10,loops=1),progress=dict(count=3,seconds=90),inflight=2)
    (path/"checkpoint.json").write_text(json.dumps(cp))
    assert app.home()["jobs"][0]["won"]==3
    archived=app.task_state(JOB)
    assert not archived["can_resume"] and archived["progress"]["inflight"]==2
    screen=panel(app.root,JOB)
    screen.apply(dict(event="finished",at="2026-12-01T15:42:00",stop="已按要求停止，保留断点",saved_items={"1":2}))
    saved=screen.snapshot()
    assert saved["progress"]["inflight"]==saved["loops"][0]["inflight"]==2
    assert saved["queue"]["reserved"]==2 and not saved["loops"][0]["running"]
