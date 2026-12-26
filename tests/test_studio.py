"""The web workflow uses the real scheduler with offline model and source fixtures."""
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
import json
import threading

import pytest

import cli_config
import live
import scout
import studio
from test_scout import FakeTeam, fake_check


@pytest.fixture
def app(tmp_path,monkeypatch):
    monkeypatch.setattr(scout,"ROOT",tmp_path)
    monkeypatch.setattr(cli_config,"_active",dict(cli_config._DEFAULT,key="private-api-key"))
    monkeypatch.setenv("SCOUT_DEMO_SPEED","0")
    return studio.Studio(scout,{})


def test_cli_no_args_and_ui_share_startup(monkeypatch, tmp_path):
    import codex_provider
    monkeypatch.setattr(codex_provider,"credential_id",lambda label:"a"*64)
    calls=[]
    monkeypatch.setenv("SCOUT_CONFIG",str(tmp_path/"unused"))
    monkeypatch.setattr(cli_config,"_active",cli_config._DEFAULT)
    monkeypatch.setattr(studio,"launch",lambda engine,opts:calls.append((engine,opts)) or 0)
    assert scout.main([])==0
    assert scout.main(["ui","--no-open","--port","8978","--google-token-env","SHEETS_TOKEN"])==0
    assert calls[0][0] is scout and calls[0][1]["ui"] and calls[0][1]["port"]==0
    assert not calls[0][1]["no_open"]
    assert calls[1][1]["google_token_env"]=="SHEETS_TOKEN" and calls[1][1]["port"]==8978
    assert calls[1][1]["no_open"]
    with pytest.raises(ValueError):scout.parse(["--ui","--demo"],form=True)


def test_automatic_browser_and_clean_exit(monkeypatch,app):
    opened=[]
    def stop(**kw):raise KeyboardInterrupt
    server=SimpleNamespace(serve_forever=stop,server_close=lambda:opened.append("closed"))
    monkeypatch.setattr(studio.Studio,"server",lambda self,port:(server,"http://127.0.0.1:12345/"))
    monkeypatch.setattr(live,"open_page",opened.append)
    assert studio.launch(scout,{"port":0})==0
    assert opened==["http://127.0.0.1:12345/","closed"]


def request(app):
    text="只在 YouTube 找 1 条吊环视频，开 1 个分支。"
    return dict(app.handle("/api/interpret",{"text":text}),vision="metadata")


def test_edit_and_validate_without_model_or_secret(app):
    body=app.handle("/api/interpret",dict(text="找一万小时体操视频，只在 YouTube，开 5 个分支"))
    draft=app.plan(dict(body,model="overridden",gateway="ignored",key="ignored",loops=6,
                        sheets=["https://docs.google.com/spreadsheets/d/example/edit#gid=1"]))
    cfg=draft["fields"]
    assert cfg["total_seconds"]==36000000 and cfg["loops"]==6
    assert cfg["token_budget"]==100000 and cfg["budget_usd"]==.5
    assert draft["channels"]==["Agent Reach","SearXNG"] and draft["forecast"]["warnings"]
    assert "example" not in json.dumps(draft)
    assert "private-api-key" not in json.dumps([draft,app.home()])
    assert app.drafts[draft["draft"]][1]["model"]==cli_config.MODEL
    assert app.panel is None and not app.root.exists()
    for bad in [dict(loops=1.2),dict(loops=True),dict(vision="bad"),dict(platforms=["bad"]),
                dict(sheets=["/path/file.xlsx"]),dict(base="../bad"),dict(resume="../../old"),
                dict(token_budget=-5),dict(budget_usd=float("nan")),dict(min_seconds=75,max_seconds=30)]:
        with pytest.raises(ValueError):app.plan(dict(body,**bad))
    with pytest.raises(ValueError):app.handle("/api/interpret",dict(text="看 https://example.org"))
    app.drafts[draft["draft"]]=(0,None)
    with pytest.raises(ValueError):app.submit("invalid-id")


def source(plan,page,limit,channels):
    if list(channels)==["SearXNG"]:return [],[]
    assert list(channels)==["Agent Reach"]
    return [dict(url="https://youtu.be/%011d"%i,query="e",source=channels[0],hint="test")
            for i in (1,2)],[]


def install_offline(monkeypatch,fetch=source):
    paths=[]
    def run(cfg,panel,options,stop,observer):
        paths.extend(Path(path) for path in cfg["existing"])
        return scout.execute(cfg,panel.folder,team_factory=FakeTeam,fetch=fetch,verify=fake_check,
                             observer=observer,stop=stop)
    monkeypatch.setattr(scout,"run_job",run)
    return paths


def finish(app):
    app.worker.join(30)
    assert not app.busy()
    s=app.panel.snapshot()
    assert s["status"]=="finished",s["stop"]
    return s


def test_csv_index_and_resume(app,monkeypatch):
    paths=install_offline(monkeypatch)
    draft=app.plan(request(app))["draft"]
    buf=b"url\nhttps://www.youtube.com/watch?v=00000000001\n"
    job=app.submit(draft,BytesIO(buf),json.dumps([dict(ext="csv",size=len(buf))]),len(buf))["job"]
    snap=finish(app)
    assert len(paths)==1 and not paths[0].parent.exists()
    assert snap["history"]["indexed"]==1 and snap["history"]["retrieval"]==1
    assert snap["progress"]["seconds"]==snap["loops"][0]["seconds"]==65
    file=app.panel.folder
    assert json.loads((file/"report.json").read_text())["records"][0]["uid"].endswith("00000000002")
    assert all("scout-tables-" not in (file/name).read_text()
               for name in ["config.json","trace.jsonl","checkpoint.json","report.json"])
    with pytest.raises(ValueError,match="过期"):app.submit(draft)
    history=app.home()["jobs"][0]
    assert history["id"]==job and history["collected"]==65 and history["lanes"][1]["seconds"]==65
    assert "private-api-key" not in json.dumps([snap,app.home()])
    draft=app.plan({"resume":job})["draft"]
    app.submit(draft)
    resumed=finish(app)
    assert resumed["progress"]["previous_seconds"]==65
    assert resumed["progress"]["added_seconds"]==0 and resumed["loops"][0]["seconds"]==65
    assert resumed["history"]["indexed"]==1


def test_one_writer_stop_in_flight_and_resume(app,monkeypatch):
    started,release=threading.Event(),threading.Event()
    calls=[]
    def fetch(*a,**kw):
        calls.append(a[3][0])
        started.set()
        assert release.wait(5)
        return source(*a,**kw)
    install_offline(monkeypatch,fetch)
    job=app.submit(app.plan(request(app))["draft"])["job"]
    try:
        assert started.wait(5)
        assert app.home()["active"]
        with pytest.raises(ValueError):app.submit(demo=True)
        with pytest.raises(ValueError):app.cancel("old")
        assert app.handle("/api/stop",{"job":job})["ok"]
    finally:release.set()
    s=finish(app)
    assert "停止" in s["stop"] and s["progress"]["count"]==0
    with pytest.raises(ValueError):app.cancel(job)
    app.submit(app.plan({"resume":job})["draft"])
    s=finish(app)
    assert s["progress"]["added_seconds"]==65 and sorted(calls)==["Agent Reach","SearXNG"]


@pytest.mark.parametrize("ext,size,length",[("zip",1,1),("../csv",1,1),("csv",0,1),("csv",2,1),("csv",1,2),("csv",2,2)])
def test_invalid_attachments_never_start(app,ext,size,length):
    draft=app.plan(request(app))["draft"]
    with pytest.raises(ValueError):
        app.submit(draft,BytesIO(b"a"),json.dumps([dict(ext=ext,size=size)]),length)
    assert not app.busy() and app.worker is None


def test_offline_demo_all_lanes_and_replay(app):
    assert app.handle("/api/demo",{})["ok"]
    s=finish(app)
    assert s["mode"]=="demo" and len(s["loops"])==4 and not app.home()["jobs"]
    assert sum(l["seconds"] for l in s["loops"])==s["progress"]["seconds"]==1251
    u=s["usage"]
    assert len(u["lanes"])==5 and u["lanes"][0]["tokens"]>0
    for key in ("tokens","reserved_tokens","reserved","usd","reserved_usd"):
        assert sum(l[key] for l in u["lanes"])==pytest.approx(u[key])
    doc=live.offline(app.panel.folder).read_text()
    assert app.secret not in doc and "/api/stop" not in doc
    frames=json.loads(doc.split('id="recording">')[1].split("</script>")[0])
    assert frames[-1]["usage"]["lanes"]==u["lanes"]
    for f in frames:
        assert sum(x["seconds"] for x in f["loops"])==f["progress"]["seconds"]
        if "lanes" in f["usage"]:
            assert sum(x["tokens"] for x in f["usage"]["lanes"])==f["usage"]["tokens"]


def test_http_start_without_files_and_session_guard(app,monkeypatch):
    # Exercise the HTTP handler with byte streams. No listening socket needed in CI.
    install_offline(monkeypatch)
    monkeypatch.setattr(studio,"ThreadingHTTPServer",lambda address,handler:
        SimpleNamespace(server_port=8978,handler=handler))
    server,url=app.server(8978)
    def send(method,path,body=b"",**extra):
        headers={"Host":"127.0.0.1:8978","Origin":url.rstrip("/"),"X-Scout":app.secret,
                 "Content-Type":"application/json","Content-Length":len(body),**extra}
        raw=method+" "+path+" HTTP/1.1\r\n"+"".join(f"{k}: {v}\r\n" for k,v in headers.items())+"\r\n"
        stream=BytesIO(raw.encode()+body)
        result=BytesIO()
        conn=SimpleNamespace(settimeout=lambda t:None,makefile=lambda *a:stream,sendall=result.write)
        server.handler(conn,("127.0.0.1",55555),server)
        head,content=result.getvalue().split(b"\r\n\r\n",1)
        return int(head.split()[1]),content
    assert send("GET","/",Host="invalid")[0]==403
    assert send("POST","/api/demo",b"{}",Origin="https://example.org")[0]==403
    assert send("POST","/api/demo",b"{}",**{"X-Scout":"wrong"})[0]==403
    assert app.secret.encode() in send("GET","/")[1]
    status,plan=send("POST","/api/plan",json.dumps(request(app)).encode())
    assert status==200
    headers={"X-Draft":json.loads(plan)["draft"],"Content-Type":"application/octet-stream","X-Files":"[]"}
    status,body=send("POST","/api/start",**headers)
    assert status==400 and "video-scout configure" in json.loads(body)["error"]
    assert not app.busy()
    monkeypatch.setattr(cli_config,"_active",dict(cli_config._active,gateway="https://fixtures.invalid/v1",model="mock"))
    assert send("POST","/api/start",**headers)[0]==200
    finish(app)
    assert send("POST","/api/start",**headers)[0]==400
    assert json.loads(send("GET","/api/state")[1])["progress"]["seconds"]==65
    assert "各 Loop 贡献与用量" in send("GET","/monitor")[1].decode()
    assert send("GET","/history/../result.xlsx")[0]==404


def test_history_separates_reservations_with_and_without_new_checkpoint(app):
    folder=app.root/"20260102-123000-abcdef"
    folder.mkdir(parents=True)
    progress=dict(count=1,seconds=123)
    scout.dump(folder/"config.json",dict(topic="历史",loops=2))
    cp=dict(tokens=60,progress=progress)
    scout.dump(folder/"checkpoint.json",cp)
    calls=[dict(loop=0,status="done",tokens=10),dict(loop=2,status="done",tokens=20),
           dict(loop=1,status="reserved",tokens=30)]
    scout.dump(folder/"report.json",dict(usage=dict(calls=calls),status=progress,records=[
        dict(loop=2,status="入选",seconds=123),dict(loop=1,status="重复",seconds=123)]))
    old=app.home()["jobs"][0]
    assert old["spent"]==old["reserved"]==30
    assert [r["tokens"] for r in old["lanes"]]==[10,0,20]
    assert [r["seconds"] for r in old["lanes"]]==[0,0,123]
    assert [r["reserved_tokens"] for r in old["lanes"]]==[0,30,0]
    scout.dump(folder/"checkpoint.json",dict(cp,confirmed_tokens=30,reserved_tokens=30,lanes=old["lanes"]))
    scout.dump(folder/"report.json",{})
    assert app.home()["jobs"][0]==old


def test_rejected_input_stops_before_model(app,monkeypatch):
    paths=install_offline(monkeypatch)
    buf=b"URL\ninvalid\n"
    app.submit(app.plan(request(app))["draft"],BytesIO(buf),json.dumps([dict(ext="csv",size=len(buf))]),len(buf))
    app.worker.join(5)
    s=app.panel.snapshot()
    assert s["status"]=="interrupted" and "没有可识别" in s["stop"]
    assert not paths[0].parent.exists() and not app.home()["jobs"] and not s["usage"]["tokens"]
