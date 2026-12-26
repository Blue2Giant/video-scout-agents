"""Offline fault injection at page, receipt and SQLite commit boundaries."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from memory import Memory
from scout import execute
from test_memory import config, items, many
from test_scout import FakeTeam, fake_check


def options(*args):
    return config("--count","2","--checks-per-round","2","--loops","1","--rounds","1",*args)


def forbidden(*args,**kwargs):
    pytest.fail("Unexpected new page or search request")


class Receipts(FakeTeam):
    """A synthetic team that uses the real durable role ledger."""
    invalid=False
    def decide(self,name,data):
        if name!="reviewer":return super().decide(name,data)
        key=self.meter.key(name,data)
        cached=self.meter.cached(key)
        if cached:return cached
        self.meter.reserve(key,name,"{}",0)
        answer=None if self.invalid else super().decide(name,data)
        self.meter.receipt(key,name,SimpleNamespace(input_tokens=101,output_tokens=39),answer)
        if self.invalid:raise RuntimeError("synthetic invalid response")
        return answer


def _kill_subprocess(folder):
    """Exit immediately after the billed receipt, before the reviewer can return."""
    import os
    class ExitAfterReceipt(Receipts):
        def decide(self,name,data):
            answer=super().decide(name,data)
            if name=="reviewer":os._exit(87)
            return answer
    def page(row):
        return dict(fake_check(row),_preview={"spec":"temporary-signed-url"})
    execute(options(),folder,ExitAfterReceipt,many,page)


def test_hard_exit_after_receipt_recovers_without_second_charge(tmp_path):
    folder=tmp_path/"job"
    result=subprocess.run([sys.executable,"-B","-c",
        "import sys, pathlib; sys.path.insert(0, str(pathlib.Path.cwd().parent / 'src')); import test_wave_resume as test; test._kill_subprocess(pathlib.Path(sys.argv[1]))",
        str(folder)],cwd=Path(__file__).resolve().parent,capture_output=True,timeout=40)
    assert result.returncode==87,result.stderr.decode()
    assert not (folder/"report.json").exists()
    with closing(sqlite3.connect(tmp_path/"memory.sqlite3")) as db:
        raw=db.execute("SELECT state FROM jobs WHERE job='job'").fetchone()[0]
        assert "temporary-signed-url" not in raw and "_preview" not in raw
        assert json.loads(raw)["jobs"]["1"]["pages_checked"]
        assert db.execute("SELECT count(*) FROM pool WHERE state='reserved'").fetchone()[0]==2
    report=execute(dict(options(),resume="job"),folder,Receipts,forbidden,forbidden)
    assert report["selected"]==[1,2] and report["supply"]["reserved"]==0
    assert report["usage"]["tokens"]==140 and len(report["usage"]["calls"])==1
    assert report["status"]["seconds"]==130


def test_invalid_receipt_is_kept_but_cannot_be_used_as_an_answer(tmp_path):
    class Invalid(Receipts):
        invalid=True
    folder=tmp_path/"job"
    with pytest.raises(RuntimeError,match="synthetic invalid response"):
        execute(options(),folder,Invalid,many,fake_check)
    report=execute(dict(options(),resume="job"),folder,Receipts,forbidden,forbidden)
    assert [c["status"] for c in report["usage"]["calls"]]==["invalid","done"]
    assert report["usage"]["tokens"]==280 and report["selected"]==[1,2]


def test_rollback_does_not_inflate_report_or_skip_pending_work(tmp_path,monkeypatch):
    original=Memory.save
    def interrupted(mem,st):
        if mem.db.execute("SELECT count(*) FROM results").fetchone()[0]==2:
            raise sqlite3.OperationalError("synthetic commit failure")
        return original(mem,st)
    folder=tmp_path/"job"
    with monkeypatch.context() as patch:
        patch.setattr(Memory,"save",interrupted)
        with pytest.raises(sqlite3.OperationalError):
            execute(options(),folder,Receipts,many,fake_check)
    partial=json.loads((folder/"report.json").read_text())
    assert partial["selected"]==[1] and partial["status"]["seconds"]==65
    assert partial["supply"]["reserved"]==1
    class NoModel(FakeTeam):
        decide=forbidden
    report=execute(dict(options(),resume="job"),folder,NoModel,forbidden,forbidden)
    assert report["selected"]==[1,2] and report["status"]["seconds"]==130
    assert report["supply"]["reserved"]==0
    assert len(report["usage"]["calls"])==1


def test_missing_reservation_stops_before_any_paid_call(tmp_path):
    folder=tmp_path/"job"
    def fail_page(row):
        raise RuntimeError("synthetic outage")
    with pytest.raises(RuntimeError,match="synthetic outage"):
        execute(options(),folder,FakeTeam,many,fail_page)
    with closing(sqlite3.connect(tmp_path/"memory.sqlite3")) as db,db:
        db.execute("UPDATE pool SET state='pending' WHERE state='reserved'")
    with pytest.raises(RuntimeError,match="断点.*队列"):
        execute(dict(options(),resume="job"),folder,forbidden,forbidden,forbidden)


def test_goal_extension_after_numbering_gap_preserves_existing_ids(tmp_path):
    folder=tmp_path/"job"
    cfg=options("--count","1")
    execute(cfg,folder,FakeTeam,many,fake_check)
    # A different lane can finish first and release a lower unstarted slot.
    with closing(sqlite3.connect(tmp_path/"memory.sqlite3")) as db,db:
        row=json.loads(db.execute("SELECT data FROM results WHERE n=1").fetchone()[0])
        row["n"]=2
        db.execute("UPDATE results SET n=2,data=? WHERE n=1",(json.dumps(row),))
    report=execute(dict(cfg,resume="job",count=2,rounds=2),folder,FakeTeam,forbidden,fake_check)
    assert report["selected"]==[2,3] and report["records"][0]==row
    with closing(sqlite3.connect(tmp_path/"memory.sqlite3")) as db:
        assert db.execute("SELECT n FROM results ORDER BY n").fetchall()==[(2,),(3,)]


def test_resume_does_not_recheck_already_rejected_author(tmp_path):
    folder=tmp_path/"job"
    cfg=options("--max-per-author","1")
    def page(row):return dict(fake_check(row),author="A")
    def initial(*args):return items(1,3),[]
    result=execute(cfg,folder,FakeTeam,initial,page)
    assert result["status"]["count"]==1 and result["supply"]["pending"]==1
    def new(*args):return items(1,4),[]
    def next_page(row):
        assert row["uid"].endswith("3")
        return dict(fake_check(row),author="B")
    report=execute(dict(cfg,resume="job",rounds=2),folder,FakeTeam,new,next_page)
    assert report["selected"]==[1,3] and len(report["records"])==3


def test_resumed_visual_rejects_source_change_before_auditing(tmp_path):
    folder=tmp_path/"job"
    cfg=options("--count","1","--vision","strict","--max-checks","1")
    def page(row):return dict(fake_check(row),channel_id="first")
    def failure(row):raise RuntimeError("synthetic preview outage")
    with pytest.raises(RuntimeError,match="synthetic preview outage"):
        execute(cfg,folder,FakeTeam,many,page,failure)
    changed=lambda row:dict(fake_check(row),channel_id="different")
    report=execute(dict(cfg,resume="job"),folder,FakeTeam,forbidden,changed,forbidden)
    assert not report["selected"]
    assert "证据改变" in report["records"][0]["reason"]
