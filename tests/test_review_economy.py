"""Use only the mock Responses transport, synthetic images and ephemeral ledgers."""
from copy import deepcopy
import json
import pytest

from coordinator import review_size
from meter import digest
from review import wire_input
from test_lean import offline, _validate


def test_minimal_wire_is_lossless_for_distinct_evidence():
    rows = [
        dict(n=1, title="工笔动画 · 夜", description="工笔动画 · 夜", author=""),
        dict(n=2, title="工笔动画 · 夜", description="工笔动画 · 夜（非正片）", author="甲"),
    ]
    payload = dict(spec=dict(topic="工笔动画",scope="工笔动画，不限制平台"),rows=rows)
    original = deepcopy(payload)
    sent = wire_input("reviewer",payload)
    assert payload==original
    assert sent["spec"]==dict(topic="工笔动画")
    a,b = [dict(zip(sent["fields"],row,strict=True)) for row in sent["rows"]]
    assert a["description"] is None and a["title"]==rows[0]["title"]
    assert b==rows[1]
    for scope in ("工笔动画，不限平台，排除片头","工笔动画，只要英文","不要工笔动画"):
        payload["spec"]["scope"]=scope
        assert wire_input("auditor",payload)["spec"]["scope"]==scope


def negative(**changes):
    return dict(dict(verdict="no",hits=[],why="只有球场"),**changes)


def see(offline, n=1, photo="AAAA", **changes):
    img="data:image/jpeg;base64,"+photo
    p=dict(n=n,spec=offline.spec,cells=6,columns=2,evidence=digest(img))
    p.update(changes)
    return offline.team.decide("auditor",p,[img])


def test_only_byte_identical_definitive_misses_are_reused(offline):
    events=[]
    offline.team.log=lambda e,**kw:events.append((e,kw))
    offline.answer=negative()
    result=see(offline)
    result["hits"].append(4)
    offline.team.meter.turn=2
    assert see(offline,2)==negative()
    assert len(offline.requests)==1
    assert len(offline.team.meter.summary()["calls"])==1
    assert events[-1][0]=="visual_reuse" and events[-1][1]["original"]==1
    cache=offline.team.meter.conn.execute("SELECT * FROM visual_misses").fetchall()
    assert len(cache)==1 and "base64" not in str(cache)
    assert not offline.team.local.members["auditor"].memory.steps
    see(offline,3,photo="AAAB")
    see(offline,4,spec=dict(offline.spec,scope="不同条件"))
    see(offline,5,columns=3)
    see(offline,6,cells=4)
    see(offline,7,evidence="bad-proof")
    assert len(offline.requests)==6


@pytest.mark.parametrize("verdict,hits",[("yes",[1,2,3,4]),("unsure",[]),("no",[1]),("no",[9])])
def test_no_visual_shortcut_for_ambiguous_or_positive_cases(offline,verdict,hits):
    offline.answer=negative(verdict=verdict,hits=hits)
    see(offline)
    see(offline,2)
    assert len(offline.requests)==2


def test_style_uncertainty_does_not_enter_cache(offline):
    s=dict(offline.spec,animation=dict(style="水墨",traits="水墨晕染"))
    offline.answer=negative(style_match="no",animated_scene="unsure")
    see(offline,spec=s)
    see(offline,2,spec=s)
    assert len(offline.requests)==2
    assert _validate(offline.requests[0])["spec"]==s


def test_bounded_batches_near_goal_and_in_bulk():
    cfg=dict(bulk=True,avg_minutes=15)
    need=dict(short_seconds=360000,missing=0)
    assert review_size(cfg,need,30,20)==12
    assert review_size(cfg,dict(need,short_seconds=60),30,20)==8
    assert review_size(cfg,need,7,10)==7
    assert review_size(cfg,need,40,3)==3
    assert review_size(cfg,dict(short_seconds=0,missing=1),5,4)==1
