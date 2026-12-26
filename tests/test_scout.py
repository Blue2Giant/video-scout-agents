from scout import execute, goals, parse, same
from verify import identity, metadata, sec, check
from sources import shortlist
import pytest

def test_id_and_hosts():
    k=identity("https://youtu.be/AbCdE_12345?t=400")
    assert k and k==identity("https://m.youtube.com/shorts/AbCdE_12345")
    assert not identity("https://www.youtube.com.foo.com/watch?v=AbCdE_12345")
    assert not identity("https://www.youtube.com@127.0.0.1/watch?v=AbCdE_12345")
    assert not identity("https://www.youtube.com/playlist?list=1")
    assert identity("https://www.bilibili.com/video/BV1WPSsznEqc?p=2")[1].endswith("?p=2")

def test_seconds():
    assert sec("1:02:03")==3723 and sec("4:05")==245 and sec("PT1H2M3S")==3723 and sec(None)==0

@pytest.mark.parametrize("state,vid",[("LOGIN_REQUIRED","12345678901"),("OK","12345678902")])
def test_false_200(state,vid):
    import json
    with pytest.raises(ValueError):
        metadata("YouTube","12345678901",'var ytInitialPlayerResponse = '+json.dumps(dict(playabilityStatus=dict(status=state),videoDetails=dict(videoId=vid))))

def test_duplicate():
    items=[dict(url=x,source="test") for x in ("https://youtu.be/AbCdE_12345","https://www.youtube.com/watch?v=AbCdE_12345&t=234","https://other.site/")]
    rows,cnt=shortlist(items,set(),[])
    assert len(rows)==1 and cnt["duplicates"]==1 and cnt["unsupported"]==1
    assert same(dict(uid="A",title="gymnastics routine",seconds=120),dict(uid="B",title="GYMNASTICS: routine",seconds=122))

class FakeTeam:
    def __init__(self,log):pass
    def decide(self,name,data):
        if name=="planner":return dict(zh="z",en="e",web="w")
        if name=="reviewer":return dict(results=[dict(n=r['n'],verdict="yes",why="test") for r in data["rows"]])
        return dict(keep=[r["n"] for r in data["batch"]]+[999],duplicate=[],note="")

def fetch(plan,page,limit,channels):
    return [dict(url="https://youtu.be/%011d"%page["Agent Reach"],query="demo",source="Agent Reach",hint="test")],[]

def fake_check(item):
    return dict(item,checked="2026-01-02T03:04:05+08:00",status="原页通过",title="运动"+str(item["n"]),description="",author="",seconds=65,reason="")

def test_auto_expand(tmp_path):
    cfg=parse(["体育","--vision","metadata","--count","1","--total-seconds","120","--rounds","2"])
    d=execute(cfg,tmp_path/"test",FakeTeam,fetch,fake_check)
    assert d["rounds"]==2 and d["status"]["met"] and d["status"]["seconds"]==130
    assert d["selected"]==[1,2]

def test_shortage_and_time(tmp_path):
    cfg=parse(["体育","--vision","metadata","--min-seconds","66","--max-checks","2","--count","5"])
    d=execute(cfg,tmp_path/"test",FakeTeam,fetch,fake_check)
    assert not d["status"]["met"] and d["status"]["missing"]==5 and d["selected"]==[]
    assert all(x["status"]=="时长不符" for x in d["records"])

def test_exclusion(tmp_path):
    d=execute(parse(["体育","--vision","metadata","--exclude","运动"]),tmp_path/"test",FakeTeam,fetch,fake_check)
    assert not d["selected"] and all(x["status"]=="主题不符" for x in d["records"])

def test_bad_bounds():
    with pytest.raises(SystemExit):parse(["运动","--min-seconds","80","--max-seconds","60"])
