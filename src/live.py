"""Read-only loopback dashboard and replay. Only project public event fields."""
from copy import deepcopy
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import json, secrets, threading, time, webbrowser
from meter import LIMITS, attributable, is_uncapped
from standalone import public_stage_workers
import funnel

ROOT=Path(__file__).resolve().parents[1]
NAMES=dict(export="阶段导出",planner="规划",reviewer="元数据初审",auditor="画面复审",arbitrator="重复仲裁")
MAX_QUERIES=60
MAX_FRAMES=480


def open_page(url):
    try:webbrowser.open(url)
    except (OSError,webbrowser.Error):pass


def _public_counts(data):
    return {k:v for k,v in data.items() if isinstance(k,str) and isinstance(v,(float,int))}


def _usage(data):
    usage={k:data[k] for k in ("tokens","usd","reserved","reserved_tokens","reserved_usd","token_budget","budget_usd")
           if k in data}
    usage["uncapped"]=is_uncapped(data)
    usage["roles"]=[{k:r[k] for k in ("role","calls","input","output","cached","write","tokens","usd") if k in r}
                    for r in data.get("roles",[]) if r.get("role") in LIMITS]
    if "lanes" in data and attributable(data):
        keys=("loop","tokens","usd","reserved_tokens","reserved_usd","reserved","calls")
        usage["lanes"]=[{k:r[k] for k in keys if k in r and isinstance(r[k],(int,float))}
                        for r in data["lanes"] if isinstance(r.get("loop"),int)]
    return usage


class Panel:
    def __init__(self,cfg,folder):
        self.cfg,self.folder=cfg,folder
        self.launch=secrets.token_hex(16)
        self.lock=threading.RLock()
        self.server=None
        self.arrived=time.monotonic()
        self.last_at=None
        self.runtime=0.
        self.busy={k:0. for k in cfg["channels"]}
        self.scheduled={}
        self.searches={}
        self.data=dict(job=folder.name,topic=cfg["topic"],vision=cfg.get("vision","strict"),
            model=cfg.get("model","unconfigured"),provider=cfg.get("provider","custom"),
            mode="demo" if cfg.get("demo") else "live",status="starting",stop="",revision=0,
            round=0,rounds=cfg["rounds"],elapsed=0,goal=dict(count=cfg["count"],total_seconds=cfg.get("total_seconds",0)),
            limits=dict(platforms=list(cfg.get("platforms",[])),min_seconds=cfg.get("min_seconds",0),
                        max_seconds=cfg.get("max_seconds",0),max_checks=cfg.get("max_checks",0),
                        max_per_author=cfg.get("max_per_author",0),
                        regulated=bool(cfg.get("bulk") or cfg.get("queue_high"))),
            progress=dict(count=0,seconds=0,checked=0,pending=0,duplicates=0,
                          resumed=bool(cfg.get("resume")),restoring=bool(cfg.get("resume")),
                          previous_seconds=0,previous_count=0),
            recent_win={},
            queue={},diversity={},queries=[],query_count=0,history={},
            planner=dict(status="idle",focus="",action="",reason="",chars=0),
            loops=[dict(loop=i+1,focus="",stage="idle",detail="等待规划",queries=[],raw=0,fresh=0,checked=0,won=0,
                        seconds=0,added_seconds=0)
                   for i in range(cfg.get("loops",1))],
            tools=[dict(name=k,active=0,limit=1,waiting=0,loop=0,q="",page=0) for k in cfg["channels"]],
            usage=dict(tokens=0,usd=0,reserved=0,reserved_tokens=0,reserved_usd=0,roles=[],uncapped=is_uncapped(cfg),
                       token_budget=cfg.get("token_budget",0),budget_usd=cfg.get("budget_usd",0)),
            events=[],xlsx=False,retries=0,last_retry="",isolated=0,last_error="")
        if cfg.get("campaign"):self.data["campaign"]=True

    def status(self,value):
        with self.lock:
            self.data.update(status=value,xlsx=value=="finished" and (self.folder/"视频寻源.xlsx").is_file())
            self.data["revision"]+=1

    def partial_ready(self):
        with self.lock:
            self.data.update(xlsx=(self.folder/"视频寻源.xlsx").is_file())
            self.data["revision"]+=1

    def apply(self,item):
        with self.lock:self._apply(item)

    def _tick(self,e):
        # Integrate tool occupancy from actual transitions, never from poll frequency.
        # A crash with no final event must not charge the offline gap to a tool.
        stamp=datetime.fromisoformat(e["at"]).timestamp()
        if self.last_at is not None and self.data["status"]=="running" and e["event"] not in ("start","resume"):
            stamp=max(self.last_at,stamp)
            delta=stamp-self.last_at
            self.runtime+=delta
            for tool in self.data["tools"]:
                if tool["active"]:self.busy[tool["name"]]+=delta
        self.last_at=stamp
        self.arrived=time.monotonic()
        self.data["revision"]+=1

    def _close_tools(self):
        for tool in self.data["tools"]:
            tool.update(active=0,waiting=0,loop=0,q="",page=0)
        for query in self.searches.values():
            if query["status"]=="检索中":query["status"]="无回执"
        self.searches.clear()

    def _query(self,src,lane,fields):
        s=self.data
        plan=self.scheduled.get((lane,src),{})
        row=dict(source=src,loop=lane,round=s["round"],q=fields.get("q") or plan.get("q",""),
                 page=fields.get("page") or plan.get("page",1),strategy=fields.get("strategy") or plan.get("strategy",""),
                 status="检索中")
        s["queries"].append(row)
        s["queries"]=s["queries"][-MAX_QUERIES:]
        s["query_count"]+=1
        self.searches[(src,lane)]=row
        return row

    def _ledger(self,e):
        s=self.data
        g=s["progress"]
        if g["restoring"] and "seconds" in e.get("progress",{}):
            g.update(restoring=False,previous_seconds=g["seconds"],previous_count=g["count"])
        s["progress"]["duplicates"]=e.get("duplicates",s["progress"]["duplicates"])
        if e.get("existing_duplicates") or e.get("history_rejected") or s["history"]:
            h=s["history"]
            h["retrieval"]=e.get("existing_duplicates",h.get("retrieval",0))
            h["gate"]=e.get("history_rejected",h.get("gate",0))
        for prior in e.get("prior",[]):
            if 0<prior["loop"]<=len(s["loops"]):
                lane=s["loops"][prior["loop"]-1]
                # A query's originating lane can differ from the accepting worker.
                # Older restarts with no lane duration must not invent a split.
                if "seconds" not in prior and prior.get("won",0)!=lane["won"]:
                    lane["seconds"]=None if prior.get("won",0) else 0
                lane.update({k:prior[k] for k in ("raw","fresh","checked","won","seconds") if k in prior})
        if g["resumed"] and not e.get("prior") and sum(r["seconds"] or 0 for r in s["loops"])!=g["seconds"]:
            for lane in s["loops"]:lane["seconds"]=None
        if e.get("queries"):
            s["queries"]=[]
            for q in e["queries"][-MAX_QUERIES:]:
                entry={k:q[k] for k in ("round","loop","source","strategy","q","page","fresh","checked","won","seconds") if k in q}
                entry.update(status="检索失败" if str(q.get("note","")).startswith("渠道失败") else "已返回",
                             raw=q.get("rows",0),probe=q.get("id",q.get("probe")))
                if "valid" in q:entry["duplicates"]=max(0,q["valid"]-q.get("fresh",0))
                s["queries"].append(entry)
            s["query_count"]=max(s["query_count"],e.get("query_count",0),len(s["queries"]))

    def _tool(self,e,lane):
        src=e["source"]
        tool=next((t for t in self.data["tools"] if t["name"]==src),None)
        if not tool:return ""
        tool.update(active=e["active"],waiting=e.get("waiting",0))
        if tool["active"] and not e.get("finished"):
            q=self._query(src,lane,e)
            tool.update(loop=lane,q=q["q"],page=q["page"])
            return f'{src} 检索 {q["q"]} · P{q["page"]}'
        q=self.searches.pop((src,lane),None)
        if q and q["status"]=="检索中":q["status"]="无回执"
        remaining=next((r for (source,_),r in self.searches.items() if source==src),None)
        if remaining:
            tool.update(loop=remaining["loop"],q=remaining["q"],page=remaining["page"])
        else:
            tool.update(loop=0,q="",page=0)
        return ""

    def _retrieval(self,e,lane,row):
        s=self.data
        s["progress"]["duplicates"]+=e.get("duplicates",0)
        if e.get("existing_duplicates"):
            h=s["history"]
            h["retrieval"]=h.get("retrieval",0)+e["existing_duplicates"]
        if row:
            row["fresh"]+=e.get("unique",0)
            row["raw"]+=e.get("raw",0)
        channels=e.get("channels",[])
        for c in channels:
            src=c["source"]
            q=self.searches.pop((src,lane),None)
            if q is None:
                q=self._query(src,lane,dict(q=e.get("q") or c.get("q"),page=e.get("page") or e.get("pages",{}).get(src),
                                            strategy=e.get("strategy")))
                self.searches.pop((src,lane),None)
            failed=str(c.get("note","")).startswith("渠道失败")
            q.update(status="检索失败" if failed else "已返回",raw=c.get("rows",e.get("raw",0)))
            if e.get("q"):q["q"]=e["q"]
            if len(channels)==1:
                q.update(fresh=e.get("unique",0),duplicates=e.get("duplicates",0))
                if "existing_duplicates" in e or s["history"].get("status")=="ready":
                    q["history"]=e.get("existing_duplicates",0)
                if e.get("probe") is not None:q.update(probe=e["probe"],checked=0,won=0,seconds=0)
        names="、".join(c["source"] for c in channels)
        if any(str(c.get("note","")).startswith("渠道失败") for c in channels):
            return names+" 检索失败"
        return f'{names} 返回 {e.get("raw",0)} 条，新增 {e.get("unique",0)} 条，重复 {e.get("duplicates",0)} 条'

    def _inventory(self,e):
        s=self.data
        if "pending" in e:s["progress"]["pending"]=e["pending"]
        queue={k:e[k] for k in ("reserved","known","seconds","facets","high","low","reason","remaining_checks","active_checks")
               if k in e and isinstance(e[k],(str,int,float))}
        workers=public_stage_workers(e)
        if workers and not self.cfg.get("demo"):
            queue["stage_workers"]=workers
        queue["platforms"]=_public_counts(e.get("platforms",{}))
        if "diversity" in e:
            d=e["diversity"]
            s["diversity"]={k:d[k] for k in ("authors","facets","platforms") if isinstance(d.get(k),int)}
            if isinstance(d.get("platforms"),dict):s["diversity"]["platforms"]=len(d["platforms"])
        s["queue"]=queue

    def _queue(self,e):
        s=self.data
        self._inventory(e)
        s["progress"]["inflight"]=e["inflight"]
        jobs={j["loop"]:j for j in e.get("jobs",[])}
        for r in s["loops"]:
            job=jobs.get(r["loop"])
            r["inflight"]=job["count"] if job else 0
            r["running"]=bool(job and job["running"])
            for kind in ("link","review","visual"):
                r.pop(kind+"_active",None)
                if job and type(job.get(kind)) is int and 0<=job[kind]<=10:
                    r[kind+"_active"]=job[kind]
            if job:
                phase=job["phase"]
                if s["vision"]=="metadata" and phase=="visual":phase="commit"
                if job["running"]:
                    if r["stage"]=="retry":continue
                    if r["stage"]!=phase:r["detail"]="正在处理已领取的候选"
                    r["stage"]=phase
                else:
                    detail={"link":"等待链接核验","review":"等待初审"}.get(phase,"等待去重与提交")
                    r.update(stage="queued",detail=detail)
            elif r["stage"] in ("queued","link","review","visual","commit"):
                r.update(stage="idle",detail="暂无已领取候选")

    def _gate(self,e,row,before):
        s=self.data
        g=s["progress"]
        won=bool(e.get("won",e.get("result")=="入选"))
        seconds=0
        if won:
            # Prefer the committed aggregate delta. Older events may omit item seconds.
            if "seconds" in e.get("progress",{}):
                seconds=max(0,g["seconds"]-before)
            else:
                seconds=max(0,e.get("seconds",0))
                g["seconds"]+=seconds
            if "count" not in e.get("progress",{}):g["count"]+=1
            if seconds:
                s["recent_win"]=dict(loop=e.get("loop",0),n=e.get("n"),time=e["at"][11:19],
                                     platform=e.get("platform",""),seconds=seconds)
        if e.get("result")=="历史重复":
            h=s["history"]
            h["gate"]=h.get("gate",0)+1
        if "inflight" in s["progress"]:
            s["progress"]["inflight"]=max(0,s["progress"]["inflight"]-1)
        probe=e.get("probe")
        if probe is not None and e.get("result")!="初审备选":
            q=next((q for q in reversed(s["queries"]) if q.get("probe")==probe),None)
            if q:
                q["checked"]=q.get("checked",0)+1
                q["won"]=q.get("won",0)+int(won)
                q["seconds"]=q.get("seconds",0)+seconds
        if row:
            row["checked"]+=1
            row["won"]+=int(won)
            if row["seconds"] is not None:row["seconds"]+=seconds
            row["added_seconds"]+=seconds
            if "inflight" in row:row["inflight"]=max(0,row["inflight"]-1)
            seconds=int(seconds)
            stamp=f' +{seconds//3600:02d}:{seconds//60%60:02d}:{seconds%60:02d}' if seconds else ""
            row.update(stage="queued" if row.get("inflight") else "done",
                       detail=f'#{e.get("n","—")} · {e.get("result","已提交")}{stamp}')
            return row["detail"]
        return ""

    def _apply(self,e):
        self._tick(e)
        s=self.data
        t=e["event"]
        lane=e.get("loop",0)
        row=s["loops"][lane-1] if 0<lane<=len(s["loops"]) else None
        g=s["progress"]
        before=g["seconds"]
        p=s["planner"]
        if t=="ledger" and "funnel" in e:
            s["funnel"]=funnel.public(e["funnel"])
        elif t in ("retrieval","gate") and "funnel" in s:
            s["funnel"].update(funnel.public(e.get("funnel")))
        if e.get("round"):s["round"]=e["round"]
        if "usage" in e:s["usage"]=_usage(e["usage"])
        for k in ("count","seconds"):
            if k in e.get("progress",{}):g[k]=e["progress"][k]
        if g["restoring"] and t not in ("resume","ledger") and "seconds" in e.get("progress",{}):
            # Pre-ledger traces may first disclose the restored aggregate at a gate.
            first_win=t=="gate" and e.get("won",e.get("result")=="入选")
            if first_win and "seconds" in e:before=max(0,g["seconds"]-e["seconds"])
            prior=before if first_win else g["seconds"]
            g.update(restoring=False,previous_seconds=prior,previous_count=max(0,g["count"]-int(first_win)))
            if sum(r["seconds"] or 0 for r in s["loops"])!=prior:
                for r in s["loops"]:r["seconds"]=None
        for k in ("pending","checked"):
            if k in e and t!="detail_checks":g[k]=e[k]
        text=""
        if t in ("start","resume"):
            self._close_tools()
            s.update(status="running",stop="",xlsx=False,queue={},recent_win={})
            g.update(resumed=t=="resume",restoring=t=="resume",previous_seconds=before,previous_count=g["count"])
            g["pending"]=e.get("prior_pending",g["pending"])
            g.pop("inflight",None)
            for r in s["loops"]:
                r.update(stage="idle",detail="等待调度",added_seconds=0)
                r.pop("inflight",None)
            text="读取全局任务和历史记忆" if t=="start" else "从上一次断点恢复"
        elif t=="ledger":self._ledger(e)
        elif t=="history_index":
            h=s["history"]
            old=h.get("status")
            h.update({k:e[k] for k in ("status","sources","rows","indexed","duplicates","hidden","retained") if k in e})
            h.update({k:e[k] for k in ("works","aliases","work_rows") if type(e.get(k)) is int})
            if old!=h.get("status"):
                works=f'，{h["works"]:,} 部作品' if h.get("works") else ""
                text={"building":"读取历史链接，建立排重索引","ready":f'排重索引就绪，共 {h.get("indexed",0):,} 个唯一 ID{works}',
                      "error":"历史索引建立失败"}.get(h.get("status"),"")
        elif t=="planner_context":
            self._close_tools()
            p.update(status="running",chars=e["chars"],focus="按剩余目标分配检索方向")
            text=f'Planner 读取 {e["chars"]:,} 字符记忆摘要'
            for x in s["loops"]:x.update(stage="plan",detail="等待分配",queries=[])
        elif t=="reuse_queue":
            text="优先核验已有候选，跳过模型规划"
            p.update(status="idle",chars=0,focus=text)
        elif t=="assignment":
            self._close_tools()
            s["adjustment"]=str(e.get("adjustment") or "")[:240]
            self.scheduled.clear()
            for b in e["branches"]:
                r=s["loops"][b["loop"]-1]
                for src,q in b["scheduled"].items():self.scheduled[(b["loop"],src)]=q
                queries=[f'{src} · {v["q"]} · P{v["page"]}' for src,v in b["scheduled"].items()]
                r.update(focus=b["focus"],queries=queries,stage="queued" if queries else "idle",
                         detail="等待工具" if queries else "等待候选")
            for tool in s["tools"]:
                name=tool["name"]
                tool.update(waiting=e.get("waiting",{}).get(name,0),limit=e.get("search_limits",{}).get(name,1))
            queued=sum(e.get("waiting",{}).values())
            p.update(status="done" if queued else "idle",focus=" · ".join(dict.fromkeys(x["focus"] for x in s["loops"])))
            text=f'分配 {len(e["branches"])} 个 Loop，共 {queued} 次待检索'
        elif t=="queue":self._queue(e)
        elif t=="tool":text=self._tool(e,lane)
        elif t=="retrieval":text=self._retrieval(e,lane,row)
        elif t=="stage" and row:
            row.update(stage=e["stage"],detail=e["detail"])
            if e["stage"]!="commit":text=e["detail"]
        elif t=="gate":text=self._gate(e,row,before)
        elif t=="round_end":
            self._close_tools()
            p.update(action=e.get("action","continue"),reason=e.get("reason",""))
            text=p["reason"] or "本轮结束"
            if "inflight" in g:g["inflight"]=0
            s["queue"]["reason"]=""
            for worker in s["queue"].get("stage_workers",{}).values():worker["active"]=0
            for r in s["loops"]:r.update(stage="done",detail="本轮结束",inflight=0,running=False)
        elif t=="reserve":
            text=NAMES[e["role"]]+" · 已预留预算"
            if row and row["stage"]=="retry":
                row.update(stage="review" if e["role"]=="reviewer" else "visual",detail=text)
        elif t in LIMITS:
            text=f'{NAMES[t]}回执 · {e["input_tokens"]+e["output_tokens"]:,} Token'
            if s.get("provider")!="codex-enterprise":text+=f' · ${e["usd"]:.6f}'
            if t=="planner":p["status"]="done"
        elif t=="projection":
            s.update({k:e[k] for k in ("csv","stage","csv_count","stage_count","stage_checked") if k in e})
            if e.get("stage"):s["stage_updated"]=e["at"][11:19]
        elif t=="item_error":
            label=e.get("source") or NAMES.get(e.get("role"),"原页核验")
            text=label+" · "+e.get("reason","本项异常，继续处理")
            if e.get("n"):text+=f' · #{e["n"]}'
        elif t=="model_failure":text="请求未受理，已释放预留" if e["known"] else "回执未知，保留预算"
        elif t in ("model_retry","model_split","model_pause","model_skip"):
            label=NAMES.get(e.get("role"),"模型")
            text=label+" · "+e.get("reason","未取得有效判断")
            if t=="model_retry":
                text+=f' · {e.get("delay",0):g} 秒后第 {e.get("attempt",2)} 次尝试'
                s["retries"]+=1
                s["last_retry"]=text
                if row:row.update(stage="retry",detail=text)
                elif e.get("role")=="planner":p.update(focus=text)
            elif t=="model_split":text+=f' · 拆分 {e.get("count",0)} 条候选'
            elif t=="model_skip":
                text+=f' · {e["count"]} 条待核验' if e.get("count",1)>1 else f' · #{e.get("n","—")} 留待核验'
        elif t in ("finished","interrupted"):
            s.update(status=t,stop=e["stop"])
            if e.get("supply"):
                supply=dict(e["supply"])
                if e.get("diversity"):supply["diversity"]=e["diversity"]
                self._inventory(supply)
            if p["status"]=="running":p["status"]="idle"
            self._close_tools()
            saved=e.get("saved_items",{})
            if "inflight" in g or saved:g["inflight"]=sum(saved.values())
            if saved:s["queue"]["reserved"]=g["inflight"]
            paused="按要求停止" in e["stop"]
            for r in s["loops"]:
                r.update(stage="done" if t=="finished" and not paused else "stop",
                         detail="已暂停" if paused else "结束" if t=="finished" else "已中断",
                         inflight=saved.get(str(r["loop"]),0),running=False)
            text=e["stop"]
        if t in ("item_error","model_skip"):
            s["isolated"]+=1
            s["last_error"]=(f"Loop {lane} · " if lane else "")+text
        if text:
            s["events"].append(dict(time=e["at"][11:19],loop=lane,text=text))
            s["events"]=s["events"][-30:]

    @staticmethod
    def _idle(s,tool):
        if tool["active"]:return ""
        if s["history"].get("status")=="building":return "等待历史索引"
        if s["status"]!="running":
            return {"starting":"等待启动","exporting":"正在导出","interrupted":"任务中断"}.get(s["status"],"检索结束")
        platform={"OpenCLI":"B站","Agent Reach":"YouTube"}.get(tool["name"])
        allowed=s["limits"]["platforms"]
        if allowed and platform and platform not in allowed:return "平台未启用"
        if s["planner"]["status"]=="running":return "等待规划"
        reason=s["queue"].get("reason","")
        if reason and reason not in ("工具正在检索","等待工具空位"):return reason
        if tool["waiting"]:return "等待派发"
        return "没有排队查询"

    def snapshot(self):
        with self.lock:
            s=deepcopy(self.data)
            running=s["status"]=="running"
            if not running:s["queue"].pop("stage_workers",None)
            tail=max(0,time.monotonic()-self.arrived) if running and s["mode"]!="replay" else 0.
            elapsed=self.runtime+tail
            s["elapsed"]=round(elapsed,3)
            g=s["progress"]
            if not g["restoring"]:
                g.update(added_seconds=max(0,g["seconds"]-g["previous_seconds"]),
                         added_count=max(0,g["count"]-g["previous_count"]))
            for tool in s["tools"]:
                busy=self.busy[tool["name"]]+(tail if tool["active"] else 0)
                tool["busy_seconds"]=round(busy,3)
                tool["busy_ratio"]=round(busy/elapsed,5) if elapsed else None
                tool["idle_reason"]=self._idle(s,tool)
            for row in s["loops"]:
                if not running:
                    for kind in ("link","review","visual"):row.pop(kind+"_active",None)
                # Retrieval is orthogonal to candidate processing and may overlap it.
                sources=[src for src,lane in self.searches if lane==row["loop"]]
                row["searching"]=sources
                if sources and not row.get("inflight") and row["stage"] in ("idle","plan","queued","done"):
                    row.update(stage="search",detail="、".join(sources)+" 检索中")
            return s

    def start(self):
        panel=self
        html=(ROOT/"static/dashboard.html").read_bytes()
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):
                if self.headers.get("Host")!=address or self.headers.get("Sec-Fetch-Site")=="cross-site":
                    return self.send_error(403)
                if self.path=="/":blob,mime=html,"text/html; charset=utf-8"
                elif self.path=="/api/growth":
                    with panel.lock:
                        turn,vision=panel.data["round"],panel.data["vision"]
                    points=funnel.growth(panel.folder,vision,turn)
                    blob=json.dumps(dict(job=panel.folder.name,points=points),separators=(",",":")).encode()
                    mime="application/json; charset=utf-8"
                elif self.path=="/api/state":
                    blob=json.dumps(panel.snapshot(),ensure_ascii=False,separators=(",",":")).encode()
                    mime="application/json; charset=utf-8"
                elif self.path in ("/live.csv","/stage.xlsx"):
                    import interim
                    kind="csv" if self.path=="/live.csv" else "stage"
                    if not panel.snapshot().get(kind):return self.send_error(404)
                    return interim.serve(self,panel.folder,kind)
                elif self.path=="/result.xlsx" and panel.snapshot()["xlsx"]:
                    blob=(panel.folder/"视频寻源.xlsx").read_bytes()
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                else:return self.send_error(404)
                self.send_response(200)
                self.send_header("Content-Type",mime)
                self.send_header("Content-Length",str(len(blob)))
                self.send_header("Cache-Control","no-store")
                self.send_header("Cross-Origin-Resource-Policy","same-origin")
                self.send_header("Content-Security-Policy","default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
                self.send_header("X-Content-Type-Options","nosniff")
                self.end_headers()
                try:self.wfile.write(blob)
                except (BrokenPipeError,ConnectionResetError):pass
        try:self.server=ThreadingHTTPServer(("127.0.0.1",self.cfg.get("port",0)),Handler)
        except OSError as exc:raise RuntimeError(f"无法启动本机看板（{exc}），可更换 --port 或使用 --no-dashboard") from None
        address=f"127.0.0.1:{self.server.server_port}"
        self.url="http://"+address+"/"
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        print("实时看板",self.url,flush=True)
        if not self.cfg.get("no_open"):open_page(self.url)

    def close(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server=None


def offline(folder):
    from standalone import build
    from recovery import trace_events
    cfg=json.loads((folder/"config.json").read_text())
    panel=Panel(cfg,folder)
    panel.data["mode"]="replay"
    frames=[]
    interval=.09
    for entry in trace_events(folder/"trace.jsonl"):
        panel.apply(entry)
        # Integrate all events. Bound both archive memory and snapshot copy work.
        if (frames and panel.runtime-frames[-1]["elapsed"]<interval
                and panel.data["history"].get("status")==frames[-1]["history"].get("status")):continue
        frames.append(panel.snapshot())
        if len(frames)>=MAX_FRAMES:
            frames=frames[::2]
            interval*=2
    if not frames:raise RuntimeError("没有可回放的事件")
    if frames[-1]["revision"]!=panel.data["revision"]:frames.append(panel.snapshot())
    points=funnel.growth(folder,panel.data["vision"],panel.data["round"])
    return build(frames,folder/"运行回放.html",points)
