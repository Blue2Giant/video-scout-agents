"""Durable search ledger. Queries, pages and candidate outcomes are first-class state."""
import heapq, json, math, re, sqlite3, time, unicodedata
from functools import lru_cache
from collections import Counter, defaultdict
from rapidfuzz.fuzz import ratio
from meter import digest
from verify import identity,flat,sec
from sources import SOURCES

KEYS=dict(zip(SOURCES,("zh","en","web")))
PAGE_SIZE=20

def batch_lane(key):
    """A lane can own multiple batches. Old checkpoints use the lane number alone."""
    if not isinstance(key,str) or not re.fullmatch(r"(?:[1-9]|10)(?::[1-9][0-9]*)?",key):
        raise RuntimeError("断点批次编号无效")
    return int(key.split(":",1)[0])

def norm(text):
    text=unicodedata.normalize("NFKC",str(text)).casefold()
    return " ".join(sorted(re.findall(r"[\w]+",text)))

def scope_id(cfg):
    # Keep semantic/filters isolation; changing target volume or budget reuses the same pool.
    keys=("topic","scope","platforms","must","exclude","min_seconds","max_seconds","vision","channels")
    def canonical(x):
        if isinstance(x,list):return sorted(canonical(v) for v in x)
        if isinstance(x,str):return " ".join(unicodedata.normalize("NFKC",x).casefold().split())
        return x
    if "memory_channels" in cfg:cfg=dict(cfg,channels=cfg["memory_channels"])
    return digest({k:canonical(cfg[k]) for k in keys})[:24]

def encode(obj):
    return json.dumps(obj,separators=(",",":"),ensure_ascii=False)

def _name(value):
    return " ".join(unicodedata.normalize("NFKC",str(value or "")).casefold().split())[:100]

@lru_cache(256)
def _terms(text):
    s=unicodedata.normalize("NFKC",text).casefold()
    words=set(re.findall(r"[a-z0-9]{3,}",s))
    for phrase in re.findall(r"[\u3400-\u9fff]+",s):
        words.update(phrase[i:i+2] for i in range(len(phrase)-1))
    return words


class Memory:
    def __init__(self,path,cfg,job):
        path.parent.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(path,timeout=10)
        self.db.row_factory=sqlite3.Row
        self.job,self.cfg=job,cfg
        self.space=scope_id(cfg) if not cfg["fresh"] else job
        self._already_filtered=set()
        self._topic=flat(cfg["topic"])
        self._excluded=[flat(x) for x in cfg["exclude"] if flat(x)]
        self.db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS jobs(job TEXT PRIMARY KEY, space TEXT, state TEXT);
        CREATE TABLE IF NOT EXISTS saved_plans(job TEXT,n INTEGER,data TEXT,PRIMARY KEY(job,n));
        CREATE TABLE IF NOT EXISTS results(job TEXT,n INTEGER,data TEXT,PRIMARY KEY(job,n));
        CREATE TABLE IF NOT EXISTS probes(id INTEGER PRIMARY KEY, space TEXT, job TEXT,
           turn INTEGER, src TEXT, qkey TEXT,q TEXT,facet TEXT,page INTEGER,raw INTEGER,
           valid INTEGER,fresh INTEGER,checked INTEGER DEFAULT 0,won INTEGER DEFAULT 0,
           secs INTEGER DEFAULT 0, note TEXT, at REAL);
        CREATE INDEX IF NOT EXISTS by_query ON probes(space,src,qkey,id);
        CREATE INDEX IF NOT EXISTS recent_queries ON probes(space,at);
        CREATE INDEX IF NOT EXISTS by_turn ON probes(job,turn,id);
        CREATE TABLE IF NOT EXISTS pool(space TEXT,uid TEXT,probe INTEGER,src TEXT,
           job TEXT,state TEXT,data TEXT,updated REAL,PRIMARY KEY(space,uid));
        CREATE INDEX IF NOT EXISTS backlog ON pool(space,state,probe);
        CREATE INDEX IF NOT EXISTS recent_checks ON pool(space,updated DESC)
            WHERE state NOT IN ('pending','reserved','作者限额','历史排除');
        CREATE TABLE IF NOT EXISTS aliases(space TEXT,uid TEXT,PRIMARY KEY(space,uid));
        CREATE TABLE IF NOT EXISTS existing_ids(job TEXT,uid TEXT,PRIMARY KEY(job,uid));
        CREATE TABLE IF NOT EXISTS accepted(space TEXT,uid TEXT,job TEXT,seconds INTEGER,
            title TEXT,author TEXT,url TEXT,PRIMARY KEY(space,uid));
        CREATE INDEX IF NOT EXISTS by_length ON accepted(space,seconds);
        CREATE TABLE IF NOT EXISTS fingerprints(space TEXT,uid TEXT,model TEXT,
            phashes TEXT,vec BLOB,PRIMARY KEY(space,uid));
        """)

        columns={r[1] for r in self.db.execute("PRAGMA table_info(probes)")}
        if "lane" not in columns:self.db.execute("ALTER TABLE probes ADD COLUMN lane INTEGER DEFAULT 1")
        if "strategy" not in columns:self.db.execute("ALTER TABLE probes ADD COLUMN strategy TEXT DEFAULT ''")
        self._upgrade_queue()

    def _features(self,item,q,facet):
        # Compute expensive, immutable relevance signals once per unique URL.
        # A change in the total runtime goal does not invalidate scope_id.
        hint=str(item.get("hint") or "")
        title=flat(hint)
        words=_terms(q or "")
        relevance=.5*(self._topic in title)+len(words & _terms(hint))/max(1,len(words))
        try:seconds=sec(item.get("estimate"))
        except (ValueError,OverflowError):seconds=0
        if not 0<seconds<=2147483647:seconds=0
        if any(x in title for x in self._excluded):relevance-=2
        allowed=not seconds or (seconds>=self.cfg["min_seconds"] and
                           (not self.cfg["max_seconds"] or seconds<=self.cfg["max_seconds"]))
        if not allowed:relevance-=1.5
        if self.cfg["vision"]=="strict" and item["platform"] not in ("B站","YouTube"):relevance-=2
        # A duration hint is never proof of eligibility. Bound its influence
        # so a long unrelated result cannot displace an on-topic one.
        bonus=.36*min(1,math.sqrt(seconds/3600)) if allowed else 0.
        author=_name(item.get("author") or item.get("author_hint") or item.get("uploader"))
        return item["platform"],_name(facet),author,seconds,relevance,relevance+bonus

    def _upgrade_queue(self):
        """Migrate only the active scope, where the original filters are known."""
        cols={r[1] for r in self.db.execute("PRAGMA table_info(pool)")}
        for name,kind in (("platform","TEXT"),("facet","TEXT"),("creator","TEXT"),
                          ("estimate","INTEGER"),("score","REAL"),("long_score","REAL"),
                          ("prior_job","TEXT")):
            if name not in cols:self.db.execute(f"ALTER TABLE pool ADD COLUMN {name} {kind}")
        self.db.executescript("""
        CREATE INDEX IF NOT EXISTS unranked ON pool(space) WHERE score IS NULL;
        CREATE INDEX IF NOT EXISTS creator_wins ON pool(job,platform,creator) WHERE state='入选';
        CREATE TABLE IF NOT EXISTS inventory(
            space TEXT,dim TEXT,name TEXT,waiting INTEGER,held INTEGER,known INTEGER,
            seconds INTEGER,won INTEGER,PRIMARY KEY(space,dim,name)) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS underrepresented ON inventory(space,dim,won+held,name) WHERE waiting>0;
        CREATE INDEX IF NOT EXISTS covered ON inventory(space,dim,won DESC,name) WHERE won>0;
        """)
        for score in ("score","long_score"):
            for dim in ("","facet","creator","platform"):
                fields="space,"+(dim+"," if dim else "")+score+" DESC"
                self.db.execute(f"""CREATE INDEX IF NOT EXISTS queue_{score}_{dim}
                                ON pool({fields}) WHERE state='pending'""")
        # All counters live in the same transaction as allocation, release,
        # rejection, expiry or acceptance. Rollback restores the old frontier.
        for verb,ref,sign in (("INSERT","NEW",1),("DELETE","OLD",-1),
                              ("UPDATE","NEW",1),("UPDATE","OLD",-1)):
            event=verb if verb!="UPDATE" else "UPDATE OF state,score,creator"
            values=[]
            for dim,col in (("all","''"),("platform",ref+".platform"),("src",ref+".src"),
                            ("facet",ref+".facet"),("creator",ref+".creator")):
                values.append(f"""({ref}.space,'{dim}',{col},
                    {sign}*({ref}.state='pending'),{sign}*({ref}.state='reserved'),
                    {sign}*({ref}.state='pending' AND {ref}.estimate>0),
                    {sign}*({ref}.state='pending')*{ref}.estimate,{sign}*({ref}.state='入选'))""")
            self.db.execute(f"""CREATE TRIGGER IF NOT EXISTS inventory_{verb}_{ref}
                AFTER {event} ON pool WHEN {ref}.score IS NOT NULL
                AND {ref}.state IN ('pending','reserved','入选') BEGIN
                INSERT INTO inventory VALUES {','.join(values)}
                ON CONFLICT(space,dim,name) DO UPDATE SET waiting=waiting+excluded.waiting,
                    held=held+excluded.held,known=known+excluded.known,
                    seconds=seconds+excluded.seconds,won=won+excluded.won;
                END""")
        with self.db:
            while True:
                old=self.db.execute("""SELECT a.rowid,a.data,p.q,p.facet FROM pool a JOIN probes p
                     ON p.id=a.probe WHERE a.space=? AND a.score IS NULL LIMIT 500""",(self.space,)).fetchall()
                if not old:break
                self.db.executemany("""UPDATE pool SET platform=?,facet=?,creator=?,estimate=?,
                      score=?,long_score=? WHERE rowid=?""",
                      [(*self._features(json.loads(r[1]),r[2],r[3]),r[0]) for r in old])
            # An interrupted job might not have reached release_existing().
            # The process lock is already held when this writer opens. Restore
            # stock even if the next job has no exclusion file of its own.
            self.db.execute("""UPDATE pool SET state='pending',job=prior_job,prior_job=NULL
                        WHERE space=? AND state='历史排除' AND job!=?""",(self.space,self.job))
            # Older jobs saved the verified AV alias in the page evidence but
            # only indexed the BV URL they found. Preserve the exact part.
            self.db.execute("""INSERT OR IGNORE INTO aliases(space,uid)
                SELECT space,json_extract(data,'$.page_alias') FROM pool
                WHERE space=? AND state='入选' AND uid GLOB 'B站:BV*'
                  AND json_extract(data,'$.page_alias') GLOB 'B站:av[0-9]*'""",(self.space,))

    def save(self,state):
        # Only the active wave is mutable. Archive completed waves exactly once.
        snap={k:v for k,v in state.items() if k!="records"}
        plans=state.get("plans",[])
        if len(plans)>1:
            done=self.db.execute("SELECT COALESCE(MAX(n),0) FROM saved_plans WHERE job=?",(self.job,)).fetchone()[0]
            if done<len(plans)-1:
                self.db.executemany("INSERT INTO saved_plans VALUES(?,?,?)",
                    [(self.job,i+1,encode(plans[i])) for i in range(done,len(plans)-1)])
            snap.update(plans=plans[-1:],_plan_prefix=len(plans)-1)
        self.db.execute("INSERT OR REPLACE INTO jobs VALUES(?,?,?)",
                        (self.job,self.space,encode(snap)))

    def restore(self):
        row=self.db.execute("SELECT state FROM jobs WHERE job=? AND space=?",(self.job,self.space)).fetchone()
        if not row:return None
        st=json.loads(row[0])
        prefix=st.pop("_plan_prefix",0)
        if prefix:
            earlier=[json.loads(r[0]) for r in self.db.execute(
                "SELECT data FROM saved_plans WHERE job=? AND n<=? ORDER BY n",(self.job,prefix))]
            if len(earlier)!=prefix:raise RuntimeError("计划断点缺失，无法恢复")
            st["plans"]=earlier+st["plans"]
        if "records" in st:  # Upgrade early snapshots in place.
            with self.db:
                for item in st["records"]:self.record(item,legacy=True)
        else:
            st["records"]=[json.loads(r[0]) for r in self.db.execute("SELECT data FROM results WHERE job=? ORDER BY n",(self.job,))]
        if "jobs" in st:
            self.check_wave(st,self.db,self.space,self.job,{r["n"] for r in st["records"]},len(st["records"]))
        # Those exclusions are temporarily released for other jobs on exit.
        # Do not spend checks on the same work/channel or capped author again.
        self._already_filtered={r["origin_uid"] for r in st["records"]
                                if r.get("origin_uid") and r.get("status") in ("历史排除","作者限额")}
        return st

    @staticmethod
    def check_wave(st,db,space,job,numbers,record_count):
        """Check the durable frontier before starting tools or paying for calls."""
        inside=st["phase"]=="wave"
        finished=st["plans"][:-1] if inside else st["plans"]
        if all("checked" in p for p in finished):
            expected=sum(p["checked"] for p in finished)+(st["used"] if inside else 0)
            if record_count!=expected:
                raise RuntimeError("断点与已提交的核验条数不一致，已停止以保护原进度")
        if len(numbers)!=record_count:raise RuntimeError("断点中的核验编号重复")
        claims=set()
        for lane,task in st["jobs"].items():
            if not inside or not task["items"] or task["phase"] not in ("review","visual"):
                raise RuntimeError("断点中存在无法识别的审核任务，已停止以保护原进度")
            for row in task["items"]:
                claim=(row["origin_uid"],row["probe"])
                if (claim in claims or row["n"] in numbers or row.get("loop",1)!=batch_lane(lane) or
                    row["round"]!=st["turn"]):
                    raise RuntimeError("断点中的批次、编号或分支不一致，已停止以保护原进度")
                claims.add(claim)
                numbers.add(row["n"])
        held={tuple(r) for r in db.execute(
            "SELECT uid,probe FROM pool WHERE space=? AND job=? AND state='reserved'",(space,job))}
        if held!=claims:
            raise RuntimeError("断点内的待核验候选与队列不一致，已停止以保护原进度")
        st["next_n"]=max(st.get("next_n",1),max(numbers,default=0)+1)

    def record(self,row,*,legacy=False):
        try:
            self.db.execute("INSERT INTO results VALUES(?,?,?)",(self.job,row["n"],encode(row)))
        except sqlite3.IntegrityError:
            if legacy:
                previous=self.db.execute("SELECT data FROM results WHERE job=? AND n=?",
                                         (self.job,row["n"])).fetchone()
                if previous and json.loads(previous[0])==row:return
            raise RuntimeError("断点中的核验编号已提交，已停止以避免覆盖原结果") from None

    def health(self):
        # Rolling window distinguishes inaccessible links from poor semantic matches.
        info=defaultdict(Counter)
        for platform,status,preview in self.db.execute("""SELECT platform,state,
                     CASE WHEN state IN ('待核验','视觉待核验') THEN data END FROM pool
                     WHERE space=? AND state NOT IN ('pending','reserved','作者限额','历史排除')
                     AND updated>? ORDER BY updated DESC LIMIT 120""",(self.space,time.time()-86400)):
            if preview and json.loads(preview).get("model_pending"):continue
            h=info[platform]
            h["tested"]+=1
            h["inaccessible"]+=status=="待核验"
            h["preview_unavailable"]+=int(status=="视觉待核验" and not json.loads(preview).get("samples"))
            h["accepted"]+=status=="入选"
        return dict(info)

    def blocked(self,health=None):
        return {k for k,h in (self.health() if health is None else health).items() if h["tested"]>=4 and
                h["inaccessible"]/h["tested"]>=.85 and not h["accepted"]}

    def pending(self):
        row=self.db.execute("SELECT waiting FROM inventory WHERE space=? AND dim='all' AND name=''",(self.space,)).fetchone()
        return row[0] if row else 0

    def supply(self):
        row=self.db.execute("""SELECT waiting,held,known,seconds FROM inventory
                               WHERE space=? AND dim='all' AND name=''""",(self.space,)).fetchone()
        pending,reserved,known,seconds=row or (0,0,0,0)
        facets=self.db.execute("""SELECT COUNT(*) FROM inventory
                    WHERE space=? AND dim='facet' AND name!='' AND waiting>0""",(self.space,)).fetchone()[0]
        platforms=dict(self.db.execute("""SELECT name,waiting FROM inventory
                      WHERE space=? AND dim='platform' AND waiting>0""",(self.space,)))
        return dict(pending=pending,reserved=reserved,known=known,seconds=seconds,
                    facets=facets,platforms=platforms)

    def diversity(self):
        """A compact, scope-wide summary. Do not send titles or candidate lists."""
        def count(dim):
            return self.db.execute("""SELECT COUNT(*) FROM inventory WHERE space=? AND dim=?
                      AND name!='' AND won>0""",(self.space,dim)).fetchone()[0]
        def top(dim,limit):
            return [[name[:24],n] for name,n in self.db.execute("""SELECT name,won FROM inventory
                      WHERE space=? AND dim=? AND name!='' AND won>0 ORDER BY won DESC,name LIMIT ?""",
                      (self.space,dim,limit))]
        accepted,seconds=self.db.execute("""SELECT COUNT(*),COALESCE(SUM(seconds),0)
                    FROM accepted WHERE space=?""",(self.space,)).fetchone()
        return dict(accepted=accepted,seconds=seconds,authors=count("creator"),top_authors=top("creator",5),
                    facets=count("facet"),top_facets=top("facet",8),platforms=dict(top("platform",8)))

    def release_limited(self):
        """Keep over-quota candidates off this job's queue until its final exit."""
        return self.db.execute("""UPDATE pool SET state='pending',updated=?
                  WHERE space=? AND job=? AND state='作者限额'""",
                  (time.time(),self.space,self.job)).rowcount

    def hide_existing(self):
        """Call once per startup (including resume), inside the writer transaction.

        The job lock guarantees that a previous holder has stopped. Restore
        stranded exclusions first, then atomically apply this job's ID set.
        Leave the original discovery timestamp and all reserved rows intact.
        """
        self.db.execute("""UPDATE pool SET state='pending',job=prior_job,prior_job=NULL
                        WHERE space=? AND state='历史排除'""",(self.space,))
        hidden=self.db.execute("""UPDATE pool SET state='历史排除',prior_job=job,job=?
                      WHERE space=? AND state='pending' AND uid IN
                      (SELECT uid FROM existing_ids WHERE job=?)""",
                      (self.job,self.space,self.job)).rowcount
        if self._already_filtered:
            self.db.executemany("""UPDATE pool SET state='历史排除',prior_job=job,job=?
                       WHERE space=? AND state='pending' AND uid=?""",
                       ((self.job,self.space,uid) for uid in self._already_filtered))
        return hidden

    def release_existing(self):
        return self.db.execute("""UPDATE pool SET state='pending',job=prior_job,prior_job=NULL
                      WHERE space=? AND job=? AND state='历史排除'""",
                      (self.space,self.job)).rowcount

    def history(self):
        groups={}
        for r in self.db.execute("""SELECT src,qkey,q,facet,id,page,valid,fresh,checked,won,secs,at FROM probes
                                 WHERE space=? AND at>? AND COALESCE(note,'') NOT LIKE '渠道失败%' ORDER BY id DESC""",
                                 (self.space,time.time()-30*86400)):
            key=(r["src"],r["qkey"])
            if key not in groups:groups[key]=([], [0]*5)
            recent,totals=groups[key]
            if len(recent)<5:recent.append(r)
            for i,value in enumerate(r[6:11]):totals[i]+=value
        hist=[]
        for (src,key),(rs,totals) in groups.items():
            last=rs[0]
            valid,fresh,n,won,secs=totals
            low=lambda x:x["fresh"]/max(1,x["valid"])<self.cfg["min_novelty"]
            stale=len(rs)>=2 and all(low(x) for x in rs[:2])
            exhausted=src=="Agent Reach" and last["page"]*PAGE_SIZE>=60
            poor=last["checked"]>=6 and last["won"]==0
            cooldown=(stale or exhausted or poor or not last["valid"]) and time.time()-last["at"]<86400
            # Decay old evidence. Bayesian smoothing avoids a single hit dominating.
            weights=[0.6**k for k in range(min(5,len(rs)))]
            hits=sum(w*r["won"] for w,r in zip(weights,rs))
            trials=sum(w*r["checked"] for w,r in zip(weights,rs))
            novelty=sum(w*r["fresh"] for w,r in zip(weights,rs))/max(1,sum(w*r["valid"] for w,r in zip(weights,rs)))
            score=(hits+1)/(trials+3)*novelty
            hist.append(dict(src=src,q=last["q"],key=key,facet=last["facet"],id=last["id"],
                  page=0 if (exhausted or stale or poor or not last["valid"]) and not cooldown else last["page"],
                  valid=valid,new=fresh,checked=n,won=won,seconds=secs,
                  novelty=round(fresh/max(1,valid),3),yield_rate=round(won/max(1,valid),3),
                  pass_rate=round(won/n,3) if n else None,score=round(score,3),cool=cooldown))
        return hist

    def context(self,hist):
        totals=defaultdict(Counter)
        facets=Counter()
        for item in hist:
            totals[item["src"]].update({k:item[k] for k in ("valid","new","checked","won","seconds")})
            facets[item["facet"]]+=item["won"]
        backlog=dict(self.db.execute("SELECT name,waiting FROM inventory WHERE space=? AND dim='src' AND waiting>0",(self.space,)))
        ctx=dict(queries=len(hist),backlog=backlog,channels=dict(totals),platform_health=self.health(),
                 covered=facets.most_common(10),recent=[],strong=[],cooldown=[])
        seen=set()
        def include(which,rows,count):
            for h in rows:
                if len(ctx[which])>=count:break
                if h["id"] in seen:continue
                item={k:h[k] for k in ("src","q","facet","page","new","novelty","checked","won","pass_rate","yield_rate","seconds","cool")}
                ctx[which].append(item)
                if len(encode(ctx))>4000:
                    ctx[which].pop()
                    break
                seen.add(h["id"])
        include("recent",hist,6)
        include("strong",heapq.nlargest(11,(x for x in hist if x["won"] and not x["cool"]),key=lambda x:x["score"]),5)
        include("cooldown",(x for x in hist if x["cool"]),4)
        assert len(encode(ctx))<=4200
        return ctx

    def schedule(self,plan,hist):
        scheduled={}
        blocked=self.blocked()
        for src in self.cfg["channels"]:
            platform={"OpenCLI":"B站","Agent Reach":"YouTube"}.get(src)
            if len(self.cfg["channels"])>1 and platform in blocked and self.pending()>0:continue
            if platform and self.cfg["platforms"] and platform not in self.cfg["platforms"]:continue
            k=KEYS[src]
            previous={h["key"]:h for h in hist if h["src"]==src}
            best=max((h for h in previous.values() if not h["cool"] and h["checked"]>=3
                      and h["score"]>=.37),key=lambda h:h["score"],default=None)
            choices=[(plan.get(k,""),"探索"),(plan.get("alt_"+k,""),"备用")]
            # Exploit a proven direction once, then leave room for exploration.
            if best and best["page"]==1 and best["won"]>=2:
                choices.insert(0,(best["q"],"高产翻页"))
            for q,why in choices:
                q=q.strip()[:100]
                if not norm(q) or q.startswith("-") or re.search(r"https?://|[\r\n\x00]",q):continue
                key=norm(q)
                past=previous.get(key)
                if any(h["cool"] and (key==h["key"] or ratio(key,h["key"])>=92) for h in previous.values()):continue
                if past:
                    q=past["q"]
                    if why!="高产翻页":why="续页"
                page=(past["page"] if past else 0)+1
                facet=past["facet"] if past else (plan.get("facet_"+k,q) if why!="备用" else q)
                scheduled[src]=dict(q=q,key=key,page=page,facet=facet[:24],strategy=why)
                break
        return scheduled

    def ingest(self,turn,scheduled,raw,notes):
        stats=Counter(raw=len(raw))
        bysrc={s:dict(valid=0,fresh=0) for s in scheduled}
        ids={}
        for src,query in scheduled.items():
            note=next((n for n in notes if n["source"]==src),{})
            ids[src]=self.db.execute("""INSERT INTO probes(space,job,turn,src,qkey,q,facet,page,raw,
                valid,fresh,note,at,lane,strategy) VALUES(?,?,?,?,?,?,?,?,?,0,0,?,?,?,?)""",
                (self.space,self.job,turn,src,query["key"],query["q"],query["facet"],query["page"],
                 note.get("rows",0),note.get("note",""),time.time(),query.get("loop",1),query.get("strategy",""))).lastrowid
        for r in raw:
            ref=identity(r["url"])
            if not ref:
                stats["unsupported"]+=1
                continue
            kind,key,url=ref
            if self.cfg["platforms"] and kind not in self.cfg["platforms"]:
                stats["filtered"]+=1
                continue
            src=r["source"]
            uid=kind+":"+key
            bysrc[src]["valid"]+=1
            excluded=self.db.execute("""SELECT 1 FROM existing_ids WHERE job=? AND uid=?
                     UNION ALL SELECT 0 FROM aliases WHERE space=? AND uid=? LIMIT 1""",
                     (self.job,uid,self.space,uid)).fetchone()
            if excluded:
                stats["duplicates"]+=1
                if excluded[0]:stats["existing_duplicates"]+=1
                continue
            item=dict(r,platform=kind,uid=uid,url=url,probe=ids[src],origin_uid=uid)
            features=self._features(item,scheduled[src]["q"],scheduled[src]["facet"])
            added=self.db.execute("""INSERT OR IGNORE INTO pool(space,uid,probe,src,job,state,data,updated,
                    platform,facet,creator,estimate,score,long_score) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (self.space,uid,ids[src],src,self.job,"pending",encode(item),time.time(),*features)).rowcount
            if added:
                bysrc[src]["fresh"]+=1
                stats["unique"]+=1
            else:stats["duplicates"]+=1
        for src,x in bysrc.items():
            self.db.execute("UPDATE probes SET valid=?,fresh=? WHERE id=?",(x["valid"],x["fresh"],ids[src]))
        return stats

    def claim(self,batch):
        for task in batch:
            result=self.db.execute("""UPDATE pool SET state='reserved',job=?,updated=?
                WHERE space=? AND uid=? AND state='pending'""",
                (self.job,time.time(),self.space,task["origin_uid"]))
            if result.rowcount!=1:raise RuntimeError("候选已被其他任务占用")

    def release(self,row):
        released=self.db.execute("""UPDATE pool SET state='pending',updated=? WHERE space=? AND uid=?
                           AND job=? AND state='reserved'""",
                        (time.time(),self.space,row["origin_uid"],self.job))
        if released.rowcount!=1:raise RuntimeError("候选已释放或不属于本任务，停止重复写入")

    def take(self,n,owner=None,turn=None,exclude_turn=None):
        """Rank a bounded frontier across the *whole* queue, not the latest N pages."""
        if n<=0:return []
        score="long_score" if self.cfg.get("total_seconds") else "score"
        ids=set()
        size=max(n, min(160,max(48,6*n)))
        if owner is not None:
            # A lane has only a few current probes. The backlog index narrows
            # candidates before sorting, even with large unrelated histories.
            probes=self.db.execute("SELECT id FROM probes WHERE job=? AND turn=? AND lane=?",
                                   (self.job,turn,owner))
            for probe, in probes:
                ids.update(x[0] for x in self.db.execute(f"""SELECT rowid FROM pool
                    INDEXED BY backlog WHERE space=? AND state='pending' AND probe=?
                    ORDER BY {score} DESC,rowid LIMIT ?""",(self.space,probe,size)))
        else:
            # Pending scores are indexed by scope, with an additional path for
            # underexposed authors/facets/platforms behind thousands of ties.
            extra="" if exclude_turn is None else "AND a.probe NOT IN (SELECT id FROM probes WHERE job=? AND turn=?)"
            excluded=() if exclude_turn is None else (self.job,exclude_turn)
            def candidates(dim="",key="",limit=size):
                filt=f"AND a.{dim}=?" if dim else ""
                args=(self.space,*((key,) if dim else ()),*excluded,limit)
                return self.db.execute(f"""SELECT a.rowid FROM pool a INDEXED BY queue_{score}_{dim}
                    WHERE a.space=? AND a.state='pending' {filt} {extra}
                    ORDER BY a.{score} DESC,a.rowid LIMIT ?""",args)
            ids.update(x[0] for x in candidates())
            if len(ids)==size:
                for dim in ("creator","facet","platform"):
                    keys=self.db.execute("""SELECT name FROM inventory WHERE space=? AND dim=?
                          AND name!='' AND waiting>0 ORDER BY won+held,name LIMIT 12""",(self.space,dim))
                    for name, in keys:
                        ids.update(x[0] for x in candidates(dim,name,min(n,3)))
        if not ids:return []
        health=self.health()
        blocked=self.blocked(health)
        # Recompute only dynamic signals. Count held work as well as prior
        # wins so simultaneous loops do not all prefer the same creator.
        heap=[]
        frontier=list(ids)
        cap=self.cfg.get("max_per_author",0)
        quota="""(SELECT COUNT(*) FROM pool w WHERE w.job=? AND w.platform=a.platform
                      AND w.creator=a.creator AND w.state='入选')""" if cap else "0"
        for start in range(0,len(frontier),500):
            chunk=frontier[start:start+500]
            marks=",".join("?"*len(chunk))
            rows=self.db.execute(f"""SELECT a.rowid,a.{score},a.creator,a.facet,a.platform,
                a.probe,p.won,p.checked,c.won+c.held,f.won+f.held,t.won+t.held,{quota}
                FROM pool a JOIN probes p ON p.id=a.probe
                JOIN inventory c ON c.space=a.space AND c.dim='creator' AND c.name=a.creator
                JOIN inventory f ON f.space=a.space AND f.dim='facet' AND f.name=a.facet
                JOIN inventory t ON t.space=a.space AND t.dim='platform' AND t.name=a.platform
                WHERE a.rowid IN ({marks})""",([self.job] if cap else [])+chunk)
            for rid,base,creator,facet,platform,probe,won,checked,authors,topics,sites,own in rows:
                h=health.get(platform,{})
                tested=h.get("tested",0)
                reliability=(tested-h.get("inaccessible",0)+2)/(tested+3)
                value=base+.45*reliability+.6*(won+1)/(checked+3)-4*(platform in blocked)
                value-=min(.32,.16*math.sqrt(authors)) if creator else 0
                value-=min(.25,.11*math.sqrt(topics))+min(.08,.035*math.sqrt(sites))
                if cap and creator and own>=cap:value-=2.5
                heap.append((-value,rid,-value,creator,facet,platform,probe))
        # Lazy heap updates: batch penalties can only increase.
        heapq.heapify(heap)
        picked=[]
        authors,topics,sites,probes=(Counter() for _ in range(4))
        while heap and len(picked)<n:
            prev,rid,base,a,f,t,p=heapq.heappop(heap)
            cost=base+min(.55,.24*authors[a]+.16*topics[f]+.06*sites[t]+.14*probes[p])
            if cost>prev:
                heapq.heappush(heap,(cost,rid,base,a,f,t,p))
                continue
            if a:authors[a]+=1
            topics[f]+=1
            sites[t]+=1
            probes[p]+=1
            data=self.db.execute("SELECT data FROM pool WHERE rowid=?",(rid,)).fetchone()[0]
            picked.append(json.loads(data))
        return picked

    def mark(self,row):
        if self.db.execute("""SELECT 1 FROM pool WHERE space=? AND uid=? AND probe=?
                AND job=? AND state='reserved'""",
                (self.space,row["origin_uid"],row["probe"],self.job)).fetchone() is None:
            raise RuntimeError("候选的领取记录与任务不符，停止重复写入")
        won=int(row["status"]=="入选")
        self.db.execute("UPDATE probes SET checked=checked+1,won=won+?,secs=secs+? WHERE id=?",
                        (won,row.get("seconds",0) if won else 0,row["probe"]))
        if row["status"] in ("作者限额","历史排除"):
            self.db.execute("""UPDATE pool SET prior_job=CASE WHEN ?='历史排除' THEN job END,
                          job=?,state=?,updated=? WHERE space=? AND uid=?""",
                          (row["status"],self.job,row["status"],time.time(),self.space,row["origin_uid"]))
        else:
            self.db.execute("""UPDATE pool SET job=?,state=?,data=?,updated=?,
                    creator=CASE WHEN ? THEN ? ELSE creator END WHERE space=? AND uid=?""",
                    (self.job,row["status"],encode(row),time.time(),won,_name(row.get("author")),
                     self.space,row["origin_uid"]))
        if won:
            ids={row["uid"],row["origin_uid"]}
            if row.get("page_alias") and row["uid"].startswith("B站:BV"):
                ids.add(row["page_alias"])
            for uid in ids:
                self.db.execute("INSERT OR IGNORE INTO aliases VALUES(?,?)",(self.space,uid))
            self.db.execute("INSERT INTO accepted VALUES(?,?,?,?,?,?,?)",
                (self.space,row["uid"],self.job,row["seconds"],row["title"],row["author"],row["url"]))

    def queries(self,turn=None):
        sql="SELECT * FROM probes WHERE job=?"+(" AND turn=?" if turn is not None else "")+" ORDER BY id"
        return [dict(id=r["id"],round=r["turn"],source=r["src"],loop=r["lane"],strategy=r["strategy"],q=r["q"],page=r["page"],facet=r["facet"],rows=r["raw"],
            valid=r["valid"],fresh=r["fresh"],checked=r["checked"],won=r["won"],seconds=r["secs"],note=r["note"])
            for r in self.db.execute(sql,(self.job,turn) if turn is not None else (self.job,))]

    def purge_expired(self):
        # Never expire accepted rows. Keep historical yield, expire retryable failures earlier.
        with self.db:
            self.db.execute("""DELETE FROM pool WHERE space=? AND state NOT IN ('入选','reserved') AND
                  (updated<? OR (state IN ('待核验','视觉待核验') AND updated<?))""",
                  (self.space,time.time()-7*86400,time.time()-86400))
            self.db.execute("""DELETE FROM inventory WHERE space=? AND waiting=0 AND held=0 AND won=0""",
                            (self.space,))
