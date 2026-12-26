"""Local, job-scoped title exclusion for MMS sheets and acquisition catalogs.

Store only normalized titles, row fingerprints and counts. A row's MMS URL
is used solely to test non-emptiness. No links are followed. Shared immutable
Aho-Corasick tries keep screening linear in metadata length plus actual hits.
"""
from collections import OrderedDict, deque
from hashlib import sha256
import re
import secrets
import threading
import unicodedata

from import_rows import InputError, iter_rows


_HEADERS = ("待爬名称", "外文检索名", "其他名称/原文", "其他名称或原文", "其他名称", "原文")
_YEAR = r"(?:18|19|20)\d{2}"
_SUFFIX = re.compile(rf"\s*(?:[\[(【](?:(?:[^)\]】]{{1,32}}[·•]\s*)?{_YEAR}年?[^)\]】]{{0,18}}|电视动画|剧场版|新版|映画|tv|film|movie)[\])】]|[ -]+{_YEAR}年?)\s*$",re.I)
_PREFIX = re.compile(r"^(?:剧场版|劇場版|映画|电影版|電影版|ova\b)\s*[:：]?\s*",re.I)
_SPLIT = re.compile(r"[|\n；]|\s+/\s+|;\s+|(?<=[^a-zA-Z0-9])/(?!\d)")
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]")
_URL = re.compile(r"(?:https?://|www\.)\S+", re.I)
_CUE = re.compile(r"(?:第?[0-9一二三四五六七八九十]+[期集话季話部卷]|剧场版|劇場版|电影版|动画版|アニメ|正片|预告|\b(?:ep(?:isode)?[ .#]*\d+|movie|anime|trailer|official clip|amv|film|ova)\b)",re.I)
# Fold common CJK script differences without translating kana to Mandarin.
_VARIANTS = str.maketrans(dict(zip(
    "與尋鬱憂聲葉氣鈴輕羅蘭恆園龍涼宮轉學戰動機愛國畫風師場劇門時異靈貓續將終樂隊傳書紅獵東華魚樂貝無銀鐵夢鋼燈見龍飛遠歸藍嶼設國車間藝對遊變海寶體極麗馬長雙這頭墜邊華槍戀騎騙風後島邊飛鬥騷葉綠飯",
    "与寻郁忧声叶气铃轻罗兰恒园龙凉宫转学战动机爱国画风师场剧门时异灵猫续将终乐队传书红猎东华鱼乐贝无银铁梦钢灯见龙飞远归蓝屿设国车间艺对游变海宝体极丽马长双这头坠边华枪恋骑骗风后岛边飞斗骚叶绿饭", strict=True)))
# Short, generic terms cannot serve as unrestricted substrings. In particular
# never treat common words such as "up" or "loop" as independent evidence.
_WEAK = frozenset("""
    up out wind days touch wish sing cars loop goat soul lava mono suits float
    listeners memories dinosaur onward brave feast bubble turkey frozen elemental
    pluto archer invincible lifted tangled rejected thepainting gettingstarted
    daynight headoverheels oceanwaves partlycloudy howto doityourself diy
    日常 房子 漂浮 回声 回聲 泡泡 乒乓 善意 猎人 深海 恐龙
""".split())
_LOCK = threading.Lock()
_CACHE = OrderedDict()


def _fold(text):
    return unicodedata.normalize("NFKC", text).casefold().translate(_VARIANTS)


def _key(text):
    return "".join(c for c in _fold(text) if c.isalnum())


def _aliases(value):
    if "://" in value or value.startswith("="):
        return
    for item in _SPLIT.split(value):
        item = re.sub(r"^(?:用户检索写法|又名|别名|原名|译名)[:：]\s*", "", item.strip())
        normalized = unicodedata.normalize("NFKC", item)
        bare = _PREFIX.sub("", _SUFFIX.sub("", normalized))
        for form in (normalized, bare):
            key = _key(form)
            if key and key not in {"na","无","暂无","不详","未知","待定","none","null"}:
                if len(key)>512:
                    raise InputError("作品名称过长，请检查排重清单的标题列")
                yield key


_WORK_TYPES = {"剧集", "短片", "动画", "动画片", "影片", "作品", "电影", "长片", "番剧", "动漫", "电视剧", "纪录片"}
_ORIGINAL = re.compile(r"^(?:原名|又名|片名|原题|外文名|英文名|日文名|原文)\s*[:：]\s*(.+)$")
_PUBLISHER = re.compile(
    r"发布方|版权方|出品方|工作室|电视台|频道|出版社|公司|官方|株式会社|製作委員会|^@|://|"
    r"\b(?:studios?|productions?|entertainment|official|network|company|corp|inc|ltd|channel|publishing)\b",re.I)


def _column(value):
    return re.sub(r"\s+","",unicodedata.normalize("NFKC",value)).casefold()


def _original(value):
    # The same field contains distributors, directors and channel names. Do
    # not guess that a free-text string is a title based solely on its script.
    for item in re.split(r"[；;\n]",value):
        item=item.strip()
        if _PUBLISHER.search(item):
            continue
        label=_ORIGINAL.fullmatch(item)
        if label:
            yield label[1]
        elif re.fullmatch(r"《[^》]+》|「[^」]+」",item):
            yield item[1:-1]


class Collector:
    """Accept one stream of tab rows. Keep only unique keys and fingerprints."""

    def __init__(self):
        self.sheet=None
        self.mode=None
        self.head={}
        self.rows=set()
        self.terms=set()
        self.catalog=False

    def add(self,sheet,n,cells):
        if sheet!=self.sheet or n==1:
            self.sheet=sheet
            self.mode=None
            self.head={}
        if not self.mode:
            names={_column(c):i for i,c in enumerate(cells)}
            if "mms_url" in names:
                if "待爬名称" not in names:
                    return
                self.mode="mms"
            elif {"类型","作品/频道","采集url"}<=names.keys():
                self.mode="catalog"
            elif "片名" in names and {"视频直链","资源入口","bt种子"} & names.keys():
                self.mode="film"
            else:
                return
            self.head=names
            return

        def value(key):
            i=self.head.get(key,len(cells))
            return cells[i].strip() if i<len(cells) else ""

        if self.mode=="mms":
            if not value("mms_url"):
                return
            title=value("待爬名称")
            keys=[value(k) for k in _HEADERS]
        elif self.mode=="catalog":
            if value("类型") not in _WORK_TYPES:
                return
            title=value("作品/频道")
            keys=[title,*_original(value("原名/发布方"))]
        else:
            title=value("片名")
            keys=[title]
        terms={term for name in keys for term in _aliases(name)}
        if not title or not terms:
            if self.mode=="mms":
                raise InputError(f"作品排重表第 {n} 行有 MMS 记录但缺少有效作品名称")
            return
        self.catalog |= self.mode!="mms"
        row_hash=sha256(repr((sheet,n,title,sorted(terms))).encode()).hexdigest()
        self.rows.add((row_hash,sha256(title.encode()).hexdigest()))
        self.terms.update(terms)

    def finish(self,db,job):
        # All writes belong to the caller's transaction with its URL index.
        db.execute("CREATE TABLE IF NOT EXISTS work_rows(job TEXT,row_hash TEXT,work_hash TEXT,PRIMARY KEY(job,row_hash)) WITHOUT ROWID")
        db.execute("CREATE TABLE IF NOT EXISTS work_aliases(job TEXT,term TEXT,PRIMARY KEY(job,term)) WITHOUT ROWID")
        db.execute("CREATE TABLE IF NOT EXISTS work_revisions(job TEXT PRIMARY KEY,revision TEXT) WITHOUT ROWID")
        if self.rows:
            db.executemany("INSERT OR IGNORE INTO work_rows VALUES (?,?,?)",((job,r,h) for r,h in self.rows))
            db.executemany("INSERT OR IGNORE INTO work_aliases VALUES (?,?)",((job,k) for k in self.terms))
            previous=db.execute("SELECT revision FROM work_revisions WHERE job=?",(job,)).fetchone()
            catalog=self.catalog or (previous and previous[0].startswith("catalog:"))
            revision=("catalog:" if catalog else "")+secrets.token_hex(16)
            db.execute("INSERT OR REPLACE INTO work_revisions VALUES (?,?)",(job,revision))
        rows,works=db.execute("SELECT count(*),count(DISTINCT work_hash) FROM work_rows WHERE job=?",(job,)).fetchone()
        aliases=db.execute("SELECT count(*) FROM work_aliases WHERE job=?",(job,)).fetchone()[0]
        return dict(work_rows=rows,works=works,aliases=aliases)


def build(db,job,files):
    """Called inside the coordinator transaction. Empty input restores, never clears."""
    combined=Collector()
    for source in files:
        if "://" in str(source) or str(source).startswith("//"):
            raise InputError("作品排重只接受本机表格")
        item=Collector()
        for row in iter_rows(source):
            item.add(*row)
        if not item.rows:
            raise InputError("未找到可用的作品名称，请检查采集清单表头或「待爬名称」及非空「mms_url」列")
        combined.rows.update(item.rows)
        combined.terms.update(item.terms)
        combined.catalog |= item.catalog
    return combined.finish(db,job)


def _reliable(term,text,a,b,description):
    # Require whole word boundaries for names ending or starting in Latin
    # script. CJK titles are commonly adjacent to surrounding text.
    left=text[a-1] if a else ""
    right=text[b] if b<len(text) else ""
    if any(c.isalnum() and not _CJK.match(c) and not _CJK.match(edge)
           for c,edge in ((left,term[0]),(right,term[-1]))):
        return False
    if left and right and left in "《「『【[\"“" and right in "》」』】]\"”":
        return True
    if len(term)==1 or term.isdigit():
        return False
    if not description and not text[:a].strip() and not text[b:].strip(" .!?。!"):
        return True
    following = _CUE.match(text[b:].lstrip(" :.-|!"))
    if term in _WEAK:
        return bool(following and (not left or not left.isalnum()))
    if _CJK.search(term):
        return len(term)>=3 or bool(following) or (not description and
                not left.isalnum() and not right.isalnum())
    if len(term)<3:
        return False
    if len(term)<=4:
        return bool(re.search(r"\w[-.]\w",text[a:b]) or following)
    if description and term=="yourname" and re.search(r"(?:enter|type|what is|write|mention|send|comment)\s*$",text[:a]):
        return False
    return True


class Matcher:
    def __init__(self,terms,catalog=False):
        self.source="历史" if catalog else "MMS 历史"
        edges=[{}]
        fail=[0]
        hits=[[]]
        for term in terms:
            node=0
            for c in term:
                if c not in edges[node]:
                    edges[node][c]=len(edges)
                    edges.append({})
                    fail.append(0)
                    hits.append([])
                node=edges[node][c]
            hits[node].append(term)
        queue=deque(edges[0].values())
        while queue:
            node=queue.popleft()
            for c,target in edges[node].items():
                parent=fail[node]
                while parent and c not in edges[parent]:
                    parent=fail[parent]
                fail[target]=edges[parent].get(c,0)
                hits[target].extend(hits[fail[target]])
                queue.append(target)
        self.edges,self.fail,self.hits=edges,fail,hits

    def reason(self,row):
        for key,label in (("title","标题"),("description","简介")):
            text=_fold(_URL.sub(" ",row.get(key) or ""))
            indexes=[]
            node=0
            best=""
            for offset,ch in enumerate(text):
                if not ch.isalnum():
                    continue
                indexes.append(offset)
                while node and ch not in self.edges[node]:
                    node=self.fail[node]
                node=self.edges[node].get(ch,0)
                for term in self.hits[node]:
                    a,b=indexes[-len(term)],offset+1
                    if len(term)>len(best) and _reliable(term,text,a,b,key=="description"):
                        best=term
            if best:
                return f"{label}命中 {self.source}作品名或别名「{best[:90]}」"
        return ""


def load(mem):
    """One version lookup per metadata batch. Works with query_only readers."""
    db,job=mem.db,mem.job
    row=db.execute("SELECT revision FROM work_revisions WHERE job=?",(job,)).fetchone()
    if not row:
        raise InputError("缺少任务的作品排重索引，已停止核验")
    key=(job,row[0])
    with _LOCK:
        if key not in _CACHE:
            terms=db.execute("SELECT term FROM work_aliases WHERE job=?",(job,))
            matcher=Matcher((r[0] for r in terms),catalog=row[0].startswith("catalog:"))
            if len(matcher.edges)<=1:
                raise InputError("作品排重索引为空，已停止核验")
            _CACHE[key]=matcher
            if len(_CACHE)>4:
                _CACHE.popitem(last=False)
        _CACHE.move_to_end(key)
        return _CACHE[key]
