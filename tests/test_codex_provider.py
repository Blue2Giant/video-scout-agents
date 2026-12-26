"""Enterprise integration. Synthetic receipts only, never call an installed CLI."""
from io import StringIO
import json
from pathlib import Path
import socket
import sqlite3
import sys
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
import agents
import audit_memory
import cli_config as config
import codex_provider as cp
import import_rows
import meter
import portable_export
import scout
import sources
import studio
import xlsx_check
from test_memory import photos
from test_scout import fake_check, fetch

ENTERPRISE=["--provider","codex-enterprise"]
GW=["--provider","gatewayA","--gateway","http://127.0.0.1:12345/v1",
    "--model","gateway-model","--rates","1,0,1,2","--api-key-env","TEST_GATEWAY"]
SENTINEL="test-only-enterprise-isolated"
USAGE=dict(inputTokens=180,cachedInputTokens=40,outputTokens=24,reasoningOutputTokens=4,totalTokens=204)
AUDIT=dict(verdict="yes",hits=[1,2,3,4],why="泳道")


@pytest.fixture(autouse=True)
def isolated(tmp_path,monkeypatch):
    monkeypatch.setattr(scout,"ROOT",tmp_path)
    monkeypatch.setattr(config,"_active",config._DEFAULT)
    monkeypatch.setenv("SCOUT_CONFIG",str(tmp_path/"profile.json"))
    monkeypatch.setenv("TEST_GATEWAY","gateway-sentinel")
    monkeypatch.setenv("CODEX_ACCESS_TOKEN",SENTINEL)
    monkeypatch.setattr(socket.socket,"connect",lambda *_:pytest.fail("unexpected network"))
    monkeypatch.setattr(socket,"getaddrinfo",lambda *_:pytest.fail("unexpected DNS"))
    monkeypatch.setattr(cp,"_launch",lambda *a:pytest.fail("unexpected CLI execution"))
    config.main(ENTERPRISE)


def command(*args,code=0):
    with pytest.raises(SystemExit) as err:config.main(list(args))
    assert err.value.code==code


def test_switch_without_fallback(monkeypatch,capsys):
    command("configure",*GW)
    initial=config._path().read_bytes()
    assert config.main(ENTERPRISE+["ui","--no-open"])==["ui","--no-open"]
    assert config._path().read_bytes()==initial
    assert config.settings()["model"]=="gpt-6.1-sol" and config.is_plan()
    with pytest.raises(RuntimeError):config.api_key()
    command("configure",*ENTERPRISE,"--model","chosen")
    command("configure","--show")
    config.main([])
    assert config.settings()["model"]=="chosen"
    assert not set(config.settings()) & {"api_key_env","key","saved_gateway","plan_account"}
    assert SENTINEL not in config._path().read_text()
    assert "CODEX_ACCESS_TOKEN" not in sources.env()
    monkeypatch.delenv("CODEX_ACCESS_TOKEN")
    monkeypatch.setattr(cp,"_local_login",lambda label:"0"*64)
    with pytest.raises(cp.CodexFailure) as changed:config.require_access()
    assert changed.value.code=="codex_identity"
    assert config.is_plan()
    command("configure","--use-gateway")
    config.main([])
    assert config.api_key()=="gateway-sentinel" and config._path().read_bytes()==initial
    out=capsys.readouterr()
    assert not any(s in out.out+out.err for s in (SENTINEL,"gateway-sentinel","TEST_GATEWAY"))


def test_empty_token_cannot_switch_to_cli(monkeypatch):
    monkeypatch.setenv("CODEX_ACCESS_TOKEN","")
    monkeypatch.setattr(cp,"_local_login",lambda *_:pytest.fail("unexpected login fallback"))
    with pytest.raises(cp.CodexFailure) as err:config.require_access()
    assert err.value.code=="codex_auth"


@pytest.mark.parametrize("account,requires_auth",[
    (None,True),
    (dict(type="apiKey",planType="enterprise",email="user@example.invalid"),True),
    (dict(type="chatgpt",planType="plus",email="user@example.invalid"),True),
    (dict(type="chatgpt",planType="enterprise",email=None),True),
    (dict(type="chatgpt",planType="enterprise",email="user@example.invalid"),False),
])
def test_reject_unconfirmed_cli_account(account,requires_auth):
    rpc=SimpleNamespace(request=lambda *_:dict(account=account,requiresOpenaiAuth=requires_auth))
    with pytest.raises(cp.CodexFailure) as err:cp._account(rpc,"default")
    assert err.value.code=="codex_auth" and "example.invalid" not in str(err.value)


def test_boundaries(monkeypatch):
    monkeypatch.setattr(sys,"stdin",StringIO("fixture\n"))
    for args in (["--api-key-stdin"],["--api-key-env","TEST_GATEWAY"],
                 ["--gateway","http://127.0.0.1:9876"],["--rates","1,2,3,4"]):
        command(*ENTERPRISE,*args,code=2)
    assert sys.stdin.tell()==0
    command(*GW[:-1],"CODEX_ACCESS_TOKEN",code=2)
    with pytest.raises(import_rows.InputError):next(import_rows._private("x","1","CODEX_ACCESS_TOKEN"))
    assert not config._path().exists()
    config.main(ENTERPRISE)
    with pytest.raises(ValueError,match="美元"):scout.parse(["测试","--budget-usd","2"],form=True)
    app=studio.Studio(scout,{})
    draft=app.plan(app.handle("/api/interpret",dict(text="查 1 条游泳视频")))
    assert draft["fields"]["budget_usd"]==0 and draft["fields"]["token_budget"]>0
    assert app.home()["plan_account"]=="default"
    assert "plan_id" not in json.dumps([app.home(),draft])
    assert not app.root.exists()


class Reply:
    started=False
    def __init__(self,answer,seen):
        self.answer=answer
        self.seen=seen
        self.events=[]
    def send(self,**msg):
        assert msg["method"]=="initialized"
    def request(self,method,params):
        assert SENTINEL not in str(params)
        if method=="initialize":return {}
        if method=="thread/start":
            assert params["ephemeral"] and params["sandbox"]=="read-only" and params["approvalPolicy"]=="never"
            return dict(model=params["model"],modelProvider="openai",thread={"id":"thread1"},
                        sandbox={"type":"readOnly","networkAccess":False},approvalPolicy="never")
        assert method=="turn/start"
        self.started=True
        images=[i for i in params["input"] if i["type"]=="image"]
        assert all(v["url"].startswith("data:image/") and "detail" not in v for v in images)
        self.seen.append((sorted(params["outputSchema"]["properties"]),len(images)))
        def event(method,**kw):
            self.events.append(dict(method=method,params=dict(threadId="thread1",turnId="turn1",**kw)))
        event("item/completed",item=dict(type="userMessage",content=[] if self.answer=="dropped" else params["input"]))
        if self.answer=="quota":
            event("turn/completed",turn=dict(id="turn1",status="failed",
                  error=dict(codexErrorInfo="usageLimitExceeded",message="never-print-this")))
        else:
            if self.answer=="tool":event("item/started",item={"type":"commandExecution"})
            if self.answer=="reroute":event("model/rerouted")
            event("item/completed",item=dict(type="agentMessage",id="one",phase="final_answer",
                 text=json.dumps(self.answer if isinstance(self.answer,dict) else AUDIT)))
            if self.answer!="missing":
                event("thread/tokenUsage/updated",tokenUsage=dict(total=USAGE,last=USAGE))
            event("turn/completed",turn=dict(id="turn1",status="completed"))
        return dict(turn=dict(id="turn1"))
    def read(self):
        return self.events.pop(0)


@pytest.mark.parametrize("plan",["enterprise","ent26","enterprise_cbp_automation","enterprise_cbp_usage_based"])
def test_cli_identity_rechecked_before_thread(monkeypatch,plan):
    monkeypatch.delenv("CODEX_ACCESS_TOKEN")
    account=dict(type="chatgpt",planType=plan,email=" User@example.invalid ")
    methods=[]
    class LoginReply(Reply):
        def request(self,method,params):
            methods.append(method)
            if method=="account/read":
                assert params==dict(refreshToken=False)
                return dict(account=account,requiresOpenaiAuth=True)
            return super().request(method,params)
    def launch(folder,binary,token):
        assert token is None
        return LoginReply(AUDIT,[])
    monkeypatch.setattr(cp,"_binary",lambda:"/fake/codex")
    monkeypatch.setattr(cp,"_launch",launch)
    monkeypatch.setattr(cp,"_RPC",lambda child,**kwargs:child)
    monkeypatch.setattr(cp,"_stop",lambda child:None)
    expected=cp.credential_id("default")
    assert methods==["initialize","account/read"] and "example.invalid" not in expected
    client=cp.CodexClient("default",expected)
    args=(config.PLAN_MODEL,[],{"parameters":agents.tool_schema(agents.Audit)})
    account["email"]="user@example.invalid"
    methods.clear()
    assert client.infer(*args).usage.input_tokens==USAGE["inputTokens"]
    assert methods==["initialize","account/read","thread/start","turn/start"]
    account["email"]="another@example.invalid"
    methods.clear()
    with pytest.raises(cp.CodexFailure) as err:client.infer(*args)
    assert err.value.code=="codex_identity" and client.halted.is_set()
    assert methods==["initialize","account/read"] and "example.invalid" not in str(err.value)


@pytest.fixture
def wire(monkeypatch):
    script,seen=[],[]
    monkeypatch.setattr(cp.shutil,"which",lambda _: "/fake/codex")
    monkeypatch.setattr(cp,"_launch",lambda *args:Reply(script.pop(0),seen))
    monkeypatch.setattr(cp,"_RPC",lambda child:child)
    monkeypatch.setattr(cp,"_stop",lambda child:None)
    monkeypatch.setattr(config,"api_key",lambda:pytest.fail("gateway fallback"))
    return script,seen


def test_pause_then_resume_and_export(wire,tmp_path):
    script,seen=wire
    cfg=scout.parse(["游泳","--count","1","--loops","1","--channel","Agent Reach"])
    assert cfg["budget_usd"]==0 and cfg["token_budget"]>0
    plan=dict(branches=[dict.fromkeys(agents.branches.Branch.model_fields,"游泳")])
    review=dict(results=[dict(n=1,verdict="yes",why="游泳")])
    script.extend([plan,review,"quota",AUDIT])
    path=tmp_path/"runs"/"20260726-010203-abcdef"
    options=dict(fetch=fetch,verify=fake_check,sampler=lambda r:(photos(),"test"))
    with pytest.raises(agents.ModelPause) as paused:scout.execute(cfg,path,**options)
    assert paused.value.code=="codex_limit" and len(seen)==3
    checkpoint=json.loads((path/"checkpoint.json").read_text())
    assert checkpoint["confirmed_tokens"]==408 and checkpoint["progress"]["count"]==0
    assert checkpoint["reserved_tokens"]>0
    config.main(GW)
    with pytest.raises(ValueError,match="原服务商"):scout.parse(["--resume","latest"],form=True)
    config.main(ENTERPRISE+["--plan-account","other"])
    with pytest.raises(ValueError,match="原服务商"):scout.parse(["--resume","latest"],form=True)
    config.main(ENTERPRISE)
    restored=scout.parse(["--resume","latest","--token-budget","90000","--retry-unknown"])
    assert restored["budget_usd"]==0
    result=scout.execute(restored,path,**options)
    assert not script and seen==[(["branches"],0),(["results"],0),(["hits","verdict","why"],1),(["hits","verdict","why"],1)]
    assert result["status"]["met"] and result["status"]["seconds"]==65
    assert result["usage"]["confirmed"]["tokens"]==612 and result["usage"]["reserved"]==1
    for name in ["trace.jsonl","errors.jsonl","report.json","config.json","checkpoint.json"]:
        data=(path/name).read_text()
        assert all(s not in data for s in [SENTINEL,"never-print-this","gateway-sentinel"])
    portable_export.export(path)
    xlsx_check.check(path)
    assert "Codex 企业额度" in audit_memory.readback(path)
    for file in ("视频寻源.xlsx","阶段结果.xlsx"):
        with ZipFile(path/file) as z:
            text="".join(z.read(n).decode() for n in z.namelist() if n.endswith(".xml"))
            assert "Codex" in text and "估算费用" not in text and "费用 (USD)" not in text
    assert (path/"已入选.csv").read_text().count("youtu")==1


@pytest.mark.parametrize("cause",["tool","reroute","missing","dropped","quota"])
def test_halt_without_new_turn(wire,cause):
    script,seen=wire
    script.append(cause)
    team=agents.Team(lambda *a,**kw:None)
    conn=sqlite3.connect(":memory:")
    try:
        team.meter=meter.Meter(conn,"test",scout.parse(["测试"]),team.log)
        for i in (1,2):
            with pytest.raises(agents.ModelPause):team.decide("auditor",{"n":i},["data:image/jpeg;base64,AAAA"])
        assert len(seen)==1 and team.client.halted.is_set()
    finally:team.client.close();conn.close()


def test_arbitrator_two_images(wire):
    script,seen=wire
    expected={"verdict":"different","why":"不同"}
    script.append(expected)
    team=agents.Team(lambda *a,**kw:None)
    conn=sqlite3.connect(":memory:")
    try:
        team.meter=meter.Meter(conn,"test",scout.parse(["测试"]),team.log)
        assert team.decide("arbitrator",{"n":1},["data:image/jpeg;base64,AAAA"]*2)==expected
        assert seen[0][1]==2 and team.meter.summary()["tokens"]==204
    finally:team.client.close();conn.close()
