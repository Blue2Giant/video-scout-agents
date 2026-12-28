"""Metadata screening, independent visual review, and evidence-based deduplication."""
import sqlite3
from PIL import Image
from requests import RequestException
from smolagents.utils import AgentGenerationError, AgentParsingError
from verify import flat,check
from previews import sample,montage
from fingerprints import title_matches
from meter import digest, StopBudget
from history_index import matches
from import_rows import InputError
import works_index
import style_intent
from source_index import CHANNEL,channel_hit

NETWORK_ERRORS=(RequestException,TimeoutError,ConnectionError)
EVIDENCE_ERRORS=NETWORK_ERRORS+(ValueError,KeyError,IndexError,TypeError,AttributeError,OverflowError,
                                Image.DecompressionBombError,OSError)

def check_fatal(exc):
    # Never downgrade a budget, operator, configuration, or storage stop wrapped
    # inside an adapter error. Import lazily: agents imports wire_input here.
    from agents import ModelPause
    seen=set()
    while exc and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc,(StopBudget,ModelPause,sqlite3.Error,InputError,MemoryError)):
            raise exc
        if isinstance(exc,OSError) and exc.errno and not isinstance(exc,NETWORK_ERRORS):
            raise exc
        exc=exc.__cause__ or exc.__context__

def item_error(log,role,row,code,reason,**fields):
    if log:
        if "n" in row:fields["n"]=row["n"]
        log("item_error",role=role,round=row.get("round",0),loop=row.get("loop",0),
            code=code,reason=reason,**fields)

def verify_one(verify,row,strict,log):
    """Keep queue identity and fail closed if the external page is malformed."""
    try:
        result=verify(dict(row,_visual=strict))
        if not isinstance(result,dict) or result.get("status") not in ("待核验","原页通过"):
            raise ValueError
        if any(result.get(k)!=row[k] for k in ("n","round","loop","probe","origin_uid","url","platform")
               if k in row):
            raise ValueError
        if result["status"]=="原页通过" and (
                type(result.get("seconds")) is not int or not 0<result["seconds"]<=2147483647 or
                any(not isinstance(result.get(k),str) or not result[k].strip() for k in ("uid","title")) or
                any(not isinstance(result.get(k,""),str) for k in ("description","author","channel_id"))):
            raise ValueError
        if result["status"]=="原页通过":result.setdefault("description","")
    except EVIDENCE_ERRORS as exc:
        check_fatal(exc)
        reason="原页访问异常或字段无效，保留待核"
        item_error(log,"verify",row,"page_error",reason)
        return dict(row,status="待核验",reason=reason)
    if result["status"]=="待核验" and str(result.get("reason","")).startswith(("网络异常","解析失败","原页字段缺失")):
        item_error(log,"verify",row,"page_error","原页访问或解析异常，保留待核")
    return result

def decide(team,role,payload,row,log,images=None):
    # A paid request must never be replayed here. The model layer owns retries,
    # reservation accounting, and receipt recovery.
    try:
        answer=team.decide(role,payload) if images is None else team.decide(role,payload,images)
    except NETWORK_ERRORS+(AgentGenerationError,AgentParsingError,ValueError) as exc:
        check_fatal(exc)
        reason="模型未返回有效判断，保留待核"
        item_error(log,role,row,"model_error",reason,count=len(payload.get("rows",[row])))
        return dict(_pending=reason)
    return answer if isinstance(answer,dict) else {}

def invalid_answer(log,role,row):
    reason="判断缺失、重复或格式错误，保留待核"
    item_error(log,role,row,"decision_invalid",reason)
    return reason

def valid_decision(answer,choices):
    return (answer.get("verdict") in choices and isinstance(answer.get("why"),str)
            and bool(answer["why"].strip()))

def channel_excluded(cfg,mem,row):
    if not cfg.get("channel_filter") or row.get("platform")!="YouTube":return False
    if not CHANNEL.fullmatch(row.get("channel_id") or ""):
        row.update(status="待核验",reason="原页没有可核对的频道 ID")
    elif channel_hit(mem,row):
        row.update(status="历史排除",reason="原页频道 ID 命中历史频道")
    else:return False
    return True

def wire_input(role, payload):
    """Compact only the transport copy. The ledger and demo retain the full payload."""
    if role not in {"reviewer", "auditor", "arbitrator"}:
        return payload
    data = dict(payload)
    if "spec" in data:
        # Never use a fuzzy or substring test for instructions. A single extra
        # word can be the user's exclusion or an important content requirement.
        brief = data["spec"] = {k:v for k,v in data["spec"].items() if v not in (None, "", [])}
        topic = brief.get("topic")
        if topic and brief.get("scope") in (topic, topic+"，不限制平台", topic+"，不限平台"):
            brief.pop("scope")
    if role == "reviewer":
        # Repeated or empty descriptions carry no evidence beyond the title.
        # Do not truncate a unique suffix or rewrite the persisted row.
        rows = []
        for raw in data["rows"]:
            row = {k:v for k,v in raw.items() if v is not None and v != ""}
            if row.get("description") == row.get("title"):
                row.pop("description",None)
            rows.append(row)
        data["rows"] = rows
        if len(data["rows"]) > 1:
            # Keep IDs and every metadata value, but send each field name only once.
            rows = data.pop("rows")
            fields = list(dict.fromkeys(key for row in rows for key in row))
            data["fields"] = fields
            data["rows"] = [[row.get(key) for key in fields] for row in rows]
    else:
        # These identify the local decision, not anything visible in a frame.
        for key in ("evidence", "n", "reference"):
            data.pop(key, None)
    return data

def criteria(c,r):
    if r["status"]!="原页通过":return
    if r["seconds"]<c["min_seconds"] or (c["max_seconds"] and r["seconds"]>c["max_seconds"]):
        r.update(status="时长不符",reason="单条时长超出设定范围")
    elif any(flat(k) in flat(r["title"]) for k in c["exclude"]):
        r.update(status="主题不符",reason="原页标题命中排除词")
    elif not all(flat(k) in flat(r["title"]+" "+r["description"]) for k in c["must"]):
        r.update(status="主题不符",reason="原页标题和简介缺少必含词")
    elif style_intent.for_request(c) and (reason:=style_intent.off_topic(r["title"])):
        r.update(status="主题不符",reason="动画成片要求：原页标题指向"+reason)

def known(mem,row):
    return mem.db.execute("SELECT 1 FROM aliases WHERE space=? AND uid=?",(mem.space,row["uid"])).fetchone()

def screen(cfg,team,mem,batch,verify,log,limited=None):
    rows=detail_checks(cfg,mem,batch,verify,log)
    return classify(cfg,team,mem,rows,limited,log)

def detail_checks(cfg,mem,batch,verify,log):
    """Collect the evidence that the writer saves before a paid review."""
    todo=[r for r in batch if not matches(mem,r)]
    # Link concurrency is bounded by the shared stage executor. Avoid
    # multiplying each configured worker into another private thread pool.
    verified={r["n"]:verify_one(verify,r,cfg["vision"]=="strict",log) for r in todo}
    rows=[verified[r["n"]] if r["n"] in verified else dict(r,status="历史排除",reason="历史基线已收录") for r in batch]
    log("detail_checks",checked=len(todo),passed=sum(r["status"]=="原页通过" for r in rows))
    return rows

def classify(cfg,team,mem,verified,limited=None,log=None):
    # A resumed job can add files while previous work is still reserved.
    # Never mutate the checkpoint's rows in a worker: another lane can commit
    # the shared wave while this decision is still in flight.
    rows=[dict(r) for r in verified]
    works=works_index.load(mem) if cfg.get("work_filter") else None
    eligible=[]
    for row in rows:
        row["page_passed"]=row["status"]=="原页通过"
        criteria(cfg,row)
        if row["status"]!="原页通过":continue
        if channel_excluded(cfg,mem,row):continue
        if matches(mem,row):
            row.update(status="历史排除",reason="详情页 ID 命中历史基线")
        elif works and (reason:=works.reason(row)):
            row.update(status="历史排除",reason=reason)
        elif known(mem,row):
            row.update(status="重复",reason="原页 ID 已在记忆库中")
        elif limited and limited(row):
            row.update(status="作者限额",reason="作者未知或该站点同一作者已达本任务上限")
        elif cfg["vision"]=="strict" and row.get("preview_available") is False:
            row.update(status="视觉待核验",visual="原页无可用时间轴，跳过两次模型判断",samples=[])
        else:
            eligible.append({k:row.get(k) for k in ("n","platform","title","author","seconds","description")})
    if eligible:
        first=next(r for r in rows if r["status"]=="原页通过")
        answer=decide(team,"reviewer",dict(spec=spec(cfg),rows=eligible),first,log)
        res=answer.get("results")
        res=res if isinstance(res,list) else []
        for r in rows:
            if r["status"]!="原页通过":continue
            decisions=[m for m in res if isinstance(m,dict) and type(m.get("n")) is int and m["n"]==r["n"]]
            m=decisions[0] if len(decisions)==1 else {}
            pending=answer.get("_pending") or m.get("_pending")
            if pending or not valid_decision(m,("yes","no","unsure")):
                r.update(status="待核验",model_pending=True,
                         reason=pending or invalid_answer(log,"reviewer",r))
                continue
            r.update(reason=m["why"][:200],initial=m["verdict"])
            if r["initial"]=="no":r["status"]="主题不符"
            elif r["initial"]=="unsure" and cfg["vision"]!="strict":r["status"]="待核验"
    return rows

def spec(cfg):
    info={k:cfg[k] for k in ("topic","must","exclude","scope")}
    if style:=style_intent.for_request(cfg):
        info["animation"]=dict(style=style.name,traits=style.traits)
    return info

def preview(sampler,row,log):
    try:
        frames,label=sampler(row)
        if not isinstance(frames,(list,tuple)) or not isinstance(label,str) or any(
                not isinstance(frame,(list,tuple)) or len(frame)!=2 or type(frame[0]) is not int
                for frame in frames):
            raise ValueError
    except EVIDENCE_ERRORS as exc:
        check_fatal(exc)
        frames,label=[],"公开预览不可用，保留待核"
    if not frames and label.startswith("公开预览不可用"):
        item_error(log,"auditor",row,"preview_error","预览读取或解析异常，保留待核")
    return frames,label

def visual(cfg,team,index,r,frames,label,log):
    mem=index.mem
    if channel_excluded(cfg,mem,r):return
    # A resumed batch may already have passed review before a new import.
    if cfg.get("work_filter") and (reason:=works_index.load(mem).reason(r)):
        r.update(status="历史排除",reason=reason)
        return
    if known(mem,r):
        r.update(status="重复",reason="原页 ID 已选")
        return
    if cfg["vision"]=="metadata":
        r["visual"]="未启用画面复审"
        for old in mem.db.execute("SELECT * FROM accepted WHERE space=? AND seconds BETWEEN ? AND ?",
                               (mem.space,r["seconds"]-2,r["seconds"]+2)):
            if title_matches(r,old):
                r.update(status="疑似重复",duplicate_of=old["uid"])
                return
        r["status"]="入选"
        return
    r.update(timeline=label,samples=[t for t,_ in frames],hits=[])
    if not frames:
        r.update(status="视觉待核验",visual=label)
        return
    try:
        hashes,vec=index.encode(frames)
        image=montage(frames)
    except (ValueError,TypeError,AttributeError,Image.DecompressionBombError) as exc:
        check_fatal(exc)
        item_error(log,"auditor",r,"frame_error","预览帧无法编码，保留待核")
        r.update(status="视觉待核验",visual="预览帧无法编码")
        return
    if len(set(hashes))<3:
        r.update(status="视觉待核验",visual="静态或重复画面，信息不足")
        return
    near=index.nearest(r,hashes,vec)
    r["neighbors"]=[{k:m[k] for k in ("uid","score","matched","similar_title")} for m in near]
    log("index",n=r["n"],size=len(index.ids),samples=r["samples"],near=r["neighbors"])
    for other in near:
        if other["high"]:
            r.update(status="重复",duplicate_of=other["uid"],visual=f"时长接近，{other['matched']} 个预览帧按顺序近同")
            return
        if cfg.get("demo"):
            r.update(status="疑似重复",duplicate_of=other["uid"],visual="演示模式不联网")
            return
        original=dict(url=other["url"],hint=other["title"],_visual=True)
        try:
            old=check(original)
            prior,_=sample(old) if old["status"]=="原页通过" and old["uid"]==other["uid"] else ([],None)
            if prior:photos=[image,montage(prior)]
        except EVIDENCE_ERRORS as exc:
            check_fatal(exc)
            item_error(log,"arbitrator",r,"reference_error","历史预览异常，保留疑似重复")
            prior=[]
        if not prior:
            r.update(status="疑似重复",duplicate_of=other["uid"],visual="疑似重发，历史预览无法复核")
            return
        decision=decide(team,"arbitrator",dict(n=r["n"],reference=other["uid"],
            seconds=[r["seconds"],old["seconds"]],evidence=digest(photos)),r,log,photos)
        if decision.get("_pending") or not valid_decision(decision,("same","different","unsure")):
            r.update(status="疑似重复",duplicate_of=other["uid"],
                     visual=decision.get("_pending") or invalid_answer(log,"arbitrator",r))
            return
        r.setdefault("arbitration",[]).append(dict(decision,uid=other["uid"]))
        if decision["verdict"]!="different":
            r.update(status="重复" if decision["verdict"]=="same" else "疑似重复",
                     duplicate_of=other["uid"],visual=decision["why"][:200])
            return
    # Do not pass titles, text verdicts, descriptions, or author claims to the visual auditor.
    ans=decide(team,"auditor",dict(spec=spec(cfg),n=r["n"],cells=len(frames),columns=2,
                                   evidence=digest(image)),r,log,[image])
    hits=ans.get("hits")
    if (ans.get("_pending") or not valid_decision(ans,("yes","no","unsure")) or
            not isinstance(hits,list) or not all(type(n) is int and 1<=n<=len(frames) for n in hits)
            or len(set(hits))!=len(hits)):
        r.update(status="视觉待核验",visual=ans.get("_pending") or invalid_answer(log,"auditor",r))
        return
    r.update(visual=ans["why"][:240],verdict=ans["verdict"])
    r["hits"]=[frames[n-1][0] for n in sorted(hits)]
    if style_intent.for_request(cfg):
        # A legacy overall yes does not independently establish both criteria.
        factors=[ans.get(k) for k in ("style_match","animated_scene")]
        if any(v not in ("yes","no","unsure") for v in factors):
            r.update(status="视觉待核验",visual=invalid_answer(log,"auditor",r))
            return
        r.update(style_match=factors[0],animated_scene=factors[1])
        if "no" in factors:r["verdict"]="no"
        elif "unsure" in factors and r["verdict"]=="yes":r["verdict"]="unsure"
    if r["verdict"]=="no":r["status"]="画面不符"
    elif r["verdict"]!="yes" or len(hits)*2<=len(frames):
        r["status"]="视觉待核验"
    else:
        r["status"]="入选"
        return hashes,vec
