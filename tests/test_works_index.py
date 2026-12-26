"""Exercise the works filter without network, video downloads or model requests."""
import csv
import sqlite3
from types import SimpleNamespace

import pytest

import works_index as works
from import_rows import InputError
from review import screen, visual


def write(tmp_path,rows,filename="records.csv",third="其他名称/原文"):
    p=tmp_path/filename
    with p.open("w",encoding="utf-8-sig",newline="") as f:
        out=csv.writer(f)
        out.writerow(["资料"])
        out.writerow(["待爬名称","外文检索名",third,"mms_url","MMS视频ID","核对提示"])
        for row in rows:
            out.writerow([*row,"PRIVATE_ID","https://example.org/PRIVATE_QUERY"])
    return p


@pytest.fixture
def prior(tmp_path):
    db=sqlite3.connect(tmp_path/"index.sqlite")
    rows=[
        ["你的名字。","Your Name.","君の名は。","https://example.org/PRIVATE_MMS"],
        ["你的名字。","Kimi no Na wa","君の名は。","https://example.org/PRIVATE_MMS"],
        ["天气之子（2019）","Weathering with You","天気の子","present"],
        ["轻音少女","K-ON!","けいおん！","present"],
        ["风","Wind","", "present"],
        ["龙猫","My Neighbor Totoro","となりのトトロ", "present"],
        ["日常","Nichijou","", "present"],
        ["无关条目","Skip Me","空白标题", " \t "],
    ]
    path=write(tmp_path,rows)
    with db:
        db.execute("CREATE TABLE aliases(space,uid)")
        db.execute("CREATE TABLE existing_ids(job,uid)")
        counts=works.build(db,"job",[path])
    assert counts["works"]==6 and counts["work_rows"]==7 and counts["aliases"]>=16
    mem=SimpleNamespace(db=db,job="job",space="test")
    try:
        yield mem,path
    finally:
        db.close()


@pytest.mark.parametrize("term",[
    "你的名字片头", "《你的名字。》", "天氣之子 MV", "YOUR NAME: scene", "君の名は。",
    "けいおん! オープニング", "K-ON! Live", "Kimi No Na Wa (2016)", "龙猫 第3集", "动画 龙猫",
    "天気の子 本編", "日本电影《风》", "《日常》", "ＷＥＡＴＨＥＲＩＮＧ　WITH YOU",
])
def test_match_variants(prior,term):
    mem,_=prior
    assert "标题" in works.load(mem).reason(dict(title=term))


@pytest.mark.parametrize("term",[
    "龙猫咪", "日常工笔画", "绘画 日常 练习", "冬天的风", "山风画卷", "wind in the trees",
    "My Neighbor Totoros", "MyYour Name", "背景音乐", "turning up", "空白标题 Skip Me", "无关条目",
    "https://example.invalid/path/your-name", "1 hour sunset",
])
def test_no_substrings_or_empty_mms(prior,term):
    mem,_=prior
    assert not works.load(mem).reason(dict(title=term))


def test_profile_version_and_resume(tmp_path,prior):
    mem,path=prior
    once=works.load(mem)
    assert "简介" in once.reason(dict(title="动画赏析",description="作品 Weathering with You"))
    assert not once.reason(dict(title="讲座",description="enter your name in the comments"))
    assert "PRIVATE_" not in str(list(mem.db.iterdump()))
    with mem.db:
        assert works.build(mem.db,"job",[path])["work_rows"]==7
    path.unlink()
    assert works.build(mem.db,"job",[])["works"]==6
    new=write(tmp_path,[["百鸟朝凤","Birds","其他名称 / 其他原文","present"]],third="其他名称或原文")
    with mem.db:
        assert works.build(mem.db,"job",[new])["works"]==7
        assert works.build(mem.db,"other",[new])["works"]==1
    assert not once.reason(dict(title="百鸟朝凤"))
    with sqlite3.connect((tmp_path/"index.sqlite").as_uri()+"?mode=ro",uri=True) as db:
        reopen=SimpleNamespace(db=db,job="job")
        db.execute("PRAGMA query_only=ON")
        match=works.load(reopen)
        assert match.reason(dict(title="其他原文"))
        assert match.reason(dict(title="百鸟朝凤"))
        assert works.load(reopen) is match
        assert match.reason(dict(title="你的名字"))
        assert not works.load(SimpleNamespace(db=db,job="other")).reason(dict(title="你的名字"))
    db.close()


def test_invalid_input_rollback(tmp_path,prior):
    mem,_=prior
    bad=write(tmp_path,[["未添加名称","","","present"],["","","","present"]])
    with pytest.raises(InputError), mem.db:
        works.build(mem.db,"job",[bad])
    assert works.build(mem.db,"job",[])["works"]==6
    for p in ("https://example.org/data.csv",write(tmp_path,[["零","",""," "]])):
        with pytest.raises(InputError), mem.db:
            works.build(mem.db,"job",[p])
    with pytest.raises(InputError):
        works.load(SimpleNamespace(db=mem.db,job="missing"))


def test_exclude_before_any_model_call(prior):
    mem,_=prior
    cfg=dict(vision="strict",work_filter=True,min_seconds=0,max_seconds=0,exclude=[],must=[])
    batch=[dict(n=i,uid=f"datum{i}",title=title,description="",seconds=30) for i,title in enumerate(
        ["天気の子 片段","你的名字 预告片","原名 K-ON!"],1)]
    def verified(r):return dict(r,status="原页通过")
    rows=screen(cfg,None,mem,batch,verified,lambda *a,**k:None)
    assert all(r["status"]=="历史排除" and "MMS" in r["reason"] for r in rows)
    resumed=dict(batch[0],status="原页通过")
    visual(cfg,None,SimpleNamespace(mem=mem),resumed,[],None,None)
    assert resumed["status"]=="历史排除"


def test_only_new_rows_sent_to_model(prior):
    mem,_=prior
    cfg=dict(vision="metadata",topic="测试",scope="",work_filter=True,min_seconds=0,max_seconds=0,exclude=[],must=[])
    def decide(name,payload):
        assert name=="reviewer" and [r["n"] for r in payload["rows"]]==[2]
        assert "PRIVATE" not in str(payload) and "天気の子" not in str(payload)
        return dict(results=[dict(n=2,verdict="yes",why="测试")])
    batch=[dict(n=i,uid=f"x{i}",title=title,description="",seconds=30) for i,title in enumerate(
        ["天気の子","新绘画作品"],1)]
    rows=screen(cfg,SimpleNamespace(decide=decide),mem,batch,lambda r:dict(r,status="原页通过"),lambda *a,**k:None)
    assert [r["status"] for r in rows]==["历史排除","原页通过"]
    assert rows[1]["initial"]=="yes"


def test_stream_catalog_channel_separation_and_second_tab(monkeypatch):
    db=sqlite3.connect(":memory:")
    def forbidden(*a,**kw):pytest.fail("Collector should not read the workbook itself")
    monkeypatch.setattr(works,"iter_rows",forbidden)
    collector=works.Collector()
    collector.add("main",1,["清单"])
    collector.add("main",2,[])
    collector.add("main",3,["处理","优先级","类型","作品 / 频道","平台","采集 URL","原名 / 发布方"])
    for i,(kind,name,alt) in enumerate([
        ("频道","测试画廊频道","原名：不是电影"),
        ("目录","作品归档目录","《归档合集》"),
        ("剧集","夜空试镜","原名：星空试镜"),
        ("短片","月光彩带","Large Publisher Studio"),
        ("短片","直播片段","Anonymous Person"),
        ("短片","飞越天际","《越过星云》"),
        ("剧集","松竹兰梅","原名：配音工作室"),
    ],4):
        collector.add("main",i,["","",kind,name,"","https://example.org/PRIVATE",alt])
    collector.add("titles",1,["片名","视频直链","BT 种子","资源入口"])
    collector.add("titles",2,["落日归山（高清版 · 2010）","https://example.org/PRIVATE_LINK","PRIVATE_BT","PRIVATE_SOURCE"])
    collector.add("titles",3,["月光彩带"])
    collector.add("titles",4,[""])
    collector.add("summary",1,["片名","数量"])
    collector.add("summary",2,["统计汇总","30"])
    with db:
        stats=collector.finish(db,"case")
    assert stats==dict(work_rows=7,works=6,aliases=9)
    assert stats==collector.finish(db,"case")==works.build(db,"case",[])
    m=works.load(SimpleNamespace(db=db,job="case"))
    for name in ["夜空试镜","星空试镜","月光彩带","落日归山高清版2010","高清 落日归山","越过星云","飞越天际"]:
        message=m.reason(dict(title=name))
        assert message and "MMS" not in message
    for name in ["测试画廊频道","不是电影","归档合集","作品归档目录","Large Publisher Studio","Anonymous Person","配音工作室","统计汇总"]:
        assert not m.reason(dict(title=name))
    assert "PRIVATE" not in str(list(db.iterdump()))
    db.close()


def test_collector_mms_and_catalog_are_sheet_scoped():
    db=sqlite3.connect(":memory:")
    collector=works.Collector()
    collector.add("mms",1,["待爬名称","外文检索名","其他名称/原文","mms_url"])
    collector.add("mms",2,["已有电影","Original name","日文别名","https://example.org/private"])
    collector.add("mms",3,["未有电影","Absent","","  "])
    collector.add("movies",1,["片名","视频直链"])
    collector.add("movies",2,["动画短片（2019）"])
    counts=collector.finish(db,"case")
    assert counts==dict(work_rows=2,works=2,aliases=5)
    match=works.load(SimpleNamespace(db=db,job="case"))
    assert match.reason(dict(title="已有电影"))
    assert match.reason(dict(title="动画短片"))
    assert not match.reason(dict(title="未有电影"))
    db.close()
