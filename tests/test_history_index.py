"""Exercise external exclusion, resume and incremental sessions on temporary storage."""
import json
import sqlite3
import pytest

import history_index as hist
import scout
import portable_export
from test_scout import FakeTeam, fake_check
from test_large_export import fixture_report

ONE='20261226-091512-aaaaaa'
TWO='20261226-091513-bbbbbb'


def cfg(*args):
    return scout.parse(["体操","--platform","youtube","--vision","metadata","--count","1","--loops","1",*args])


def link(n):return f"https://youtu.be/{n:011d}"


def source(*numbers):
    return lambda *args:([dict(source="Agent Reach",hint="模拟体操",query="e",url=link(n)) for n in numbers],[])


def add(path,*numbers):
    path.write_text("主页\n"+"".join(link(n)+"?t=30\n" for n in numbers))
    return str(path)


def test_urls_parts_and_no_guessing(tmp_path):
    ids=hist.row_ids(["播放链接 https://youtu.be/AbCdE_12345?t=50，https://m.youtube.com/shorts/AbCdE_12345",
        "https://www.youtube.com/watch?v=AbCdE_12345&list=abc","youtu.be/AbCdE_12345","B站:BV1WPSsznEqc?p=1",
        "www.bilibili.com/video/BV1WPSsznEqc/?p=2","https://evil.youtube.com/watch?v=00000000001","01234567890"],{})
    assert ids=={"YouTube:AbCdE_12345","B站:BV1WPSsznEqc","B站:BV1WPSsznEqc?p=2"}
    p=tmp_path/"ids.csv"
    p.write_text("YouTube ID,BVID\nAbCdE_12345,BV1WPSsznEqc\n")
    assert list(hist.imported_rows(p,None))[-1]=={"YouTube:AbCdE_12345","B站:BV1WPSsznEqc"}


def test_native_export_skips_rejected_and_title_urls(tmp_path):
    report=fixture_report()
    report["selected"]=report["selected"][1:]
    report["records"][-1]["status"]="主题不符"
    report["records"][0]["title"]="补充资料 "+link(99)
    portable_export.export(tmp_path,report)
    p=tmp_path/"视频寻源.xlsx"
    info=hist.preflight(tmp_path,{"existing":[str(p)]})
    assert info["indexed"]==len(report["selected"])
    assert not (tmp_path/"memory.sqlite3").exists()


def test_preflight_and_actual_before_team(tmp_path):
    root=tmp_path/"runs"
    secret=add(tmp_path/"private.csv",1,2,2)
    settings=cfg("--existing",secret,"--google-token-env","PRIVATE_TOKEN_ENV")
    seen=[]
    class Init(FakeTeam):
        def __init__(self,log):
            assert seen[-3:]==["ready","ledger","projection"]
        def decide(self,name,data):
            assert "private.csv" not in str(data)
            if name=="reviewer":assert len(data["rows"])==1
            return super().decide(name,data)
    def only_new(row):
        assert row["origin_uid"].endswith("3")
        return fake_check(row)
    r=scout.execute(settings,root/ONE,Init,source(1,2,3),only_new,
                    observer=lambda e:seen.append(e["status"] if e["event"]=="history_index" else e["event"]))
    assert r["status"]["count"]==1 and r["stats"]["existing_duplicates"]==2
    assert r["history"]["indexed"]==2 and r["history"]["duplicates"]==1
    for p in (root/ONE).iterdir():
        if p.suffix==".xlsx":
            import zipfile
            with zipfile.ZipFile(p) as book:blob=b"".join(book.read(k) for k in book.namelist())
        else:blob=p.read_bytes()
        assert b"private.csv" not in blob and b"PRIVATE_TOKEN_ENV" not in blob


def test_error_no_partial_import(tmp_path):
    p=add(tmp_path/"ok.csv",1)
    bad=tmp_path/"empty.csv"
    bad.write_text("unrecognized\n")
    with pytest.raises(ValueError,match="来源 2"):
        scout.execute(cfg("--existing",p,"--existing",str(bad)),tmp_path/ONE,
                      lambda *a:pytest.fail("created team before initializing history"))
    with sqlite3.connect(tmp_path/"memory.sqlite3") as db:
        assert not db.execute("SELECT * FROM existing_ids").fetchall()
        assert not db.execute("SELECT * FROM jobs").fetchall()
    assert not (tmp_path/ONE/"config.json").exists()


def test_fork_and_resume_inherit_baseline_across_scopes(tmp_path,monkeypatch):
    monkeypatch.setattr(scout,"ROOT",tmp_path)
    root=tmp_path/"runs"
    p=tmp_path/"existing.csv"
    r=scout.execute(cfg("--existing",add(p,1),"--rounds","1"),root/ONE,FakeTeam,source(1,2),fake_check)
    assert r["status"]["count"]==1
    p.unlink()
    resume=scout.parse(["--resume","latest","--rounds","2","--count","2"])
    assert resume["resume"]==ONE and resume["count"]==2
    r=scout.execute(resume,root/ONE,FakeTeam,source(1,2,3),fake_check)
    assert r["status"]["count"]==2 and r["stats"]["existing_duplicates"]==2
    assert r["history"]["indexed"]==1
    with pytest.raises(SystemExit):scout.parse(["--resume","latest","--count","1"])
    with pytest.raises(SystemExit):scout.parse(["--resume","latest","--platform","yt"])
    new=scout.parse(["--continue-from","latest","--fresh","--count","1"])
    assert new["topic"]=="体操" and new["platforms"]==["YouTube"] and new["vision"]=="metadata"
    d=scout.execute(new,root/TWO,FakeTeam,source(1,2,3,4),fake_check)
    assert d["history"]["indexed"]==3 and d["stats"]["existing_duplicates"]==3
    assert d["status"]["count"]==1 and d["status"]["seconds"]==65
    assert hist.preflight(root,scout.parse(["--index-only","--continue-from",TWO]))["indexed"]==4


def test_reserved_jobs_skipped_on_new_import(tmp_path):
    class Interrupted(FakeTeam):
        def decide(self,name,data):
            if name=="reviewer":raise RuntimeError("kill")
            return super().decide(name,data)
    folder=tmp_path/ONE
    c=cfg("--count","2","--rounds","1","--max-checks","2")
    with pytest.raises(RuntimeError,match="kill"):
        scout.execute(c,folder,Interrupted,source(1,2),fake_check)
    c.update(resume=ONE,existing=[add(tmp_path/"more.csv",1)])
    def verify(row):
        assert row["uid"].endswith("2")
        return fake_check(row)
    d=scout.execute(c,folder,FakeTeam,lambda *a:pytest.fail("extra query"),verify)
    assert {r["status"] for r in d["records"]}=={"历史排除","入选"}
    assert d["status"]["count"]==1


def test_reserved_alias_check_before_paid_review(tmp_path):
    class NoPaidReview(FakeTeam):
        def decide(self,name,data):
            assert name=="planner"
            return super().decide(name,data)
    options=cfg("--existing",add(tmp_path/"old.csv",2),"--rounds","1")
    d=scout.execute(options,tmp_path/ONE,NoPaidReview,source(1),
                    lambda row:dict(fake_check(row),page_alias="YouTube:00000000002"))
    assert d["records"][0]["status"]=="历史排除"
    assert not d["status"]["met"]


def test_hidden_stock_and_reuse(tmp_path):
    scout.execute(cfg(),tmp_path/ONE,FakeTeam,source(1,2,3),fake_check)
    d=scout.execute(cfg("--existing",add(tmp_path/"recent.csv",2,3)),tmp_path/TWO,FakeTeam,source(4),fake_check)
    assert d["history"]["hidden"]==2 and d["records"][0]["uid"].endswith("4")
    with sqlite3.connect(tmp_path/"memory.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM pool WHERE state='pending'").fetchone()[0]==2


def test_audit_tab_alone(monkeypatch):
    def rows(*args):
        yield "核验记录",1,["编号","结果","平台","原页或搜索标题",*[""]*5,"规范链接","页面标识"]
        for i,status in enumerate(("主题不符","入选","重复"),1):
            yield "核验记录",i+1,[str(i),status,*[""]*7,link(i),""]
    monkeypatch.setattr(hist,"iter_rows",rows)
    assert list(hist.imported_rows("fixture",None))==[{"YouTube:00000000002"}]


def test_resume_with_prior_picks_is_cumulative(tmp_path):
    c=cfg()
    scout.execute(c,tmp_path/ONE,FakeTeam,source(1),fake_check)
    c.update(resume=ONE,existing=[add(tmp_path/"previous.csv",1)])
    r=scout.execute(c,tmp_path/ONE,FakeTeam,lambda *a:pytest.fail("should not search"),fake_check)
    assert r["history"]["retained"]==r["status"]["count"]==1


def test_all_sessions_including_legacy(tmp_path,monkeypatch):
    monkeypatch.setattr(scout,"ROOT",tmp_path)
    root=tmp_path/"runs"
    old=root/ONE
    old.mkdir(parents=True)
    (old/"report.json").write_text(json.dumps(dict(config={"topic":"旧任务"},
        records=[dict(status="入选",url=link(1)),dict(status="重复",url=link(2))])))
    scout.execute(cfg(),root/TWO,FakeTeam,source(3),fake_check)
    d=scout.parse(["--index-only","--continue-from","all"])
    assert hist.preflight(root,d)["indexed"]==2
    with pytest.raises(SystemExit):scout.parse(["--resume",ONE])


@pytest.mark.parametrize("options,expected",[(["--max-per-author","1"],"作者限额"),(["--vision","strict"],"视觉待核验")])
def test_unusable_evidence_prevents_paid_model_checks(tmp_path,options,expected):
    class JustPlan(FakeTeam):
        def decide(self,name,data):
            assert name=="planner"
            return super().decide(name,data)
    result=scout.execute(cfg(*options,"--rounds","1"),tmp_path/ONE,JustPlan,source(1),
                         lambda item:dict(fake_check(item),preview_available=False))
    assert result["records"][0]["status"]==expected
