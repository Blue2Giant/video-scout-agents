"""Only platform-issued timeline images. Never contact playback or manifest endpoints."""
from urllib.parse import urlsplit, parse_qsl, urlencode, urlunsplit
import base64, io, math, json
import requests
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore
from PIL import Image, ImageOps, ImageStat

UA="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"

def read(url,ref,meta=False):
    u=urlsplit(url)
    if u.scheme!="https" or u.port or u.username or u.password:raise ValueError("预览地址不安全")
    if meta:
        valid=u.hostname=="api.bilibili.com" and u.path=="/x/player/videoshot"
    else:
        valid=((u.hostname or "").endswith(".hdslb.com") and u.path.startswith(("/videoshot","/bfs/videoshot/")) or
               u.hostname in ("i.ytimg.com","i9.ytimg.com","i1.ytimg.com") and u.path.startswith(("/sb/","/sbp/")))
        valid=valid and u.path.lower().endswith((".jpg",".jpeg",".webp"))
    if ".." in u.path or "%" in u.path or not valid:raise ValueError("没有受支持的预览图")
    with requests.get(url,headers={"User-Agent":UA,"Referer":ref},stream=True,timeout=(5,10),allow_redirects=False) as r:
        mime=r.headers.get("Content-Type","").split(";")[0].strip().lower()
        if r.status_code!=200 or mime not in (("application/json","text/json") if meta else ("image/jpeg","image/webp")):
            raise ValueError("预览不可用 HTTP "+str(r.status_code))
        blob=bytearray()
        for chunk in r.iter_content(65536):
            blob.extend(chunk)
            if len(blob)>(1500000 if meta else 7000000):raise ValueError("预览超限")
    if meta:return json.loads(blob)
    image=Image.open(io.BytesIO(blob),formats=["JPEG","WEBP"])
    if image.width*image.height>18000000:raise ValueError("预览像素超限")
    return image

def timeline(meta,duration,ref):
    if meta["kind"]=="bili":
        params=urlencode(dict(bvid=meta["bvid"],cid=meta["cid"],index=1))
        res=read("https://api.bilibili.com/x/player/videoshot?"+params,ref,True)
        if res.get("code")!=0:raise ValueError("平台未提供时间轴")
        d=res["data"]
        cols,rows,w,h=[int(d[k]) for k in ("img_x_len","img_y_len","img_x_size","img_y_size")]
        urls=["https:"+x if x.startswith("//") else x for x in d["image"]]
        times=list(map(int,d["index"]))
        if times[:2]==[0,0]:times=times[1:]
        return [(t,urls[k//(cols*rows)],k%(cols*rows),cols,w,h) for k,t in enumerate(times)
                if 0<=t<duration and k<len(urls)*cols*rows]
    template,*levels=meta["spec"].split("|")
    if "/"+meta["id"]+"/" not in urlsplit(template).path:raise ValueError("预览 ID 不符")
    for level,entry in reversed(list(enumerate(levels))):
        f=entry.split("#")
        if len(f)!=8:continue
        w,h,count,cols,rows,interval=map(int,f[:6])
        if not 3<=count<=50000 or not cols*rows or not interval or w<80:continue
        def link(k):
            url=template.replace("$L",str(level)).replace("$N",f[6]).replace("$M",str(k//(cols*rows)))
            u=urlsplit(url)
            return urlunsplit(u._replace(query=u.query+"&"+urlencode(dict(sigh=f[7]))))
        return [(round(k*interval/1000),link(k),k%(cols*rows),cols,w,h) for k in range(count)
                if k*interval/1000<duration]
    raise ValueError("未提供带时间信息的预览")

_sheets=BoundedSemaphore(4)

def _tiles(group,ref):
    url,choices=group
    with _sheets:
        try:img=read(url,ref)
        except Exception:return []
        tiles=[]
        for sec,_,pos,cols,w,h in choices:
            left,top=pos%cols*w,pos//cols*h
            if left+w>img.width or top+h>img.height or w<80 or h<40:continue
            frame=img.crop((left,top,left+w,top+h)).convert("RGB")
            if ImageStat.Stat(frame.convert("L")).stddev[0]>=7:tiles.append((sec,frame))
        return tiles

def sample(row):
    meta=row.get("_preview")
    if not meta:return [],"原页没有可用的时间轴预览"
    try:
        timeline_rows=timeline(meta,row["seconds"],row["url"])
        if not timeline_rows:return [],"时间轴为空"
        targets=[.1,.25,.4,.6,.75,.9]
        choices=sorted(set(min(timeline_rows,key=lambda x:abs(x[0]-t*row["seconds"])) for t in targets))
        groups={}
        for cell in choices:groups.setdefault(cell[1],[]).append(cell)
        # Bound total network and decode concurrency across all lanes. Return
        # only small crops. A missing sheet must not reorder other samples.
        frames=[]
        with ThreadPoolExecutor(min(len(groups),3)) as pool:
            chunks=pool.map(lambda group:_tiles(group,row["url"]),groups.items())
            for sec,frame in sorted((cell for chunk in chunks for cell in chunk),key=lambda x:x[0]):
                if not frames or frames[-1][0]!=sec:frames.append((sec,frame))
        if len(frames)<3 or frames[-1][0]-frames[0][0]<row["seconds"]*.45:
            return [],"预览不足三帧或时间覆盖不足"
        return frames,"B站时间轴" if meta["kind"]=="bili" else "YouTube 时间轴"
    except Exception as e:
        return [],"平台未提供时间轴" if str(e)=="平台未提供时间轴" else "公开预览不可用 "+type(e).__name__

def montage(frames):
    # Transient, low-resolution visual model input. No preview images written to disk.
    sheet=Image.new("RGB",(512,144*math.ceil(len(frames)/2)),(20,20,20))
    for k,(_,im) in enumerate(frames):
        tile=ImageOps.contain(im,(254,142))
        sheet.paste(tile,(256*(k%2)+(256-tile.width)//2,144*(k//2)+(144-tile.height)//2))
    out=io.BytesIO()
    sheet.save(out,format="JPEG",quality=88)
    return "data:image/jpeg;base64,"+base64.b64encode(out.getvalue()).decode()
