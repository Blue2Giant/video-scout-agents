"""Offline public/dashboard contract across completed, paused and pre-ledger runs."""
import json
import sqlite3
import threading

import pytest

import archived
import scout
from test_scout import FakeTeam, fetch, fake_check


JOB="20261220-213100-e1149c"


def save(path,data):
    path.write_text(json.dumps(data,ensure_ascii=False),encoding="utf8")


def run(root,*,stop=None):
    cfg=scout.parse(["测试","--vision","metadata","--platform","youtube","--loops","1","--count","1"])
    cfg.update(gateway="https://gateway.private",scope="PRIVATE_SCOPE")
    scout.execute(cfg,root/JOB,FakeTeam,fetch,fake_check,stop=stop)
    return root/JOB


def test_job_snapshot_readonly_cached_projection(tmp_path):
    folder=run(tmp_path)
    before={p:(p.stat().st_mtime_ns,p.read_bytes()) for p in tmp_path.rglob("*") if p.is_file()}
    s=archived.snapshot(tmp_path,JOB)
    assert s["mode"]=="archive" and s["can_resume"] and s["lifecycle"]=="completed"
    assert (s["job"],s["round"],s["goal"]["count"])==(JOB,1,1)
    assert s["progress"]["seconds"]==65 and s["progress"]["count"]==1
    assert s["funnel"]["1"]["initial"]==s["funnel"]["1"]["accepted"]==1
    assert s["funnel"]["1"]["frames"]==0
    assert s["loops"][0]["seconds"]==65 and not s["loops"][0]["running"]
    assert not any(t["active"] or t["waiting"] for t in s["tools"])
    assert s["events"] and s["csv"] and s["stage"] and not s["xlsx"]
    raw=json.dumps(s,allow_nan=False)
    for text in ("gateway.private","PRIVATE_SCOPE","parameters","decision","https://youtu.be/"):
        assert text not in raw
    s["loops"].clear()
    assert archived.snapshot(tmp_path,JOB)["loops"]
    assert before=={p:(p.stat().st_mtime_ns,p.read_bytes()) for p in tmp_path.rglob("*") if p.is_file()}
    (folder/"视频寻源.xlsx").write_bytes(b"file")
    assert archived.snapshot(tmp_path,JOB)["xlsx"]


def test_paused_job_and_restarted_ledger(tmp_path):
    stop=threading.Event()
    stop.set()
    folder=run(tmp_path,stop=stop)
    s=archived.snapshot(tmp_path,JOB)
    assert s["lifecycle"]=="paused" and s["can_resume"] and s["progress"]["seconds"]==0
    # A subsequent execution of the same ID must invalidate the cached history.
    cfg=json.loads((folder/"config.json").read_text())
    scout.execute(dict(cfg,resume=JOB),folder,FakeTeam,fetch,fake_check)
    s=archived.snapshot(tmp_path,JOB)
    assert s["lifecycle"]=="completed" and s["progress"]["added_count"]==1
    with (folder/"trace.jsonl").open("ab") as stream:
        stream.write(b'{"event":"resume","at":"2031-12-12T10:00:00"}\n')
    s=archived.snapshot(tmp_path,JOB)
    assert s["lifecycle"]=="interrupted" and not s["progress"]["restoring"]
    assert s["progress"]["seconds"]==65


def test_crash_recovers_durable_counts_and_ledger(tmp_path):
    folder=run(tmp_path)
    (folder/"checkpoint.json").write_text("{")
    (folder/"report.json").unlink()
    trace=folder/"trace.jsonl"
    trace.write_bytes(trace.read_bytes().splitlines()[0]+b'\n{"partial":"\xf0')
    with sqlite3.connect(tmp_path/"memory.sqlite3") as db:
        db.execute("""INSERT INTO calls(job,key,turn,role,status,i,o,cached,writes,usd,images,lane)
                  VALUES (?,?,1,'reviewer','reserved',500,600,0,0,.05,0,1)""",(JOB,'pending'))
    s=archived.snapshot(tmp_path,JOB)
    assert s["status"]=="interrupted" and s["lifecycle"]=="interrupted"
    assert s["progress"]["seconds"]==65 and s["progress"]["checked"]==1
    assert not s["trace_complete"] and s["can_resume"]
    assert s["funnel"]["1"]["page"]==s["funnel"]["1"]["accepted"]==1
    assert s["usage"]["reserved_tokens"]==1100 and s["usage"]["reserved_usd"]==.05
    assert s["usage"]["reserved"]==1


def test_preledger_report_only_is_archived_and_redacted(tmp_path):
    folder=tmp_path/JOB
    folder.mkdir()
    save(folder/"report.json",dict(config=dict(topic="传统美术",count=5,api_key="PRIVATE_KEY"),
        status=dict(count=2,seconds=390),rounds=3,stats=dict(checked=13),stop="原任务结束",
        provider="legacy",model="v1",records=[dict(title="PRIVATE_TITLE")]))
    s=archived.snapshot(tmp_path,JOB)
    assert not s["can_resume"] and s["lifecycle"]=="archived" and not s["trace_complete"]
    assert not s["usage_known"] and s["usage"]["tokens"] is None
    assert s["progress"]["checked"]==13 and s["progress"]["seconds"]==390
    assert s["loops"][0]["won"]==2 and s["loops"][0]["seconds"]==390
    assert s["provider"]=="legacy" and s["model"]=="v1"
    assert "PRIVATE_" not in json.dumps(s)


def test_large_report_prefix_and_truncated_event_window(tmp_path,monkeypatch):
    monkeypatch.setattr(archived,"JSON_LIMIT",1024)
    monkeypatch.setattr(archived,"TRACE_LIMIT",1024)
    folder=tmp_path/JOB
    folder.mkdir()
    save(folder/"report.json",dict(config=dict(topic="传统美术",count=5,loops=2),
        status=dict(count=2,seconds=390),rounds=3,stats=dict(checked=13),
        usage=dict(tokens=99,usd=.02),records=[dict(title="私人"*200000)]))
    trace=folder/"trace.jsonl"
    trace.write_text('{"at":"2026-01-01T01:01:01","event":"start"}\n'*100)
    s=archived.snapshot(tmp_path,JOB)
    assert not s["trace_complete"] and s["progress"]["count"]==2
    assert s["progress"]["seconds"]==390 and s["usage"]["tokens"]==99
    assert s["loops"][0]["seconds"] is None
    assert len(json.dumps(s))<10000


def test_checkpoint_only_can_restore_usage_without_unsettled_dollar_guess(tmp_path):
    folder=tmp_path/JOB
    folder.mkdir()
    save(folder/"config.json",dict(topic="播种",count=2,loops=2))
    save(folder/"checkpoint.json",dict(progress=dict(count=1,seconds=101),checked=10,
        confirmed_tokens=1001,reserved_tokens=10,usd=.3,
        lanes=[dict(loop=i,seconds=v,tokens=t,reserved_tokens=r) for i,v,t,r in
               [(0,0,700,0),(1,0,100,10),(2,101,201,0)]]))
    s=archived.snapshot(tmp_path,JOB)
    assert s["usage"]["tokens"]==1001 and s["usage"]["usd"] is None
    assert [x["seconds"] for x in s["loops"]]==[0,101]
    assert [x["tokens"] for x in s["usage"]["lanes"]]==[700,100,201]


@pytest.mark.parametrize("job",["../"+JOB,"latest",JOB+"\n",None,"20261220-213100-000000"])
def test_requires_a_known_explicit_task_id(tmp_path,job):
    with pytest.raises(ValueError):archived.snapshot(tmp_path,job)


@pytest.mark.parametrize("name",["","config.json","trace.jsonl","report.json","视频寻源.xlsx","../memory.sqlite3"])
def test_files_must_belong_to_the_saved_job(tmp_path,name):
    target=tmp_path/"elsewhere"
    folder=tmp_path/JOB
    if name:
        folder.mkdir()
        save(folder/"checkpoint.json",dict(config=dict(topic="工笔")))
        save(target,dict(topic="private"))
    else:target.mkdir()
    (folder/name).symlink_to(target)
    with pytest.raises(ValueError):archived.snapshot(tmp_path,JOB)


@pytest.mark.parametrize("reason,met,expected",[
    ("已按要求停止，保留断点",False,"paused"),
    ("有未确认的请求，需核对费用后选择是否允许重发。",False,"interrupted"),
    ("调用中断，已保存断点",False,"interrupted"),
    ("达到原页核验预算",False,"partial"),
    ("",True,"completed"),
    ("",None,"archived"),
])
def test_lifecycle(reason,met,expected):
    assert archived.lifecycle(reason,met)==expected
