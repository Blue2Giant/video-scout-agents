"""Offline tests for user-confirmed style, medium, query allocation and the two visual gates."""
import json

import pytest

import branches
from intent import parse_intent
import review
import style_intent
from test_branches import ledger
from test_lean import offline, _validate
from test_memory import photos, new_mem, VisualIndex


TOPIC="工笔画风的动画"


@pytest.mark.parametrize("text",[
    TOPIC, "不限平台，帮我找工笔画风的动画", "全平台，工笔画风的动画，不要绘画教程",
    "工笔画风的动画，不限制平台", "比如说我这里如果输入的是工笔画风的动画，是不是能拿到更多真实的这种风格的动画片，测试一下，不限制平台",
])
def test_clarify_animation_preserves_scope(text):
    p=parse_intent(text)
    assert p["topic"]==TOPIC and p["scope"]==text and p["platforms"]==[]
    assert "工笔" in p["intent_hint"] and "动画成片" in p["intent_hint"]
    assert not p["facets"] and p["count"]==5


@pytest.mark.parametrize("text,style",[
    ("水墨动画短片","水墨"), ("剪纸风格的动画片","剪纸"), ("工筆畫風的動畫","工笔"),
    ("新海诚风格动画","新海诚"), ("Find gongbi-style animations on all platforms","工笔"),
    ("京阿尼动画剧集","京阿尼"), ("浮世绘风格的动画片","指定画风"),
])
def test_other_styles_and_aliases(text,style):
    info=parse_intent(text)
    assert style_intent.for_request(info).name==style
    assert info["platforms"]==[]


@pytest.mark.parametrize("text",["工笔","工笔画风","工笔动画制作教程","教我工笔动画制作过程",
                                  "工笔动画，不要成片，讲一下制作过程","工笔画，不要动画","京都动画","游泳比赛","水彩画示范"])
def test_regular_searches_not_upgraded(text):
    p=parse_intent(text)
    assert "intent_hint" not in p
    assert "animation" not in review.spec(dict(p,must=[]))


def test_explicit_constraints_and_prompts(tmp_path):
    p=parse_intent("YouTube，10条，关键词是工笔画风的动画，重点看人物，英文，排除片头")
    assert p["count"]==10 and p["platforms"]==["YouTube"] and p["exclude"]==["片头"]
    assert p["facets"]==["人物"] and p["languages"]==["英文"]
    m=ledger(tmp_path,**p)
    payloads=[branches.payload(m.cfg,{},m,dict(request=p,round=n)) for n in (1,2)]
    for data in payloads:
        assert data["animation"]["style"]=="工笔"
        assert all(d["facet"]=="人物" and d["language"]=="英文" for d in data["directions"])
    assert len({tuple(d["examples"]) for item in payloads for d in item["directions"]})==6
    assert all("工笔" in d["examples"][0] and "gongbi" in d["examples"][1] for d in payloads[0]["directions"])
    m.db.close()


def test_scheduling_stays_anchored_across_channels_and_spares(tmp_path):
    cfg=dict(topic=TOPIC,scope=TOPIC,channels=["Agent Reach","SearXNG"],prefetch_pages=2)
    m=ledger(tmp_path,**cfg)
    proposal=dict(branches=[
        dict(en="Gongbi painting workshop",alt_en="animated series episode",web="工笔 神话",alt_web="演示技法"),
        dict(en="gongbi film",alt_en="Gongbi painting lesson",web="水乡 动画电影",alt_web="工笔 少儿动画"),
    ])
    lanes=branches.schedule(m.cfg,{},m,proposal,[])
    terms=[entry["q"] for lane in lanes for key in ("scheduled","spares") for entry in lane.get(key,{}).values()]
    assert len(terms)==5 and all(style_intent.anchored(q,style_intent.for_request(cfg))==q for q in terms)
    assert all("工笔" in q or "gongbi" in q.casefold() for q in terms)
    assert all("动画" in q or "animat" in q for q in terms)
    assert not any("workshop" in q or "lesson" in q or "技法" in q for q in terms)
    assert not m.cfg["platforms"]
    m.db.close()


@pytest.mark.parametrize("title",["工筆畫入門", "跟老師學工筆畫","花鸟画教程","工笔绘画过程","工笔动画电影解说",
                                   "Chinese Painting Book", "Gongbi painting class","Lesson 4","Selling book - Gongbi",
                                   "Painting full process", "painting live workshop", "Gongbi instructional demonstration",
                                   "工笔画册翻页", "Gongbi art slide show"])
def test_title_rejection_only_for_finished_animation(title):
    cfg=dict(topic=TOPIC,min_seconds=0,max_seconds=0,exclude=[],must=[])
    row=dict(title=title,status="原页通过",seconds=70)
    review.criteria(dict(cfg,topic="工笔"),row)
    assert row["status"]=="原页通过"
    review.criteria(cfg,row)
    assert row["status"]=="主题不符"


@pytest.mark.parametrize("title",["山海篇 第一集", "工笔动画短片《梦》", "The Book of Life animated feature", "工笔人物写生般的动效"])
def test_titles_need_no_literal_keyword(title):
    assert not style_intent.off_topic(title)


@pytest.mark.parametrize("style,scene,goal",[
    ("yes","yes","入选"), ("yes","no","画面不符"), ("no","yes","画面不符"),
    ("yes","unsure","视觉待核验"), ("unsure","yes","视觉待核验"),("yes",None,"视觉待核验")])
def test_visual_checks_are_blind_and_independent(tmp_path,style,scene,goal):
    m=new_mem(tmp_path,topic=TOPIC,vision="strict")
    row=dict(n=1,title="DO NOT SEND",author="DO NOT SEND",uid="film-01",seconds=80,initial="yes")
    class Judge:
        def decide(self,name,payload,images):
            assert name=="auditor" and len(images)==1 and "DO NOT SEND" not in json.dumps(payload)
            assert "细劲勾线" in payload["spec"]["animation"]["traits"]
            return dict(verdict="yes",hits=[1,2,3,4],why="测试",style_match=style,animated_scene=scene)
    review.visual(m.cfg,Judge(),VisualIndex(m),row,photos(),"test",lambda *a,**k:None)
    assert row["status"]==goal
    m.db.close()


def test_smolagents_strict_animation_schema_and_cache(offline,tmp_path):
    m=ledger(tmp_path,topic=TOPIC,scope=TOPIC,channels=["SearXNG"],loops=1)
    p=branches.payload(m.cfg,{},m,dict(request=dict(topic=TOPIC),round=1))
    spec=review.spec(m.cfg)
    offline.answer=dict(branches=[dict(focus="动画",zh="",en="",web="工笔动画",alt_zh="",alt_en="",alt_web="工笔电影",
                                       facet_zh="",facet_en="",facet_web="动画")])
    assert offline.team.decide("planner",p)==offline.answer
    assert _validate(offline.requests[-1])==p
    assert "动画成片" in offline.requests[-1]["input"][0]["content"]
    offline.answer=dict(results=[dict(n=1,verdict="unsure",why="标题未提画风")])
    assert offline.team.decide("reviewer",dict(spec=spec,rows=[dict(n=1,title="动画短片")]))==offline.answer
    assert "动画成片" in offline.requests[-1]["input"][0]["content"]
    assert "animation" in _validate(offline.requests[-1])["spec"]
    image=["data:image/jpeg;base64,AAAA"]
    visual=dict(n=1,spec=spec,cells=6,columns=2,evidence="frame_id")
    offline.answer=dict(verdict="yes",hits=[1,2,3,4],why="细线角色前后移动",style_match="yes",animated_scene="yes")
    for _ in range(2):
        assert offline.team.decide("auditor",visual,image)==offline.answer
    assert len(offline.requests)==3
    req=offline.requests[-1]
    assert "animation" in _validate(req)["spec"] and "抽帧不能证实连续运动" in req["input"][0]["content"]
    assert {"style_match","animated_scene"}<=set(req["tools"][0]["parameters"]["required"])
    assert req["max_output_tokens"]==650
    offline.answer=dict(verdict="yes",hits=[1,2,3,4],why="游泳")
    assert offline.team.decide("auditor",dict(visual,spec=offline.spec),image)==offline.answer
    assert "style_match" not in offline.requests[-1]["tools"][0]["parameters"]["required"]
    m.db.close()


@pytest.mark.parametrize("query",["工笔花鸟整幅绘制 直播回放","工笔牡丹临摹全程","工笔画整幅勾染全程"])
def test_anchoring_rejects_studio_demonstrations(query):
    assert not style_intent.anchored(query,style_intent.profile("工笔画风的动画"))
