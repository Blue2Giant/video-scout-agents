"""Offline dual search: exercise the adapters, the scheduler and ID deduplication."""
import json
import os
from pathlib import Path
from subprocess import TimeoutExpired
import sys
from threading import Barrier
from types import SimpleNamespace

import pytest

import branches
from memory import Memory
import searx_query as sx
import sources


DUAL=["Agent Reach","SearXNG"]
PLAN=dict(en="gongbi painting",web="花鸟 工笔",_platforms=["YouTube"],_direct=DUAL)
SAMPLE="https://youtu.be/abc12345678"


class Stub:
    def __init__(self,*responses):
        self.queries=[]
        self.responses=iter(responses)

    def get(self,path,query_string,headers):
        assert path=="/search"
        self.queries.append(query_string)
        data=next(self.responses)
        if isinstance(data,Exception):raise data
        return SimpleNamespace(status_code=200,get_json=lambda:data)


def test_site_restriction_and_fallback():
    good=dict(url=SAMPLE,engine="bing videos",title="工笔")
    web=dict(results=[good,dict(good,url="https://youtube.com.example.invalid/watch?v=abc12345678")],
             unresponsive_engines=[["google videos","timeout private"],["unknown","private"]])
    client=Stub(web)
    data=sx.search(client,"工笔",1,{"YouTube"},DUAL)
    assert not data["fallback"] and [r["url"] for r in data["results"]]==[SAMPLE]
    assert data["failures"]==[["google videos","超时"]]
    q,=client.queries
    assert q["q"]=="site:youtube.com 工笔" and q["engines"].split(",")==list(sx.YT_INDEXES)
    assert "youtube" not in sx.YT_INDEXES
    client=Stub(RuntimeError("private"),dict(results=[dict(good,engine="youtube")]))
    data=sx.search(client,"工笔",1,{"YouTube"},DUAL)
    assert data["fallback"] and data["results"][0]["engine"]=="youtube"
    assert "private" not in str(data)
    assert client.queries[-1]["q"]=="工笔" and client.queries[-1]["engines"]=="youtube"
    client=Stub(dict(results=[],unresponsive_engines=1))
    assert not sx.search(client,"工笔",2,{"YouTube"},DUAL)["fallback"]
    assert len(client.queries)==1


def test_old_plan_and_parallel_deduplication(tmp_path,monkeypatch):
    cfg=dict(topic="工笔",scope="",must=[],exclude=[],platforms=["YouTube"],channels=DUAL,
             loops=1,vision="strict",fresh=False,min_seconds=0,max_seconds=0)
    m=Memory(tmp_path/"test.sqlite3",cfg,"test")
    lane,=branches.schedule(cfg,{},m,dict(en=PLAN["en"],alt_en=PLAN["web"]),[])
    assert lane["scheduled"]["SearXNG"]["q"]==PLAN["web"]
    barrier=Barrier(2,timeout=3)
    caches=[]
    monkeypatch.setattr(sys,"platform","linux")
    monkeypatch.setenv("PATH",os.defpath)
    monkeypatch.setenv("MODEL_KEY","private")
    def cmd(argv,env,**kwargs):
        assert "MODEL_KEY" not in env and "node_modules" not in env["PATH"]
        barrier.wait()
        good=dict(url=SAMPLE,title="工笔")
        if argv[0].name=="agent-reach":payload=dict(items=[good])
        else:
            caches.append(Path(env["TMPDIR"]))
            assert caches[-1].is_dir()
            assert json.loads(env["SCOUT_PLATFORMS"])==["YouTube"] and argv[4:]==DUAL
            payload=dict(results=[dict(good,url="https://www.youtube.com/live/abc12345678"),
                                  dict(good,url="https://vimeo.com/11111"),None],
                         failures=[["google videos","超时"],["private","private"]])
        return SimpleNamespace(stdout=json.dumps(payload),returncode=0)
    monkeypatch.setattr(sources.subprocess,"run",cmd)
    rows,notes=sources.search(PLAN,1,20,DUAL)
    assert len(rows)==2 and len(caches)==1 and not caches[0].exists()
    assert notes[1]["note"].startswith("部分异常") and "private" not in str(notes)
    assert rows[1]["url"]=="https://www.youtube.com/watch?v=abc12345678"
    counts=m.ingest(1,lane["scheduled"],rows,notes)
    assert counts["unique"]==counts["duplicates"]==1
    m.db.close()
    assert not sources.opencli_enabled()


@pytest.mark.parametrize("query",["!g cat","cat :en","cat <5","site:example.com","https://x.invalid",None])
def test_invalid_query(query):
    assert not sx.plain_query(query)
    rows,note=sources.run("SearXNG",dict(PLAN,web=query),1,20)
    assert not rows and not note["q"] and note["note"].startswith("渠道失败")


@pytest.mark.parametrize("mode",["timeout","invalid"])
def test_faulty_source_isolation(monkeypatch,mode):
    def cmd(argv,**kwargs):
        if argv[0].name=="agent-reach":
            return SimpleNamespace(stdout=json.dumps(dict(items=[dict(url=SAMPLE,title="工笔")])),returncode=0)
        if mode=="timeout":raise TimeoutExpired("private",20)
        return SimpleNamespace(returncode=0,stdout="private")
    monkeypatch.setattr(sources.subprocess,"run",cmd)
    rows,notes=sources.search(PLAN,1,20,DUAL)
    assert [r["source"] for r in rows]==["Agent Reach"]
    assert "private" not in str(notes) and notes[1]["note"].startswith("渠道失败")
