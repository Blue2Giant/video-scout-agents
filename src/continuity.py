"""On-demand, read-only inventory of one saved run, never a live agent session."""
from collections import Counter
from contextlib import closing
import json
import sqlite3

import fingerprints
from memory import Memory, scope_id, batch_lane
from meter import LIMITS, committed_usage


def _ledger(db,job,tables):
    roles={role:dict(valid=0,invalid=0,unknown=0,held=0) for role in LIMITS}
    if "calls" not in tables:return roles
    rows=db.execute("""SELECT role, CASE
        WHEN status='reserved' THEN CASE WHEN instr(key,':')=0 THEN 'unknown' ELSE 'held' END
        WHEN status='done' AND instr(key,':')=0 AND json_valid(answer)
            AND json_type(answer)='object' AND length(answer)>2 THEN 'valid'
        ELSE 'invalid' END AS kind,count(*)
        FROM calls WHERE job=? GROUP BY role,kind""",(job,))
    for role,kind,n in rows:
        if role in roles:roles[role][kind]=n
    return roles


def _records(db,job,st):
    # Legacy versions saved the completed list inline instead of in results.
    if "records" in st:
        for r in st["records"]:
            yield r["n"],r.get("loop",1),r["status"],r.get("seconds")
        return
    for n,number,lane,status,seconds in db.execute("""SELECT n,json_extract(data,'$.n'),
            coalesce(json_extract(data,'$.loop'),1),json_extract(data,'$.status'),
            json_extract(data,'$.seconds') FROM results WHERE job=?""",(job,)):
        if n!=number:raise ValueError("断点与核验记录的编号不一致")
        yield n,lane,status,seconds


def _snapshot(db,job,cfg):
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    stored=db.execute("SELECT space,state FROM jobs WHERE job=?",(job,)).fetchone()
    if not stored:raise ValueError("未找到该任务的断点")
    space,raw=stored
    if space!=(job if cfg.get("fresh") else scope_id(cfg)):
        raise ValueError("检索条件与原记忆库不匹配，请检查原任务配置")
    st=json.loads(raw)
    prefix=st.get("_plan_prefix",0)
    if prefix:
        # Only checked counts are needed for consistency checking. No archived
        # model text or user-supplied query goes to the browser here.
        past=[]
        for number,checked in db.execute("""SELECT n,json_extract(data,'$.checked') FROM saved_plans
                WHERE job=? AND n<=? ORDER BY n""",(job,prefix)):
            if number!=len(past)+1:raise ValueError("断点的历史规划缺失")
            past.append(dict(checked=checked) if checked is not None else {})
        if len(past)!=prefix:raise ValueError("断点的历史规划缺失")
        st["plans"]=past+st["plans"]
    plans=st["plans"]
    if len(plans)!=st["turn"]:raise ValueError("断点轮数与已保存的规划不一致")
    lanes={n:dict(loop=n,checked=0,won=0,seconds=0,inflight=0,frames=0,commit=0,
                  phase="idle",focus="") for n in range(1,cfg.get("loops",1)+1)}
    for lane in st.get("lanes",[]) or (plans[-1].get("branches",[]) if plans else []):
        lanes[lane["loop"]]["focus"]=str(lane.get("focus") or "")[:80]
    counts=Counter()
    numbers=set()
    for n,lane,status,seconds in _records(db,job,st):
        if not isinstance(status,str) or not status:raise ValueError("断点中的核验状态缺失")
        entry=lanes[lane]
        numbers.add(n)
        counts[status]+=1
        entry["checked"]+=1
        if status=="入选":
            entry["won"]+=1
            entry["seconds"]+=seconds
    checked=sum(counts.values())
    tasks=st.get("jobs",{})
    if "jobs" in st:
        Memory.check_wave(st,db,space,job,numbers,checked)
        # A resumed job can expand at the next planning boundary. Validate
        # the unfinished wave against the exact branches saved for that round.
        expected=set(lanes)
        if st["phase"]=="wave" and plans and plans[-1].get("branches"):
            planned=plans[-1]["branches"]
            if [b["loop"] for b in planned]==list(range(1,len(planned)+1)) and len(planned)<len(lanes):
                expected=set(range(1,len(planned)+1))
        if st["phase"]=="wave" and {l["loop"] for l in st["lanes"]}!=expected:
            raise ValueError("断点中缺少当前轮的分支，无法确认全部进度")
    elif st.get("batch"):
        tasks={"1":dict(phase=st["phase"],items=st["batch"])}
    strict=cfg.get("vision")=="strict"
    for lane,task in tasks.items():
        entry=lanes[batch_lane(lane)]
        items=task["items"]
        phase=task["phase"]
        entry["inflight"]+=len(items)
        phase_name="verify" if phase=="review" and not task.get("pages_checked") else phase
        order=("idle","verify","review","visual")
        if order.index(phase_name)>order.index(entry["phase"]):entry["phase"]=phase_name
        if phase=="visual":
            entry["frames"]+=sum(strict and r.get("status")=="原页通过" for r in items)
            entry["commit"]+=len(items)-sum(r.get("status")=="原页通过" for r in items)
    def count(query,*params):return db.execute("SELECT count(*) FROM "+query,params).fetchone()[0]
    queries=count("probes WHERE job=?",job)
    pending=count("pool WHERE space=? AND state='pending'",space)
    prints=count("""fingerprints f JOIN accepted a ON a.space=f.space AND a.uid=f.uid
                 WHERE f.space=? AND f.model=? AND a.job=?""",space,fingerprints.VERSION,job) if (
                 {"fingerprints","accepted"}<=tables) else 0
    history=st.get("history") or {}
    indexed=count("existing_ids WHERE job=?",job) if "existing_ids" in tables else 0
    aliases=count("work_aliases WHERE job=?",job) if "work_aliases" in tables else 0
    channels=count("source_keys WHERE job=? AND kind='channel'",job) if "source_keys" in tables else 0
    if indexed!=history.get("indexed",0) or aliases!=history.get("aliases",0) or channels!=history.get("channels",0):
        raise ValueError("历史排重索引与断点记录不一致，请检查原任务库")
    roles=_ledger(db,job,tables)
    usage=committed_usage(db,job) if "calls" in tables else {}
    def total(key):return sum(lane[key] for lane in lanes.values())
    return dict(job=job,turn=st["turn"],phase=st["phase"],checked=checked,won=counts["入选"],
                seconds=total("seconds"),inflight=total("inflight"),pending=pending,frames=total("frames"),
                commit=total("commit"),prints=prints,strict=strict,plans=len(plans),queries=queries,
                plan_input=bool(st.get("plan_input")),feedback=bool(st.get("adaptive")),
                indexed=indexed,aliases=aliases,channels=channels,history=bool(history),
                tokens=usage.get("tokens"),reserved=usage.get("reserved_tokens"),usage=usage,roles=roles,lanes=list(lanes.values()),
                counts=dict(counts),ledger="calls" in tables)


def inspect(root,job,cfg):
    path=root/"memory.sqlite3"
    if not path.is_file():raise ValueError("未找到本机断点库")
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as db:
            db.execute("BEGIN")
            return _snapshot(db,job,cfg)
    except RuntimeError as exc:
        raise ValueError(str(exc)) from None
    except (OSError,sqlite3.Error,KeyError,json.JSONDecodeError,IndexError,AttributeError,TypeError):
        raise ValueError("无法核对原任务的结果和分支记录，请检查本机断点库") from None
