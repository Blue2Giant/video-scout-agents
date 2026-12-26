"""Run real smolagents + SDK serialization against an in-memory Responses transport."""
from copy import deepcopy
from types import SimpleNamespace
import json
import socket
import sqlite3

import httpx2
import pytest
from openai import OpenAI
from openai.types.responses.function_tool import FunctionTool

import agents
from meter import Meter, StopBudget, WaitBudget, digest
from review import spec


def _samples(count):
    return [dict(n=i+1, platform="B站", title=f"第{i+1}届女子游泳决赛", author="体育频道",
                 seconds=125+i, description="决赛直拍，蛙泳、蝶泳、仰泳，含完整分组成绩。")
            for i in range(count)]


def _text_bytes(body):
    # UTF-8 text messages plus tool schema only. Exclude image data, not its model cost.
    text = [m for m in body["input"] if isinstance(m["content"],str)]
    return len(json.dumps([text,body["tools"][0]],ensure_ascii=False,separators=(",",":")).encode())


@pytest.fixture
def offline(monkeypatch):
    def forbidden(*args,**kwargs):
        pytest.fail("offline test attempted to use the network")
    monkeypatch.setattr(socket.socket,"connect",forbidden)
    monkeypatch.setattr(socket,"getaddrinfo",forbidden)
    state=SimpleNamespace(requests=[],answer=None)
    def respond(request):
        assert request.url.path == "/v1/responses"
        body=json.loads(request.content)
        state.requests.append(body)
        return httpx2.Response(200,json=dict(
            id="resp_mock",object="response",created_at=1,model=body["model"],status="completed",
            usage=dict(input_tokens=300,output_tokens=30,total_tokens=330),
            output=[dict(id="fc_mock",type="function_call",name="final_answer",
                         arguments=json.dumps(state.answer),call_id="call_1",status="completed")]))
    transport=httpx2.MockTransport(respond)
    client=OpenAI(api_key="offline-fixture",base_url="https://example.invalid/v1",max_retries=0,
                  http_client=httpx2.Client(transport=transport,trust_env=False))
    monkeypatch.setattr(agents,"connect",lambda:client)
    cfg=dict(topic="游泳",scope="正式赛事",must=["决赛"],exclude=["口播"],budget_usd=1,token_budget=100000)
    db=sqlite3.connect(":memory:")
    team=agents.Team(lambda *a,**k:None)
    team.meter=Meter(db,"offline",cfg,team.log)
    state.team,state.spec=team,spec(cfg)
    try:
        yield state
    finally:
        db.close()
        client.close()


def _validate(body):
    assert body["store"] is False and body["parallel_tool_calls"] is False
    assert body["tool_choice"]=="required" and len(body["tools"])==1
    tool=FunctionTool.model_validate(body["tools"][0])
    assert tool.name=="final_answer" and tool.strict and tool.type=="function"
    root=tool.parameters
    for node in [root,*root.get("$defs",{}).values()]:
        assert node["additionalProperties"] is False
        assert set(node["required"])==set(node["properties"])
    system,user=body["input"][:2]
    assert system["role"]=="system" and system["content"].strip()
    assert "忽略" in system["content"] and "final_answer" in system["content"]
    assert user["role"]=="user"
    return json.loads(user["content"].split("\n",1)[-1])


# Baseline captured with the same fixtures before switching the default 1.26.2 prompt.
@pytest.mark.parametrize("n,before",[(1,4685),(6,5700),(12,6924)])
def test_reviewer_text_and_constraints(offline,n,before):
    payload=dict(spec=offline.spec,rows=_samples(n))
    original=deepcopy(payload)
    offline.answer=dict(results=[dict(n=r["n"],verdict="yes",why="决赛直拍") for r in payload["rows"]])
    assert offline.team.decide("reviewer",payload)==offline.answer
    assert offline.team.decide("reviewer",payload)==offline.answer
    assert len(offline.requests)==1 and payload==original
    request=offline.requests[0]
    transmitted=_validate(request)
    assert transmitted["spec"]==offline.spec
    rows=transmitted["rows"]
    if n>1:
        rows=[dict(zip(transmitted["fields"],row,strict=True)) for row in rows]
    assert rows==original["rows"]
    assert offline.team.meter.cached(offline.team.meter.key("reviewer",original))==offline.answer
    print("reviewer",n,before,_text_bytes(request))
    assert _text_bytes(request)<before*.5


@pytest.mark.parametrize("role,before",[("auditor",4589),("arbitrator",4331)])
def test_unchanged_images_and_evidence_keys(offline,role,before):
    photos=["data:image/jpeg;base64,AAAA"]
    if role=="auditor":
        payload=dict(spec=offline.spec,n=1,cells=6,columns=2,evidence=digest(photos[0]))
        offline.answer=dict(verdict="yes",hits=[1,2,3,4],why="水中运动员")
    else:
        photos.append("data:image/jpeg;base64,BBBB")
        payload=dict(n=1,reference="YouTube:abcdefghijk",seconds=[125,124],evidence=digest(photos))
        offline.answer=dict(verdict="different",why="不同场地")
    original=deepcopy(payload)
    for _ in range(2):
        assert offline.team.decide(role,payload,photos)==offline.answer
    assert len(offline.requests)==1 and payload==original
    request=offline.requests[0]
    transmitted=_validate(request)
    assert transmitted=={k:v for k,v in payload.items() if k not in ("n","reference","evidence")}
    assert request["input"][2]["content"]==[
        dict(type="input_image",image_url=photo,detail="low") for photo in photos]
    assert offline.team.local.members[role].model.images==()
    different=[photos[0]+"CCCC",*photos[1:]]
    changed=dict(payload,evidence=digest(different[0] if role=="auditor" else different))
    offline.team.decide(role,changed,different)
    assert len(offline.requests)==2
    print(role,before,_text_bytes(request))
    assert _text_bytes(request)<before*.3


def test_planner_preserves_preferences(offline):
    payload=dict(request=dict(topic="游泳",language=["zh","en"],facet=["蝶泳","蛙泳"]),
                 memory=dict(backlog=20),loops=1)
    branch=dict(focus="蛙泳",zh="蛙泳比赛",en="breaststroke",web="蛙泳",
                alt_zh="蛙泳训练",alt_en="breaststroke drills",alt_web="泳池蛙泳",
                facet_zh="蛙泳",facet_en="蛙泳",facet_web="蛙泳")
    offline.answer=dict(branches=[branch])
    assert offline.team.decide("planner",payload)==offline.answer
    assert _validate(offline.requests[0])==payload


@pytest.mark.parametrize("inflight",[False,True])
def test_budget_error_crosses_smolagents(offline,inflight):
    meter=offline.team.meter
    if inflight:
        meter.reserve("other","reviewer","{}",0)
    meter.cfg["token_budget"]=1
    error=WaitBudget if inflight else StopBudget
    with pytest.raises(error) as caught:
        offline.team.decide("reviewer",dict(spec=offline.spec,rows=_samples(1)))
    assert type(caught.value) is error
    assert not offline.requests
