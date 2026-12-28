"""Bounded fan-out and single-writer commit. Workers never mutate the shared queue."""
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextlib import contextmanager
from copy import copy
from types import SimpleNamespace
import math, sqlite3, subprocess, threading
import adaptation, branches, capacity, unicodedata
from memory import encode, KEYS, PAGE_SIZE, batch_lane
from meter import current_loop, WaitBudget, StopBudget
from review import (classify,detail_checks,known,matches,check_fatal,item_error,
                    preview,verify_one,EVIDENCE_ERRORS)


def clean(item):
    return {k:v for k,v in item.items() if not k.startswith("_")}


def review_size(cfg, need, free, per_lane):
    """Amortize the fixed rubric for large hour targets without waiting to fill a batch."""
    if need["short_seconds"]:
        far = need["short_seconds"] >= 12 * cfg.get("avg_minutes",15) * 60
        limit = 12 if cfg.get("bulk") and far else 8
    else:
        limit = 1 if need["missing"]==1 else max(2,2*need["missing"])
    return min(12,free,limit,max(1,per_lane))


def search_order(queue, searching, completed, alternatives):
    """Finish first attempts before follow-ups, spreading work across both channels."""
    running = Counter(lane for claimed in searching.values() for lane in claimed)
    def priority(ticket):
        lane = ticket["loop"]
        # Prefer a lane that has no other route when coverage is sparse.
        return (ticket.get("attempt", 1), running[lane] + completed[lane],
                running[lane], alternatives[lane])
    return sorted(queue, key=priority)


def fair_slots(ready, occupied, limit, cursors, stage, loops):
    """Fill a stage from its least occupied ready lanes, cycling ties after each grant."""
    for _ in range(limit - sum(occupied.values())):
        if not ready:
            break
        last = cursors.get(stage, 0)
        lane = min(ready, key=lambda n: (occupied[n], (n - last - 1) % loops))
        task = ready[lane].popleft()
        if not ready[lane]:
            del ready[lane]
        occupied[lane] += 1
        cursors[stage] = lane
        yield lane, task


class Coordinator:
    def __init__(self,cfg,st,mem,team,index,log,progress,checkpoint,fetch,verify,sampler,visual,funnel,stop=None,on_accept=None):
        self.stop=stop
        self.funnel=funnel
        self.on_accept=on_accept
        self.cfg,self.st,self.mem,self.team,self.index=cfg,st,mem,team,index
        self.log,self.progress,self.checkpoint=log,progress,checkpoint
        self.fetch,self.verify,self.sampler,self.visual=fetch,verify,sampler,visual
        self.statuses=Counter(r["status"] for r in st["records"])
        self.authors=Counter(self.author_key(r) for r in st["records"] if r["status"]=="入选")
        self.index_lock=threading.Lock()
        self.encode_lock=threading.Lock()
        self.path=mem.db.execute("PRAGMA database_list").fetchone()[2]

    @staticmethod
    def author_key(row):
        author=" ".join(unicodedata.normalize("NFKC",row.get("author") or "").casefold().split())
        return row.get("platform"),author

    def limited(self,row):
        limit=self.cfg.get("max_per_author",0)
        if not limit:return False
        key=self.author_key(row)
        return not key[1] or self.authors[key]>=limit

    def save(self):
        with self.mem.db:self.mem.save(self.st)

    def transition(self,key,job,operation=None,**updates):
        """Publish a lane change only after both the queue and the snapshot commit."""
        jobs=self.st["jobs"]
        updated=jobs.copy()
        if job is None:del updated[key]
        else:updated[key]=job
        with self.mem.db:
            if operation:operation()
            self.mem.save(dict(self.st,jobs=updated,**updates))
        if job is None:del jobs[key]
        else:jobs[key]=job
        self.st.update(updates)

    @contextmanager
    def reader(self,lane):
        token=current_loop.set(lane)
        db=sqlite3.connect(self.path,timeout=10)
        db.row_factory=sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        try:yield SimpleNamespace(db=db,space=self.mem.space,job=self.mem.job)
        finally:
            db.close()
            current_loop.reset(token)

    def planning(self):
        cfg,st,mem=self.cfg,self.st,self.mem
        turn=st["turn"]+1
        left=cfg["max_checks"]-len(st["records"])
        cap=min(left,cfg.get("checks_per_round") or max(12,math.ceil(left/(cfg["rounds"]-turn+1))))
        # Allow three consecutive batches (link, metadata, visual) to overlap.
        # An explicit per-round limit and total check limit take precedence.
        if cfg.get("bulk") and not cfg.get("checks_per_round"):
            wanted=self.progress()
            depth=18*cfg["loops"]
            cap=min(left,max(cap,depth if wanted["short_seconds"] else min(depth,2*wanted["missing"])))
        self.team.meter.turn=turn
        stock=mem.supply()
        pending=stock["pending"]
        req={k:cfg[k] for k in ("topic","scope","must","exclude","count","platforms","channels",
                                "min_seconds","max_seconds","total_seconds","vision")}
        req.update({k:cfg[k] for k in ("languages","facets","max_per_author") if cfg.get(k)})
        need=self.progress()
        limits=capacity.window(cfg,need,stock,cap,left)
        if pending<=limits["low"]:st["throttled"]=False
        if pending>=limits["high"]:st["throttled"]=True
        reuse=(not st.get("plan_input") and pending>0 and
            ((st.get("throttled") and (cfg.get("bulk") or cfg.get("queue_high"))) or
             (pending>=cap and pending>=max(5,3*need["missing"]) and not cfg["expand_each_round"]
              and not limits["time_short"] and st.get("adaptive",{}).get("action")!="expand")))
        chars=0
        growth={}
        if reuse:
            lanes=[dict(loop=i+1,focus="复用待核验候选",scheduled={}) for i in range(cfg["loops"])]
            self.log("reuse_queue",round=turn,pending=pending)
        else:
            hist=mem.history()
            base=dict(request=req,progress=need,memory=mem.context(hist),round=turn,
                      inventory=stock,coverage=mem.diversity(),outcomes=dict(self.statuses),
                      rounds_left=cfg["rounds"]-turn,checks_left=left)
            data=st.get("plan_input") or branches.payload(cfg,st,mem,base)
            cached=None
            if data["request"].get("channels")!=cfg["channels"]:
                # A durable receipt may predate a deployment/channel change.
                # Reuse it without paying twice. schedule() limits it to the new routes.
                meter=self.team.meter
                cached=meter.cached(meter.key("planner",data))
                if not cached:data=dict(data,request=dict(data["request"],channels=cfg["channels"]))
            context=data["memory"]
            chars=len(encode(context))
            st["plan_input"]=data
            self.save()
            self.log("planner_context",round=turn,memory=context,chars=chars,progress=need)
            plan=cached or self.team.decide("planner",data)
            growth=context.get("adaptive",{}).get("growth",{})
            lanes=branches.schedule(cfg,st,mem,plan,hist,growth)
        st.pop("plan_input",None)
        focus=" · ".join(dict.fromkeys(x["focus"] for x in lanes))
        st["plans"].append(dict(round=turn,backlog=pending,context_chars=chars,
                                focus=focus,branches=lanes,scheduled=lanes[0]["scheduled"]))
        if growth:st["plans"][-1]["growth"]=growth
        st.pop("tickets",None)
        # Reservations released on reaching the target can leave numbering gaps.
        # A later target increase must not reuse a larger, already committed ID.
        st.update(turn=turn,cap=cap,used=0,phase="wave",jobs={},lanes=lanes,
                  completed=[],reuse=reuse,next_n=max(st.get("next_n",1),len(st["records"])+1))
        self.save()

    def upgrade(self):
        # A pre-parallel checkpoint has a single queue and at most one active batch.
        s=self.st
        lanes=[dict(loop=1,focus=s["plans"][-1]["focus"],scheduled=s.get("scheduled",{}))]
        jobs={}
        if s["batch"]:
            jobs["1"]=dict(phase="visual" if s["phase"]=="visual" else "review",
                           items=[dict(r,loop=1) for r in s["batch"]])
        done=[] if s["phase"]=="search" else [[1,src] for src in lanes[0]["scheduled"]]
        s.update(jobs=jobs,lanes=lanes,completed=done,reuse=not lanes[0]["scheduled"],
                 phase="wave",next_n=len(s["records"])+len(s["batch"])+1)
        self.save()

    def search(self,lane,src):
        scheduled={k:v for k,v in lane["scheduled"].items() if k in self.cfg["channels"]}
        if src not in scheduled:raise RuntimeError("断点检索渠道与启用渠道不符")
        plan={KEYS[k]:q["q"] for k,q in scheduled.items()}
        plan["_direct"]=list(self.cfg["channels"])
        plan["_platforms"]=self.cfg["platforms"]
        query=scheduled[src]
        target=query.get("target")
        if src=="SearXNG" and target in ("YouTube","B站") and (not plan["_platforms"] or target in plan["_platforms"]):
            plan["_platforms"]=[target]
        pages={k:q["page"] for k,q in scheduled.items()}
        where=dict(loop=lane["loop"],round=self.st["turn"])
        try:
            raw,notes=self.fetch(plan,pages,4 if query.get("probe_only") else PAGE_SIZE,[src])
            if not isinstance(raw,(list,tuple)) or not isinstance(notes,(list,tuple)):raise ValueError
        except EVIDENCE_ERRORS+(subprocess.SubprocessError,RuntimeError) as exc:
            check_fatal(exc)
            item_error(self.log,"search",where,"search_error","渠道调用异常，跳过本页",source=src)
            return [],dict(source=src,rows=0,note="渠道失败 调用异常")
        rows=[r for r in raw if isinstance(r,dict) and r.get("source")==src and
              isinstance(r.get("url"),str) and r["url"].strip() and
              isinstance(r.get("hint"),str) and r["hint"].strip()]
        note=next((x for x in notes if isinstance(x,dict) and x.get("source")==src),{})
        # The adapter emits only enumerated failure labels, never subprocess stderr.
        detail=note.get("note","")
        if not isinstance(detail,str):detail="渠道失败 响应格式异常"
        if note.get("failures") or detail.startswith(("渠道失败","部分异常")):
            code="search_partial" if rows else "search_error"
            item_error(self.log,"search",where,code,"部分引擎异常，保留有效结果" if rows else "渠道异常，跳过本页",
                       source=src,failures=note.get("failures",[]),fallback=bool(note.get("fallback")))
        if len(rows)!=len(raw):
            item_error(self.log,"search",where,"search_invalid","跳过字段无效或来源不符的候选",
                       source=src,count=len(raw)-len(rows))
            if not rows:detail="渠道失败 无有效候选记录"
        return rows,dict(note,source=src,rows=len(rows),note=detail)

    def next_ticket(self,lane,src,counts,note):
        """Bound page depth per direction; never speculate past a failed/duplicate-only page."""
        attempt=lane.get("attempt",1)
        if attempt>=self.cfg.get("prefetch_pages",1) or note.get("note","").startswith("渠道失败"):return
        previous=lane["scheduled"][src]
        if previous.get("probe_only"):return
        fresh=counts.get("unique",0)
        fraction=fresh/max(1,fresh+counts.get("duplicates",0))
        pages=lane.get("more",[])[:]
        threshold=self.cfg["min_novelty"]
        if previous.get("selective"):
            threshold=max(threshold,.4)
            if fresh<.08*counts.get("raw",0):fraction=0
        if fresh and fraction>=threshold and (src!="Agent Reach" or previous["page"]<3):
            pages.append(dict(previous,page=previous["page"]+1,
                              strategy=previous["strategy"] if previous.get("target") else "高新增续页"))
        if not pages:return
        query=pages.pop(0)
        return dict(loop=lane["loop"],scheduled={src:query},attempt=attempt+1,more=pages)

    def ingest(self,lane,src,result):
        s,mem=self.st,self.mem
        num=lane["loop"]
        raw,note=result
        query=dict(lane["scheduled"][src],loop=num)
        with mem.db:
            counts=mem.ingest(s["turn"],{src:query},raw,[note])
            stats=dict(Counter(s["stats"])+counts)
            completed=[*s["completed"],[num,src]]
            # In-flight tickets stay durable until their own results commit.
            remaining=s["tickets"][src].copy()
            remaining.remove(lane)
            following=self.next_ticket(lane,src,counts,note)
            if following:remaining.append(following)
            probe=mem.db.execute("SELECT MAX(id) FROM probes WHERE job=? AND turn=?",
                                 (mem.job,s["turn"])).fetchone()[0]
            mem.save(dict(s,stats=stats,completed=completed,tickets={**s["tickets"],src:remaining}))
        s.update(stats=stats,completed=completed)
        s["tickets"][src]=remaining
        self.log("retrieval",round=s["turn"],loop=num,pages={src:query["page"]},
                 funnel=self.funnel.search(probe,num,counts["raw"],counts["unique"]+counts["duplicates"],counts["unique"]),
                 channels=[note],pending=mem.pending(),probe=probe,q=query["q"],
                 page=query["page"],strategy=query["strategy"],**counts)

    def review(self,lane,items,pages_checked):
        with self.reader(lane) as reader:
            if not pages_checked:
                return detail_checks(self.cfg,reader,items,self.verify,self.log)
            return classify(self.cfg,self.team,reader,items,limited=self.limited,log=self.log)

    def inspect(self,lane,item):
        with self.reader(lane) as reader:
            row=dict(item)
            if row.pop("_restore",False) and self.cfg["vision"]=="strict":
                fresh=verify_one(self.verify,row,True,self.log)
                if fresh["status"]!="原页通过" or any(fresh.get(k)!=row.get(k) for k in
                        ("uid","title","seconds","author","description","channel_id")):
                    row.update(status="待核验",reason="断点恢复时页面或证据改变")
                    return row,None
                if "_preview" in fresh:row["_preview"]=fresh["_preview"]
            frames,label=preview(self.sampler,row,self.log) if self.cfg["vision"]=="strict" else ([],"")
            # Share only the immutable model and the briefly locked ANN lookup.
            # Each worker uses a dedicated read connection. No locks around network I/O.
            view=copy(self.index)
            view.mem=reader
            def encode_frames(frames):
                with self.encode_lock:return self.index.encode(frames)
            nearest=view.nearest
            def lookup(*args):
                with self.index_lock:return nearest(*args)
            view.encode,view.nearest=encode_frames,lookup
            fp=self.visual(self.cfg,self.team,view,row,frames,label,self.log)
            return row,fp

    def needs_recheck(self,row,fp):
        if row["status"]!="入选":return False
        if known(self.mem,row):
            row.update(status="重复",reason="提交前原页 ID 已入选")
        elif fp:
            with self.index_lock:near=self.index.nearest(row,*fp)
            cleared={m["uid"] for m in row.get("arbitration",[]) if m["verdict"]=="different"}
            return any(x["uid"] not in cleared for x in near)
        elif self.cfg["vision"]=="metadata":
            from fingerprints import title_matches
            for old in self.mem.db.execute("SELECT * FROM accepted WHERE space=? AND seconds BETWEEN ? AND ?",
                    (self.mem.space,row["seconds"]-2,row["seconds"]+2)):
                if title_matches(row,old):
                    row.update(status="疑似重复",duplicate_of=old["uid"])
                    break
        return False

    def commit(self,key,item,fp=None):
        lane=batch_lane(key)
        s,mem=self.st,self.mem
        row=clean(item)
        if self.progress()["met"] and row["status"] in ("入选","原页通过"):
            row.update(status="初审备选",visual="已达标，保留候选")
        if row["status"]=="入选" and matches(mem,row):
            row.update(status="历史排除",reason="提交前 ID 命中历史基线")
        if row["status"]=="入选" and self.limited(row):
            row.update(status="作者限额",reason="作者未知或该站点同一作者已达本任务上限")
        if self.needs_recheck(row,fp):
            self.log("stage",loop=lane,stage="visual",detail="最新索引出现近邻，重新判重")
            return False
        self.log("stage",loop=lane,stage="commit",detail="核对最新 ID 与指纹")
        job=s["jobs"][key]
        group=[x for x in job["items"] if x["n"]!=row["n"]]
        if len(group)!=len(job["items"])-1:
            raise RuntimeError("断点中的候选编号缺失或重复，已暂停写入")
        accepted=row["status"]=="入选"
        def write():
            mem.record(row)
            if row["status"]=="初审备选":mem.release(row)
            else:mem.mark(row)
            if accepted and fp:self.index.remember(row,*fp,publish=False)
        self.transition(key,dict(job,items=group) if group else None,write,used=s["used"]+1)
        # The report and display must not include a row if SQLite rolled it back.
        s["records"].append(row)
        if accepted and self.on_accept:self.on_accept(row)
        self.statuses[row["status"]]+=1
        if accepted:self.authors[self.author_key(row)]+=1
        if accepted and fp:
            with self.index_lock:self.index.add(row["uid"],fp[1])
        self.log("gate",loop=lane,progress=self.progress(),pending=mem.pending(),checked=len(s["records"]),
                 funnel=self.funnel.submit(row),
                 n=row["n"],result="历史重复" if row["status"]=="历史排除" else row["status"],won=int(accepted),probe=row["probe"],
                 seconds=row.get("seconds",0) if accepted else 0,platform=row.get("platform",""),author=row.get("author",""))
        self.checkpoint()
        return True

    def restrict_routes(self):
        """Drop obsolete tool tickets on resume, preserving probes and claimed reviews."""
        s=self.st
        enabled=set(self.cfg["channels"])
        changed=False
        def allowed(lane):
            nonlocal changed
            current=lane
            for field in ("scheduled","spares"):
                queries=lane.get(field,{})
                if queries.keys()-enabled:
                    changed=True
                    current={**current,field:{k:v for k,v in queries.items() if k in enabled}}
            return current
        lanes=[allowed(lane) for lane in s["lanes"]]
        if "tickets" in s:
            queues={src:[allowed(ticket) for ticket in queue] for src,queue in s["tickets"].items()
                    if src in enabled}
            changed=changed or len(queues)!=len(s["tickets"])
            if changed:s["tickets"]=queues
        if changed:
            s["lanes"]=lanes
            self.save()

    def wave(self):
        s,mem,cfg=self.st,self.mem,self.cfg
        turn=s["turn"]
        self.team.meter.turn=turn
        if s["phase"]!="wave":self.upgrade()
        self.restrict_routes()
        lanes=s["lanes"]
        jobs=s["jobs"]
        if "tickets" not in s:
            queues=s["tickets"]={}
            for k,src in enumerate(cfg["channels"]):
                offset=(turn-1+k)%len(lanes)
                order=lanes[offset:]+lanes[:offset]
                queues[src]=[]
                for lane in order:
                    if src not in lane["scheduled"] or [lane["loop"],src] in s["completed"]:continue
                    spare=lane.get("spares",{}).get(src)
                    queues[src].append(dict(loop=lane["loop"],scheduled=lane["scheduled"],more=[spare] if spare else []))
            self.save()
        queues=s["tickets"]
        search_limits={src:capacity.search_slots(src,cfg["loops"]) for src in cfg["channels"]}
        searching={src:set() for src in cfg["channels"]}
        cursors=s.setdefault("last_served",{})
        executed=Counter(r.get("loop",1) for r in s["records"][-s["used"]:] if r["round"]==turn) if s["used"] else Counter()
        link_limit=cfg.get("link_workers",len(lanes))
        review_limit=cfg.get("review_workers",len(lanes))
        visual_limit=cfg.get("vision_workers",len(lanes))
        limits=dict(link=link_limit,review=review_limit,visual=visual_limit)
        depth=3 if cfg.get("bulk") and not cfg.get("max_per_author") else 1
        def phase(job):
            if job["phase"]=="visual":return "visual"
            return "review" if job.get("pages_checked") else "link"
        left=cfg["max_checks"]-len(s["records"])
        bounds=capacity.window(cfg,self.progress(),mem.supply(),s["cap"],left)
        regulate=cfg.get("bulk",False) or bool(cfg.get("queue_high"))
        high,low=bounds["high"],bounds["low"]
        self.log("assignment",round=turn,branches=lanes,pending=mem.pending(),
                 adjustment=adaptation.summary(s["plans"][-1].get("growth")),
                 waiting={k:len(v) for k,v in queues.items()},search_limits=search_limits)
        # Only clean records enter the checkpoint. Signed storyboard URLs stay here.
        cache={}
        active={}
        paused=None
        def done_search():
            return (not any(queues.values()) or blocked) and not any(v[0]=="search" for v in active.values())
        def free_checks():
            return s["cap"]-s["used"]-sum(len(j["items"]) for j in jobs.values())
        def stage(lane,phase,text):
            self.log("stage",loop=lane,stage=phase,detail=text)
        def report(reason,refresh=False):
            counts=Counter(v[0] for v in active.values() if v[0]!="search")
            stats={name:dict(active=counts[name],limit=limit) for name,limit in limits.items()}
            workers=Counter(v[1] for v in active.values() if v[0]!="search")
            grouped={}
            active_checks=0
            for key,job in jobs.items():
                lane=batch_lane(key)
                row=grouped.setdefault(lane,dict(loop=lane,count=0,running=False,phase=phase(job),
                                                  link=0,review=0,visual=0))
                row["count"]+=len(job["items"])
                if workers[key]:
                    row[phase(job)]+=workers[key]
                    active_checks+=workers[key] if phase(job)=="visual" else len(job["items"])
                    if not row["running"]:row.update(running=True,phase=phase(job))
            work=list(grouped.values())
            inflight=sum(j["count"] for j in work)
            extra=dict(diversity=mem.diversity()) if refresh else {}
            self.log("queue",round=turn,jobs=work,high=high,low=low,reason=reason,
                inflight=inflight,active_checks=active_checks,stage_workers=stats,
                remaining_checks=max(0,cfg["max_checks"]-len(s["records"])-inflight),**mem.supply(),**extra)
        def finish(key,row,fp=None):
            if self.commit(key,row,fp):
                executed[batch_lane(key)]+=1
                cache.pop(row["n"],None)

        def dispatch_checks():
            # Workers hold either a whole batch (link/review) or one row (visual).
            # Count all live slots per lane, including borrowed ones across batches.
            occupied={kind:Counter() for kind in limits}
            ready={kind:defaultdict(deque) for kind in limits}
            busy=set()
            inspecting=set()
            for kind,key,n in active.values():
                if kind=="search":continue
                occupied[kind][batch_lane(key)]+=1
                busy.add(key)
                if kind=="visual":inspecting.add(n)

            need=self.progress()
            parallel_rows=depth>1 and cfg["vision"]=="strict"
            for key,job in list(jobs.items()):
                kind=phase(job)
                num=batch_lane(key)
                if key in busy and not (kind=="visual" and parallel_rows):continue
                if kind!="visual":
                    if need["met"]:
                        def release():
                            for r in job["items"]:mem.release(r)
                        self.transition(key,None,release)
                    else:
                        ready[kind][num].append(key)
                    continue
                for row in job["items"]:
                    if row["n"] in inspecting:continue
                    if row["status"]=="原页通过" and matches(mem,row):
                        row.update(status="历史排除",reason="复审前 ID 命中历史基线")
                    if row["status"]=="原页通过" and self.limited(row):
                        row.update(status="作者限额",reason="作者未知或该站点同一作者已达本任务上限")
                    if row["status"]!="原页通过" or need["met"]:
                        finish(key,row)
                        continue
                    ready["visual"][num].append((key,row))
                    if not parallel_rows:break

            for kind,pool in (("link",links),("review",initial)):
                checked=kind=="review"
                for num,key in fair_slots(ready[kind],occupied[kind],limits[kind],cursors,kind,len(lanes)):
                    items=jobs[key]["items"]
                    stage(num,kind,("主题初审" if checked else "原页与时长核验")+f' · {len(items)} 条')
                    active[pool.submit(self.review,num,items,checked)]=(kind,key,None)
            target=visual_limit if need["short_seconds"] else min(visual_limit,need["missing"])
            for num,(key,row) in fair_slots(ready["visual"],occupied["visual"],target,cursors,"visual",len(lanes)):
                n=row["n"]
                item=cache.get(n,dict(row,_restore=True))
                label="预览复审与去重" if cfg["vision"]=="strict" else "标题与 ID 去重"
                stage(num,"visual" if cfg["vision"]=="strict" else "commit",f"{label} · #{n}")
                active[final.submit(self.inspect,num,item)]=("visual",key,n)

        report("分配检索与审核任务",True)
        with (ThreadPoolExecutor(sum(search_limits.values()),thread_name_prefix="search") as tools,
              ThreadPoolExecutor(link_limit,thread_name_prefix="link") as links,
              ThreadPoolExecutor(review_limit,thread_name_prefix="review") as initial,
              ThreadPoolExecutor(visual_limit,thread_name_prefix="visual") as final):
            while True:
                if self.stop and self.stop.is_set() and (not paused or isinstance(paused,WaitBudget)):
                    paused=StopBudget("已按要求停止，保留断点")
                met=self.progress()["met"]
                if paused and not active:
                    if isinstance(paused,WaitBudget):
                        paused=None  # Peers settled. Recheck before spending the unused part.
                    else:
                        report("任务暂停，保留断点",True)
                        raise paused
                pending=mem.pending()
                if regulate and pending>=high:s["throttled"]=True
                elif pending<=low:s["throttled"]=False
                blocked=regulate and s.get("throttled",False)
                next_round=(turn<cfg["rounds"] and left>s["cap"])
                lookahead=cfg.get("bulk") and next_round and (self.progress()["short_seconds"] or self.progress()["missing"]>1)
                reason=""
                if met:reason="已达标，停止派单"
                elif paused:reason="等待在途调用结算"
                elif blocked:reason=f"库存已达高水位，降至 {low} 条后补搜"
                elif free_checks()<=0 and not lookahead:reason="本轮核验名额已分配"
                elif not any(queues.values()):reason="优先消化库存" if s["reuse"] else "本轮可用查询已执行完"
                if not reason:
                    completed=Counter(lane for lane,_ in s["completed"])
                    alternatives=Counter(t["loop"] for queue in queues.values() for t in queue)
                    for src,queue in queues.items():
                        claimed=searching[src]
                        if len(claimed)>=search_limits[src]:continue
                        for branch in search_order(queue,searching,completed,alternatives):
                            if len(claimed)>=search_limits[src]:break
                            lane=branch["loop"]
                            if lane in claimed:continue
                            claimed.add(lane)
                            query=branch["scheduled"][src]
                            self.log("tool",loop=lane,source=src,active=len(claimed),waiting=len(queue)-len(claimed),
                                     q=query["q"],page=query["page"],strategy=query["strategy"])
                            active[tools.submit(self.search,branch,src)]=("search",branch,src)
                if not met and not paused and free_checks()>0:
                    held=Counter(batch_lane(k) for k in jobs)
                    linking={batch_lane(k) for k,j in jobs.items() if phase(j)=="link"}
                    available=[l["loop"] for l in lanes if held[l["loop"]]<depth and l["loop"] not in linking]
                    last=cursors.get("claim",0)
                    available.sort(key=lambda n:(held[n],(n-last-1)%len(lanes)))
                    # Give each ready lane first pick of its own results. Spare
                    # capacity can take unclaimed work without changing its probe.
                    candidates=deque((num,False) for num in available)
                    while candidates and free_checks()>0 and pending:
                        num,borrow=candidates.popleft()
                        # Reserve room for other branches whose tool calls are still in flight.
                        if not done_search() and not any(ln==num for ln,_ in s["completed"]) and not cfg.get("bulk"):continue
                        need=self.progress()
                        if not need["short_seconds"] and need["missing"]<=1 and jobs:break
                        waiting=sum(len(j["items"]) for j in jobs.values())
                        if depth>1 and not need["short_seconds"] and waiting>=2*need["missing"]:break
                        batch_cap=math.ceil(s["cap"]/len(lanes))
                        if depth>1 and batch_cap>=12:batch_cap=max(6,math.ceil(batch_cap/depth))
                        size=review_size(cfg,need,free_checks(),batch_cap)
                        if depth>1 and not need["short_seconds"]:size=min(size,2*need["missing"]-waiting)
                        if not done_search():
                            spent=executed[num]+sum(len(j["items"]) for k,j in jobs.items() if batch_lane(k)==num)
                            size=min(size,math.ceil(s["cap"]/len(lanes))-spent)
                            if size<1:continue
                        if borrow:
                            # Small jobs keep the current batch's ordering near the target.
                            prior_only=jobs and not cfg.get("bulk")
                            tasks=mem.take(size,exclude_turn=turn if prior_only else None)
                        else:
                            tasks=mem.take(size,num,turn)
                        if not tasks:
                            if not borrow and (done_search() or cfg.get("bulk")):
                                candidates.append((num,True))
                            continue
                        pending-=len(tasks)
                        for n,row in enumerate(tasks,s["next_n"]):
                            row.update(n=n,round=turn,loop=num)
                        key=str(num) if not held[num] else f'{num}:{s["next_n"]}'
                        cursors["claim"]=num
                        self.transition(key,dict(phase="review",items=tasks),
                                        lambda:mem.claim(tasks),next_n=s["next_n"]+len(tasks))
                        stage(num,"queued",f"已领取 {len(tasks)} 条候选")
                if not paused:
                    dispatch_checks()
                report(reason or ("工具正在检索" if any(v[0]=="search" for v in active.values()) else "等待工具空位"))
                if not active:
                    if jobs:continue
                    if not met and free_checks()>0 and mem.pending():continue
                    break
                ready=wait(active,return_when=FIRST_COMPLETED).done
                for f in list(active):
                    if f not in ready:continue
                    kind,num,ref=active.pop(f)
                    if kind=="search":searching[ref].remove(num["loop"])
                    try:result=f.result()
                    except Exception as exc:
                        # A failed worker never discards another lane's paid response.
                        if paused is None or isinstance(paused,WaitBudget):paused=exc
                        continue
                    if kind=="search":
                        self.ingest(num,ref,result)
                        self.log("tool",loop=num["loop"],source=ref,finished=True,active=len(searching[ref]),
                                 waiting=len(queues[ref])-len(searching[ref]))
                    elif kind=="link":
                        # Persist the exact metadata and order before a model request.
                        # A process crash after receipt can then reuse that decision.
                        cache.update({r["n"]:r for r in result})
                        self.transition(num,dict(phase="review",pages_checked=True,
                                                      items=[clean(r) for r in result]))
                    elif kind=="review":
                        for r in result:
                            if r["n"] in cache:cache[r["n"]].update(r)
                        self.transition(num,dict(phase="visual",items=[clean(r) for r in result]))
                    else:
                        finish(num,*result)
        report("本轮结算",True)
        rows=mem.queries(turn)
        metrics=[]
        this_round=s["records"][-s["used"]:] if s["used"] else []
        for lane in lanes:
            num=lane["loop"]
            q=[x for x in rows if x["round"]==turn and x["loop"]==num]
            checked=[r for r in this_round if r["round"]==turn and r.get("loop",1)==num]
            # Separate throughput of a worker from yield of the queries it originated.
            won=sum(r["status"]=="入选" for r in checked)
            metrics.append(dict(loop=num,focus=lane["focus"],valid=sum(r["valid"] for r in q),
                           fresh=sum(r["fresh"] for r in q),executed=len(checked),accepted=won,
                           checked=len(checked) if s["reuse"] else sum(r["checked"] for r in q),
                           won=won if s["reuse"] else sum(r["won"] for r in q),
                           failed=bool(q) and all(r["note"].startswith("渠道失败") for r in q)))
        if s["reuse"]:s.pop("branch_round",None)
        else:s["branch_round"]=sorted({num for num,src in s["completed"]})
        feedback=branches.feedback(cfg,s,metrics,mem.pending())
        if self.progress()["met"]:feedback=dict(action="stop",reason="条数和累计时长均已达标")
        s["phase"]="plan"
        s["plans"][-1].update(checked=s["used"],progress=self.progress(),metrics=metrics,feedback=feedback)
        self.save()
        self.log("round_end",round=turn,progress=self.progress(),metrics=metrics,**feedback)
        return feedback

    def run(self):
        while self.st["phase"]!="plan" or (not self.progress()["met"] and len(self.st["records"])<self.cfg["max_checks"]):
            if self.stop and self.stop.is_set():raise StopBudget("已按要求停止，保留断点")
            if self.st["phase"]=="plan":
                if self.st["turn"]>=self.cfg["rounds"]:return "达到检索轮数上限"
                self.planning()
            feedback=self.wave()
            if feedback["action"]=="stop":return feedback["reason"]
        return "数量与累计时长均达标" if self.progress()["met"] else "达到原页核验预算"
