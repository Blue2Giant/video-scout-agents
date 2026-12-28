"""Autonomous keyword -> verified pages -> workbook. No interactive ranking or URL injection."""
from datetime import datetime
import sqlite3, threading, time, signal
import cli_config, capacity, history_index
from coordinator import Coordinator
from funnel import Funnel
from collections import Counter
from pathlib import Path
import math,fcntl
from memory import Memory,encode,batch_lane
from meter import Meter,StopBudget,current_loop,attributable
from fingerprints import VisualIndex,title_matches
from review import visual
from previews import sample
import argparse, json, re, sys, subprocess, os, uuid
from agents import Team, ModelPause
import recovery
from sources import search, ROOT, WORK, SOURCES
from verify import check, flat

def dump(path,data):
    tmp=path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding="utf8")
    tmp.replace(path)


def same(a,b):
    return a["uid"]==b["uid"] or title_matches(a,b)

def goals(cfg,accepted):
    n=len(accepted)
    total=sum(a["seconds"] for a in accepted)
    return dict(count=n,seconds=total,missing=max(0,cfg["count"]-n),
         short_seconds=max(0,cfg["total_seconds"]-total),
         met=n>=cfg["count"] and total>=cfg["total_seconds"])

def export(folder):
    import portable_export
    portable_export.export(folder)
    subprocess.run([sys.executable, ROOT/"src/xlsx_check.py", folder], check=True)

def execute(cfg,folder,team_factory=Team,fetch=search,verify=check,sampler=None,observer=None,after_run=None,stop=None,after_pause=None):
    cfg=dict(cfg)
    inputs=history_index.take_inputs(cfg)
    folder.mkdir(parents=True,exist_ok=bool(cfg.get("resume")))
    with (folder.parent/".scout.lock").open("a+") as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise RuntimeError("已有任务运行中，请等待该任务完成")
        path=folder.parent/"memory.sqlite3"
        mem=Memory(path,cfg,folder.name)
        billing=sqlite3.connect(path,timeout=15,check_same_thread=False)
        try:
            result=loop(cfg,folder,mem,billing,team_factory,fetch,verify,sampler or sample,observer,inputs,stop,after_pause)
        finally:
            with mem.db:mem.release_existing()
            billing.close()
            mem.db.close()
        # Keep the same process lock through export and verification, not the UI linger.
        if after_run:after_run()
        return result

ERROR_EVENTS={"item_error","model_failure","model_retry","model_split","model_skip","model_pause","interrupted"}


def error_record(item):
    """Only internal labels and numbers. Never store requests, links, images or model output."""
    record={k:item[k] for k in ("at","event","role","round","loop","code","n","count","streak","attempt",
                    "delay","source","fallback","known","unknown","reason","stop") if k in item}
    if "ids" in item:record["ids"]=[i for i in item["ids"] if type(i) is int]
    if item.get("failures"):
        from searx_query import ENGINES
        labels=("超时","验证码","限流","访问受限","HTTP 错误","暂不可用","响应异常","请求异常",
                "部分记录格式异常","工具进程异常退出","渠道未就绪","响应格式异常","缺少工具或运行环境",
                "工具调用异常","检索词无效","当前环境未启用")
        record["failures"]=[dict(engine=f["engine"],reason=f["reason"]) for f in item["failures"]
            if isinstance(f,dict) and isinstance(f.get("engine"),str) and f["engine"] in ENGINES|set(SOURCES)
            and f.get("reason") in labels]
    return record


def loop(cfg,folder,mem,billing,team_factory,fetch,verify,sampler,observer,inputs,stop=None,after_pause=None):
    trace_lock=threading.Lock()
    def log(event,**data):
        with trace_lock:
            data.setdefault("loop",current_loop.get())
            item=dict(at=datetime.now().astimezone().isoformat(timespec="milliseconds"),event=event,**data)
            with (folder/"trace.jsonl").open("a",encoding="utf8") as f:f.write(encode(item)+"\n")
            if event in ERROR_EVENTS or (event=="history_index" and data.get("status")=="error"):
                record=error_record(item)
                if event=="history_index":record["code"]="import_error"
                with (folder/"errors.jsonl").open("a",encoding="utf8") as f:
                    f.write(encode(record)+"\n")
            if observer:observer(item)
            if event in ("stage","tool","reserve","index","detail_checks","queue","projection"):return
            extra=data.get("reason") or data.get("stop") or data.get("progress","")
            if "total_tokens" in data:
                extra=f'{data["total_tokens"]} tokens'
                if cfg.get("provider")!=cli_config.PLAN:extra+=f'  ${data["total_usd"]:.6f}'
            print(item["at"][11:19],event,extra,flush=True)

    if cfg.get("resume"):
        st=mem.restore()
        if not st:raise RuntimeError("找不到该任务的 SQLite 断点")
        # Separate a final partial JSON line left by a forced exit from the
        # next event. Never overwrite existing evidence in a previous trace.
        trace=folder/"trace.jsonl"
        if trace.is_file() and trace.stat().st_size:
            with trace.open("ab+") as f:
                f.seek(-1,2)
                if f.read(1)!=b"\n":f.write(b"\n")
        log("resume",round=st["turn"],phase=st["phase"])
    else:
        mem.purge_expired()
        st=dict(turn=0,records=[],phase="plan",stats={},plans=[],used=0)
        log("start",parameters=cfg,provider=cfg["provider"],model=cfg["model"],memory=mem.space,prior_pending=mem.pending())
    with mem.db:
        baseline=history_index.build(mem.db,mem.job,folder.parent,inputs,st.get("history",{}),log,cfg=cfg)
        hidden=mem.hide_existing()
        if baseline:
            baseline["hidden"]=hidden
            from source_index import channel_hit
            import works_index
            matcher=works_index.load(mem) if cfg.get("work_filter") else None
            baseline["retained"]=sum(1 for r in st["records"] if r["status"]=="入选" and
                (history_index.matches(mem,r) or (matcher and matcher.reason(r)) or
                 (cfg.get("channel_filter") and channel_hit(mem,r))))
            st["history"]=baseline
        mem.save(st)
    if baseline:
        log("history_index",status="ready",**baseline)
        print(f'历史基线 {baseline["indexed"]:,} 个 ID，库存命中 {hidden:,} 条，不计入新增目标。',flush=True)
        if baseline["retained"]:
            print(f'原任务已入选的 {baseline["retained"]} 条与补充索引重合，仍按原进度保留。如只需新增，请另用 --continue-from。',flush=True)
    dump(folder/"config.json",cfg)
    meter=Meter(billing,mem.job,cfg,log)
    if cfg.get("retry_unknown"):
        with billing:
            billing.execute("""UPDATE calls SET key=key||':'||rowid WHERE job=?
                    AND status='reserved' AND instr(key,':')=0""",(mem.job,))
    records=st["records"]
    cursor=selected=seconds=0
    lane_seconds=Counter()
    def progress():
        nonlocal cursor,selected,seconds
        for row in records[cursor:]:
            if row["status"]=="入选":
                selected+=1
                seconds+=row["seconds"]
                lane_seconds[row.get("loop",1)]+=row["seconds"]
        cursor=len(records)
        return dict(count=selected,seconds=seconds,missing=max(0,cfg["count"]-selected),
                    short_seconds=max(0,cfg["total_seconds"]-seconds),
                    met=selected>=cfg["count"] and seconds>=cfg["total_seconds"])
    def checkpoint(stop_reason=""):
        now=progress()
        usage=meter.snapshot()
        lanes=[dict(loop=row["loop"],seconds=lane_seconds[row["loop"]],tokens=row["tokens"],
                    reserved_tokens=row["reserved_tokens"]) for row in usage["lanes"]]
        dump(folder/"checkpoint.json",dict(config=cfg,phase=st["phase"],round=st["turn"],stop=stop_reason,
            inflight=sum(len(j["items"]) for j in st.get("jobs",{}).values()),
            checked=len(records),progress=now,pending=mem.pending(),funnel=funnel.rows,
            lanes=lanes if attributable(usage) else [],
            confirmed_tokens=usage["tokens"],reserved_tokens=usage["reserved_tokens"],
            tokens=usage["tokens"]+usage["reserved_tokens"],usd=round(usage["usd"]+usage["reserved_usd"],10)))
    prior=[]
    queries=[]
    if cfg.get("resume"):
        queries=mem.queries()
        for num in range(1,cfg["loops"]+1):
            done=[r for r in records if r.get("loop",1)==num]
            probes=[q for q in queries if q["loop"]==num]
            prior.append(dict(loop=num,checked=len(done),won=sum(r["status"]=="入选" for r in done),
                              seconds=sum(r["seconds"] for r in done if r["status"]=="入选"),
                              raw=sum(r["rows"] for r in probes),fresh=sum(r["fresh"] for r in probes)))
    funnel=Funnel(cfg["vision"],queries,records)
    log("ledger",usage=meter.snapshot(),progress=progress(),checked=len(records),pending=mem.pending(),
        funnel={key:row.copy() for key,row in funnel.rows.items()},
        prior=prior,queries=queries[-60:],query_count=len(queries),duplicates=st["stats"].get("duplicates",0),
        existing_duplicates=st["stats"].get("existing_duplicates",0),
        history_rejected=sum(r["status"]=="历史排除" for r in records))
    error=None
    team=outputs=None
    try:
        if not cfg.get("demo"):
            from interim import Outputs
            outputs=Outputs(folder,cfg,records,log)
        if cfg.get("resume") and recovery.outstanding(billing,mem.job):
            raise StopBudget("存在回执未知的请求，保留估算额度，停止自动重发")
        if stop and stop.is_set():raise StopBudget("已按要求停止，保留断点")
        team=team_factory(log)
        team.meter=meter
        if isinstance(team,Team):
            team.stop=stop
            team.set_parallelism(cfg)
        reason=Coordinator(cfg,st,mem,team,VisualIndex(mem),log,progress,checkpoint,
                           fetch,verify,sampler,visual,funnel,stop=stop,
                           on_accept=outputs.accepted if outputs else None).run()
    except StopBudget as e:reason=str(e)
    except Exception as e:
        if isinstance(e,ModelPause):
            reason=str(e)+"。已保存断点。"
        elif isinstance(e,(RuntimeError,ValueError)) and str(e).startswith(
                ("模型配置未完成","API Key 缺失","断点")):
            reason=str(e)
        elif isinstance(e,sqlite3.Error):
            reason="记忆库写入异常，已暂停。请检查磁盘和 SQLite 断点。"
        else:
            reason="调用中断，已保存断点 "+type(e).__name__
        error=e
    finally:
        if outputs:outputs.close()
        if isinstance(team,Team) and getattr(team,"client",None):team.client.close()
    if cfg.get("max_per_author") and st["phase"]=="plan":
        with mem.db:mem.release_limited()
    stats=Counter(st["stats"])
    stats.update(checked=len(records),unqueued=mem.pending())
    checkpoint(reason)
    records.sort(key=lambda x:x["n"])
    result=dict(config=cfg,provider=cfg["provider"],model=cfg["model"],completed=datetime.now().astimezone().isoformat(timespec="seconds"),
               status=progress(),stop=reason,funnel=funnel.rows,history=baseline,supply=mem.supply(),diversity=mem.diversity(),channels=mem.queries(),stats=dict(stats),plans=st["plans"],usage=meter.summary(),
               records=records,selected=[a["n"] for a in records if a["status"]=="入选"],rounds=st["turn"],memory=mem.space)
    dump(folder/"report.json",result)
    if error and after_pause:
        try:after_pause()
        except Exception as exc:print("阶段结果导出失败，原始断点仍保留",type(exc).__name__,flush=True)
    saved_items=Counter()
    for key,work in st.get("jobs",{}).items():saved_items[str(batch_lane(key))]+=len(work["items"])
    log("finished" if not error else "interrupted",round=st["turn"],stop=reason,progress=progress(),usage=meter.snapshot(),checked=len(records),pending=mem.pending(),
        saved_items=dict(saved_items),
        supply=result["supply"],diversity=result["diversity"])
    if error:
        if not cfg.get("demo"):
            print(f"断点 {mem.job} · 运行 video-scout 后在「全部任务」中选择「断点续跑」。",flush=True)
        raise error
    return result

class FormParser(argparse.ArgumentParser):
    def error(self,message):
        raise ValueError(message)


STAGE_WORKERS=("link_workers","review_workers","vision_workers")


def stage_workers(cfg,parser):
    """Derive unselected stage limits from this job's saved or requested loop count."""
    loops=cfg.setdefault("loops",1)
    if type(loops) is not int or not 1<=loops<=10:parser.error("Loop 范围是 1 到 10")
    for name in STAGE_WORKERS:
        if cfg.get(name) is None:cfg[name]=loops
        if type(cfg[name]) is not int or not 1<=cfg[name]<=10:
            parser.error("链接核验、元信息初审和画面复审的并发数应为 1 到 10")


def parse(argv=None, *, form=False):
    parser=FormParser if form else argparse.ArgumentParser
    p=parser(prog="video-scout",allow_abbrev=False,description="定向视频寻源 · video-scout configure 设置网关，--provider codex-enterprise 使用企业 Codex")
    cli_config.add_arguments(p)
    p.add_argument("--ui",action="store_true",help="打开自然语言寻源窗口。直接运行 video-scout 也可以")
    p.add_argument("--existing",metavar="FILE_OR_SHEET",action="append",default=[],help="启动前排除已有 CSV、XLSX 或 Google Sheet 中的视频，可重复")
    p.add_argument("--google-token-env",metavar="NAME",help="私有 Google Sheet 的只读 OAuth 访问令牌环境变量名")
    p.add_argument("--continue-from",metavar="ID",action="append",default=[],help="旧任务入选和历史基线作排除集，另开增量任务，支持 latest 或 all，可重复")
    p.add_argument("--index-only",action="store_true",help="只预检已有数据，不运行模型或搜索")
    p.add_argument("--index-output",metavar="PATH",help="预检时保存独立的 .sqlite3 索引，禁止覆盖")
    p.add_argument("--work-filter",action="store_true",help="按历史作品名称、别名进行额外排重")
    p.add_argument("--channel-filter",action="store_true",help="排除表中列出的 YouTube 频道及其所有视频")
    p.add_argument("--uncapped",action="store_true",help="显式关闭本地 Token 与费用上限，保留计量和核验限额")
    p.add_argument("--list-sessions",action="store_true",help="列出本机历史任务及进度")
    p.add_argument("--flow",action="store_true",help="打开离线版调度流程图")
    p.add_argument("--plan-only",action="store_true",help="本地估算需要多少条、核验量及本次预算能否覆盖")
    p.add_argument("--avg-minutes",type=float,default=15,help="容量测算假设的入选平均分钟数，不用于筛选")
    p.add_argument("--pass-rate",type=float,default=.15,help="容量测算假设的核验通过率，默认 0.15")
    p.add_argument("--language",dest="languages",action="append",default=[],help="检索语言偏好，可重复")
    p.add_argument("--facet",dest="facets",action="append",default=[],help="优先覆盖的子类或场景，可重复")
    p.add_argument("--max-per-author",type=int,default=0,help="每个站点每位作者的入选上限，0 表示不限")
    p.add_argument("--queue-high",type=int,help="候选库存高水位，达到后暂停派发新检索")
    p.add_argument("--prefetch-pages",type=int,help="每轮每个分支在每个检索渠道最多发出的页数，1 到 4")
    p.add_argument("--link-workers",type=int,help="并行链接核验数，1 到 10，默认等于 Loop 数")
    p.add_argument("--review-workers",type=int,help="并行元信息初审批次，1 到 10，默认等于 Loop 数")
    p.add_argument("--vision-workers",type=int,help="并行画面复审数，1 到 10，默认等于 Loop 数")
    p.add_argument("--loops",type=int,default=3,help="并发检索分支 1 到 10，默认 3")
    p.add_argument("--patience",type=int,default=2,help="换词后连续无入选且无库存的早停轮数，0 关闭")
    p.add_argument("--total-hours",type=float,help="累计整片小时数，可用小数，与 --total-seconds 二选一")
    p.add_argument("--demo",action="store_true",help="离线游泳示例，模拟回执，无真实费用")
    p.add_argument("--replay",metavar="RUN_ID",help="从已保存的 trace 生成可离线回放的网页")
    p.add_argument("--no-dashboard",action="store_true",help="只运行命令行，不启动网页")
    p.add_argument("--no-open",action="store_true",help="显示本机地址但不自动打开浏览器")
    p.add_argument("--port",type=int,default=0,help="本机网页端口，默认自动分配")
    p.add_argument("--linger",type=int,default=90,help="运行结束后网页保留秒数，默认 90")
    p.add_argument("--resume",metavar="RUN_ID",help="从原任务断点续跑")
    p.add_argument("--retry-unknown",action="store_true",help="允许重发无回执请求，旧预留继续占用预算")
    p.add_argument("--fresh",action="store_true",help="新建独立记忆空间")
    p.add_argument("--vision",choices=["strict","metadata"],default="strict")
    p.add_argument("--min-novelty",type=float,default=.2)
    p.add_argument("--checks-per-round",type=int)
    p.add_argument("--expand-each-round",action="store_true",help="即使有库存也每轮重新规划")
    p.add_argument("--budget-usd",type=float,help="仅 API 网关可用，美元累计上限含已结算与预留费用")
    p.add_argument("--token-budget",type=int,help="本地累计 Token 目标。仅 API 网关从无限额切换到有限额时还需指定 --budget-usd")
    p.add_argument("topic",nargs="?",help="主题或关键词")
    p.add_argument("--scope",default="",help="类目定义及语义排除项")
    p.add_argument("--count",type=int,default=5)
    p.add_argument("--min-seconds",type=int,default=0)
    p.add_argument("--max-seconds",type=int,default=0)
    p.add_argument("--total-seconds",type=int,default=0)
    p.add_argument("--max-checks",type=int)
    p.add_argument("--rounds",type=int)
    p.add_argument("--must",action="append",default=[],help="必含词，可重复")
    p.add_argument("--exclude",action="append",default=[],help="排除词，可重复")
    p.add_argument("--platform",dest="platforms",type=capacity.platform_name,action="append",help="可重复，youtube 或 yt 限定 YouTube 并默认并行启用 Agent Reach 与 SearXNG",choices=["B站","YouTube","央视","Olympics","Vimeo"],default=[])
    p.add_argument("--channel",dest="channels",action="append",choices=SOURCES)
    args=list(sys.argv[1:] if argv is None else argv)
    flags={x.split("=")[0] for x in args if x.startswith("--")}
    a=p.parse_args(args)
    if not a.resume:
        a.worker_overrides=[k for k in STAGE_WORKERS if getattr(a,k) is not None]
        stage_workers(vars(a),p)
    if a.ui:
        if a.topic or flags-{"--ui","--port","--no-open","--google-token-env"}:
            p.error("窗口模式支持 --port、--no-open 和 --google-token-env，其余条件在窗口内设置")
        if not 0<=a.port<=65535:p.error("请检查端口")
        if a.google_token_env and not re.fullmatch("[A-Za-z_][A-Za-z0-9_]*",a.google_token_env):
            p.error("--google-token-env 只能接收环境变量名")
        return vars(a)
    if sum(bool(x) for x in (a.flow,a.list_sessions,a.index_only,a.plan_only,a.replay,a.demo,a.resume))>1:
        p.error("请选择一种运行模式")
    if a.google_token_env and not re.fullmatch("[A-Za-z_][A-Za-z0-9_]*",a.google_token_env):
        p.error("--google-token-env 只能接收环境变量名")
    if a.index_output and not a.index_only:p.error("--index-output 仅用于 --index-only")
    if a.uncapped and (a.token_budget is not None or a.budget_usd is not None or a.resume):
        p.error("--uncapped 仅用于新任务，不与预算参数同时使用")
    if a.flow or a.list_sessions:return vars(a)
    if cli_config.is_plan() and a.budget_usd is not None:
        p.error("Codex 企业通道使用工作区额度，无法按美元限额。请用 --token-budget 并核对企业工作区额度。")
    if a.demo or a.replay:
        if a.existing or a.continue_from:p.error("演示或回放不能导入历史数据")
    a.channels_explicit=bool(a.channels)
    if a.resume and a.continue_from:p.error("--resume 累计原进度，--continue-from 单独计算新增，请二选一")
    try:
        if a.continue_from:
            if "all" in a.continue_from:
                if not a.index_only and not a.topic:p.error("合并所有历史任务时请明确指定本次主题")
                previous=list(history_index.sessions(ROOT/"runs"))
                if not previous:p.error("本机没有可用于排重的历史任务")
            else:
                previous=[history_index.resolve(ROOT/"runs",s) for s in a.continue_from]
            a.continue_from=list(dict.fromkeys(job for job,_ in previous))
            if not a.topic and not a.index_only:
                first=previous[0][1]
                a.topic=first["topic"]
                for k in ("scope","must","exclude","platforms","channels","min_seconds","max_seconds","vision","facets","languages","max_per_author"):
                    flag="--"+dict(platforms="platform",channels="channel",facets="facet",languages="language").get(k,k.replace("_","-"))
                    if flag not in flags and k in first and not (k=="channels" and "--platform" in flags):
                        if k=="channels":
                            a.channels_explicit=first.get("channels_explicit",False)
                            a.channels=capacity.inherited(first)
                        else:setattr(a,k,first[k])
        if a.resume:a.resume,saved=history_index.resolve(ROOT/"runs",a.resume)
    except ValueError as exc:p.error(str(exc))
    if a.index_only:
        if not a.continue_from and not a.existing:p.error("请用 --existing 或 --continue-from 指定历史数据")
        return vars(a)
    if a.prefetch_pages is not None and not 1<=a.prefetch_pages<=4:
        p.error("预取页数应为 1 到 4")
    if a.queue_high is not None and not 1<=a.queue_high<=100000:p.error("候选高水位须在 1 到 100000")
    if not 0<a.pass_rate<=1 or not 0<a.avg_minutes<=1e7 or a.max_per_author<0:p.error("请检查通过率、均长和作者上限")
    if a.plan_only and (a.resume or a.replay or a.demo):p.error("容量测算需要新任务参数")
    for values in (a.languages,a.facets):
        if len(values)>32 or any(not flat(v) or len(v)>40 for v in values):p.error("语言或方向最多 32 项，每项 1 到 40 字")
        values[:]=list(dict.fromkeys(values))
    if a.patience<0:p.error("patience 不能为负")
    if not 0<=a.port<=65535 or a.linger<0:p.error("请检查端口和网页保留时间")
    if a.total_hours is not None:
        if not any(x.split("=")[0]=="--count" for x in (sys.argv[1:] if argv is None else argv)):a.count=1
        if not 0<a.total_hours<=1e9 or a.total_seconds:p.error("请指定有效小时数，不要同时指定秒数")
        a.total_seconds=math.ceil(a.total_hours*3600)
    del a.total_hours
    if a.demo and (a.resume or a.replay or a.topic):p.error("演示与真实任务不能混用")
    if a.demo:a.topic="游泳"
    if a.replay:
        if a.resume or a.topic or not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{6}",a.replay):p.error("请提供正确的回放任务目录名")
        return vars(a)
    if a.resume:
        if a.topic or not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{6}",a.resume):p.error("请只传入原任务目录名与预算参数")
        path=ROOT/"runs"/a.resume/"config.json"
        if not path.is_file():p.error("旧报告没有可恢复的断点，请改用 --continue-from")
        routes=capacity.inherited(saved)
        if routes!=saved.get("channels"):
            saved.setdefault("memory_channels",saved.get("channels",[]))
            saved["channels"]=routes
        old_scheduler="prefetch_pages" not in saved
        worker_flags={"--"+key.replace("_","-") for key in STAGE_WORKERS}
        if flags-worker_flags-{"--loops","--resume","--existing","--work-filter","--channel-filter","--google-token-env","--total-hours","--total-seconds","--count","--rounds","--max-checks","--token-budget","--budget-usd","--no-dashboard","--no-open","--port","--linger","--retry-unknown"}:
            p.error("恢复保留原筛选条件。换平台或筛选条件请用 --continue-from")
        for k in ("rounds","max_checks","count","total_seconds"):
            if k=="count" and "--count" not in flags:continue
            if k=="total_seconds" and not {"--total-hours","--total-seconds"} & flags:continue
            x=getattr(a,k)
            if x is not None:
                if x<saved[k] or not math.isfinite(x):p.error("恢复时只能增加执行上限和累计目标")
                saved[k]=x
        if saved.get("demo"):p.error("不能恢复演示任务")
        if cli_config.is_plan() or saved.get("provider")==cli_config.PLAN:
            if (not cli_config.is_plan() or saved.get("provider")!=cli_config.PLAN
                    or saved.get("plan_id")!=cli_config.settings()["plan_id"]):
                p.error("请用原服务商和原 Codex 企业凭据恢复。切换计费方式请另建任务，用 --continue-from 复用排重清单。")
        for k,v in cli_config.settings().items():
            if saved.get(k,v)!=v:p.error("请用原模型、网关与费率恢复，以免混用预算")
            saved[k]=v
        if flags & {"--budget-usd","--token-budget"}:
            from meter import resume_limits
            try:saved.update(resume_limits(ROOT/"runs"/"memory.sqlite3",a.resume,saved,a.token_budget,a.budget_usd))
            except ValueError as exc:p.error(str(exc))
        if "--loops" in flags:
            if a.loops < saved.get("loops",1):
                p.error("恢复保留原筛选条件，已有分支只能增加")
            saved["loops"]=a.loops
        # Older checkpoints store effective limits without recording which were manual.
        overrides=set(saved.get("worker_overrides",[k for k in STAGE_WORKERS if saved.get(k) is not None]))
        for key in STAGE_WORKERS:
            if getattr(a,key) is not None:
                saved[key]=getattr(a,key)
                overrides.add(key)
            elif key not in overrides:
                saved[key]=None
        saved["worker_overrides"]=sorted(overrides)
        stage_workers(saved,p)
        saved.setdefault("patience",2)
        for key,default in dict(languages=[],facets=[],max_per_author=0,queue_high=None,
                prefetch_pages=1,bulk=False,plan_only=False).items():
            saved.setdefault(key,default)
        saved.update({k:getattr(a,k) for k in ("no_dashboard","no_open","port","linger","demo","replay")})
        if saved.pop("campaign",None) and not saved.get("campaign_topics"):
            # Preserve the option to continue the group after a solo recovery.
            tail,_=recovery.campaign_tail(a.resume,dict(saved,campaign=True),
                                         list(history_index.sessions(ROOT/"runs")))
            if tail:saved.update(campaign_id=a.resume,campaign_topics=[saved["topic"],*tail])
        for name in ("work_filter","channel_filter"):
            if getattr(a,name):saved[name]=True
        saved.update(resume=a.resume,retry_unknown=a.retry_unknown,existing=a.existing,google_token_env=a.google_token_env)
        if saved["count"]>=40 or saved["total_seconds"]>=18000:
            saved["bulk"]=True
            if old_scheduler:saved["prefetch_pages"]=3
        return saved
    if a.budget_usd is None:a.budget_usd=max(.5,.04*a.count)
    if a.token_budget is None:a.token_budget=max(100000,12000*a.count)
    if not 0<a.budget_usd<math.inf or a.token_budget<=0 or not 0<=a.min_novelty<=1:p.error("请检查模型预算和新增率")
    if a.checks_per_round is not None and a.checks_per_round<1:p.error("每轮核验上限应大于零")
    if not a.topic or not flat(a.topic) or len(a.topic)>100 or a.topic.strip().startswith("-"):p.error("主题需为1至100字的有效关键词")
    if a.count<1 or min(a.min_seconds,a.max_seconds,a.total_seconds)<0 or 0<a.max_seconds<a.min_seconds:p.error("请检查条数或单条时长范围")
    a.bulk=a.total_seconds>=5*3600 or a.count>=40 or (a.prefetch_pages or 0)>1
    if a.prefetch_pages is None:a.prefetch_pages=3 if a.bulk else 1
    if a.uncapped and a.max_checks is None:
        a.max_checks=max(30,math.ceil(max(a.count,a.total_seconds/900)*2/.15))
    if a.max_checks is None:
        a.max_checks=max(30,5*a.count)
        if a.bulk and a.total_seconds:
            # Only use already configured budgets. Never multiply a token cap by requested hours.
            a.max_checks=max(a.max_checks,min(max(1,a.token_budget//800),math.ceil(a.total_seconds/60)))
    if a.bulk and a.rounds is None:
        a.rounds=max(3,math.ceil(a.max_checks/(a.checks_per_round or max(24,6*a.loops))))
    if a.rounds is None:a.rounds=max(3,(a.count+9)//10)
    if a.uncapped:a.token_budget,a.budget_usd=0,0.0
    if cli_config.is_plan():a.budget_usd=0.0
    if a.rounds<1 or a.max_checks<1:p.error("预算须为正整数")
    a.platforms=list(dict.fromkeys(a.platforms))
    try:a.channels=capacity.routes(a.platforms,a.channels)
    except ValueError as exc:p.error(str(exc))
    if (not a.plan_only and a.platforms and a.vision=="strict" and
        not set(a.platforms).intersection(capacity.DIRECT)):
        p.error("所选平台均缺少已接入的公开时间轴，请调整平台或明确选择 --vision metadata")
    if len(a.scope)>800 or sum(map(len,a.must+a.exclude))>600:p.error("请精简类目说明或过滤词")
    return dict(vars(a),**cli_config.settings())


def main(argv):
    import live
    args=cli_config.main(argv)
    if not args or args[0]=="ui":args=["--ui",*args[1:]]
    cfg=parse(args)
    if cfg.get("ui"):
        from studio import launch
        return launch(sys.modules[__name__],cfg)
    if cfg.get("flow"):
        flow=ROOT/"static"/"flow.html"
        print(flow)
        if not cfg["no_open"]:live.open_page(flow.as_uri())
        return 0
    if cfg.get("list_sessions"):
        history_index.list_sessions(ROOT/"runs")
        return 0
    if cfg.get("index_only"):
        history_index.preflight(ROOT/"runs",cfg)
        return 0
    if cfg.get("plan_only"):
        capacity.explain(cfg)
        return 0
    if cfg.get("replay"):
        folder=ROOT/"runs"/cfg["replay"]
        if not (folder/"trace.jsonl").is_file():raise SystemExit("未找到回放记录")
        path=live.offline(folder)
        print(path)
        if not cfg["no_open"]:live.open_page(path.as_uri())
        return 0
    if not cfg["demo"]:cli_config.require_access()
    panel,options=prepare(cfg)
    if not cfg["no_dashboard"]:panel.start()
    stop=threading.Event()
    def request_stop(*_):
        stop.set()
    prior_signal=None
    try:
        if threading.current_thread() is threading.main_thread():
            prior_signal=signal.signal(signal.SIGINT,request_stop)
            print("按 Ctrl+C 停止派单，等待在途请求结算并保存断点。",flush=True)
        try:
            import control
            with control.publish(panel,stop):r=run_job(cfg,panel,options,stop=stop)
        finally:
            if prior_signal is not None:signal.signal(signal.SIGINT,prior_signal)
        if panel.server and cfg["linger"] and not stop.is_set():
            print("网页保留",cfg["linger"],"秒，按 Ctrl+C 可退出。",flush=True)
            try:time.sleep(cfg["linger"])
            except KeyboardInterrupt:pass
        return 0 if r["status"]["met"] else 2
    finally:panel.close()


def prepare(cfg):
    import live
    options={}
    if cfg["demo"]:
        from replay import demo
        options=demo(cfg)
    folder=ROOT/("demos" if cfg["demo"] else "runs")/(cfg["resume"] or datetime.now().strftime("%Y%m%d-%H%M%S")+"-"+uuid.uuid4().hex[:6])
    print("输出目录",folder,flush=True)
    budget="本地 Token 和费用不限" if cfg.get("uncapped") else f'上限 {cfg["token_budget"]:,} Token / ${cfg["budget_usd"]:g}'
    if cfg.get("provider")==cli_config.PLAN:
        limit="未设本地 Token 上限" if cfg.get("uncapped") else f'本地目标 {cfg["token_budget"]:,} Token'
        budget=limit+"，在途请求可能超出。按企业工作区计量，权限说明 https://developers.openai.com/codex/enterprise/access-tokens"
    print("离线模拟，不会产生费用" if cfg["demo"] else f'{cfg["provider"]} / {cfg["model"]} · {cfg["loops"]} Loop · {budget}',flush=True)
    if cfg.get("bulk") and not cfg.get("demo"):
        projection=capacity.forecast(cfg)
        print(f'按均长 {projection["avg_seconds"]/60:g} 分钟、通过率 {projection["pass_rate"]:.0%} 估计需核验 {projection["expected_checks"]:,} 条，本次上限 {projection["checks_limit"]:,} 条。',flush=True)
    panel=live.Panel(cfg,folder)
    if cfg.get("provider")==cli_config.PLAN:panel.data["plan_account"]=cli_config.plan_account()
    return panel,options


def run_job(cfg,panel,options,stop=None,observer=None):
    import live
    folder=panel.folder
    def publish():
        if not cfg["demo"]:
            panel.status("exporting")
            export(folder)
            subprocess.run([sys.executable,ROOT/"src/audit_memory.py",folder],check=True)
            print(folder/"视频寻源.xlsx",flush=True)
        panel.status("finished")
        if not cfg["demo"]:
            print(live.offline(folder),flush=True)
    def partial():
        if cfg["demo"]:return
        import portable_export, xlsx_check
        portable_export.export(folder)
        xlsx_check.check(folder)
        panel.partial_ready()
        print("已导出阶段结果",folder/"视频寻源.xlsx",flush=True)
    r=execute(cfg,folder,observer=observer or panel.apply,after_run=publish,after_pause=partial,stop=stop,**options)
    result=r["status"]
    costs=r["usage"]["confirmed"]
    expense="" if cfg.get("provider")==cli_config.PLAN else f'估算 ${costs["usd"]:.6f}，'
    print(f'入选 {result["count"]} 条，整片 {result["seconds"]:,} 秒，差 {result["short_seconds"]:,} 秒。'
          f'已回执 {costs["tokens"]:,} Token，{expense}待核 {costs["reserved"]} 次。',flush=True)
    return r

if __name__=="__main__":
    try:sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:sys.exit(130)
    except (ValueError,RuntimeError) as e:sys.exit(str(e))
