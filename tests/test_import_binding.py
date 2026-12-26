"""End-to-end local attachment integrity and migration. No network or live session."""
from io import BytesIO
import json
import socket

import pytest

import capacity
import live
import memory
import scout
import studio
from test_import_rows import workbook
from test_studio import app, finish, install_offline, request
from test_scout import FakeTeam, fake_check

JOB="20260102-123000-abcdef"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*a,**k):pytest.fail("network in local upload test")
    monkeypatch.setattr(socket.socket,"connect",forbidden)
    monkeypatch.setattr(socket,"getaddrinfo",forbidden)


def upload(buf):
    return BytesIO(buf),json.dumps([dict(ext="xlsx",size=len(buf))]),len(buf)


def test_mounted_index_is_used_and_survives_restart(app,monkeypatch):
    files=install_offline(monkeypatch)
    data=workbook()
    info=app.index(*upload(data))
    assert len(info["sheets"])==2 and info["videos"]==2 and info["yt_videos"]==1
    req=dict(request(app),scope="和输入的xlsx排重",import_id=info["import_id"])
    plan=app.plan(req)
    job=app.submit(plan["draft"],*upload(data),http=True)["job"]
    state=finish(app)
    assert state["history"]["indexed"]==2 and files and not files[0].exists()
    folder=app.root/job
    for name in ("trace.jsonl","report.json","config.json","checkpoint.json"):
        blob=(folder/name).read_text()
        assert info["import_id"] not in blob and str(files[0]) not in blob
    again=studio.Studio(scout,{})
    row=again.home()["jobs"][0]
    assert row["has_history"] and not row["needs_history"] and row["indexed"]==2
    again.submit(again.plan(dict(resume=job))["draft"],http=True)
    assert finish(again)["history"]["indexed"]==2


def test_no_launch_for_lost_changed_or_stale_files(app,monkeypatch):
    monkeypatch.setattr(scout,"prepare",lambda *a,**k:pytest.fail("task should never start"))
    data=workbook()
    info=app.index(*upload(data))
    req=dict(request(app),scope="输入的 XLSX 要去重")
    signed=dict(req,import_id=info["import_id"])
    with pytest.raises(ValueError,match="清单"):app.submit(app.plan(req)["draft"],http=True)
    with pytest.raises(ValueError,match="预检"):app.submit(app.plan(req)["draft"],*upload(data),http=True)
    with pytest.raises(ValueError,match="丢失"):app.submit(app.plan(signed)["draft"],http=True)
    with pytest.raises(ValueError,match="变化"):
        app.submit(app.plan(signed)["draft"],*upload(data[:-1]+b"X"),http=True)
    with pytest.raises(ValueError,match="预检"):
        other=studio.Studio(scout,{})
        other.submit(other.plan(signed)["draft"],*upload(data),http=True)
    with pytest.raises(ValueError,match="清单"):
        app.submit(app.plan(dict(req,work_filter=True,allow_missing=True))["draft"],http=True)
    with pytest.raises(ValueError):app.index(*upload(b"bad workbook"))
    with pytest.raises(ValueError):app.plan(dict(req,allow_missing="true"))
    assert not app.root.exists() and not app.busy()


def test_legacy_automatic_channels_and_group_after_old_resume(app):
    cfg=scout.parse(["工笔","--platform","youtube","--vision","metadata","--scope",
                     "工笔、皮影、新海诚、京阿尼，每类100小时，只要YouTube，和输入的xlsx中都要去重"])
    cfg.pop("channels_explicit")
    cfg.update(channels=["Agent Reach"],campaign=True)
    folder=app.root/JOB
    folder.mkdir(parents=True)
    (folder/"trace.jsonl").write_text(json.dumps(dict(event="start",parameters=cfg))+"\n")
    cfg.pop("campaign")
    scout.dump(folder/"config.json",cfg)
    resumed=scout.parse(["--resume",JOB])
    assert resumed["campaign_topics"]==["工笔","皮影","新海诚","京阿尼"]
    assert resumed["channels"]==["Agent Reach","SearXNG"]
    assert memory.scope_id(cfg)==memory.scope_id(resumed)
    assert scout.parse(["--continue-from",JOB])["channels"]==resumed["channels"]
    scout.dump(folder/"config.json",dict(cfg,scope="其他条件",channels_explicit=True))
    other=scout.parse(["--resume",JOB])
    assert "campaign_topics" not in other and other["channels"]==["Agent Reach"]


def test_disabled_opencli(monkeypatch):
    monkeypatch.setenv("SCOUT_NO_OPENCLI","1")
    assert capacity.routes([],None)==capacity.routes(["YouTube"],None)==["Agent Reach","SearXNG"]
    assert capacity.routes(["B站"],None)==["SearXNG"]
    assert capacity.inherited(dict(channels=["OpenCLI"],platforms=["B站"],channels_explicit=True))==["SearXNG"]
    with pytest.raises(ValueError):capacity.routes([],["OpenCLI"])


def test_search_error_is_redacted_visible_and_does_not_block_progress(app):
    cfg=scout.parse(["体操","--platform","youtube","--count","1","--loops","1","--vision","metadata"])
    panel=live.Panel(cfg,app.root/JOB)
    def source(plan,page,limit,channels):
        if channels==["Agent Reach"]:raise TimeoutError("api_key=DO_NOT_LOG")
        return [dict(url="https://youtu.be/00000000001",source=channels[0],query="w",hint="体操")],[
            dict(source=channels[0],failures=[dict(engine="bing videos",reason="超时")])]
    result=scout.execute(cfg,panel.folder,FakeTeam,source,fake_check,observer=panel.apply)
    assert result["status"]["seconds"]==65 and panel.snapshot()["isolated"]==2
    lines=(panel.folder/"errors.jsonl").read_text()
    assert "DO_NOT_LOG" not in lines and "超时" in lines and app.home()["jobs"][0]["errors"]
    assert {e["code"] for e in map(json.loads,lines.splitlines())}=={"search_error","search_partial"}
    assert not studio.current_workbook(panel.folder)
