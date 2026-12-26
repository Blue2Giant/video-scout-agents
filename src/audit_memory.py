"""Read-only reconciliation of saved task state, search yields and model receipts."""
import json
from collections import Counter,defaultdict
from pathlib import Path
import sqlite3,sys

def readback(folder):
    root=Path(folder).resolve()
    data=json.loads((root/"report.json").read_text())
    from recovery import trace_events
    events=[e for e in trace_events(root/"trace.jsonl") if e.get("event")=="planner_context"]
    db=sqlite3.connect((root.parent/"memory.sqlite3").as_uri()+"?mode=ro",uri=True)
    try:
        probes=dict(db.execute("SELECT id,job FROM probes WHERE space=?",(data["memory"],)))
        vectors={uid for uid, in db.execute("SELECT uid FROM fingerprints WHERE space=?",(data["memory"],))}
        prior=set()
        for job, in db.execute("SELECT job FROM jobs WHERE space=? AND job<?",(data["memory"],root.name)):
            path=root.parent/job/"report.json"
            if path.is_file():
                other=json.loads(path.read_text())
                prior.update(r["uid"] for r in other["records"])
    finally:db.close()
    records=data["records"]
    by_number={r["n"]:r for r in records}
    picks=[by_number[n] for n in data["selected"]]
    strict=data["config"]["vision"]=="strict"
    assert all(r["status"]=="入选" and r["seconds"]>=data["config"]["min_seconds"] and
               (not data["config"]["max_seconds"] or r["seconds"]<=data["config"]["max_seconds"]) for r in picks)
    assert len(set(r["uid"] for r in picks))==len(picks)==data["status"]["count"]
    assert sum(r["seconds"] for r in picks)==data["status"]["seconds"]
    if strict:
        for r in picks:
            assert r["uid"] in vectors and r["verdict"]=="yes" and 3<=len(r["samples"])<=6
            assert set(r["hits"])<=set(r["samples"]) and len(set(r["hits"]))*2>len(r["samples"])
            assert all(0<=t<r["seconds"] for t in r["samples"])
    assert all(p["context_chars"]<=4200 for p in data["plans"])
    previous=sum(r["uid"] in prior for r in records)
    reused=sum(probes[r["probe"]]!=root.name for r in picks)
    count=len(picks)
    channels=data["channels"]
    n=sum(x["valid"] for x in channels)
    fresh=sum(x["fresh"] for x in channels)
    assert fresh==data["stats"].get("unique",0)
    assert n-fresh==data["stats"].get("duplicates",0)
    assert sum(x["rows"] for x in channels)==data["stats"].get("raw",0)
    calls=data["usage"]["calls"]
    assert sum(x["tokens"] for x in calls)==data["usage"]["tokens"]
    assert abs(sum(x["usd"] for x in calls)-data["usage"]["usd"])<1e-8
    traces={x["round"]:x["memory"] for x in events if x["event"]=="planner_context"}
    byrole=defaultdict(Counter)
    for x in calls:
        byrole[x["role"]].update({k:x[k] for k in ("tokens","input","output","usd")})
        byrole[x["role"]]["requests"]+=1
    def hms(seconds):
        return f"{seconds//3600}:{seconds//60%60:02}:{seconds%60:02}"
    target=data["config"].get("total_seconds",0)
    seconds=data["status"]["seconds"]
    goal=(f'整片时长目标 {hms(target)}，已入选 {hms(seconds)}，完成 {seconds/target:.2%}，'
          f'还差 {hms(max(0,target-seconds))}。' if target else f'累计整片时长 {hms(seconds)}。')
    stop=data['stop'].replace('剩余Token预算','剩余 Token 预算')
    lines=[f'# {data["config"]["topic"]}寻源验收','',
           f'完成核验 {len(records)} 条，入选 {count} 条。{goal}{stop}。',
           '',data["config"]["scope"] or f'本次按 {data["config"]["topic"]} 筛选。',
           '',"未完成核验的候选不计入目标。抽样支持主题判断，整片时长包含片头和转场，不能据此推断连续有效画面时长或全网可供总量。",
           '', '## 检索记忆','',
           f'- 本次查询返回 {n} 个可识别且符合平台限制的候选条次，首次入队 {fresh} 条，拦截重复 {n-fresh} 条次。',
           f'- 入选中 {reused} 条来自历史待核验队列，{count-reused} 条由本次查询首次发现。',
           f'- 与同一记忆空间下现存更早任务的 {len(prior)} 条已核验记录比较，本次重复核验了 {previous} 条。按原页视频 ID 比较。',
           '', '|轮次|已记忆查询数|轮前库存|摘要字符数|本轮核验|累计入选|缺少条数|',
           '|---:|---:|---:|---:|---:|---:|---:|']
    if data.get("history"):
        hist=data["history"]
        lines[lines.index("## 检索记忆")+2:lines.index("## 检索记忆")+2]=[
            f'- 任务历史索引含 {hist["indexed"]:,} 个规范 ID，来源 {hist["sources"]} 个，排除的历史时长和条数不抵扣新增目标。',
            f'- 本次启动暂时排除库存 {hist["hidden"]} 条，累计拦截检索命中 {data["stats"].get("existing_duplicates",0)} 次，核验或提交阶段拦截 {sum(r["status"]=="历史排除" for r in records)} 次。']
    by_round=Counter(a["round"] for a in records)
    for p in data["plans"]:
        t=p["round"]
        g=p.get("progress",data["status"])
        final_count=by_round[t]
        lines.append(f'|{t}|{traces.get(t,{}).get("queries","直接取队列")}|{p["backlog"]}|{p["context_chars"]}|{p.get("checked",str(final_count)+"（暂停）")}|{g.get("count","未完")}|{g.get("missing","未完")}|')
    if data["config"].get("loops"):
        lines.extend(["","## 分支执行统计","","|Loop|完成核验|入选|累计整片时长|模型 Token（含预留）|","|---:|---:|---:|---:|---:|"])
        for lane in range(1,data["config"]["loops"]+1):
            rows=[r for r in records if r.get("loop")==lane]
            accepted=[r for r in rows if r["status"]=="入选"]
            tokens=sum(c["tokens"] for c in calls if c.get("loop")==lane)
            lines.append(f'|{lane}|{len(rows)}|{len(accepted)}|{hms(sum(r["seconds"] for r in accepted))}|{tokens:,}|')
        lines.extend(["","全局规划费用单列。分支可能核验库存，表中按执行分支统计。原始查询贡献见工作簿的渠道记录。",""])
        for plan in data["plans"]:
            focus="、".join(dict.fromkeys(b["focus"] for b in plan.get("branches",[]))) or plan["focus"]
            feedback=plan.get("feedback",{}).get("reason",stop)
            lines.append(f'- 第 {plan["round"]} 轮 · {focus}。{feedback}。')
        errors=sum(c["note"] not in ("成功","无结果","") for c in channels)
        if errors:lines.extend(["",f'共有 {errors} 次检索记录了异常或部分引擎不可用，详见工作簿的渠道记录。'])
    if strict:
        samples=sum(len(r["samples"]) for r in picks)
        hits=sum(len(r["hits"]) for r in picks)
        lines.extend(['','## 公开预览复审','',
                 f'入选项共抽查 {samples} 个时间点，模型认定 {hits} 个符合主题。已检查命中时间属于抽样时间、落在视频时长内，且每条均有多数样本命中及本地向量记录。该检查不对模型的画面判断作二次标注。',
                 '','每条时间点均来自公开时间轴，可能有偏差。累计秒数仅代表整片时长。'])
    for path in sorted(root.glob("复查-*.json"),key=lambda p:p.stat().st_mtime,reverse=True):
        page=json.loads(path.read_text())
        if [a["url"] for a in page["records"]]!=[a["url"] for a in picks]:continue
        delta=[abs(a["expected_seconds"]-a["observed"]["seconds"]) for a in page["records"] if a["verified"]]
        lines.extend(["","## 导出后的独立复查","",f'从 Excel 重新读取 {page["count"]} 条链接，{page["passed"]} 条通过原页身份、标题和时长检查，允许时长误差 2 秒。'
            f'其中 {delta.count(0)} 条时长完全一致，{delta.count(1)} 条差 1 秒，{delta.count(2)} 条差 2 秒。[复查记录](./{path.name})'])
        break
    plan=data.get("provider")=="codex-enterprise"
    lines.extend(['','## 模型用量' ,'','|环节|请求|输入|输出|合计 Token|Token 占比|'+('' if plan else '估计费用（美元）|费用占比|'),
                  '|---|'+'---:|'*(5 if plan else 7)])
    for role,name in [("planner","规划"),("reviewer","初审"),("auditor","画面复审"),("arbitrator","重复仲裁")]:
        x=byrole[role]
        frac=x["tokens"]/(data["usage"]["tokens"] or 1)
        share=x["usd"]/(data["usage"]["usd"] or 1)
        lines.append(f'|{name}|{x["requests"]}|{x["input"]:,}|{x["output"]:,}|{x["tokens"]:,}|{frac:.1%}|'
                     +('' if plan else f'{x["usd"]:.8f}|{share:.1%}|'))
    note=('使用 Codex 企业额度。[企业权限说明](https://developers.openai.com/codex/enterprise/access-tokens)' if plan else
          f'估计费用 {data["usage"]["usd"]:.8f} 美元。实际计费以网关账单为准。')
    lines.extend(['',f'合计 {data["usage"]["tokens"]:,} Token，包含 {data["usage"]["reserved"]} 次待核预留。'+note,'',
                  '核对依据为本次运行日志、SQLite 记录和最终报告。若有独立网页复查，见同目录的复查文件。'])
    return "\n".join(lines)+"\n"

if __name__=="__main__":
    folder=Path(sys.argv[1])
    (folder/"验收.md").write_text(readback(folder),encoding="utf8")
    print("已核对查询来源、跨任务重复、命中时间和用量")
