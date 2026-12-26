"""One serialized reservation ledger per run, shared by every model worker."""
from contextlib import closing
from contextvars import ContextVar
from decimal import Decimal
from functools import wraps
import json, hashlib, math, sqlite3, time, threading

PRICES = {"input":1.5,"cached":0.075,"write":1.875,"output":7.5}
LIMITS = {"planner":900, "reviewer":1800, "auditor":650, "arbitrator":450}
current_loop = ContextVar("loop_id", default=0)
# Receipts and estimates are priced to ten decimal places. Sum SQL groups
# in those units, so reopening the ledger does not depend on row order.
_USD_UNITS = "COALESCE(SUM(CAST(ROUND(usd*10000000000) AS INTEGER)),0)"
_USD_SUM = _USD_UNITS + "/10000000000.0"

class StopBudget(Exception):
    pass

class WaitBudget(StopBudget):
    """No request was sent. Other in-flight reservations may still be released."""

def is_uncapped(cfg):
    """An explicit switch and two zero limits are required. Missing fields never opt in."""
    return (cfg.get("uncapped") is True and type(cfg.get("token_budget")) is int and
            type(cfg.get("budget_usd")) in (int,float) and
            cfg["token_budget"]==0 and cfg["budget_usd"]==0)

def committed_usage(db,job):
    """Read existing receipts at their booked rates, including all uncertain charges.

    Invalid model decisions are still billed. Both archived and live reservations
    count against the cap, even after the user has authorized a replacement call.
    """
    totals={False:(0,0), True:(0,0)}
    for held,tokens,units,ok in db.execute(f"""
            SELECT status='reserved',sum(i+o),{_USD_UNITS},
                   min(CASE WHEN status IN ('done','invalid','reserved')
                         AND typeof(i)='integer' AND typeof(o)='integer' AND i>=0 AND o>=0
                         AND typeof(usd) IN ('real','integer') AND usd>=0
                         THEN 1 ELSE 0 END)
            FROM calls WHERE job=? GROUP BY status='reserved'""",(job,)):
        if not ok:raise ValueError("历史用量记录不完整，无法核对累计预算")
        totals[held]=tokens,units
    used,paid=totals[False]
    reserved,held_cost=totals[True]
    return dict(tokens=used,usd=paid/10**10,reserved_tokens=reserved,reserved_usd=held_cost/10**10,
                total_tokens=used+reserved,total_usd=(paid+held_cost)/10**10)


def resume_limits(path,job,saved,tokens,usd):
    """A resume changes cumulative ceilings, never the ledger or original prices."""
    plan=saved.get("provider")=="codex-enterprise"
    if plan and usd is not None:
        raise ValueError("Codex 企业额度仅支持 Token 目标")
    if not plan and is_uncapped(saved) and (tokens is None or usd is None):
        raise ValueError("无上限任务改为有限预算时，请同时设置 --token-budget 和 --budget-usd")
    if tokens is None:tokens=saved.get("token_budget")
    if usd is None:usd=saved.get("budget_usd")
    if plan:
        if type(tokens) is not int or tokens<=0 or usd!=0:raise ValueError("请设置正整数 Token 目标")
    elif (type(tokens) is not int or tokens<=0 or type(usd) not in (int,float)
            or not math.isfinite(usd) or usd<=0):
        raise ValueError("Token 与美元累计上限都必须是正数")
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as db:
            db.execute("BEGIN")
            if not db.execute("SELECT 1 FROM jobs WHERE job=?",(job,)).fetchone():
                raise ValueError("未找到该任务的 SQLite 断点，无法核对累计预算")
            usage=committed_usage(db,job)
    except (OSError,sqlite3.Error):
        raise ValueError("无法读取原任务的用量账本，请检查 SQLite 断点和费用记录") from None
    if plan:
        if tokens<=usage["total_tokens"]:
            raise ValueError(f'累计目标必须高于已结算与预留合计的 {usage["total_tokens"]:,} Token')
    elif tokens<=usage["total_tokens"] or usd<=usage["total_usd"]:
        raise ValueError(f'累计预算必须高于已结算与预留合计的 {usage["total_tokens"]:,} Token'
                         f' 和 ${usage["total_usd"]:.10f}，请提高不足的上限')
    return dict(uncapped=False,token_budget=tokens,budget_usd=usd)


def attributable(usage):
    # Migrated pre-loop calls can share lane 0 with the planner. Never
    # present those older review charges as confirmed planner spending.
    planner=next((r for r in usage.get("roles",[]) if r.get("role")=="planner"),None)
    global_row=next((r for r in usage.get("lanes",[]) if r.get("loop")==0),None)
    return not planner or not global_row or planner.get("tokens")==global_row.get("tokens")

def price(i,o,cached=0,write=0,rates=PRICES):
    return round(((i-cached-write)*rates["input"]+cached*rates["cached"]+
                 write*rates["write"]+o*rates["output"])/1e6,10)

def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True).encode()).hexdigest()

def serialized(func):
    @wraps(func)
    def wrapped(self,*args,**kw):
        with self.lock:
            return func(self,*args,**kw)
    return wrapped

class Meter:
    def __init__(self, conn, job, cfg, log):
        self.conn,self.job,self.cfg,self.log=conn,job,cfg,log
        self.turn=0
        self.inflight=set()
        self.lock=threading.RLock()
        self.rates=cfg.get("rates",PRICES)
        self.plan=cfg.get("provider")=="codex-enterprise"
        if self.plan:
            self.rates=dict.fromkeys(PRICES,0.0)
        conn.execute("""CREATE TABLE IF NOT EXISTS calls(
            job TEXT, key TEXT, turn INTEGER, role TEXT, status TEXT,
            i INTEGER, o INTEGER, cached INTEGER, writes INTEGER, usd REAL, images INTEGER,
            answer TEXT, started REAL, PRIMARY KEY(job,key))""")
        if "lane" not in {r[1] for r in conn.execute("PRAGMA table_info(calls)")}:
            conn.execute("ALTER TABLE calls ADD COLUMN lane INTEGER DEFAULT 0")
        conn.execute("CREATE INDEX IF NOT EXISTS pending_calls ON calls(job,key) WHERE status='reserved'")
        # No synthetic model answers or zero-cost entries in the receipt ledger.
        conn.execute("""CREATE TABLE IF NOT EXISTS model_recovery(
            job TEXT, key TEXT, action TEXT, PRIMARY KEY(job,key))""")
        # Optional, job-local cache. A hit is never recorded as another paid call.
        try:
            conn.execute("""CREATE TABLE IF NOT EXISTS visual_misses(
                id INTEGER PRIMARY KEY, job TEXT NOT NULL, fingerprint TEXT NOT NULL,
                n INTEGER NOT NULL, why TEXT NOT NULL, style TEXT, animated TEXT,
                UNIQUE(job,fingerprint))""")
            conn.execute("CREATE INDEX IF NOT EXISTS recent_visual_misses ON visual_misses(job,id)")
        except sqlite3.Error:
            pass
        # Load once on startup/recovery. Only this serialized object mutates the ledger.
        self.used=dict(tokens=0,usd=0.)
        self.roles={r:dict(role=r,calls=0,input=0,output=0,cached=0,write=0,tokens=0,usd=0.) for r in LIMITS}
        self.held=dict(reserved=0,reserved_tokens=0,reserved_usd=0.)
        self.lanes=[]
        self._lane(cfg.get("loops",1))
        for lane,role,status,n,i,o,c,w,cost in conn.execute(f"""SELECT COALESCE(lane,0),role,status,
                    count(*),sum(i),sum(o),sum(cached),sum(writes),{_USD_SUM}
                    FROM calls WHERE job=? GROUP BY COALESCE(lane,0),role,status""",(job,)):
            self._spent(i+o,cost)
            if status=="reserved":self._hold(lane,n,i+o,cost)
            else:self._charge(lane,role,n,i,o,c,w,cost)

    def _lane(self,lane):
        # Older configs can omit loops. Keep previously recorded ownership and
        # include idle rows, so the dashboard can always address a loop by index.
        while len(self.lanes)<=lane:
            self.lanes.append(dict(loop=len(self.lanes),tokens=0,usd=0.,calls=0,
                                   reserved=0,reserved_tokens=0,reserved_usd=0.))
        return self.lanes[lane]

    def _hold(self,lane,n,tokens,usd):
        for row in (self.held,self._lane(lane)):
            row["reserved"]+=n
            row["reserved_tokens"]+=tokens
            row["reserved_usd"]=round(row["reserved_usd"]+usd,10)

    def _charge(self,lane,role,n,i,o,c,w,cost):
        row=self.roles[role]
        for k,v in dict(calls=n,input=i,output=o,cached=c,write=w,tokens=i+o).items():row[k]+=v
        row["usd"]=round(row["usd"]+cost,10)
        owner=self._lane(lane)
        owner["calls"]+=n
        owner["tokens"]+=i+o
        owner["usd"]=round(owner["usd"]+cost,10)

    def _spent(self,tokens,usd):
        self.used=dict(tokens=self.used["tokens"]+tokens,usd=round(self.used["usd"]+usd,10))

    @serialized
    def totals(self):
        row=self.conn.execute(f"SELECT COALESCE(SUM(i+o),0),{_USD_SUM} FROM calls WHERE job=?",
                              (self.job,)).fetchone()
        return dict(tokens=row[0],usd=round(row[1],10))

    @serialized
    def snapshot(self):
        return dict(roles=[row.copy() for row in self.roles.values()],
                    lanes=[row.copy() for row in self.lanes],**self.held,
                    tokens=self.used["tokens"]-self.held["reserved_tokens"],
                    usd=round(self.used["usd"]-self.held["reserved_usd"],10),
                    uncapped=is_uncapped(self.cfg),
                    token_budget=self.cfg["token_budget"],budget_usd=self.cfg["budget_usd"])

    @serialized
    def summary(self):
        entries=[]
        sql="""SELECT turn,role,status,i,o,cached,writes,usd,images,COALESCE(lane,0) FROM calls
               WHERE job=? ORDER BY started"""
        for t,role,status,i,o,c,w,cost,images,lane in self.conn.execute(sql,(self.job,)):
            entries.append(dict(round=t,role=role,status=status,input=i,output=o,cached=c,
                                write=w,usd=cost,tokens=i+o,images=images,loop=lane))
        snap=self.snapshot()
        return dict(**self.used,reserved=snap["reserved"],calls=entries,rates=self.rates,
                    confirmed=snap,includes_reservations=True)

    def key(self,role,payload):
        return digest([self.turn,role,payload])

    @staticmethod
    def _miss(fingerprint,n,why,style,animated):
        if (not isinstance(fingerprint,str) or len(fingerprint)!=64 or
                any(c not in "0123456789abcdef" for c in fingerprint) or
                type(n) is not int or not 0<n<2**63 or
                not isinstance(why,str) or not why.strip() or len(why)>240 or
                "data:image" in why.lower() or "base64" in why.lower()):
            return None
        decision=dict(verdict="no",hits=[],why=why)
        if style is not None or animated is not None:
            if (style,animated) not in (("no","yes"),("yes","no"),("no","no")):
                return None
            decision.update(style_match=style,animated_scene=animated)
        return n,decision

    @serialized
    def visual_miss(self,fingerprint):
        if not isinstance(fingerprint,str) or len(fingerprint)!=64:return None
        try:
            row=self.conn.execute("""SELECT n,why,style,animated FROM visual_misses
                WHERE job=? AND fingerprint=?""",(self.job,fingerprint)).fetchone()
            return self._miss(fingerprint,*row) if row else None
        except (sqlite3.Error,UnicodeError):
            return None

    @serialized
    def save_visual_miss(self,fingerprint,n,decision):
        """Cache only definite, zero-hit rejections. Keep no image or request payload."""
        if (not isinstance(decision,dict) or decision.get("verdict")!="no"
                or decision.get("hits")!=[]):return
        why=decision.get("why")
        style,animated=decision.get("style_match"),decision.get("animated_scene")
        if ("style_match" in decision or "animated_scene" in decision) and (
                style is None or animated is None):return
        if not self._miss(fingerprint,n,why,style,animated):return
        try:
            # Never commit or roll back another ledger operation's transaction.
            if self.conn.in_transaction:return
            with self.conn:
                self.conn.execute("""INSERT OR IGNORE INTO visual_misses
                    (job,fingerprint,n,why,style,animated) VALUES(?,?,?,?,?,?)""",
                    (self.job,fingerprint,n,why,style,animated))
                self.conn.execute("""DELETE FROM visual_misses WHERE job=? AND id<=(
                    SELECT id FROM visual_misses WHERE job=? ORDER BY id DESC LIMIT 1 OFFSET 1024)""",
                    (self.job,self.job))
        except (sqlite3.Error,UnicodeError):
            pass

    @serialized
    def cached(self,key):
        r=self.conn.execute("SELECT status,answer FROM calls WHERE job=? AND key=?",(self.job,key)).fetchone()
        if not r:return None
        if r[0]=="reserved":
            raise StopBudget("上次请求回执未知，保留估算额度，停止自动重发")
        return json.loads(r[1]) if r[1] else None

    @serialized
    def recovery(self,key,action=None):
        # Keep the split tree and held items across process restarts. Legacy
        # invalid responses have one known billable attempt and no marker.
        if action is not None:
            with self.conn:
                self.conn.execute("INSERT OR REPLACE INTO model_recovery VALUES (?,?,?)",
                                  (self.job,key,action))
            return
        # An unconfirmed review has an archived reservation only. Its original
        # key must still resolve to a durable "do not resend" disposition.
        row=self.conn.execute("SELECT action FROM model_recovery WHERE job=? AND key=?",
                              (self.job,key)).fetchone()
        if row:return row[0]
        row=self.conn.execute("SELECT 1 FROM calls WHERE job=? AND key=? AND status='invalid'",
                              (self.job,key)).fetchone()
        return "retry" if row else None

    @serialized
    def reserve(self,key,role,text,images):
        action=self.recovery(key)
        if action and action!="retry":
            raise StopBudget("该批次已有处理记录，停止重复派单")
        i=len(text.encode())+512+2048*images
        rates=self.rates
        high=max(rates[k] for k in ("input","write","cached"))
        ceiling=LIMITS[role]
        if role=="planner":ceiling=max(ceiling,400*self.cfg.get("loops",1)+350)
        # A malformed or truncated visual receipt gets one larger attempt.
        # Apply the same spending caps to the exact limit sent to the provider.
        if role=="auditor" and action=="retry":ceiling*=2
        # Keep the model's per-call output bound and the normal cost reservation.
        o=ceiling
        if self.plan and not is_uncapped(self.cfg):
            # CLI-managed context may be much larger than our typed payload.
            # Use confirmed input (including cached tokens) as a floor when
            # several workers reserve in parallel, including after a resume.
            observed=self.roles[role]
            if observed["calls"]:
                i=max(i,observed["input"]//observed["calls"])
            else:
                i=max(i,max((r["input"]//r["calls"] for r in self.roles.values() if r["calls"]),default=0))
            # Plan requests cannot set max_output_tokens. Only dispatch if the
            # whole estimate fits. Completed receipts always replace estimates.
            if self.used["tokens"]+i+o>self.cfg["token_budget"]:
                failure=WaitBudget if self.inflight else StopBudget
                raise failure("剩余 Token 预算不足以预留下一次 Codex 请求，已停止派单")
        elif not is_uncapped(self.cfg):
            # Subtract displayed decimal amounts before flooring. Binary cancellation
            # at the boundary can otherwise reject a request that fits exactly.
            remaining=Decimal(str(self.cfg["budget_usd"]))-Decimal(str(self.used["usd"]))
            allowance=(remaining*10**6-i*Decimal(str(high)))/Decimal(str(rates["output"]))
            o=min(ceiling,self.cfg["token_budget"]-self.used["tokens"]-i,int(allowance))
        if not self.plan and o<min(350,ceiling):
            failure=WaitBudget if self.inflight else StopBudget
            short=[]
            minimum=min(350,ceiling)
            if self.cfg["token_budget"]-self.used["tokens"]<i+minimum:short.append("Token")
            if allowance<minimum:short.append("美元")
            label=" 和 ".join(short)
            raise failure(f"剩余 {label} 预算不足以预留下一次请求，已停止派单")
        estimate=round((i*high+o*rates["output"])/1e6,10)
        lane=current_loop.get()
        with self.conn:
            if action=="retry":
                self.conn.execute("UPDATE calls SET key=key||':'||rowid WHERE job=? AND key=? AND status='invalid'",(self.job,key))
                # Preserve the previous attempt through a temporary rejection.
                self.conn.execute("INSERT OR REPLACE INTO model_recovery VALUES (?,?,'retry')",(self.job,key))
            self.conn.execute("INSERT INTO calls VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.job,key,self.turn,role,"reserved",i,o,0,0,estimate,images,None,time.time(),lane))
        self._hold(lane,1,i+o,estimate)
        self._spent(i+o,estimate)
        self.inflight.add(key)
        self.log("reserve",loop=lane,role=role,round=self.turn,usage=self.snapshot())
        return o

    def _reservation(self,key):
        return self.conn.execute("""SELECT i+o,usd,COALESCE(lane,0),role,turn FROM calls
                           WHERE job=? AND key=? AND status='reserved'""",(self.job,key)).fetchone()

    @serialized
    def receipt(self,key,role,usage,answer,*,disposition=None):
        old=self._reservation(key)
        if old is None:return
        # The callback can arrive in a different worker, round, or process.
        tokens,estimate,lane,role,turn=old
        i,o=usage.input_tokens,usage.output_tokens
        d=getattr(usage,"input_tokens_details",None)
        c=min(i,getattr(d,"cached_tokens",0) or 0)
        w=min(i-c,getattr(d,"cache_write_tokens",0) or 0)
        usd=price(i,o,c,w,self.rates)
        with self.conn:
            changed=self.conn.execute("""UPDATE calls SET status=?,i=?,o=?,cached=?,writes=?,usd=?,answer=?
                        WHERE job=? AND key=? AND status='reserved'""",("done" if answer else "invalid",i,o,c,w,usd,
                        json.dumps(answer,ensure_ascii=False) if answer else None,self.job,key)).rowcount
            if changed and answer:
                self.conn.execute("DELETE FROM model_recovery WHERE job=? AND key=? AND action='retry'",(self.job,key))
            elif changed and disposition:
                # A crash while writing the trace must not turn the second
                # billed failure into another model attempt on the next run.
                self.conn.execute("INSERT OR REPLACE INTO model_recovery VALUES (?,?,?)",
                                  (self.job,key,disposition))
        self.inflight.discard(key)
        if not changed:return
        self._hold(lane,-1,-tokens,-estimate)
        self._spent(i+o-tokens,usd-estimate)
        self._charge(lane,role,1,i,o,c,w,usd)
        snap=self.snapshot()
        self.log(role,model=self.cfg.get("model","unconfigured"),provider=self.cfg.get("provider","custom"),
                 loop=lane,round=turn,input_tokens=i,output_tokens=o,cached_tokens=c,cache_write_tokens=w,usd=usd,
                 total_tokens=snap["tokens"],total_usd=snap["usd"],decision=answer,usage=snap)

    @serialized
    def failed(self,key,known_rejection,*,defer=False):
        old=self._reservation(key)
        if old is None:return
        tokens,estimate,lane,role,turn=old
        self.inflight.discard(key)
        if known_rejection:
            with self.conn:
                changed=self.conn.execute("DELETE FROM calls WHERE job=? AND key=? AND status='reserved'",
                                          (self.job,key)).rowcount
            if changed:
                self._hold(lane,-1,-tokens,-estimate)
                self._spent(-tokens,-estimate)
        elif defer and role in ("reviewer","auditor","arbitrator"):
            # Never release, settle, or replay a possibly billable request.
            # Archive the reservation and block its original key atomically,
            # even if the process exits before the review worker checkpoints.
            with self.conn:
                self.conn.execute("""UPDATE calls SET key=key||':'||rowid
                    WHERE job=? AND key=? AND status='reserved'""",(self.job,key))
                self.conn.execute("INSERT OR REPLACE INTO model_recovery VALUES (?,?,'unconfirmed')",
                                  (self.job,key))
        self.log("model_failure",loop=lane,role=role,round=turn,known=known_rejection,usage=self.snapshot())
