"""Read-only public dashboard for a saved job, including pre-database reports."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime
from functools import lru_cache
import json
from pathlib import Path
import sqlite3

import history_index
import funnel
import interim
import live
from meter import committed_usage
import recovery


# Never retain the entire report or log of a long campaign. The first fields
# of a report contain the configuration and progress, before the large arrays.
TRACE_LIMIT=8*1024**2
JSON_LIMIT=4*1024**2
BAD=(OSError,ValueError,KeyError,IndexError,TypeError,AttributeError,OverflowError,RecursionError)


def lifecycle(stop,met,interrupted=False):
    reason=stop or ""
    if interrupted or any(x in reason for x in ("中断","未确认的请求","回执未知","未得到有效判断","模型请求失败","已暂停")):
        return "interrupted"
    if any(x in reason for x in ("按要求停止","手动暂停","用户暂停","按要求暂停")):
        return "paused"
    if met is True:return "completed"
    return "archived" if met is None else "partial"


def _document(path):
    if not path.is_file():return {}
    try:
        with path.open("rb") as stream:
            if path.stat().st_size<=JSON_LIMIT:
                data=json.load(stream)
                return data if isinstance(data,dict) else {}
            # Only decode complete top-level fields of a large legacy report.
            prefix=stream.read(128*1024).decode("utf8",errors="ignore").strip()
        result={}
        if prefix.startswith("{"):
            decoder=json.JSONDecoder()
            rest=prefix[1:].lstrip()
            while rest:
                try:
                    key,end=decoder.raw_decode(rest)
                    rest=rest[end:].lstrip()
                    if not rest.startswith(":") or key in ("channels","records","plans"):break
                    rest=rest[1:].lstrip()
                    field,end=decoder.raw_decode(rest)
                    result[key]=field
                    rest=rest[end:].lstrip()
                    if not rest.startswith(","):break
                    rest=rest[1:].lstrip()
                except ValueError:break
        return result
    except BAD:return {}


def _trace(panel,path):
    """Project events through the normal public allowlist, never expose raw events."""
    complete=True
    with path.open("rb") as f:
        if path.stat().st_size>TRACE_LIMIT:
            f.seek(-TRACE_LIMIT,2)
            f.readline()
            complete=False
        for line in f:
            try:
                item=json.loads(line)
                # Early trace versions did not have prices on model events.
                if item["event"] in live.NAMES and "usd" not in item:continue
                panel.apply(item)
            except BAD:
                # A partial final line can remain after a process exits abruptly.
                complete=False
    return complete


def _usage(s,cp,report):
    usage=report.get("usage") or {}
    if isinstance(usage.get("confirmed"),dict):
        s["usage"].update(live._usage(usage["confirmed"]))
    elif usage.get("tokens") is not None and not usage.get("reserved"):
        s["usage"].update(tokens=usage["tokens"],usd=usage.get("usd"))
    if "confirmed_tokens" in cp:
        if (s["usage"].get("tokens")!=cp["confirmed_tokens"] or
                s["usage"].get("reserved_tokens")!=cp.get("reserved_tokens")):
            # checkpoint.usd includes holds and cannot be split without a ledger.
            s["usage"].update(roles=[],usd=None if cp.get("reserved_tokens") else cp.get("usd"),
                              reserved_usd=None if cp.get("reserved_tokens") else 0)
            s["usage"].pop("lanes",None)
        s["usage"].update(tokens=cp["confirmed_tokens"],reserved_tokens=cp.get("reserved_tokens"))
    elif "tokens" in cp and not usage and not s["usage"].get("reserved"):
        s["usage"].update(tokens=cp["tokens"],usd=cp.get("usd"))


def _database(root,job,cfg,s):
    """Reconcile totals against one committed database snapshot without running migrations."""
    path=root/"memory.sqlite3"
    if not path.is_file():return {}
    # Do not create WAL sidecars in a copied or standalone, checkpointed archive.
    wal=root/"memory.sqlite3-wal"
    opts="?mode=ro" if wal.is_file() and wal.stat().st_size else "?mode=ro&immutable=1"
    with closing(sqlite3.connect(path.resolve().as_uri()+opts,uri=True,timeout=1)) as db:
        db.execute("BEGIN")
        g,u=s["progress"],s["usage"]
        # Same reconciliation as Studio.home. An absent checkpoint must not
        # suppress recovery of the actual count from the results table.
        info=recovery._details(db,job,cfg,dict(checked=g.get("checked"),stop=s["stop"]))
        if not info:return {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='calls' AND type='table'").fetchone():
            amounts=committed_usage(db,job)
            if any(u.get(k)!=amounts[k] for k in ("tokens","reserved_tokens","usd","reserved_usd")):
                u.update(roles=[])
                u.pop("lanes",None)
            u.update({k:amounts[k] for k in ("tokens","usd","reserved_tokens","reserved_usd")})
            u["reserved"]=db.execute("SELECT count(*) FROM calls WHERE job=? AND status='reserved'",(job,)).fetchone()[0]
        for key,field in (("won","count"),("collected","seconds"),("checked","checked"),
                          ("pending","pending"),("inflight","inflight")):
            if key in info:g[field]=info[key]
        # A long job may have no ledger in the retained tail of the trace.
        # Rebuild older or stale projections once, inside this same read transaction.
        try:
            raw=db.execute("SELECT coalesce(sum(raw),0) FROM probes WHERE job=?",(job,)).fetchone()[0]
            if ("funnel" not in s or sum(r["raw"] for r in s["funnel"].values())!=raw
                    or sum(r["checked"] for r in s["funnel"].values())!=g["checked"]):
                queries=(dict(id=i,loop=lane,rows=n,valid=v,fresh=f) for i,lane,n,v,f in db.execute(
                    "SELECT id,lane,raw,valid,fresh FROM probes WHERE job=?",(job,)))
                records=(json.loads(r[0]) for r in db.execute("SELECT data FROM results WHERE job=?",(job,)))
                s["funnel"]=funnel.public(funnel.Funnel(s["vision"],queries,records).rows)
        except (*BAD,sqlite3.Error):
            pass  # Older archives may lack the probe or result tables.
        s["round"]=info["turn"]
        if info["has_history"]:s["history"].update(status="ready",indexed=info["indexed"])
        return info


def _lanes(s,cp,report):
    g,lanes=s["progress"],s["loops"]
    # A complete trace has already populated the lane counters. A partial
    # trace or a legacy export must not assign all work to the first lane.
    if len(lanes)==1:
        lanes[0].update(won=g["count"],checked=g["checked"],seconds=g["seconds"])
    elif sum(r["checked"] for r in lanes)!=g["checked"] or sum(r["seconds"] or 0 for r in lanes)!=g["seconds"]:
        for row in lanes:row.update(checked=None,won=None,seconds=None,added_seconds=None)
        records=report.get("records") or []
        if len(records)==g["checked"] and all(1<=r.get("loop",0)<=len(lanes) for r in records):
            for row in lanes:
                rows=[r for r in records if r["loop"]==row["loop"]]
                wins=[r for r in rows if r.get("status")=="入选"]
                row.update(checked=len(rows),won=len(wins),seconds=sum(r["seconds"] for r in wins))
    saved=cp.get("lanes",[])
    u=s["usage"]
    if (saved and [r["loop"] for r in saved]==list(range(len(lanes)+1)) and
            sum(r["seconds"] for r in saved)==g["seconds"] and sum(r["tokens"] for r in saved)==u.get("tokens") and
            sum(r["reserved_tokens"] for r in saved)==u.get("reserved_tokens")):
        for row,item in zip(lanes,saved[1:]):row["seconds"]=item["seconds"]
        if not u.get("lanes"):
            u["lanes"]=[{k:r[k] for k in ("loop","tokens","reserved_tokens")} for r in saved]


def _version(path):
    if path.is_symlink():raise ValueError("任务文件不能是符号链接")
    if not path.is_file():return None
    stat=path.stat()
    return stat.st_ino,stat.st_size,stat.st_mtime_ns


def snapshot(root,job):
    """Return a bounded dashboard snapshot for one explicit ID, never 'latest'."""
    if not isinstance(job,str) or not history_index.RUN.fullmatch(job):
        raise ValueError("请选择历史任务")
    root=Path(root)
    folder=root/job
    if folder.is_symlink() or not folder.is_dir():raise ValueError("找不到历史任务")
    try:
        versions=tuple(_version(folder/name) for name in (
            "config.json","checkpoint.json","trace.jsonl","report.json","视频寻源.xlsx","已入选.csv","阶段结果.xlsx"))
        versions+=tuple(_version(root/name) for name in ("memory.sqlite3","memory.sqlite3-wal","memory.sqlite3-shm"))
        return deepcopy(_read(root,job,versions))
    except BAD:
        raise ValueError("未找到可用的历史记录，请检查任务目录") from None


@lru_cache(maxsize=8)
def _read(root,job,versions):
    folder=root/job
    original=_document(folder/"config.json")
    cp=_document(folder/"checkpoint.json")
    report=_document(folder/"report.json")
    cfg=original or report.get("config") or cp.get("config")
    if not cfg or cfg.get("demo") or not isinstance(cfg.get("topic"),str) or not cfg["topic"]:raise ValueError
    settings=dict(channels=[],rounds=0,count=0,model=report.get("model",""),provider=report.get("provider",""),
                  vision="metadata")
    settings.update(cfg)
    if not 1<=settings.get("loops",1)<=10 or len(settings["channels"])>16:raise ValueError
    panel=live.Panel(settings,folder)
    s=panel.data
    # A config flag alone cannot establish a previous-session baseline.
    s["progress"].update(resumed=False,restoring=False)
    s["usage"].update(tokens=None,usd=None)
    s.update(mode="archive",trace_complete=False)
    trace=folder/"trace.jsonl"
    if trace.is_file():s["trace_complete"]=_trace(panel,trace)
    unfinished=s["status"]=="running"
    interrupted=s["status"]=="interrupted"
    g=s["progress"]
    if g["restoring"]:
        # No recorded restore boundary from which to compute the new duration.
        g.update(resumed=False,restoring=False)
    stats=report.get("stats") or {}
    progress=cp.get("progress") or report.get("status") or {}
    for field in ("count","seconds"):
        if field in progress:g[field]=progress[field]
    for field,source in (("checked","checked"),("pending","unqueued"),("duplicates","duplicates")):
        g[field]=cp.get(field,stats.get(source,g[field]))
    if "inflight" in cp:g["inflight"]=cp["inflight"]
    if "checked" not in cp and "checked" not in stats and report.get("records"):
        g["checked"]=len(report["records"])
    s["round"]=cp.get("round",report.get("rounds",s["round"]))
    s["stop"]=cp.get("stop") or s["stop"] or report.get("stop") or ""
    _usage(s,cp,report)
    if "funnel" not in s:
        saved=cp.get("funnel",report.get("funnel"))
        if saved is not None:s["funnel"]=funnel.public(saved)
    try:info=_database(root,job,cfg,s)
    except (*BAD,sqlite3.Error):info={}
    if "funnel" in s and any(sum(r[k] for r in s["funnel"].values())!=g[field]
                             for k,field in (("checked","checked"),("accepted","count"))):
        s.pop("funnel")
    s["usage_known"]=s["usage"].get("tokens") is not None
    s["can_resume"]=bool(original and info)
    if info.get("stop"):s["stop"]=info["stop"]
    goal=s["goal"]
    met=progress.get("met")
    if (goal["count"] or goal["total_seconds"]) and (progress or info or s["revision"]):
        met=g["count"]>=goal["count"] and g["seconds"]>=goal["total_seconds"]
    if unfinished and (not cp.get("stop") or
                       trace.stat().st_mtime_ns>(folder/"checkpoint.json").stat().st_mtime_ns):
        interrupted=True
        s["stop"]="日志未正常结束，显示最近保存的断点"
    s["lifecycle"]=lifecycle(s["stop"],met,interrupted or bool(info.get("unknown"))) if s["can_resume"] else "archived"
    s["status"]="interrupted" if s["lifecycle"]=="interrupted" else "finished"
    panel._close_tools()
    if s["planner"]["status"]=="running":s["planner"]["status"]="idle"
    _lanes(s,cp,report)
    for r in s["loops"]:
        r.update(stage="done" if s["lifecycle"]=="completed" else "stop",running=False,
                 detail={"paused":"已暂停","interrupted":"已中断"}.get(s["lifecycle"],"已结束"))
    if "inflight" in g:s["queue"]["reserved"]=g["inflight"]
    s.update(interim.available(folder))
    target=folder/"视频寻源.xlsx"
    saved=folder/"report.json"
    s["xlsx"]=target.is_file() and (not saved.is_file() or target.stat().st_mtime_ns>=saved.stat().st_mtime_ns)
    if s["stage"]:
        stamp=datetime.fromtimestamp((folder/"阶段结果.xlsx").stat().st_mtime)
        s["stage_updated"]=stamp.strftime("%H:%M:%S")
    # A campaign endpoint belongs to the currently active run, not an
    # unrelated old session that happens to have used a campaign before.
    s.pop("campaign",None)
    result=panel.snapshot()
    if len(json.dumps(result,ensure_ascii=False,allow_nan=False))>512*1024:
        raise ValueError("历史任务摘要超出安全范围")
    return result
