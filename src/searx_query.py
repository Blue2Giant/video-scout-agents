"""In-process SearXNG, without a listening port or browser dependency."""
import contextlib
import json
import os
from pathlib import Path
import re
import secrets
import sys

# The native YouTube engine is a fallback. The first pass reaches independent
# web and video indexes with a site constraint added by us, not the planner.
YT_INDEXES=("bing videos","duckduckgo","google videos","brave.videos")
GENERAL=("bing videos","duckduckgo videos","google videos","vimeo","wikicommons.videos")
ENGINES=frozenset((*YT_INDEXES,*GENERAL,"bilibili","youtube"))
# This only decides whether to spend a fallback request. The parent checks
# verify.identity and Memory.ingest enforces the platform again before review.
_VIDEO=re.compile(r"https?://(?:(?:(?:www|m)\.)?youtube\.com/(?:watch\?(?:[^#]*&)?v=|shorts/|live/|embed/)|youtu\.be/)[a-z0-9_-]{11}(?:[/?&#]|$)",re.I|re.ASCII)


def plain_query(query):
    """Do not let a generated keyword select engines, redirects or timeouts."""
    return (isinstance(query,str) and bool(query.strip()) and len(query)<=100 and not query.lstrip().startswith("-") and
            not re.search(r"(?<!\S)[!:<]|(?:site|inurl|filetype):|https?://|www\.|[\x00-\x1f]",query,re.I))


def route(query,selected,direct):
    if not plain_query(query):
        raise ValueError("无效检索词")
    if selected=={"YouTube"}:
        if "Agent Reach" in direct:
            return "site:youtube.com "+query,YT_INDEXES
        return query,("youtube",)
    choices=list(GENERAL)
    if selected and selected.issubset({"YouTube","B站"}):choices=[]
    if (not selected or "B站" in selected) and "OpenCLI" not in direct:choices.append("bilibili")
    if (not selected or "YouTube" in selected) and "Agent Reach" not in direct:choices.append("youtube")
    # Legacy macOS profiles can still enable both native channels. Keep
    # SearXNG useful for Bilibili without duplicating the direct API search.
    if not choices and "B站" in selected:return "site:bilibili.com "+query,YT_INDEXES
    if not choices:raise ValueError("没有独立的可用引擎")
    return query,tuple(choices)


def error_category(value):
    text=str(value).casefold()
    for key,label in (("timeout","超时"),("timed out","超时"),("超时","超时"),
                      ("captcha","验证码"),("验证码","验证码"),("429","限流"),
                      ("too many","限流"),("denied","访问受限"),("blocked","访问受限"),
                      ("http","HTTP 错误")):
        if key in text:return label
    return "暂不可用"


def query_once(client,query,page,choices):
    try:
        response=client.get("/search",query_string={
            "q":query,"pageno":page,"format":"json","engines":",".join(choices),"language":"auto"},
            headers={"User-Agent":"VideoScout/1.0","Accept-Language":"zh-CN,zh;q=0.9,en;q=0.7"})
        if response.status_code!=200:return [],[["SearXNG","HTTP 错误"]]
        data=response.get_json()
        if not isinstance(data,dict) or not isinstance(data.get("results"),list):
            return [],[["SearXNG","响应异常"]]
    except Exception:
        # Preserve good results of the other pass. A provider message can
        # contain URLs, credentials or payloads and must not go into traces.
        return [],[["SearXNG","请求异常"]]
    failures=[]
    errors=data.get("unresponsive_engines")
    for pair in errors if isinstance(errors,list) else []:
        if isinstance(pair,(list,tuple)) and len(pair)>=2 and pair[0] in choices:
            failures.append([pair[0],error_category(pair[1])])
    rows=[]
    for item in data["results"]:
        if (not isinstance(item,dict) or not isinstance(item.get("url"),str)
                or not isinstance(item.get("title"),str) or not item["title"].strip()):
            if ["SearXNG","响应异常"] not in failures:failures.append(["SearXNG","响应异常"])
            continue
        row={k:item.get(k) for k in ("url","title","length","author")}
        row["engine"]=item.get("engine") if item.get("engine") in choices else ""
        rows.append(row)
    return rows,failures


def search(client,query,page,selected,direct):
    q,choices=route(query,selected,direct)
    rows,failures=query_once(client,q,page,choices)
    fallback=False
    if selected=={"YouTube"}:
        rows=[r for r in rows if _VIDEO.match(r["url"])]
        # This short-lived SearXNG process cannot preserve YouTube continuation
        # tokens. Never replay native page 1 as fallback on every web page.
        if choices==YT_INDEXES and not rows and page==1:
            fallback=True
            more,errors=query_once(client,query,page,("youtube",))
            rows.extend(r for r in more if _VIDEO.match(r["url"]))
            failures.extend(errors)
    return dict(results=rows,failures=failures,fallback=fallback)


def main():
    path=Path(__file__).resolve()
    os.environ.update(SEARXNG_SETTINGS_PATH=str(path.parents[1]/"searx.yml"),SEARXNG_SECRET=secrets.token_hex(32))
    with contextlib.redirect_stdout(sys.stderr):
        from searx.webapp import app
        with app.test_client() as client:
            selected=set(json.loads(os.getenv("SCOUT_PLATFORMS","[]")))
            result=search(client,sys.argv[1],int(sys.argv[2]),selected,sys.argv[3:])
    print(json.dumps(result))


if __name__=="__main__":
    main()
