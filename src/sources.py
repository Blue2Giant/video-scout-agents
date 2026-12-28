"""Public-search-only channels. No credentials are passed to child processes."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from itertools import zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory
import json, os, subprocess, sys
from verify import clean, identity
from searx_query import ENGINES, plain_query

ROOT=Path(__file__).resolve().parents[1]
WORK=Path(os.environ.get("SCOUT_WORK",ROOT/".runtime")).resolve()
SOURCES=("OpenCLI","Agent Reach","SearXNG")

def opencli_enabled():
    return not sys.platform.startswith("linux") and os.getenv("SCOUT_NO_OPENCLI","1")=="0"

def env():
    child={k:v for k,v in os.environ.items() if k in ("PATH","LANG","LC_ALL","TMPDIR","TZ","SSL_CERT_FILE")}
    path=[str(WORK/"py/bin")]
    if opencli_enabled():path.extend([str(WORK/"cli/node_modules/.bin"),"/opt/homebrew/bin"])
    path.append(child.get("PATH",os.defpath))
    child.update(HOME=str(WORK/"home"),PYTHONDONTWRITEBYTECODE="1",
                 PATH=os.pathsep.join(path))
    return child

def _result(source,q,rows,failures,fallback=False):
    """No raw engine messages, subprocess output, or exception text in a trace."""
    if failures:
        detail="、".join(f'{x["engine"]} {x["reason"]}' for x in failures)
        note=("部分异常 " if rows else "渠道失败 ")+detail
    else:note="成功" if rows else "无结果"
    info=dict(source=source,q=q,rows=len(rows),note=note)
    if failures:info["failures"]=failures
    if fallback:info["fallback"]=True
    return rows,info

def _failures(value):
    safe={"超时","验证码","限流","访问受限","HTTP 错误","响应异常","请求异常","暂不可用"}
    result=[]
    for pair in value if isinstance(value,list) else []:
        if not isinstance(pair,(list,tuple)) or len(pair)<2:continue
        engine,reason=pair[:2]
        name=engine if isinstance(engine,str) and engine in ENGINES else "SearXNG"
        code=reason if isinstance(reason,str) and reason in safe else "暂不可用"
        item=dict(engine=name,reason=code)
        if item not in result:result.append(item)
    return result

def run(source,plan,page,limit):
    params=env()
    q=plan.get({"OpenCLI":"zh","Agent Reach":"en","SearXNG":"web"}[source],"")
    def failed(code):
        return _result(source,q,[],[dict(engine=source,reason=code)])
    if not plain_query(q):
        q=""
        return failed("检索词无效")
    if source=="OpenCLI":
        if not opencli_enabled():return failed("当前环境未启用")
        params["OPENCLI_SITE_SLOTS"]="bilibili:1:1500-2500"
        argv=[WORK/"cli/node_modules/.bin/opencli","bilibili","search",q,"--page",str(page),"--limit",str(min(30,limit)),"-f","json"]
    elif source=="Agent Reach":
        argv=[WORK/"py/bin/agent-reach","youtube","search",q,"--limit",str(min(60,limit*page))]
    else:
        params["PYTHONPATH"]=str(WORK/"sx")
        params["SCOUT_PLATFORMS"]=json.dumps(plan.get("_platforms",[]))
        argv=[WORK/"sxpy/bin/python",ROOT/"src/searx_query.py",q,str(page),*plan.get("_direct",[])]
    failures=[]
    fallback=False
    youtube_only=source=="SearXNG" and set(plan.get("_platforms",[]))=={"YouTube"}
    try:
        # SearXNG caches live under TMPDIR. Each short-lived app has a new
        # secret; sharing these SQLite files would invalidate a sibling's cache.
        with (TemporaryDirectory(prefix="scout-sx-") if source=="SearXNG" else nullcontext()) as cache:
            if cache:params["TMPDIR"]=cache
            p=subprocess.run(argv,cwd=WORK,env=params,capture_output=True,text=True,
                             timeout=24 if source=="SearXNG" else 55)
        if p.returncode:return failed("工具进程异常退出")
        x=json.loads(p.stdout)
        if isinstance(x,dict) and x.get("ok") is False:return failed("渠道未就绪")
        if source=="SearXNG":
            rows=x["results"]
            failures=_failures(x.get("failures"))
            fallback=x.get("fallback") is True
        elif source=="OpenCLI":rows=x["data"] if isinstance(x,dict) else x
        else:rows=x["items"]
        if not isinstance(rows,list):return failed("响应格式异常")
        out=[]
        malformed=False
        for item in rows:
            if not isinstance(item,dict) or not isinstance(item.get("url"),str) or not isinstance(item.get("title"),str):
                malformed=True
                continue
            u=item["url"]
            hint=clean(item.get("title"))
            if not u or not hint:continue
            if youtube_only:
                ref=identity(u)
                if not ref or ref[0]!="YouTube":continue
                u=ref[2]
            raw=item.get("raw") if isinstance(item.get("raw"),dict) else {}
            engine=item.get("engine")
            if not isinstance(engine,str) or engine not in ENGINES:engine=""
            out.append(dict(url=u,hint=hint[:320],source=source,query=q,engine=engine,
                     author_hint=clean(item.get("author") or item.get("uploader") or item.get("channel")
                                       or raw.get("uploader"))[:100],
                     estimate=item.get("duration_sec") or raw.get("duration") or item.get("length")))
        if malformed:failures.append(dict(engine=source,reason="部分记录格式异常"))
        return _result(source,q,out,failures,fallback)
    except subprocess.TimeoutExpired:return failed("超时")
    except FileNotFoundError:return failed("缺少工具或运行环境")
    except (UnicodeError,json.JSONDecodeError,KeyError,TypeError):return failed("响应格式异常")
    except Exception:return failed("工具调用异常")

def mix(lists):
    return [x for batch in zip_longest(*lists) for x in batch if x is not None]

def search(plan,page,limit,channels=SOURCES):
    if len(channels)==1:
        src=channels[0]
        rows,note=run(src,plan,page[src] if isinstance(page,dict) else page,limit)
        return rows,[note]
    with ThreadPoolExecutor(3) as pool:
        results=list(pool.map(lambda s:run(s,plan,page[s] if isinstance(page,dict) else page,limit), channels))
    return mix([a[0] for a in results]),[a[1] for a in results]

def shortlist(raw,seen,platforms):
    groups={}
    counters={"unsupported":0,"duplicates":0,"filtered":0}
    for r in raw:
        key=identity(r['url'])
        if not key:
            counters["unsupported"]+=1
            continue
        kind,vid,url=key
        if platforms and kind not in platforms:
            counters["filtered"]+=1
            continue
        if (kind,vid) in seen:
            counters["duplicates"]+=1
            continue
        seen.add((kind,vid))
        r.update(url=url,platform=kind,uid=kind+":"+vid)
        groups.setdefault((r["source"],kind),[]).append(r)
    return mix(groups.values()),counters
