"""Exercise the installed web/CLI recovery contract without a network or API key."""
from io import BytesIO
import json

import pytest

from agents import ModelPause
import cli_config
import live
import recovery
import scout
from studio import Studio
from test_catalog import SAMPLE
from test_scout import FakeTeam, fake_check
import xlsx_check


@pytest.fixture
def app(tmp_path,monkeypatch):
    monkeypatch.setattr(scout,"ROOT",tmp_path)
    monkeypatch.setattr(cli_config,"_active",dict(cli_config._DEFAULT))
    return Studio(scout,{})


def source(plan,page,limit,channels):
    return [dict(url="https://youtu.be/%011d"%n,query="test",source=channels[0],hint="test")
            for n in range(1,10)],[]


def check(item):
    return dict(fake_check(item),channel_id="UC"+"x"*22)


def request(app):
    d=app.handle("/api/interpret",dict(text="工笔、皮影、新海诚、京阿尼，每类100小时，只要YouTube，和输入的xlsx中都要去重"))
    assert len(d["topics"])==4
    return dict(d,allow_missing=True,loops=1,uncapped=True,vision="metadata",total_seconds=65,rounds=2)


def join(app):
    app.worker.join(8)
    assert not app.busy()
    return app.panel.snapshot()


class Pause(FakeTeam):
    def decide(self,name,data):
        if name=="reviewer":
            raise ModelPause("第 1 轮 Loop 1 初审 · 测试中断","test",False)
        return super().decide(name,data)


def test_campaign_resume_after_restart_keeps_original_job_and_skips_started_topics(app,monkeypatch):
    runs=[]
    chosen=[]
    def run(cfg,panel,options,stop,observer):
        runs.append((cfg["topic"],panel.folder.name,cfg["resume"]))
        result=scout.execute(cfg,panel.folder,Pause if len(runs)==2 else FakeTeam,
            source,check,observer=observer,stop=stop)
        chosen.extend(x["uid"] for x in result["records"] if x["status"]=="入选")
        return result
    monkeypatch.setattr(scout,"run_job",run)
    data=request(app)
    first=app.submit(app.plan(data)["draft"])["job"]
    state=join(app)
    assert state["status"]=="interrupted" and "测试中断" in state["stop"]
    assert app.campaign.snapshot()["status"]=="interrupted"
    second=state["job"]
    restarted=Studio(scout,{})
    jobs={x["id"]:x for x in restarted.home()["jobs"]}
    assert not jobs[first]["remaining_topics"]
    assert jobs[second]["remaining_topics"]==["新海诚","京阿尼"]
    assert jobs[second]["has_history"] and jobs[second]["indexed"]==1
    with pytest.raises(ValueError):restarted.plan(dict(resume=first,resume_campaign=True))
    solo=restarted.plan(dict(resume=second))
    assert not solo["topics"]
    draft=restarted.plan(dict(resume=second,resume_campaign=True))
    assert draft["topics"]==data["topics"][1:]
    restarted.submit(draft["draft"])
    assert join(restarted)["status"]=="finished"
    assert restarted.campaign.snapshot()["status"]=="finished"
    assert [x[0] for x in runs]==["工笔","皮影","皮影","新海诚","京阿尼"]
    assert [x[2] for x in runs]==[None,None,second,None,None]
    assert runs[2][1]==second and len(set(chosen))==len(chosen)==4
    with pytest.raises(ValueError,match="更新"):restarted.submit(solo["draft"])


def test_legacy_group_detected_and_filters_can_be_added(app,monkeypatch):
    raw=request(app)
    topics=raw.pop("topics")
    draft=app.plan(raw)["draft"]
    cfg=app.drafts[draft][1]
    job="20260102-103011-111111"
    folder=app.root/job
    cfg.update(campaign=True)
    with pytest.raises(ModelPause):scout.execute(cfg,folder,Pause,source,check)
    before=app.home()["jobs"][0]
    assert before["needs_history"] and before["inferred"] and before["inflight"]
    assert not before["unknown"] and before["remaining_topics"]==topics[1:]
    assert app.plan(dict(resume=job,resume_campaign=True))["topics"]==topics
    with pytest.raises(ValueError):app.plan(dict(resume=job,retry_unknown=True))
    with pytest.raises(ValueError):app.plan(dict(resume=job,topics=["工笔","另一个话题"]))
    def run(cfg,panel,options,stop,observer):
        assert cfg["work_filter"] and cfg["channel_filter"] and cfg["uncapped"]
        assert cfg["resume"]==job and not cfg.get("campaign")
        return scout.execute(cfg,panel.folder,FakeTeam,source,check,observer=observer,stop=stop)
    monkeypatch.setattr(scout,"run_job",run)
    draft=app.plan(dict(resume=job,work_filter=True,channel_filter=True))
    data=SAMPLE.encode()
    app.submit(draft["draft"],BytesIO(data),json.dumps([dict(ext="csv",size=len(data))]),len(data))
    assert join(app)["status"]=="finished"
    after=Studio(scout,{}).home()["jobs"][0]
    assert after["won"]==1 and after["has_history"] and not after["needs_history"]
    assert after["remaining_topics"]==topics[1:]
    assert after["indexed"]==1 and after["work_filter"] and after["channel_filter"]


def test_unknown_requires_separate_consent_and_reservation_remains(app,monkeypatch):
    class Lost(FakeTeam):
        def decide(self,name,data):
            self.meter.reserve(self.meter.key(name,data),name,"{}",0)
            raise ModelPause("读超时","unconfirmed",True)
    cfg=scout.parse(["游泳","--platform","youtube","--count","1","--vision","metadata","--loops","1"])
    job="20260102-103011-111111"
    with pytest.raises(ModelPause):scout.execute(cfg,app.root/job,Lost,source,check)
    row=app.home()["jobs"][0]
    assert row["unknown"]==1 and row["spent"]==0 and row["reserved"]>0
    with pytest.raises(ValueError,match="回执未知"):app.plan(dict(resume=job))
    with pytest.raises(ValueError):app.plan(dict(resume=job,retry_unknown="yes"))
    def run(cfg,panel,options,stop,observer):
        return scout.execute(cfg,panel.folder,FakeTeam,source,check,observer=observer,stop=stop)
    monkeypatch.setattr(scout,"run_job",run)
    app.submit(app.plan(dict(resume=job,retry_unknown=True))["draft"])
    assert join(app)["progress"]["count"]==1
    final=app.home()["jobs"][0]
    assert final["unknown"]==0 and final["reserved"]==row["reserved"]
    assert not scout.parse(["--resume",job])["retry_unknown"]


def test_partial_export_safe_message_and_resume_with_torn_trace(app):
    job="20260102-103011-111111"
    cfg=scout.parse(["游泳","--platform","youtube","--count","2","--vision","metadata","--loops","1",
                     "--checks-per-round","1","--rounds","2"])
    class Partial(FakeTeam):
        def decide(self,name,data):
            if name=="reviewer" and self.meter.turn==2:raise ModelPause("初审认证失败","http_401",False)
            return super().decide(name,data)
    folder=app.root/job
    panel=live.Panel(cfg,folder)
    app._run(panel,cfg,dict(team_factory=Partial,fetch=source,verify=check),None,app.stop)
    state=panel.snapshot()
    assert state["status"]=="interrupted" and state["xlsx"] and "初审认证失败" in state["stop"]
    assert app.home()["jobs"][0]["won"]==len(list(xlsx_check.iter_links(folder)))==1
    with (folder/"trace.jsonl").open("ab") as f:f.write(b'{"event":"planner_context","partial":"\xe5')
    (folder/"checkpoint.json").write_text("{")
    old=app.home()["jobs"][0]
    assert old["won"]==1 and old["collected"]==65
    result=scout.execute(scout.parse(["--resume",job]),folder,FakeTeam,source,check)
    assert result["status"]["count"]==2 and result["status"]["seconds"]==130
    assert live.offline(folder).is_file()
    assert list(recovery.trace_events(folder/"trace.jsonl"))[-1]["event"]=="finished"


def test_retry_status_safe_and_resets_on_receipt(tmp_path):
    cfg=scout.parse(["游泳","--loops","1"])
    panel=live.Panel(cfg,tmp_path)
    def emit(t,**kw):
        panel.apply(dict(event=t,at="2026-01-01T00:00:00",loop=1,role="reviewer",**kw))
    emit("model_retry",reason="初审暂时受限",delay=1.3,attempt=2,private="SECRET")
    emit("queue",inflight=1,jobs=[dict(loop=1,phase="review",running=True,count=1)])
    state=panel.snapshot()
    assert "初审暂时受限" in state["last_retry"] and state["retries"]==1
    assert state["loops"][0]["stage"]=="retry" and "SECRET" not in json.dumps(state)
    emit("reserve")
    assert panel.snapshot()["loops"][0]["stage"]=="review"
