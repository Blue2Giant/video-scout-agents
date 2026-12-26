"""Read-only reconstruction of resumable jobs, including pre-manifest campaigns."""
from contextlib import closing
import json
import re
import sqlite3

import history_index


def trace_events(path):
    """Recover across a torn final write. Never silently skip earlier damage."""
    broken = False
    with path.open("rb") as trace:
        for line in trace:
            if not line.strip():continue
            try:entry=json.loads(line)
            except (UnicodeDecodeError,json.JSONDecodeError):
                if broken:raise ValueError("日志存在连续损坏的记录") from None
                broken=True
                continue
            if broken and entry.get("event")!="resume":
                raise ValueError("日志中段存在损坏记录")
            broken=False
            yield entry


def campaign_tail(job, cfg, sessions):
    """Only the latest started category may schedule its unstarted successors."""
    topics = cfg.get("campaign_topics")
    inferred = False
    if not topics and cfg.get("campaign") and cfg.get("scope"):
        # Older versions only persisted the request. Never guess a sequence
        # from free text for single runs, or accept new topics from a browser.
        from intent import parse_intent
        try:
            topics = parse_intent(cfg["scope"]).get("topics")
        except (TypeError, ValueError):
            return [], False
        inferred = True
    if (not isinstance(topics, list) or not 2 <= len(topics) <= 16 or
            any(not isinstance(x, str) or not x.strip() or len(x)>100 or x.startswith("-") for x in topics)
            or len(set(topics)) != len(topics) or cfg["topic"] not in topics):
        return [], False
    tail = topics[topics.index(cfg["topic"])+1:]
    group = cfg.get("campaign_id", job)
    for other, saved in sessions:
        if other == job or saved["topic"] not in tail:
            continue
        if saved.get("campaign_id") == group or (
                inferred and other >= job and saved.get("campaign") and saved.get("scope")==cfg["scope"]):
            return [], False
    return tail, bool(tail and inferred)


def needs_history(scope):
    return bool(re.search(r"xlsx?|csv|tsv|excel|google\s*sheet|表格|清单|表中|表内|已有结果|已有数据",scope or "",re.I)
                and re.search(r"去重|排重|排除|重复|剔除|查重|过滤|dedup|exclud",scope or "",re.I))


def outstanding(db, job):
    return db.execute("""SELECT count(*) FROM calls WHERE job=? AND
                      status='reserved' AND instr(key,':')=0""", (job,)).fetchone()[0]


def _details(db, job, cfg, fallback):
    row = db.execute("SELECT space,state FROM jobs WHERE job=?", (job,)).fetchone()
    if not row:
        return {}
    space, blob = row
    st = json.loads(blob)
    history = st.get("history") or {}
    held = sum(len(j["items"]) for j in st.get("jobs", {}).values()) or len(st.get("batch", []))
    info = dict(turn=st["turn"], inflight=held, has_history=bool(history),
                indexed=history.get("indexed",0), needs_history=not history and needs_history(cfg.get("scope")))
    tables = {t[0] for t in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if fallback is None:
        # Editing a resume draft only requires the existence of the job and
        # the state of unconfirmed receipts, not a scan of all video rows.
        info["unknown"]=outstanding(db,job) if "calls" in tables else 0
        return info
    if "inventory" in tables:
        pending = db.execute("SELECT waiting FROM inventory WHERE space=? AND dim='all' AND name=''",(space,)).fetchone()
        if pending:info["pending"] = pending[0]
    # After a power loss SQLite may be ahead of checkpoint.json. Use the
    # committed rows (never the length of the JSON report or projected hours).
    if "results" in tables and "records" not in st:
        checked = db.execute("SELECT count(*) FROM results WHERE job=?", (job,)).fetchone()[0]
        if checked != fallback.get("checked"):
            won, seconds = db.execute("""SELECT count(*),COALESCE(sum(json_extract(data,'$.seconds')),0)
                 FROM results WHERE job=? AND json_extract(data,'$.status')='入选'""",(job,)).fetchone()
            info.update(checked=checked,won=won,collected=seconds,lanes=[])
    if "calls" in tables:
        info["unknown"] = outstanding(db,job)
        spent, reserved = db.execute("""SELECT
            coalesce(sum(case when status!='reserved' then i+o else 0 end),0),
            coalesce(sum(case when status='reserved' then i+o else 0 end),0)
            FROM calls WHERE job=?""",(job,)).fetchone()
        if (spent,reserved) != (fallback.get("spent"),fallback.get("reserved")):
            info.update(spent=spent,reserved=reserved,lanes=[])
        if info["unknown"] and not fallback.get("stop"):
            info["stop"] = "有未确认的请求，需核对费用后选择是否允许重发。"
        elif not fallback.get("stop") and held:
            with_lane=any(r[1]=="lane" for r in db.execute("PRAGMA table_info(calls)"))
            invalid = db.execute(f"""SELECT role,turn,{"coalesce(lane,0)" if with_lane else "0"} FROM calls
                  WHERE job=? AND turn=? AND status='invalid' AND instr(key,':')=0
                  ORDER BY started DESC LIMIT 1""",(job,st["turn"])).fetchone()
            if invalid:
                role,turn,lane = invalid
                label = {"planner":"规划","reviewer":"初审","auditor":"画面复审","arbitrator":"仲裁"}.get(role,"模型")
                info["stop"] = f"第 {turn} 轮 Loop {lane} {label}有用量回执，但未得到有效判断。可从断点继续。"
    return info


def details(root, entries):
    """Read all metadata inside one consistent snapshot. Never create a new ledger."""
    path = root/"memory.sqlite3"
    result = {}
    if not path.is_file():return result
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
            db.execute("BEGIN")
            for job,cfg,fallback in entries:
                try:
                    detail = _details(db,job,cfg,fallback)
                    if detail:result[job] = detail
                except (KeyError,ValueError,TypeError,AttributeError,sqlite3.Error):
                    continue
    except sqlite3.Error:
        pass
    return result
