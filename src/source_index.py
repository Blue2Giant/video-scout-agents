"""Inventory of input sources. A channel or a playlist never implies a video or hours."""
from collections import Counter
from urllib.parse import parse_qs, urlsplit
import re
import works_index


CHANNEL=re.compile(r"UC[A-Za-z0-9_-]{22}")
LIST=re.compile(r"[A-Za-z0-9_-]{10,100}")
WEB=re.compile(r"""(?:https?://|(?<![\w./@-])(?:www\.|m\.)?(?=youtube\.com/))[^\s"'()<>，；。、【】（）,]+""",re.I)
YT_HOST={"youtube.com","www.youtube.com","m.youtube.com","music.youtube.com"}


def youtube_source(url):
    try:
        u=urlsplit(url if "://" in url else "https://"+url)
        if u.scheme not in ("https","http") or u.hostname not in YT_HOST or u.port or u.username is not None:return
        path=u.path.rstrip("/")
        query=parse_qs(u.query,max_num_fields=64)
    except ValueError:return
    if path.startswith("/channel/"):
        cid=path.split("/")[2]
        if CHANNEL.fullmatch(cid):return "channel",cid
    if path=="/feeds/videos.xml":
        cid=query.get("channel_id",[""])[0]
        if CHANNEL.fullmatch(cid):return "channel",cid
    if path in ("/playlist","/watch","/feeds/videos.xml"):
        pid=query.get("list",query.get("playlist_id",[""]))[0]
        if LIST.fullmatch(pid):return "playlist",pid


def channel_hit(mem,row):
    if not row.get("channel_id"):return False
    return bool(mem.db.execute("SELECT 1 FROM source_keys WHERE job=? AND kind='channel' AND skey=?",
                               (mem.job,row["channel_id"])).fetchone())


def header(text):
    return re.sub(r"[\s_-]+","",text).casefold()


class Inventory:
    def __init__(self,db,job):
        self.db,self.job=db,job
        db.execute("""CREATE TABLE IF NOT EXISTS source_keys(
            job TEXT,kind TEXT,skey TEXT,PRIMARY KEY(job,kind,skey)) WITHOUT ROWID""")
        self.sheets=[]
        self.works=works_index.Collector()
        self.counts=Counter()
        self.tab=None
        self.hits=0

    def start_file(self):
        self.tab=None
        self.works.sheet=None

    def add(self,sheet,n,cells):
        if sheet!=self.tab:
            self.tab=sheet
            self.cols={}
            self.sheet=dict(name=sheet[:80],rows=0,data_rows=0)
            self.sheets.append(self.sheet)
        rec=self.sheet
        rec["rows"]+=1
        is_header=False
        if not self.cols and n<=10:
            fields={header(v):i for i,v in enumerate(cells) if v}
            if fields.keys() & {"作品/频道","片名","待爬名称","采集url","来源id","来源编号","频道id",
                                "youtubechannelid","channelid","视频id","youtubeid","url","链接","视频链接",
                                "视频直链","mmsurl","播放列表id","playlistid"}:
                self.cols=fields
                is_header=True
                rec["data_rows"]=0
        def val(name):
            col=self.cols.get(name,len(cells))
            return cells[col].strip() if col<len(cells) else ""
        if any(cells) and not is_header:rec["data_rows"]+=1
        self.works.add(sheet,n,cells)
        if "mmsurl" in self.cols and not val("mmsurl"):
            return False
        refs=set()
        for cell in cells:
            if "youtube.com/" not in cell.lower():continue
            for match in WEB.finditer(cell):
                pair=youtube_source(match[0].rstrip(".,;:!?]}"))
                if pair:refs.add(pair)
        ids={v for kind,v in refs if kind=="channel"}
        pinned={val(k) for k in ("频道id","channelid","youtubechannelid","来源id") if CHANNEL.fullmatch(val(k))}
        if pinned and ids and pinned!=ids:
            self.counts["conflicts"]+=1
        if pinned and not ids:self.counts["reference_only"]+=1
        refs.update(("channel",i) for i in pinned)
        for k in ("播放列表id","playlistid"):
            if LIST.fullmatch(val(k)):refs.add(("playlist",val(k)))
        if refs:
            self.hits+=1
            self.counts["source_repeats"]+=len(refs)-self.db.executemany(
                "INSERT OR IGNORE INTO source_keys VALUES (?,?,?)",((self.job,k,v) for k,v in refs)).rowcount
        return True

    def finish(self,info,details):
        info.update(self.works.finish(self.db,self.job))
        counts=dict(self.db.execute("SELECT kind,COUNT(*) FROM source_keys WHERE job=? GROUP BY kind",(self.job,)))
        info.update(channels=counts.get("channel",0),playlists=counts.get("playlist",0),
                    videos=info["indexed"],yt_videos=self.db.execute(
                        "SELECT count(*) FROM existing_ids WHERE job=? AND uid GLOB 'YouTube:*'",(self.job,)).fetchone()[0],
                    conflicts=self.counts["conflicts"],reference_only=self.counts["reference_only"],
                    duplicate_rows=info["duplicates"]+self.counts["source_repeats"])
        if details:
            info.update(sheets=self.sheets,data_rows=sum(s["data_rows"] for s in self.sheets))
        return info
