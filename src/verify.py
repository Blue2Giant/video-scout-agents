"""Read only allowlisted public detail HTML and CCTV metadata. Never fetch a media stream."""
import json, re, html, time, threading
from datetime import datetime
from urllib.parse import urlsplit, parse_qs, urljoin
from difflib import SequenceMatcher
import requests
from bs4 import BeautifulSoup

# Search results can use the 15-digit AV alias of a BV detail page.
# Share this grammar with the historical ID importer.
BILI_ID = r"(?:BV[A-Za-z0-9]{10}|av[0-9]{1,15})"

def clean(s):
    return re.sub(r"\s+"," ",html.unescape(re.sub(r"<[^>]{1,120}>","",str(s or "")))).strip()

def flat(s):
    return re.sub(r"[\W_]+","",clean(s).casefold())

def identity(url):
    """Canonicalize by video ID; keep Bilibili parts distinct."""
    try:
        u=urlsplit(url)
        if u.scheme not in ("https","http") or u.username or u.password or u.port: return
        h,p,q=u.hostname,u.path.rstrip("/"),parse_qs(u.query)
    except ValueError: return
    if h in {"www.youtube.com","youtube.com","m.youtube.com","youtu.be"}:
        if h=="youtu.be": i=p[1:]
        elif p=="/watch": i=q.get("v",[""])[0]
        elif re.fullmatch(r"/(shorts|embed|live)/[\w-]+",p): i=p.split("/")[-1]
        else: return
        if re.fullmatch(r"[\w-]{11}",i,flags=re.ASCII):
            return "YouTube",i,"https://www.youtube.com/watch?v="+i
    if h in {"bilibili.com","www.bilibili.com","m.bilibili.com"}:
        m=re.fullmatch(r"/video/("+BILI_ID+r")",p)
        part=q.get("p",["1"])[0]
        if m and re.fullmatch("[1-9][0-9]{0,3}",part):
            suffix="?p="+part if part!="1" else ""
            return "B站",m[1]+suffix,"https://www.bilibili.com/video/"+m[1]+"/"+suffix
    if h in {"sports.cctv.com","tv.cctv.com","v.cctv.com","news.cctv.com"} and re.fullmatch(r"/\d{4}/\d{2}/\d{2}/VID[E0-9A-Za-z]+\.shtml",p):
        return "央视",p.split("/")[-1][:-6],"https://"+h+p
    if h in {"vimeo.com","www.vimeo.com"} and re.fullmatch(r"/\d+",p):
        return "Vimeo",p[1:],"https://vimeo.com"+p
    if h=="www.olympics.com" and re.fullmatch(r"/[a-z-]+/(?:video|videos)/[a-zA-Z0-9_-]+",p):
        return "Olympics",p.split("/")[-1],"https://www.olympics.com"+p

def sec(v):
    s=str(v or "").strip()
    if re.fullmatch(r"\d+(?:\.\d+)?",s):return int(float(s))
    if re.fullmatch(r"(?:\d+:)?\d+:\d{2}",s):return sum(int(n)*60**k for k,n in enumerate(reversed(s.split(":"))))
    m=re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?",s)
    if m: return int(sum(float(n or 0)*k for n,k in zip(m.groups(),[3600,60,1])))
    return 0

def title_match(a,b):
    a,b=flat(a),flat(b)
    if not a or not b:return False
    return (min(len(a),len(b))>=6 and (a in b or b in a)) or SequenceMatcher(None,a,b).ratio()>=.62

def raw_after(body,pattern):
    m=re.search(pattern,body)
    if not m: raise ValueError("原页缺少视频数据或需要登录")
    return json.JSONDecoder().raw_decode(body[m.end():])[0]

def metadata(kind,key,body):
    if kind=="YouTube":
        d=raw_after(body,r'(?:var\s+)?ytInitialPlayerResponse\s*=\s*')
        state=d.get("playabilityStatus",{}).get("status")
        if state!="OK":raise ValueError("播放器未开放 "+str(state))
        v=d["videoDetails"]
        if v["videoId"]!=key or v.get('isLive'): raise ValueError("ID 不符或仍在直播")
        return key,v["title"],v.get("author"),v.get("lengthSeconds"),v.get("shortDescription"),"播放器 ID、状态和 lengthSeconds"
    if kind=="B站":
        v=raw_after(body,r'window\.__INITIAL_STATE__\s*=\s*')["videoData"]
        vid,_,page=key.partition("?p=")
        if vid not in (v["bvid"],"av"+str(v["aid"])): raise ValueError("原页 ID 不符")
        if v.get("state",0)!=0 or v.get("is_upower_exclusive"): raise ValueError("原页受限")
        part=int(page or "1")
        pages=v.get("pages") or []
        if part>1 or len(pages)>1 or v.get("videos",1)>1:
            pv=next((a for a in pages if a["page"]==part),None)
            if not pv: raise ValueError("无法核验分 P")
            dur=pv["duration"]
            title=v["title"]+" / "+pv["part"]
        else:dur,title=v["duration"],v["title"]
        return v["bvid"]+("?p="+page if page else ""),title,v["owner"]["name"],dur,v.get("desc"),"详情页 BV、分 P 和 duration"
    soup=BeautifulSoup(body,"html.parser")
    if kind=="央视":
        m=re.search(r'\bvar\s+guid\s*=\s*["\x27]([0-9a-f]{32})',body)
        if not m:raise ValueError("缺少央视节目 GUID")
        page_title=soup.find("meta",property="og:title")["content"].split("_CCTV")[0]
        r=requests.get("https://vdn.apps.cntv.cn/api/getHttpVideoInfo.do",params={"pid":m[1]},timeout=9,allow_redirects=False)
        if r.status_code!=200:raise ValueError("节目时长接口不可用")
        d=r.json()
        if not title_match(page_title,d["title"]):raise ValueError("节目接口与原页标题不符")
        return m[1],d["title"],"央视网",d["video"]["totalLength"],soup.find("meta",attrs={"name":"description"})["content"],"节目 GUID、标题和 totalLength"
    for s in soup.select('script[type="application/ld+json"]'):
        try: v=json.loads(s.get_text())
        except ValueError:continue
        objects=v if isinstance(v,list) else v.get("@graph",[v]) if isinstance(v,dict) else []
        for obj in objects:
            if not isinstance(obj,dict) or obj.get("@type")!="VideoObject":continue
            if not any(key in str(obj.get(k,"")) for k in ["url","embedUrl","@id","identifier","mainEntityOfPage"]): continue
            author=obj.get("author") or obj.get("publisher") or {}
            return key,obj["name"],author.get("name") if isinstance(author,dict) else "",obj.get("duration"),obj.get("description"),"原页 VideoObject ID 和 duration"
    raise ValueError("缺少可核对的 VideoObject")

_mutex=threading.Lock()
_next={}
def pace(kind):
    with _mutex:
        start=max(time.monotonic(),_next.get(kind,0))
        _next[kind]=start+1.25
    time.sleep(max(0,start-time.monotonic()))

def check(c):
    row=dict(c,status="待核验",reason="",checked=datetime.now().astimezone().isoformat(timespec="seconds"))
    try:
        kind,key,url=identity(c["url"])
        for _ in range(4):
            pace(kind)
            with requests.get(url,headers={"User-Agent":"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"},
                     timeout=(6,12),allow_redirects=False,stream=True) as r:
                row.update(http=r.status_code)
                if r.is_redirect:
                    new_url=urljoin(url,r.headers['Location'])
                    other=identity(new_url)
                    if not other or other[:2]!=(kind,key) or not new_url.startswith("https://"):
                        raise ValueError("跳转后 ID 改变或离开详情页")
                    url=new_url
                    continue
                if r.status_code!=200:raise ValueError("HTTP "+str(r.status_code))
                if "text/html" not in r.headers.get("Content-Type",""):raise ValueError("非详情页")
                blob=bytearray()
                for chunk in r.iter_content(65536):
                    blob.extend(chunk)
                    if len(blob)>6_000_000:raise ValueError("网页超出大小限制")
                body=blob.decode("utf-8",errors="replace")
                break
        else:raise ValueError("跳转次数过多")
        newkey,title,author,duration,desc,proof=metadata(kind,key,body)
        if kind=="YouTube":
            yt=raw_after(body,r'var\s+ytInitialPlayerResponse\s*=\s*|ytInitialPlayerResponse\s*=\s*')
            row["channel_id"]=yt.get("videoDetails",{}).get("channelId","")
        if kind=="B站":
            info=raw_after(body,r'window\.__INITIAL_STATE__\s*=\s*')["videoData"]
            row["page_alias"]="B站:av"+str(info["aid"])+("?p="+key.partition("?p=")[2] if "?p=" in key else "")
        title=clean(title)
        dur=sec(duration)
        row.update(title=title,author=clean(author),seconds=dur or None,description=clean(desc)[:220],
                   uid=kind+":"+newkey,proof=proof)
        if not title_match(c["hint"],title):raise ValueError("搜索标题与原页不一致")
        if not dur:raise ValueError("原页时长未知")
        hint=sec(c.get("estimate"))
        if hint and abs(dur-hint)>max(3,dur*.02):
            raise ValueError("原页时长与搜索值差异过大")
        if c.get("_visual"):
            try:
                if kind=="YouTube":
                    spec=yt["storyboards"]["playerStoryboardSpecRenderer"]["spec"]
                    row["_preview"]=dict(kind="yt",spec=spec,id=newkey)
                elif kind=="B站":
                    bv,_,p=newkey.partition("?p=")
                    part=next(pv for pv in info["pages"] if pv["page"]==int(p or 1))
                    row["_preview"]=dict(kind="bili",bvid=bv,cid=int(part["cid"]))
            except (TypeError,KeyError,StopIteration,ValueError):pass
            row["preview_available"]="_preview" in row
        row["status"]="原页通过"
    except requests.RequestException as e: row["reason"]="网络异常 "+type(e).__name__
    except (KeyError,IndexError,AttributeError,TypeError,json.JSONDecodeError):row["reason"]="原页字段缺失或格式变化"
    except ValueError as e:row["reason"]=str(e)[:80]
    except Exception as e:row["reason"]="解析失败 "+type(e).__name__
    return row
