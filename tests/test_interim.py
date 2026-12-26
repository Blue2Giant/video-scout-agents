"""Offline integration tests for live exports, restart and campaign spending limits."""
import csv
from io import BytesIO, StringIO
import json
import socket
from threading import Event
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

import interim
import live
import live_results
import live_workbook
import scout
import studio
from import_rows import iter_rows
from test_scout import FakeTeam, fake_check
from test_studio import app, finish, install_offline, request as one_video, source


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("A local export or budget preview must not contact a provider")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)


def read_download(folder, kind):
    with interim.download(folder, kind) as (stream, size):
        data = stream.read()
        assert len(data) == size
        return data


def selected(folder):
    rows = csv.DictReader(StringIO(read_download(folder, "csv").decode("utf-8-sig")))
    return [(int(row["编号"]), row["规范链接"]) for row in rows]


def test_export_at_first_gate_then_resume_without_replaying_rows(app, monkeypatch):
    folder = app.root / "20260102-123456-bbacdd"
    cfg = scout.parse(["吊环", "--platform", "youtube", "--count", "2", "--loops", "1",
                       "--vision", "metadata"])
    pause, published = Event(), Event()
    publish = live_workbook.publish

    def signal(*args):
        result = publish(*args)
        # Signal before the worker writes to the trace. The observer below
        # holds the trace lock while checking the first published file.
        published.set()
        return result

    monkeypatch.setattr(live_workbook, "publish", signal)
    first = []

    def observe(event):
        if event["event"] == "gate" and event["won"]:
            first.extend(selected(folder))
            assert len(first) == event["progress"]["count"] == 1
            assert not (folder / "report.json").exists()
            assert published.wait(5)
            with ZipFile(BytesIO(read_download(folder, "stage"))) as book:
                assert book.testzip() is None
            pause.set()

    initial = scout.execute(cfg, folder, FakeTeam, source, fake_check, observer=observe, stop=pause)
    assert "停止" in initial["stop"] and initial["status"]["count"] == 1
    assert selected(folder) == first
    # A process killed during an append leaves a partial tail. Restoration
    # rebuilds from committed rows rather than trusting stale display files.
    with live_results.csv_path(folder).open("ab") as f:
        f.write(b'"partial')
    resumed = scout.parse(["--resume", folder.name], form=True)
    events = []
    final = scout.execute(resumed, folder, FakeTeam, source, fake_check, observer=events.append)
    assert final["status"]["met"] and final["status"]["seconds"] == 130
    rows = selected(folder)
    assert rows[:1] == first and len(rows) == len(set(rows)) == 2
    assert [n for n, url in rows] == final["selected"]
    assert [e["csv_count"] for e in events if e.get("csv")] == [1, 2]
    assert [e["stage_count"] for e in events if e.get("stage") is True][-1] == 2
    links = [r[9] for tab, n, r in iter_rows(folder / live_workbook.FILENAME)
             if tab == "入选视频" and n > 1]
    assert links == [url for _, url in rows]
    doc = live.offline(folder).read_text()
    frames = json.loads(doc.split('id="recording">')[1].split("</script>")[0])
    assert all(f["mode"] == "replay" and "csv" not in f and "stage" not in f for f in frames)


def test_export_failures_do_not_lose_commits_or_block_rebuilding(app, monkeypatch):
    install_offline(monkeypatch)

    def locked(*args, **kwargs):
        raise OSError("locked /private/file")

    with monkeypatch.context() as patch:
        patch.setattr(live_results.CsvProjection, "append", locked)
        patch.setattr(live_workbook, "publish", locked)
        job = app.submit(app.plan(one_video(app))["draft"])["job"]
        state = finish(app)
    folder = app.root / job
    assert state["progress"]["count"] == state["csv_count"] == 1
    assert state["csv"] and not state.get("stage")
    errors = (folder / "errors.jsonl").read_text()
    assert "/private/file" not in errors
    assert {json.loads(line)["code"] for line in errors.splitlines()} == {"csv_write", "stage_write"}
    current = selected(folder)
    assert len(current) == 1
    app.submit(app.plan({"resume": job})["draft"])
    restored = finish(app)
    assert restored["progress"]["added_seconds"] == 0
    assert restored["stage_count"] == restored["csv_count"] == 1
    assert restored["stage"] and selected(folder) == current
    assert read_download(folder, "stage").startswith(b"PK")


def get_client(app, monkeypatch):
    # Use the real handler on a pair of byte streams, without binding a port.
    monkeypatch.setattr(studio, "ThreadingHTTPServer", lambda address, handler:
                        SimpleNamespace(server_port=8978, handler=handler))
    server, _ = app.server(8978)

    def get(path, site="same-origin"):
        data = f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:8978\r\nSec-Fetch-Site: {site}\r\n\r\n"
        stream, reply = BytesIO(data.encode()), BytesIO()
        conn = SimpleNamespace(settimeout=lambda t: None, makefile=lambda *a: stream, sendall=reply.write)
        server.handler(conn, ("127.0.0.1", 55555), server)
        head, body = reply.getvalue().split(b"\r\n\r\n", 1)
        return int(head.split()[1]), head, body

    return get


@pytest.mark.parametrize("extension, kind", [("csv", "csv"), ("stage.xlsx", "stage")])
def test_download_is_bound_to_a_local_regular_file(app, monkeypatch, extension, kind):
    install_offline(monkeypatch)
    job = app.submit(app.plan(one_video(app))["draft"])["job"]
    finish(app)
    assert app.home()["jobs"][0][kind]
    folder = app.root / job
    path = f"/history/{job}.{extension}"
    get = get_client(app, monkeypatch)
    status, head, body = get(path)
    assert status == 200 and body == read_download(folder, kind)
    assert f"Content-Length: {len(body)}".encode() in head
    assert b"Content-Disposition: attachment" in head and b"Cache-Control: no-store" in head
    assert get(path, "cross-site")[0] == 403
    assert get(f"/history/../{job}.{extension}")[0] == 404
    assert get("/history/20250101-000000-000000." + extension)[0] == 404
    link = app.root / "20250101-000000-000000"
    link.symlink_to(folder, target_is_directory=True)
    assert get("/history/" + link.name + "." + extension)[0] == 404
    target = live_results.csv_path(folder) if kind == "csv" else folder / live_workbook.FILENAME
    target.rename(folder / "private")
    target.symlink_to(folder / "private")
    assert get(path)[0] == 404
    assert not interim.available(folder)[kind]


def test_resume_unlimited_job_with_caps_is_an_inert_draft(app, monkeypatch):
    install_offline(monkeypatch)
    original = app.plan(dict(one_video(app), uncapped=True))
    job = app.submit(original["draft"])["job"]
    finish(app)
    config = app.root / job / "config.json"
    saved = config.read_bytes()
    assert json.loads(saved)["uncapped"]
    preview = app.handle("/api/continuity", {"resume": job})
    body = dict(resume=job, revision=preview["revision"], uncapped=False, shared_budget=True)
    for missing in [{}, {"token_budget": 1000000}, {"budget_usd": 3}]:
        with pytest.raises(ValueError):
            app.handle("/api/plan", dict(body, **missing))
    plan = app.handle("/api/plan", dict(body, token_budget=1000000, budget_usd=3))
    fields = plan["fields"]
    assert fields["shared_budget"] and not fields["uncapped"]
    assert (fields["token_budget"], fields["budget_usd"]) == (1000000, 3)
    assert config.read_bytes() == saved and not app.busy()


@pytest.mark.parametrize("shared, tokens, usd, reason, expected", [
    (True, 1000, .5, "已达标", [(1000, .5), (875, .42), (750, .34)]),
    (False, 1000, .5, "已达标", [(1000, .5)] * 3),
    (True, 125, .5, "已达标", [(125, .5)]),
    (True, 1000, .08, "已达标", [(1000, .08)]),
    (True, 1000, .5, "剩余 Token 预算不足以预留下一次请求，已停止派单", [(1000, .5)]),
])
def test_campaign_caps_include_both_receipts_and_reservations(
        app, monkeypatch, shared, tokens, usd, reason, expected):
    # Simulate a settled ledger with one archived (non-retryable) reservation.
    def settled(root, jobs):
        return {job: {"unknown": 0} for job, cfg, fallback in jobs}

    starts = []

    def run(cfg, panel, options, stop, observer):
        starts.append((cfg["token_budget"], cfg["budget_usd"]))
        usage = dict(panel.snapshot()["usage"], tokens=100, usd=.06,
                     reserved=1, reserved_tokens=25, reserved_usd=.02)
        observer(dict(at="2026-01-02T03:04:05+08:00", event="finished", stop=reason,
                      progress=dict(count=1, seconds=65), checked=1, usage=usage))

    monkeypatch.setattr(studio.recovery, "details", settled)
    monkeypatch.setattr(scout, "run_job", run)
    topics = ["吊环", "单杠", "双杠"]
    body = dict(one_video(app), topic=topics[0], topics=topics, shared_budget=shared,
                token_budget=tokens, budget_usd=usd)
    app.submit(app.handle("/api/plan", body)["draft"])
    finish(app)
    group = app.campaign.snapshot()
    assert starts == expected
    assert group["shared_budget"] == shared
    assert [bool(t["job"]) for t in group["tasks"]] == [i < len(expected) for i in range(3)]
    if len(expected) < len(topics):
        assert group["status"] == "partial" and "预算" in group["note"]
    else:
        assert group["status"] == "finished"
