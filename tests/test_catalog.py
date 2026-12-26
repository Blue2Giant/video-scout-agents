"""Local-only inventory, filtering and independent task counters with synthetic sources."""
from io import BytesIO
from pathlib import Path
import json
import sqlite3
import pytest
import history_index
import scout
from source_index import youtube_source
from studio import Studio
from test_scout import FakeTeam, fake_check

CID="UC"+"a"*22
OTHER="UC"+"b"*22
PID="PL"+"c"*20
VID="d"*11
SAMPLE=f"""样例
备注
类型,作品 / 频道,平台,采集 URL,核查 URL,来源 ID
频道,频道名,YouTube,,https://www.youtube.com/feeds/videos.xml?channel_id={CID},{CID}
频道,频道乙,YouTube,,,{OTHER}
剧集,一只小猫的冒险,YouTube,https://www.youtube.com/playlist?list={PID},,
短片,小狗的旅程,YouTube,https://youtu.be/{VID},https://youtube.com/playlist?list={PID},
"""

@pytest.mark.parametrize("url",["https://evil.youtube.com/channel/"+CID,"https://youtube.com/channel/invalid",
    "https://www.youtube.com/playlist?list=x","https://youtube.com@evil.example/channel/"+CID,
    "https://youtube.com/results?search_query=example","https://youtube.com/@a"])
def test_no_guessed_channel_or_playlist(url):
    assert not youtube_source(url)


def test_standalone_inventory_preserves_tabs_and_counts(tmp_path):
    path=tmp_path/"sources.csv"
    path.write_text(SAMPLE)
    db=tmp_path/"precheck.sqlite3"
    args=scout.parse(["--index-only","--existing",str(path),"--index-output",str(db)])
    result=history_index.preflight(tmp_path,args)
    assert result["videos"]==result["yt_videos"]==1 and result["channels"]==2 and result["playlists"]==1
    assert result["work_rows"]==result["works"]==2 and result["reference_only"]==1
    assert result["rows"]==7 and result["data_rows"]==4 and result["duplicate_rows"]==1
    with sqlite3.connect(db) as cx:
        assert cx.execute("SELECT count(*) FROM existing_ids").fetchone()[0]==1
        assert cx.execute("SELECT count(*) FROM source_keys").fetchone()[0]==3
    assert b"https://" not in db.read_bytes()
    assert not (tmp_path/"memory.sqlite3").exists()
    with pytest.raises(ValueError):history_index.preflight(tmp_path,args)
    assert path.read_text()==SAMPLE


def test_form_index_does_not_start_session_or_send_to_gateway(tmp_path,monkeypatch):
    monkeypatch.setattr(scout,"ROOT",tmp_path)
    monkeypatch.setattr(scout,"run_job",lambda *a,**kw:pytest.fail("Model launch"))
    app=Studio(scout,{})
    data=SAMPLE.encode()
    result=app.index(BytesIO(data),json.dumps([dict(ext="csv",size=len(data))]),len(data))
    assert result["channels"]==2 and result==app.home()["last_index"]
    assert not app.root.exists() and not app.worker and not app.panel
    assert "https://" not in json.dumps(result) and CID not in json.dumps(result)


def test_mms_only_nonempty_valid(tmp_path):
    f=tmp_path/"historic.csv"
    f.write_text(f"待爬名称,外文检索名,mms_url,核对提示\n历史作品,Historical Title,yes,https://youtu.be/{VID}\n未入库的电影,Unlisted,,https://youtu.be/99999999999\n")
    d=history_index.preflight(tmp_path,dict(existing=[str(f)]))
    assert d["works"]==d["videos"]==d["yt_videos"]==1 and d["aliases"]==2


def test_group_independent_counters_and_cross_group_exclusion(tmp_path,monkeypatch):
    monkeypatch.setattr(scout,"ROOT",tmp_path)
    app=Studio(scout,{})
    prompt="工笔、皮影、新海诚、京阿尼，每类1000小时，只要YouTube"
    raw=app.handle("/api/interpret",{"text":prompt})
    assert raw["topics"]==["工笔","皮影","新海诚","京阿尼"] and raw["total_seconds"]==3600000
    raw.update(uncapped=True,channel_filter=True,work_filter=True,loops=1,vision="metadata",rounds=1)
    full=app.plan(raw)
    assert full["fields"]["uncapped"] and full["fields"]["token_budget"]==0 and full["channels"]==["Agent Reach","SearXNG"]
    results=[]
    def fake_run(cfg,panel,options,stop,observer):
        def source(plan,page,limit,channels):
            i=len(results)
            return [dict(url="https://youtu.be/"+v,source="Agent Reach",query="q",hint="test")
                    for v in ([VID]+["%011d"%k for k in range(1,5+i)])],[]
        def verify(item):
            key=int(item["uid"].split(":")[-1])
            return dict(fake_check(item),channel_id=CID if key==1 else "UC"+"x"*22,
                        title="一只小猫的冒险" if key==2 else "test"+str(key),seconds=65)
        results.append(scout.execute(cfg,panel.folder,team_factory=FakeTeam,fetch=source,verify=verify,
            observer=observer,stop=stop))
    monkeypatch.setattr(scout,"run_job",fake_run)
    raw.update(count=1,total_seconds=60)
    data=SAMPLE.encode()
    app.submit(app.plan(raw)["draft"],BytesIO(data),json.dumps([dict(ext="csv",size=len(data))]),len(data))
    app.worker.join(12)
    snap=app.campaign.snapshot()
    assert snap["status"]=="finished",snap
    assert [t["seconds"] for t in snap["tasks"]]==[65]*4
    assert [t["topic"] for t in snap["tasks"]]==raw["topics"]
    assert all(r["history"]["channels"]==r["history"]["works"]==2 for r in results)
    assert len({row["uid"] for r in results for row in r["records"] if row["status"]=="入选"})==4
    assert all(sum(row["status"]=="历史排除" for row in r["records"])==2 for r in results)
    assert not any(t["tokens"] for t in snap["tasks"])
