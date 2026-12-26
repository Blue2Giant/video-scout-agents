"""Per-topic progress for serialized searches with shared or separate limits."""
from datetime import datetime
from threading import RLock


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Campaign:
    def __init__(self,topics,cfg):
        self.lock=RLock()
        self.started=now()
        self.cfg={k:cfg.get(k) for k in ("model","provider","uncapped","shared_budget","token_budget","budget_usd")}
        if cfg.get("provider")=="codex-enterprise":
            import cli_config
            if cli_config.is_plan():self.cfg["plan_account"]=cli_config.plan_account()
        self.cfg.update(platform=" / ".join(cfg.get("platforms",[])),title="分类寻源 · "+"、".join(topics))
        self.tasks=[dict(topic=t,job="",status="waiting",target_seconds=cfg["total_seconds"],seconds=0,
                         count=0,checked=0,tokens=0,usd=0.,reserved_tokens=0,reserved_usd=0.,round=0,note="",xlsx=False,lanes=[])
                    for t in topics]
        self.active=None
        self.baseline={}
        self.status="starting"
        self.budget_stop=False
        self.note="分类依次运行，独立计时，共用本次总预算。" if cfg.get("shared_budget") and not cfg.get("uncapped") else "分类依次运行，每类独立计时。"


    def start(self,index,panel):
        with self.lock:
            self._capture()
            self.active=(index,panel)
            self.status="running"

    def _capture(self):
        if not self.active:return
        i,panel=self.active
        s=panel.snapshot()
        u,g=s["usage"],s["progress"]
        if i==0 and s["history"]:
            self.baseline={k:s["history"].get(k,0) for k in ("work_rows","works","aliases","indexed")}
        usage={row["loop"]:row for row in u.get("lanes",[])}
        lanes=[]
        for x in [dict(loop=0,seconds=None,won=None,stage=s["planner"]["status"]),*s["loops"]]:
            bill=usage.get(x["loop"],{})
            lanes.append({k:x.get(k) for k in ("loop","seconds","won","stage")} |
                         {k:bill.get(k) for k in ("tokens","reserved_tokens","usd")})
        status=s["status"]
        if status=="finished" and (g["seconds"]<s["goal"]["total_seconds"] or g["count"]<s["goal"]["count"]):
            status="partial"
        self.tasks[i].update(job=s["job"],status=status,seconds=g["seconds"],count=g["count"],checked=g["checked"],
            tokens=u["tokens"],usd=u["usd"],reserved_tokens=u["reserved_tokens"],reserved_usd=u.get("reserved_usd",0.),round=s["round"],
            note=s["stop"],xlsx=s["xlsx"],lanes=lanes,
            csv=s.get("csv",False),stage=s.get("stage",False),stage_count=s.get("stage_count",0),
            retries=s.get("retries",0),last_retry=s.get("last_retry",""))

    def finish(self,stopped):
        with self.lock:
            self._capture()
            self.active=None
            if any(t["status"]=="interrupted" for t in self.tasks):
                task=next(t for t in self.tasks if t["status"]=="interrupted")
                self.status,self.note="interrupted",task["topic"]+"已暂停。"+(task.get("note") or "请查看最近任务中的断点。")
            elif self.budget_stop:self.status,self.note="partial","公共预算不足，已保存断点，未启动后续分类。"
            elif stopped:
                self.status,self.note="stopped","已暂停并保存断点。后续分类尚未启动。"
                for task in reversed(self.tasks):
                    if task["job"]:
                        if task["status"]=="partial":task["status"]="stopped"
                        break
            elif all(t["status"]=="finished" for t in self.tasks):
                self.status,self.note="finished","所有分类均达标。"
            else:self.status,self.note="partial","仍有分类未达标，可在首页查看各自的断点和停止原因。"

    def snapshot(self):
        with self.lock:
            self._capture()
            return dict(**self.cfg,started=self.started,updated=now(),status=self.status,note=self.note,
                        active=self.active[1].folder.name if self.active else "",baseline=self.baseline.copy(),
                        tasks=[x.copy() for x in self.tasks])
