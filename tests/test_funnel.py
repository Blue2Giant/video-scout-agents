"""Retention counts must survive shared work, checkpoint restore and offline replay."""
import json

from funnel import Funnel, STAGES
from standalone import _public
from test_live import _small_panel, _emit


def test_visual_stages_count_videos_and_preserve_search_origin():
    queries=[dict(id=i,loop=1,rows=4,valid=2,fresh=1) for i in range(70)]
    def candidate(status,**extra):
        return dict(probe=0,loop=2,status=status,**extra)
    frames=dict(initial="yes",samples=[11,33,55])
    yes=dict(verdict="yes",hits=[11,33],neighbors=[],**frames)
    records=[
        candidate("待核验",seconds=100,proof="title mismatch"),
        candidate("视觉待核验",preview_available=False),
        candidate("主题不符",initial="no"),
        candidate("视觉待核验",initial="unsure",samples=[]),
        candidate("视觉待核验",**frames),
        candidate("重复",neighbors=[{}],duplicate_of="old",**frames),
        candidate("画面不符",neighbors=[],verdict="no",**frames),
        candidate("视觉待核验",**dict(yes,hits=[11])),
        candidate("视觉待核验",**yes),  # missing style evidence
        candidate("重复",**yes),         # final ID race
        candidate("入选",**dict(yes,initial="unsure")),
        dict(probe=999,loop=1,status="入选",**yes),
    ]
    rows=Funnel("strict",queries,records).rows
    assert set(rows)=={"1","0"}
    assert rows["1"]==dict(zip(STAGES,[280,140,70,11,10,8,7,5,2,1]))
    assert rows["0"]["accepted"]==rows["0"]["checked"]==1
    assert rows["0"]["raw"]==0


def test_resume_replaces_counts_and_replay_is_numeric_only(tmp_path):
    panel=_small_panel(tmp_path)
    counts=Funnel("metadata")
    _emit(panel,0,"start")
    _emit(panel,1,"ledger",funnel={})
    _emit(panel,2,"retrieval",loop=2,funnel=counts.search(35,2,20,12,6))
    _emit(panel,3,"detail_checks",checked=3,passed=3)
    snapshot=panel.snapshot()["funnel"]
    assert snapshot["2"]["checked"]==0
    delta=counts.submit(dict(probe=35,loop=1,status="入选",initial="yes"))
    _emit(panel,4,"gate",loop=1,n=1,won=1,funnel=delta)
    assert snapshot["2"]["accepted"]==0
    assert panel.snapshot()["funnel"]["2"]["accepted"]==1
    _emit(panel,5,"resume")
    unsafe={"2":dict(delta["2"],title="PRIVATE"),"bad":delta["2"],"1":dict(delta["2"],raw="PRIVATE")}
    _emit(panel,6,"ledger",funnel=unsafe,progress=dict(count=1,seconds=12))
    assert panel.snapshot()["funnel"]==delta
    assert "PRIVATE" not in json.dumps(_public(dict(panel.snapshot(),funnel=unsafe)))
