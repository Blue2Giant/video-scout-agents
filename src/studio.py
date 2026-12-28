"""Local web launcher. Drafts are inert, one-use and never contain API credentials."""
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
import hmac
import hashlib
import json
import math
import re
import secrets
import shutil
import threading
import time

from campaign import Campaign
import capacity
import continuity
import control
import funnel
import cli_config
import history_index
import interim
import import_rows
import live
import recovery


STATIC=Path(__file__).resolve().parents[1]/"static"
BUILD="2.9.0"
def installed_version():
    root=STATIC.parent/"src"
    return tuple((f.name,f.stat().st_mtime_ns) for f in sorted(root.glob("*.py")) if not f.name.startswith("test_"))

LOADED=installed_version()


def current_workbook(folder):
    xlsx=folder/"视频寻源.xlsx"
    report=folder/"report.json"
    return xlsx.is_file() and not xlsx.is_symlink() and (not report.is_file() or xlsx.stat().st_mtime_ns>=report.stat().st_mtime_ns)


PUBLIC=("shared_budget","work_filter","channel_filter","uncapped","topic","platforms","loops","count","total_seconds","min_seconds","max_seconds","max_per_author",
        "facets","languages","vision","token_budget","budget_usd","max_checks","rounds")
LIMITS={"count":(1,1000000),"total_seconds":(0,3600000000000),"min_seconds":(0,2147483647),
        "max_seconds":(0,2147483647),"loops":(1,10),"max_per_author":(0,1000000),
        "token_budget":(1,10**12),"budget_usd":(0.000001,10**7),"max_checks":(1,1000000),
        "rounds":(1,1000000)}
RESUME_FIELDS={"count","total_seconds","token_budget","budget_usd","max_checks","rounds"}


def string(value,limit=800):
    if not isinstance(value,str) or len(value)>limit or "\x00" in value:
        raise ValueError("请检查文字长度和格式")
    value.encode("utf-8")
    return value.strip()


def description(value):
    text=string(value)
    if not text:raise ValueError("请描述你要找的视频")
    if re.search(r"docs\.google\.com/spreadsheets|https?://",text,re.I):
        raise ValueError("请把历史表链接放在「已有结果」中，需求框只填文字")
    return text


def strings(values,limit=40):
    if not isinstance(values,list) or len(values)>32:
        raise ValueError("请检查选项列表")
    return [string(v,limit) for v in values if v]


def arguments(body,token_env):
    """Use the same CLI validators. No shell, user flags, file paths or gateway settings."""
    args=["--no-dashboard","--no-open"]
    resume=string(body.get("resume",""),32)
    if resume:
        if not history_index.RUN.fullmatch(resume):raise ValueError("请选定要恢复的任务")
        args+=["--resume",resume]
    else:
        topic=description(body.get("topic",""))
        scope=description(body.get("scope",""))
        base=string(body.get("base",""),32)
        if base:args+=["--continue-from="+base]
        args+=["--scope="+scope,"--vision="+string(body.get("vision","strict"),16)]
        for key,flag in (("platforms","platform"),("facets","facet"),("languages","language"),("exclude","exclude")):
            for v in strings(body.get(key,[])):
                args.append("--"+flag+"="+v)
    for name in ("uncapped","work_filter","channel_filter","resume_campaign","retry_unknown"):
        if type(body.get(name,False)) is not bool:raise ValueError("请确认排重与计费选项")
        if not body.get(name):continue
        if name in ("retry_unknown","resume_campaign") and not resume:raise ValueError("请先选择要恢复的任务")
        if name=="resume_campaign" or (resume and name=="uncapped"):continue
        args.append("--"+name.replace("_","-"))
    for k,(lower,upper) in LIMITS.items():
        if k=="budget_usd" and cli_config.is_plan():
            if body.get(k) not in (None,"",0):raise ValueError("Codex 企业额度不使用美元预算。请设置 Token 目标和应用额度。")
            continue
        if body.get("uncapped") and k in ("token_budget","budget_usd"):continue
        if resume and k not in RESUME_FIELDS:continue
        value=body.get(k)
        if value in ("",None):
            if k in ("max_checks","rounds"):continue
            if resume:continue
            if k=="budget_usd":value=.5
            elif k=="token_budget":value=100000
            else:raise ValueError("请检查目标条数、时长和并行分支")
        if type(value) not in (int,float) or not math.isfinite(value) or not lower<=value<=upper:
            raise ValueError("请检查目标数值、分支数与预算范围")
        if k!="budget_usd" and not isinstance(value,int):raise ValueError("时长秒数、数量和 Token 上限需要整数")
        args.append("--"+k.replace("_","-")+"="+str(value))
    for url in strings(body.get("sheets",[]),4096):
        import_rows._source(url)
        args.append("--existing="+url)
    if token_env:args.append("--google-token-env="+token_env)
    if not resume:args+=["--",topic]
    return args


def attachments(stream,header,length,directory):
    # A concatenation of user-selected files, each identified only by extension and size.
    descriptors=json.loads(header)
    if not isinstance(descriptors,list) or len(descriptors)>16:raise ValueError("一次最多导入 16 个文件")
    files=[]
    left=length
    for i,part in enumerate(descriptors):
        if not isinstance(part,dict):raise ValueError("请重新选择文件")
        ext,size=part.get("ext"),part.get("size")
        if ext not in ("csv","tsv","xlsx") or type(size)!=int or not 0<size<=min(import_rows.MAX_FILE,left):
            raise ValueError("请使用非空 CSV、TSV 或 XLSX，单个文件最大 256 MiB")
        path=Path(directory)/f"table-{i}.{ext}"
        with path.open("xb") as out:
            todo=size
            while todo:
                data=stream.read(min(todo,1024*1024))
                if not data:raise ValueError("文件读取中断")
                out.write(data)
                todo-=len(data)
        left-=size
        files.append(str(path))
    if left:raise ValueError("文件长度不一致，请重新选择")
    return files


def history_usage(folder,cp,loops):
    """Use the bounded checkpoint. Recover older small runs only when their receipts reconcile."""
    if "confirmed_tokens" in cp:
        result=dict(spent=cp["confirmed_tokens"],reserved=cp["reserved_tokens"])
        lanes=[{k:r[k] for k in ("loop","seconds","tokens","reserved_tokens")} for r in cp.get("lanes",[])]
        if (lanes and [r["loop"] for r in lanes]==list(range(loops+1)) and
            sum(r["tokens"] for r in lanes)==result["spent"] and
            sum(r["reserved_tokens"] for r in lanes)==result["reserved"] and
            sum(r["seconds"] for r in lanes)==cp["progress"]["seconds"]):
            result["lanes"]=lanes
        return result
    path=folder/"report.json"
    if not path.is_file() or path.stat().st_size>2*1024**2:return {}
    report=json.loads(path.read_text())
    if any(report["status"][k]!=cp["progress"][k] for k in ("count","seconds")):return {}
    calls=report["usage"]["calls"]
    lanes=[dict(loop=i,seconds=0,tokens=0,reserved_tokens=0) for i in range(loops+1)]
    if sum(row["tokens"] for row in calls)!=cp["tokens"]:return {}
    spent=sum(r["tokens"] for r in calls if r["status"]!="reserved")
    result=dict(spent=spent,reserved=cp["tokens"]-spent)
    for call in calls:
        lane=call.get("loop")
        if lane is None or not 0<=lane<=loops:return result
        key="reserved_tokens" if call["status"]=="reserved" else "tokens"
        lanes[lane][key]+=call["tokens"]
    for row in report["records"]:
        if row["status"]=="入选":
            lane=row.get("loop")
            if lane is None or not 1<=lane<=loops:return result
            lanes[lane]["seconds"]+=row["seconds"]
    if sum(l["seconds"] for l in lanes)==cp["progress"]["seconds"]:result["lanes"]=lanes
    return result


class Studio:
    def __init__(self,engine,opts):
        self.engine=engine
        self.root=engine.ROOT/"runs"
        self.token_env=opts.get("google_token_env")
        self.lock=threading.RLock()
        self.secret=secrets.token_urlsafe(32)
        self.panel=self.worker=None
        self.stop=threading.Event()
        self.drafts={}
        self.starting=False
        self.closing=False
        self.campaign=self.last_index=None
        self.index_lock=threading.Lock()
        self.index_key=secrets.token_bytes(32)

    def import_id(self,paths):
        # A receipt binds file order, format and bytes. No paths or cell data in the draft.
        digest=hmac.new(self.index_key,digestmod="sha256")
        for raw in paths:
            path=Path(raw)
            digest.update(path.suffix.encode("ascii")+b"\x00")
            with path.open("rb") as stream:
                digest.update(hashlib.file_digest(stream,"sha256").digest())
        return digest.hexdigest()

    def busy(self):
        return self.starting or bool(self.worker and self.worker.is_alive())

    def running(self):
        with self.lock:
            if self.worker and self.worker.is_alive() and self.panel:
                return dict(self.panel.snapshot(),launch=self.panel.launch,pausing=self.stop.is_set())
        return control.current(self.root)

    def task_state(self,job):
        if not history_index.RUN.fullmatch(job):raise ValueError("任务编号无效")
        live_state=self.running()
        if live_state and live_state["job"]==job:return live_state
        import archived
        state=archived.snapshot(self.root,job)
        state["other_active"]=bool(live_state)
        return state

    def home(self):
        profile=cli_config.settings()
        current=self.running()
        jobs=[]
        sessions=list(history_index.sessions(self.root))
        for job,c in sessions:
            folder=self.root/job
            safe={k:c[k] for k in PUBLIC if k in c}
            if c.get("provider")==cli_config.PLAN:safe["provider"]=cli_config.PLAN
            safe.setdefault("loops",1)
            tail,inferred=recovery.campaign_tail(job,c,sessions)
            safe.update(stop="",unknown=0,pending=0,inflight=0,indexed=0,has_history=False,
                        needs_history=False,remaining_topics=tail,inferred=inferred)
            try:
                cp=json.loads((folder/"checkpoint.json").read_text())
                progress=cp["progress"]
                safe.update(collected=progress["seconds"],won=progress["count"],
                            checked=cp.get("checked",0),turn=cp.get("round",0),
                            pending=cp.get("pending",0),stop=cp.get("stop",""))
                safe.update(history_usage(folder,cp,safe["loops"]))
            except (ValueError,KeyError,OSError,TypeError,AttributeError):
                # Before checkpoint.json was introduced, completed runs only
                # stored their final totals in the workbook source report.
                try:
                    import archived
                    report=archived._document(folder/"report.json")
                    progress=report["status"]
                    safe.update(collected=progress["seconds"],won=progress["count"],
                                turn=report.get("rounds",0),stop=report.get("stop",""))
                    usage=report.get("usage",{}).get("confirmed",{})
                    if usage.get("tokens") is not None:
                        safe.update(spent=usage["tokens"],reserved=usage.get("reserved_tokens",0))
                except (KeyError,TypeError,AttributeError):pass
            jobs.append(dict(id=job,resumable=False,
                             errors=(folder/"errors.jsonl").is_file(),xlsx=current_workbook(folder),**interim.available(folder),**safe))
        states=recovery.details(self.root,[(job,c,row) for (job,c),row in zip(sessions,jobs)])
        for row in jobs:
            job=row["id"]
            if job in states:
                row.update(states[job])
                row["resumable"]=(self.root/job/"config.json").is_file()
            if current and job==current["job"]:
                row.update(lifecycle="pausing" if current["pausing"] else "running",
                           launch=current["launch"],unknown=0,stop="",xlsx=False)
            else:
                import archived
                met=row.get("won",-1)>=row.get("count",1) and row.get("collected",-1)>=row.get("total_seconds",0)
                row["lifecycle"]=archived.lifecycle(row.get("stop",""),met,bool(row.get("unknown"))) if row["resumable"] else "archived"
        return dict(build=BUILD,last_index=self.last_index,campaign=self.campaign is not None,provider=profile["provider"],model=profile["model"],jobs=jobs,
                    plan_account=cli_config.plan_account() if cli_config.is_plan() else "",
                    active=self.busy() or bool(current),monitor=bool(current or self.panel),
                    active_job=current["job"] if current else "",private_sheets=bool(self.token_env))

    def index(self,stream,header,length):
        if not self.index_lock.acquire(False):raise ValueError("已有清单正在预检")
        try:
            with TemporaryDirectory(prefix="scout-index-") as tmp:
                files=attachments(stream,header,length,tmp)
                if not files:raise ValueError("请选择清单")
                result=history_index.preflight(self.root,dict(existing=files))
                result["import_id"]=self.import_id(files)
                self.last_index=result
                return result
        finally:self.index_lock.release()

    def revision(self,job,mark):
        return hmac.new(self.index_key,repr((job,mark)).encode(),"sha256").hexdigest()

    def continuity(self,job):
        job=string(job,32)
        if not history_index.RUN.fullmatch(job):raise ValueError("请选定要恢复的任务")
        before=self.resume_mark(job)
        _,saved=history_index.resolve(self.root,job)
        if not (self.root/job/"config.json").is_file():raise ValueError("未保存可恢复的任务配置")
        result=continuity.inspect(self.root,job,saved)
        if before!=self.resume_mark(job):raise ValueError("原断点已有更新，请重新打开")
        return dict(result,revision=self.revision(job,before))

    def plan(self,body):
        cfg=self.engine.parse(arguments(body,self.token_env),form=True)
        if cfg.get("resume"):
            job=cfg["resume"]
            snap=recovery.details(self.root,[(job,cfg,None)]).get(job)
            if not snap:raise ValueError("未找到可用的 SQLite 断点，请检查原任务目录与记忆库")
            if snap.get("unknown") and not cfg.get("retry_unknown"):
                raise ValueError("存在回执未知的请求，核对费用并确认允许重发后才可续跑")
            if cfg.get("retry_unknown") and not snap.get("unknown"):
                raise ValueError("当前没有待重发的请求，请重新打开断点")
            if body.get("resume_campaign"):
                sessions=list(history_index.sessions(self.root))
                tail,_=recovery.campaign_tail(job,dict(sessions)[job],sessions)
                if not tail:raise ValueError("没有可接续的分类，请选择最近启动的分类断点")
                cfg.update(campaign=True,topics=[cfg["topic"],*tail])
            cfg["_resume_mark"]=self.resume_mark(job)
            if "revision" in body and body["revision"]!=self.revision(job,cfg["_resume_mark"]):
                raise ValueError("原断点已有更新，请返回首页重新核对")
        if body.get("topics"):
            topics=[description(t) for t in strings(body["topics"],100)]
            if (cfg.get("resume") or len(set(topics))!=len(topics) or not 2<=len(topics)<=16
                    or topics[0]!=cfg["topic"] or any(t.startswith("-") for t in topics)):
                raise ValueError("请填写 2 到 16 个不重复的分类")
            cfg["topics"]=topics
            cfg["campaign"]=True
        if "uncapped" in body and bool(cfg.get("uncapped"))!=body["uncapped"]:
            if cli_config.is_plan():raise ValueError("请核对 Token 目标和额度设置。")
            raise ValueError("请核对计费模式。设置上限时需同时填写 Token 与美元金额。")
        if "shared_budget" in body:
            if type(body["shared_budget"]) is not bool:raise ValueError("请确认预算范围")
            cfg["shared_budget"]=body["shared_budget"]
        receipt=body.get("import_id","")
        if not isinstance(receipt,str) or (receipt and not re.fullmatch("[a-f0-9]{64}",receipt)):
            raise ValueError("请重新预检本地清单")
        if type(body.get("allow_missing",False)) is not bool:raise ValueError("请确认是否略过历史清单")
        already=bool(cfg.get("resume") and snap.get("has_history"))
        required=not already and not cfg.get("continue_from") and (
            cfg.get("work_filter") or cfg.get("channel_filter") or
            (recovery.needs_history(cfg.get("scope")) and not body.get("allow_missing")))
        if required:cfg["_require_table"]=True
        if receipt:cfg["_import_id"]=receipt
        draft=secrets.token_urlsafe(24)
        now=time.monotonic()
        with self.lock:
            self.drafts={k:v for k,v in self.drafts.items() if now-v[0]<1800}
            while len(self.drafts)>=32:self.drafts.pop(next(iter(self.drafts)))
            self.drafts[draft]=(now,cfg)
        fields={k:cfg.get(k) for k in PUBLIC}
        return dict(draft=draft,fields=fields,channels=cfg["channels"],topics=cfg.get("topics",[]),
                    forecast=capacity.forecast(cfg) if not cfg.get("resume") else None)

    def resume_mark(self,job):
        # A confirmation is only valid for the saved configuration/receipts
        # the user saw, never for a later interruption of the same job.
        def mark(path):
            try:stat=path.stat()
            except FileNotFoundError:return None
            if path.name.endswith("-wal") and not stat.st_size:return None
            return (stat.st_mtime_ns,stat.st_size)
        return tuple(mark(p) for p in (self.root/job/"config.json",self.root/job/"checkpoint.json",
                                      self.root/job/"trace.jsonl",self.root/"memory.sqlite3",
                                      self.root/"memory.sqlite3-wal"))

    def submit(self,draft=None,stream=None,header="[]",length=0,*,demo=False,http=False):
        if installed_version()!=LOADED:
            raise ValueError("程序已升级，当前窗口仍是旧版本。请重启 video-scout 后重新确认任务。")
        with self.lock:
            if self.closing or self.busy() or control.current(self.root):raise ValueError("已有任务在运行，请返回实时监控")
            if demo:
                cfg=self.engine.parse(["--demo","--loops","4","--no-dashboard"],form=True)
            else:
                entry=self.drafts.pop(draft,None)
                if not entry or time.monotonic()-entry[0]>=1800:raise ValueError("计划已使用或过期，请重新确认需求")
                cfg=entry[1]
            self.starting=True
        tmp=None
        try:
            if not demo:
                tmp=TemporaryDirectory(prefix="scout-tables-")
                files=attachments(stream,header,length,tmp.name)
                receipt=cfg.pop("_import_id","")
                if receipt and (not files or not hmac.compare_digest(receipt,self.import_id(files))):
                    raise ValueError("上传清单已变化或丢失，请重新选择文件并完成预检")
                if http and files and not receipt:raise ValueError("请在新版窗口中先预检本地文件")
                cfg["existing"]+=files
                if cfg.pop("_require_table",False) and not cfg["existing"]:
                    raise ValueError("任务要求按清单排重，但未收到清单。请先导入表格")
            topics=cfg.pop("topics",[])
            if cfg.get("resume"):
                job=cfg["resume"]
                if cfg.pop("_resume_mark")!=self.resume_mark(job):
                    raise ValueError("原断点已有更新，请刷新后重新确认")
                if topics:
                    sessions=list(history_index.sessions(self.root))
                    if topics[1:]!=recovery.campaign_tail(job,dict(sessions)[job],sessions)[0]:
                        raise ValueError("后续分类已变化，请重新选择断点")
            group=Campaign(topics,cfg) if topics else None
            panel,options=self.engine.prepare(cfg)
            if group:
                cfg.setdefault("campaign_id",panel.folder.name)
                cfg.setdefault("campaign_topics",topics)
            with self.lock:
                if self.closing:raise ValueError("本机服务正在退出")
                self.panel=panel
                self.campaign=group
                if group:group.start(0,panel)
                self.stop=threading.Event()
                args=(panel,cfg,options,tmp,self.stop)
                self.worker=threading.Thread(target=self._batch if group else self._run,
                    args=(*args,topics,group) if group else args,name="scout-worker")
                self.worker.start()
                tmp=None
            return dict(ok=True,job=panel.folder.name)
        finally:
            if tmp:tmp.cleanup()
            with self.lock:self.starting=False

    def _batch(self,panel,cfg,options,tmp,stop,topics,group):
        # Serialize writers. Each next task inherits the original ID and work
        # indexes, plus the previous category's committed videos, not its hours.
        try:
            for i,topic in enumerate(topics):
                if i:
                    if stop.is_set():break
                    cfg=dict(cfg,topic=topic,existing=[],continue_from=[panel.folder.name],
                             resume=None,retry_unknown=False)
                    cfg.pop("memory_channels",None)
                    panel,options=self.engine.prepare(cfg)
                    with self.lock:self.panel=panel
                    group.start(i,panel)
                self._run(panel,cfg,options,tmp if not i else None,stop)
                state=panel.snapshot()
                if stop.is_set() or state["status"]=="interrupted":break
                if cfg.get("shared_budget") and not cfg.get("uncapped") and i+1<len(topics):
                    # Each category has its own ledger. Pass only the unspent
                    # part of this run's allowance to the next one, once.
                    usage=state["usage"]
                    tokens=cfg["token_budget"]-usage["tokens"]-usage["reserved_tokens"]
                    usd=round(cfg["budget_usd"]-usage["usd"]-usage["reserved_usd"],10)
                    if tokens<=0 or (cfg.get("provider")!=cli_config.PLAN and usd<=0) or ("预算" in state.get("stop","") and
                            ("Token" in state["stop"] or "美元" in state["stop"])):
                        group.budget_stop=True
                        break
                    cfg=dict(cfg,token_budget=tokens,budget_usd=usd)
                if state["usage"]["reserved"]:
                    job=panel.folder.name
                    info=recovery.details(self.root,[(job,cfg,None)]).get(job)
                    if not info or info["unknown"]:break
        finally:group.finish(stop.is_set())

    def _run(self,panel,cfg,options,tmp,stop):
        def observe(event):
            if tmp and event.get("event")=="history_index" and event.get("status")=="ready":
                tmp.cleanup()
            panel.apply(event)
        try:
            with control.publish(panel,stop):
                self.engine.run_job(cfg,panel,options,stop=stop,observer=observe)
        except Exception as exc:
            state=panel.snapshot()
            if state["status"]=="interrupted" and state["stop"]:
                print("任务已暂停",state["stop"],flush=True)
                return
            msg="任务中断，请检查网关、模型配置或终端提示。"
            if isinstance(exc,import_rows.InputError):msg=str(exc)
            elif isinstance(exc,(RuntimeError,ValueError)) and str(exc).startswith(
                    ("已有任务","模型配置未完成","API Key 缺失","找不到该任务","模型请求失败","断点","计划断点")):
                msg=str(exc)
            elif panel.snapshot()["status"]=="exporting":msg="导出未完成，已核验进度保存在本机任务目录。"
            print("任务未完成",type(exc).__name__,msg,flush=True)
            panel.apply(dict(at=datetime.now().astimezone().isoformat(),event="interrupted",stop=msg))
        finally:
            if tmp:tmp.cleanup()

    def cancel(self,job,launch=None):
        with self.lock:
            if not self.busy():
                return control.request(self.root,job,launch)
            if not self.panel or self.panel.folder.name!=job or (launch is not None and launch!=self.panel.launch):
                raise ValueError("任务已结束或发生变化，请刷新")
            self.stop.set()
        return {"ok":True}

    def handle(self,path,body):
        if path=="/api/interpret":
            from intent import parse_intent
            return parse_intent(description(body.get("text")))
        if path=="/api/continuity":return self.continuity(body.get("resume"))
        if path=="/api/plan":
            if body.get("resume") and not body.get("revision"):
                raise ValueError("请重新打开断点并核对已保存结果")
            return self.plan(body)
        if path=="/api/demo":return self.submit(demo=True)
        if path=="/api/stop":return self.cancel(body.get("job"),body.get("launch"))
        raise ValueError("未知操作")

    def server(self,port):
        app=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def setup(self):
                super().setup()
                self.connection.settimeout(45)

            def allowed(self,write=False):
                if self.headers.get("Host")!=address:return False
                if self.headers.get("Sec-Fetch-Site") not in (None,"none","same-origin"):return False
                if write:
                    return (self.headers.get("Origin")=="http://"+address and
                            hmac.compare_digest(self.headers.get("X-Scout","").encode(),app.secret.encode()))
                return True

            def headers_for(self,mime,size,status=200):
                self.send_response(status)
                self.send_header("Content-Type",mime)
                self.send_header("Content-Length",str(size))
                self.send_header("Cache-Control","no-store")
                self.send_header("Referrer-Policy","no-referrer")
                self.send_header("Cross-Origin-Resource-Policy","same-origin")
                self.send_header("X-Content-Type-Options","nosniff")
                self.send_header("Content-Security-Policy","default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
                if "spreadsheetml" in mime:self.send_header("Content-Disposition",'attachment; filename="video-scout.xlsx"')
                if "ndjson" in mime:self.send_header("Content-Disposition",'attachment; filename="errors.jsonl"')
                self.end_headers()

            def send(self,value,status=200):
                html=isinstance(value,bytes)
                body=value if html else json.dumps(value,ensure_ascii=False,allow_nan=False).encode()
                self.headers_for(("text/html" if html else "application/json")+"; charset=utf-8",len(body),status)
                try:self.wfile.write(body)
                except (BrokenPipeError,ConnectionResetError):pass

            def result(self,folder,errors=False):
                path=folder/("errors.jsonl" if errors else "视频寻源.xlsx")
                if not errors and not current_workbook(folder):return self.send_error(404)
                if folder.is_symlink() or path.is_symlink() or not path.is_file():return self.send_error(404)
                with path.open("rb") as f:
                    self.headers_for("application/x-ndjson" if errors else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",path.stat().st_size)
                    try:shutil.copyfileobj(f,self.wfile)
                    except (BrokenPipeError,ConnectionResetError):pass

            def do_GET(self):
                if not self.allowed():return self.send_error(403)
                panel=app.panel
                if self.path=="/api/home":return self.send(app.home())
                if self.path=="/api/activity":
                    active=app.running()
                    return self.send(dict(job=active["job"] if active else "",launch=active["launch"] if active else ""))
                group=app.campaign
                if self.path=="/api/campaign" and group:
                    state=group.snapshot()
                    if panel and state["active"]==panel.folder.name:
                        state.update(launch=panel.launch,pausing=app.stop.is_set())
                    return self.send(state)
                if self.path in ("/api/state","/api/growth"):
                    state=app.running()
                    if not state and panel:state=panel.snapshot()
                    if not state:return self.send({"error":"当前没有实时任务"},404)
                    if self.path=="/api/state":return self.send(state)
                    folder=panel.folder if panel and panel.folder.name==state["job"] else app.root/state["job"]
                    return self.growth(folder,state)
                key=re.fullmatch(r"/api/archive/(\d{8}-\d{6}-[0-9a-f]{6})(/growth)?",self.path)
                if key:
                    try:state=app.task_state(key[1])
                    except ValueError as exc:return self.send({"error":str(exc)},404)
                    if key[2]:return self.growth(app.root/key[1],state)
                    return self.send(state)
                download=re.fullmatch(r"/history/(\d{8}-\d{6}-[0-9a-f]{6})\.(csv|stage\.xlsx)",self.path)
                if download:
                    job,ext=download.groups()
                    return interim.serve(self,app.root/job,"csv" if ext=="csv" else "stage")
                if self.path=="/result.xlsx" and panel and panel.snapshot()["xlsx"]:
                    return self.result(panel.folder)
                if self.path.startswith("/history/") and self.path.endswith(".errors.jsonl"):
                    job=self.path[9:-len(".errors.jsonl")]
                    if history_index.RUN.fullmatch(job) and not (app.busy() and panel and job==panel.folder.name):
                        return self.result(app.root/job,errors=True)
                if self.path.startswith("/history/") and self.path.endswith(".xlsx"):
                    job=self.path[9:-5]
                    if history_index.RUN.fullmatch(job) and not (app.busy() and panel and job==panel.folder.name):
                        return self.result(app.root/job)
                if self.path=="/flow":return self.send((STATIC/"flow.html").read_bytes())
                view=re.fullmatch(r"/history/(\d{8}-\d{6}-[0-9a-f]{6})",self.path)
                if view:
                    path=app.root/view[1]
                    if path.is_symlink() or not path.is_dir():return self.send_error(404)
                    name="dashboard.html"
                elif self.path=="/monitor" and (panel or app.running()):name="dashboard.html"
                elif self.path=="/campaign" and group:name="campaign.html"
                elif self.path in ("/","/monitor"):name="studio.html"
                else:return self.send_error(404)
                doc=(STATIC/name).read_text()
                tag='<meta name="scout-session" content="'+app.secret+'">'
                return self.send(doc.replace("<head>","<head>"+tag,1).encode())

            def growth(self,folder,state):
                points=funnel.growth(folder,state["vision"],state["round"])
                return self.send(dict(job=state["job"],points=points))

            def do_POST(self):
                if not self.allowed(True):return self.send({"error":"请从本机窗口重新打开"},403)
                try:
                    size=int(self.headers.get("Content-Length","-1"))
                    if self.headers.get("Transfer-Encoding") or size<0:raise ValueError("请求长度无效")
                    if self.path in ("/api/start","/api/index"):
                        if size>512*1024**2 or self.headers.get_content_type()!="application/octet-stream":
                            raise ValueError("每次导入文件合计最多 512 MiB")
                        args=(self.rfile,self.headers.get("X-Files","[]"),size)
                        if self.path=="/api/index":value=app.index(*args)
                        else:
                            try:cli_config.require_access()
                            except RuntimeError as exc:raise ValueError(str(exc)) from None
                            value=app.submit(self.headers.get("X-Draft",""),*args,http=True)
                    else:
                        if size>65536 or self.headers.get_content_type()!="application/json":
                            raise ValueError("请精简输入内容")
                        payload=json.loads(self.rfile.read(size).decode("utf8"))
                        if not isinstance(payload,dict):raise ValueError("请求数据格式有误")
                        if self.path=="/api/stop" and not payload.get("launch"):
                            raise ValueError("请刷新页面并重新核对要暂停的任务")
                        value=app.handle(self.path,payload)
                    self.send(value)
                except (UnicodeError,json.JSONDecodeError,OverflowError,RecursionError,TypeError,KeyError):
                    self.send({"error":"输入格式无效，请检查后重试"},400)
                except ValueError as exc:self.send({"error":str(exc)[:300]},400)
                except Exception as exc:
                    print("窗口操作失败",type(exc).__name__,flush=True)
                    self.send({"error":"无法完成操作，请检查本机安装或终端提示"},500)

        try:server=ThreadingHTTPServer(("127.0.0.1",port),Handler)
        except OSError as exc:raise RuntimeError("无法启动窗口，请尝试 video-scout ui --port 0") from exc
        address=f"127.0.0.1:{server.server_port}"
        return server,"http://"+address+"/"


def launch(engine,opts):
    app=Studio(engine,opts)
    server,url=app.server(opts["port"])
    print("视频寻源窗口",url,"· 本机服务保持运行，按 Ctrl+C 停止并退出。",flush=True)
    try:
        if not opts.get("no_open"):live.open_page(url)
        server.serve_forever(poll_interval=.25)
    except KeyboardInterrupt:pass
    finally:
        with app.lock:
            app.closing=True
            app.stop.set()
        server.server_close()
        if app.worker and app.worker.is_alive():
            print("正在等待已发出的请求结算并保存断点…",flush=True)
            app.worker.join()
    return 0
