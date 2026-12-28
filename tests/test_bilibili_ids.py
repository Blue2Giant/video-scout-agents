"""Use invented AV and BV numbers to check search, import and resume."""
import json

import pytest

from history_index import row_ids
from test_branches import ledger
from verify import identity, metadata


AV = "av123456789012345"
BV = "BV1234567890"
BASE = "https://www.bilibili.com/video/"


def test_long_av_search_and_import_agree_on_parts():
    assert identity(BASE+AV+"/?p=1&share=abc") == ("B站", AV, BASE+AV+"/")
    assert identity(BASE+AV+"?p=2") == ("B站", AV+"?p=2", BASE+AV+"/?p=2")
    assert row_ids([AV, "B站:"+AV+"?p=1", BASE+AV+"?p=2"], {0:"auto"}) == {
        "B站:"+AV, "B站:"+AV+"?p=2"}
    assert row_ids([AV], {0:"auto"}) == row_ids([AV], {0:"B站"}) == {"B站:"+AV}
    for bad in (AV+"0", AV+"x", AV+"?p=0", AV+"?p=10000", "av１２３"):
        assert not identity(BASE+bad)
        assert not row_ids(["B站:"+bad, BASE+bad], {})
    assert not identity("https://www.bilibili.com.invalid/video/"+AV)


def test_long_av_requires_matching_detail_metadata():
    info=dict(aid=int(AV[2:]), bvid=BV, title="测试", owner=dict(name="示例"), duration=120)
    body="window.__INITIAL_STATE__="+json.dumps(dict(videoData=info))
    assert metadata("B站", AV, body)[0] == BV
    with pytest.raises(ValueError, match="原页 ID 不符"):
        metadata("B站", AV[:-1]+"9", body)


def test_alias_dedup_before_review_for_new_and_legacy_winners(tmp_path):
    def ingest(mem, turn, *ids):
        rows=[dict(source="SearXNG", hint="测试", url=BASE+i, query="示例") for i in ids]
        plan=mem.schedule(dict(web="示例"), [])
        return mem.ingest(turn,plan,rows,[dict(source="SearXNG",rows=len(rows))])

    mem=ledger(tmp_path,channels=["SearXNG"])
    alias="B站:"+AV+"?p=2"
    with mem.db:
        ingest(mem,1,BV+"?p=2")
        record,=mem.take(1)
        mem.claim([record])
        mem.mark(dict(record,status="入选",page_alias=alias,title="测试",author="示例",seconds=60))
        assert ingest(mem,2,AV+"?p=2")["duplicates"] == 1
        # Simulate an older checkpoint that only indexed the BV result.
        mem.db.execute("DELETE FROM aliases WHERE uid=?", (alias,))
    mem.db.close()

    resumed=ledger(tmp_path,channels=["SearXNG"])
    counts=ingest(resumed,3,AV+"?p=2",AV,AV+"?p=1",AV+"?p=3",AV+"0")
    assert counts == dict(raw=5,unique=2,duplicates=2,unsupported=1)
    assert resumed.queries(3)[0]["valid"] == 4
    assert {r["uid"] for r in resumed.take(3)} == {"B站:"+AV,"B站:"+AV+"?p=3"}
    resumed.db.close()
