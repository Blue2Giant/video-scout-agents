"""Offline extraction of explicit search constraints. Never evaluates the text."""
import math
import re
import unicodedata
from decimal import Decimal
import style_intent


_DIGITS = dict(zip("零一二三四五六七八九", range(10)), 〇=0, 两=2)
_SCALES = {"十": 10, "百": 100, "千": 1000, "万": 10000, "亿": 100000000}
_ENGLISH = dict(zip("one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty".split(), range(1,21)))
_NUM = (r"(?:\d+(?:\.\d+)?[千万亿]?|[零〇一二两三四五六七八九十百千万亿]+|半|"
        r"(?<![a-z])(?:"+"|".join(_ENGLISH)+r"|half)(?![a-z]))")
_UNIT = r"(?:小时|钟头|分钟|分(?!支|类|析|组|钟|数)|秒钟?|(?:hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?![a-z]))"
_PART = rf"{_NUM}\s*个?\s*半?\s*{_UNIT}半?"
_PARTS = re.compile(rf"({_NUM})\s*个?\s*(半)?\s*({_UNIT})(半)?",re.I)
_RANGE = r"(?:到|至|~|～|[-–—]|\bto\b)"
_TIME = re.compile(rf"(?:({_NUM})\s*({_UNIT})?\s*{_RANGE}\s*)?({_PART}(?:\s*{_PART}){{0,2}})",re.I)
_EACH = r"(?:每(?:一)?(?:个(?:视频|片段)?|条|段|部|集|支)|单(?:个|条|片|段|部|集)|视频时长|视频长度|each|per\s+(?:video|clip))"
_TOTAL = r"(?:累计|合计|总计|一共|总共|共计|总(?:时长|长度|量)|total(?:ling|ing)?|combined|altogether)"
_LO = r"(?:不(?:能|得|应)?(?:少于|短于|低于|小于)|至少|最少|起码|≥|>=|at least|minimum(?: of)?|no less than)"
_HI = r"(?:不(?:能|得|应)?(?:超过|长于|高于|多于)|至多|最多|≤|<=|at most|up to|maximum(?: of)?|no more than)"
_STRICT_HI = r"(?:短于|小于|少于|低于|不到|<|under|less than|shorter than)"
_STRICT_LO = r"(?:长于|大于|超过|多于|>|over|more than|longer than)"
_BREAK = r"[,;。!?\n]"
_KIND = r"(?:分类|类别|类目|品类|子类|画风|风格|主题|类)"
_PER_KIND = re.compile(
    rf"(?:(?:每一?|各)\s*(?:个|种)?\s*{_KIND}|(?:各自|分别|各)(?=\s*(?:都|要|需|收集|找|累计|至少|达到)*\s*{_NUM}\s*个?\s*{_UNIT}))"
    r"(?:\s*的?\s*视频(?:数据|素材)?(?:总)?时长)?"
)
_PLATFORMS = {
    "YouTube":r"(?<![a-z])(?:youtube(?:\.com)?|yt)(?![a-z])|油管",
    "B站":r"b\s*站|(?<![a-z])bili(?:bili)?(?:\.com)?(?![a-z])|哔哩哔哩|哔站",
    "央视":r"央视网?|(?<![a-z])cctv(?:\.com)?(?![a-z])",
    "Olympics":r"olympics(?:\.com)?(?![a-z])|奥运官网",
    "Vimeo":r"(?<![a-z])vimeo(?:\.com)?(?![a-z])",
}
_LANGS = {"中文":"中文|汉语|普通话|国语|chinese|mandarin", "英文":"英文|英语|english",
          "日语":"日文|日语|japanese","韩语":"韩文|韩语|korean","西班牙语":"西班牙语|西语|spanish",
          "法语":"法语|法文|french","德语":"德语|德文|german","葡萄牙语":"葡萄牙语|葡语|portuguese",
          "俄语":"俄语|俄文|russian","粤语":"粤语|cantonese","泰语":"泰语|thai",
          "越南语":"越南语|vietnamese","印尼语":"印尼语|indonesian"}


def _number(raw):
    s = raw.casefold()
    if s in ("半","half"):
        return Decimal(".5")
    if s in _ENGLISH:
        return Decimal(_ENGLISH[s])
    if s[0].isdigit():
        return Decimal(s[:-1])*_SCALES[s[-1]] if s[-1] in _SCALES else Decimal(s)
    total = block = digits = 0
    for char in s:
        if char in _DIGITS:
            digits = digits*10 + _DIGITS[char]
        elif _SCALES[char] < 10000:
            block += (digits or 1)*_SCALES[char]
            digits = 0
        else:
            total += (block+digits or 1)*_SCALES[char]
            block = digits = 0
    return Decimal(total+block+digits)


def _integer(s):
    number = _number(s)
    if not 1 <= number <= 2**31-1 or number != int(number):
        raise ValueError("数量、分支数和作者上限必须是有效正整数")
    return int(number)


def _unit(s):
    s = s.lower()
    if s.startswith(("小","钟","h")):
        return 3600
    return 60 if s.startswith(("分","m")) else 1


def _append(output,key,value):
    if value and value not in output[key]:
        output[key].append(value)


def _budget(text, result):
    """Only explicit upper limits may prefill the confirmation form."""
    token=r"tokens?(?![a-z])"
    usd=r"(?:美元|美金|usd(?![a-z]))"
    units=rf"{usd}|{token}|[¥$€£]|人民币|欧元|日元|港元|(?<=\d)元|(?:cny|rmb|eur|gbp)(?![a-z])"
    if not re.search(rf"预算|budget\b|{units}",text,re.I):
        return text
    # Require a budget cue. A price in a search term can be the subject itself.
    marker=rf"(?:(?:(?:{token}|费用|金额|成本)\s*)?(?:总?预算|budget\b|上限|{_HI}))"
    limit=rf"(?:上限|{_HI}|cap|limit)?\s*(?:[:=]|为|是|of)?\s*"
    amount=rf"(?:(?:\$|usd)\s*({_NUM})|({_NUM})\s*{usd}|({_NUM})\s*个?\s*{token})"
    fields={}
    invalid=False
    pieces=re.split(rf"({_BREAK}|、|以及|和|与|\band\b)",text,flags=re.I)
    for i in range(0,len(pieces),2):
        part=pieces[i].strip()
        if not re.search(rf"预算|budget\b|{units}",part,re.I):
            continue
        cue=re.search(marker,part,re.I)
        if not cue and not fields:
            continue
        # The form chooses the cap's scope. A per-category or per-loop amount
        # cannot safely be treated as the shared total.
        if cue and re.search(rf"(?:每(?:个|一)?\s*(?:{_KIND}|loop|agent|条|轮)|"
                             r"不设|取消|关闭|没有|无限|无|不要|约|\bno|\bwithout)\s*$",
                             part[:cue.start()],re.I):
            invalid=True
            continue
        raw=part[cue.end():].strip() if cue else part
        raw=re.sub("^"+limit,"",raw,flags=re.I)
        if cue and re.match(token,cue[0],re.I) and re.fullmatch(_NUM,raw,re.I):
            raw+=" token"
        match=re.fullmatch(amount,raw,re.I)
        if not match:
            invalid=True
            continue
        value=_number(match[1] or match[2] or match[3])
        key="token_budget" if match[3] else "budget_usd"
        if (key in fields and fields[key]!=value or
                key=="token_budget" and (not 1<=value<=10**12 or value!=int(value)) or
                key=="budget_usd" and not Decimal(".000001")<=value<=10**7):
            invalid=True
        fields[key]=value
        pieces[i]=part[:cue.start()] if cue else ""
    if fields and not invalid:
        result["budget_suggestion"]={k:int(v) if k=="token_budget" else float(v)
                                     for k,v in fields.items()}
        _append(result,"warnings","已预填预算，请在「预算与执行上限」中核对"+
                ("，未写明的项目沿用默认上限" if len(fields)<2 else ""))
    else:
        _append(result,"warnings","未识别到明确、一致的预算上限，请在「预算与执行上限」中手动设置")
    return "".join(pieces)


def _duration(text, result):
    text = re.sub(rf"\bbetween\s+({_NUM})\s*({_UNIT})?\s+and\s+({_NUM})\s*({_UNIT})",
                  r"\1\2-\3\4",text,flags=re.I)
    def matched(m):
        lo, unit, span = m.groups()
        parts = _PARTS.findall(span)
        seconds = sum((_number(n)+Decimal(".5")*bool(before or after))*_unit(u)
                      for n,before,u,after in parts)
        prefix = re.split(_BREAK,text[:m.start()])[-1][-50:].lower()
        suffix = re.split(_BREAK,text[m.end():])[0][:40].lower().lstrip()
        if re.search(r"(?:最近|过去|近|past|last)\s*$",prefix) or re.match(r"(?:内|前)(?:上传|发布)|ago\b",suffix):
            _append(result,"warnings","发布时间仅保留在原始需求中，未计入视频时长")
            return " "
        if re.search(r"(?:排除|不要|不含|excluding|without)\s*$",prefix):
            _append(result,"warnings","否定式时长条件保留在原始需求中，请检查是否需要单条时长限制")
            return m.group()
        markers = list(re.finditer(rf"({_EACH})|({_TOTAL})",prefix))
        each = bool(markers and markers[-1][1]) or bool(re.match(
            r"(?:or (?:longer|shorter|less|more)\s+)?(?:each|per\s+(?:video|clip)|/条)",suffix))
        total = bool(markers and markers[-1][2]) or bool(re.match(r"(?:in total|combined|total|累计|合计)",suffix))
        if parts[0][2].lower()=="m" and not (each or total or lo):
            return m.group()  # 100m butterfly is an event, not 100 minutes.
        if not 0 < seconds <= 3600*10**9:
            raise ValueError("时长超出可处理范围")
        comparator = re.search(rf"({_LO})\s*$|({_HI})\s*$|({_STRICT_LO})\s*$|({_STRICT_HI})\s*$",prefix)
        lower = (comparator and (comparator[1] or comparator[3])) or re.match(r"以上|起|\+|or (?:more|longer)|minimum",suffix)
        upper = (comparator and (comparator[2] or comparator[4])) or re.match(r"以下|以内|or (?:less|shorter)|maximum",suffix)
        approx = re.search(r"(?:大约|约|around|about)\s*$",prefix) or re.match(r"左右|上下",suffix)
        start = _number(lo)*_unit(unit or parts[0][2]) if lo else None
        if start is not None and not 0 < start <= seconds:
            raise ValueError("时长区间的下限必须大于零且不超过上限")
        if not (each or total):
            each = bool(lo or upper or (lower and seconds < 3600) or
                        re.search(rf"{_NUM}\s*(?:条|部|段|个视频|videos?|clips?)",prefix))
            if not lo and not upper and not lower and not each and seconds<3600:
                _append(result,"warnings","未标明单条或累计的时长按累计目标处理")
        low = math.floor(seconds)+1 if comparator and comparator[3] else math.ceil(seconds)
        high = math.ceil(seconds)-1 if comparator and comparator[4] else math.floor(seconds)
        if each:
            if approx:
                _append(result,"warnings","单条近似时长仅保留在需求说明中，未设置硬性上下限")
                return " "
            if not upper or start is not None:
                result["min_seconds"] = max(result["min_seconds"], math.ceil(start) if start else low)
            if not lower or start is not None:
                if high<1:
                    raise ValueError("单条时长上限不足一秒")
                result["max_seconds"] = min(result["max_seconds"] or high, high)
            if not (lo or lower or upper):
                _append(result,"warnings","单条指定单一时长，按精确秒数筛选")
        elif upper:
            _append(result,"warnings","累计时长上限无法作为达标目标，已保留在需求说明中")
        else:
            if start is not None:
                _append(result,"warnings","累计时长区间按下限作为目标")
            target = math.ceil(start) if start else low
            if result["total_seconds"] and result["total_seconds"] != target:
                raise ValueError("识别到多个累计时长，请明确单条和累计要求")
            result["total_seconds"] = target
        return " "
    return _TIME.sub(matched,text)


def _labels(text, result, key, mapping):
    names = list(mapping)
    regex = "|".join(f"({pattern})" for pattern in mapping.values())
    negative = []
    previous = None
    negate = r"(?:排除|不要|不含|除了?|except|excluding|not on)"
    def matched(m):
        nonlocal previous
        label=names[m.lastindex-1]
        prev=text[:m.start()]
        link = previous and re.fullmatch(r"\s*(?:[、,/&]|和|与|或|以及|and|or)\s*",text[previous[0]:m.start()],re.I)
        if label=="Olympics" and m[0].lower()=="olympics" and not (link or
                re.search(r"(?:平台(?:是|为)?|在|从|on|from|sites?)\s*[:=]?\s*$",prev,re.I)):
            return m.group()
        negated = bool(re.search(negate+r"\s*$",prev,re.I) or (link and previous[1]) or
                       re.match(r"\s*(?:除外|以外|之外)",text[m.end():]))
        if key=="languages" and (negated or re.match(r"(?:口语|语法|发音|教学|学习)",text[m.end():])):
            return m.group()
        previous=(m.end(),negated)
        if negated:
            negative.append(label)
            return "\x01"
        else:
            _append(result,key,label)
        return " "
    text=re.sub(regex,matched,text,flags=re.I)
    if negative:
        text=re.sub(rf"(?:{negate}\s*)?\x01\s*(?:除外|以外|之外)?"," ",text,flags=re.I)
        result[key]=[k for k in (result[key] or names) if k not in negative]
        if not result[key]:
            raise ValueError("指定的平台已全部被排除")
    return text


def _lists(text, result):
    # Stop at the next constraint even if the user didn't insert punctuation.
    category = r"重点(?:是|关注|覆盖|看看?|搜索|找)?|尤其(?:是)?|侧重(?:于)?|子类(?:是|为)?|优先(?:覆盖|考虑|找|看)?|偏好|包括|例如|比如|focus(?:ing)? on|prioriti[sz]e|especially|including|such as"
    negative = r"排除|不含|不包(?:含|括)|剔除|过滤掉|不要(?:包括)?|去掉|exclude|excluding|without|\bno\s+(?!(?:more|less)\b)"
    def matched(m):
        key="exclude" if m[2] else "facets"
        values=re.split(r"、|/|和|与|以及|或者|或|\s+(?:and|or)\s+",m[3],flags=re.I)
        for value in values:
            term=value.strip(" :“”‘’\"'。.")
            if key=="exclude" and re.search(r"mms_url|历史表|已有结果|\.xlsx",term,re.I):
                continue
            if term and term not in ("在","从","下载","下载视频","链接","视频","的","搜","找") and len(term)<=40:
                if len(result[key])<32 and (key!="exclude" or sum(map(len,result[key]))+len(term)<=600):
                    _append(result,key,term)
            elif len(term)>40:
                _append(result,"warnings","较长的偏好或排除项保留在原始需求中")
        return " "
    return re.sub(
        rf"(?:({category})|({negative}))\s*[:：]?\s*(.*?)(?={_BREAK}|{category}|{negative}|{_EACH}|{_TOTAL}|$)",
        matched,text,flags=re.I)


def _topic(text):
    prefix=(r"请问|麻烦|能否|能不能|请|帮(?:助)?我|给我|我(?:想要|想|需要|要|希望)?|首先是|"
            r"帮忙|想要|想|需要|大约|约|左右(?=\s*的)|(?:只|仅)(?:想)?(?:看|用|要|限|在|从)?|限定在|限于|所有平台|平台(?:是|为)?|从|在|上面|上(?=\s|找|搜|收集|查找|$)|全网|"
            r"搜索|搜集|寻找|查找|收集|检索|找(?:到|一下|些|一些|个)?|搜(?:索|一下)?|"
            r"一些|一批|一组|有关|关于|以外|之外|除外|以|(?:视频)?主题(?:是|为)?|关键词(?:是|为)?|的|和|与|或者|或|"
            r"(?:i|please|help|me|want|need|would like|to|find|search|look(?:ing)?|get|collect|"
            r"show|for|about|on|of|from|and|or|in|only|the|videos?|clips?|links?)\b")
    suffix=(r"(?:短|长)?视频(?:素材|链接)?|素材|片段|链接|相关|为主|的|平台|上|只在|"
            r"\b(?:footage|videos?|clips?|links?|on|from|in|and|or|please|only)")
    for clause in re.split(_BREAK+r"|(?<!\d)\.(?!\d)",text):
        s=" ".join(clause.split())
        while s:
            old=s
            s=s.strip(" 、/&+-:。‘’“”\"'()[]")
            s=re.sub(rf"^(?:{prefix}|{_TOTAL}|{_LO}|{_HI})\s*","",s,flags=re.I)
            s=re.sub(rf"\s*(?:{suffix}|{_TOTAL}|{_EACH}|{_LO}|{_HI}|{_STRICT_HI}|{_STRICT_LO}|时长|长度|以上|以下|以内|且)$","",s,flags=re.I)
            if s==old:break
        if s and re.search(r"[a-z\u3400-\u9fff]",s,re.I) and not re.fullmatch(
                rf"(?:{_EACH}|{_TOTAL}|{_LO}|{_HI}|{_STRICT_HI}|{_STRICT_LO}|时长|至少|最多|累计|开|用|[\s:/~])+",
                s,re.I):
            return s
    raise ValueError("请提供明确的视频主题或关键词")


def _category_targets(body):
    """Only an explicit per-category goal can turn a list into separate requests."""
    marker=_PER_KIND.search(body)
    if not marker:
        return body,[]
    # Prevent the generic 每个 marker from binding a category goal to one clip.
    normalized=_PER_KIND.sub("累计",body)
    source=body[:marker.start()]
    if not re.search(r"[,、/和与;]",source.strip(" ,;。")):
        source=re.split(_BREAK,body[marker.end():],maxsplit=1)[-1]
    trailer=rf"(?:这|上(?:述|面)|以上)(?:些|(?:几|{_NUM})(?:个|种)?)\s*{_KIND}"
    source=re.split(trailer,source,maxsplit=1)[0]
    topics=[]
    for clause in re.split(_BREAK,source):
        clause=clause.strip()
        clause=re.sub(r"^[^、]*?(?:收集|采集|搜集|搜寻|寻找|查找|搜索|找(?:到|一下)?)\s*","",clause)
        # Never turn an imported table column, a platform restriction or a
        # per-video filter into an extra job. The original scope stays intact.
        if re.search(rf"mms_url|不为空|去重|重复|排除|不要|不能|{_EACH}|每位|单条|"
                     r"时长|分支|限(?:定|制)|平台|视频源|预算|语言|loops?\b",clause,re.I):
            continue
        clause=re.sub(rf"^(?:以下|这些)?(?:{_NUM}(?:个|种)?)?{_KIND}\s*(?:分别)?(?:是|为|包括|有|:)\s*","",clause)
        clause=re.sub(rf"(?:{_NUM}(?:种|类)(?:画风|风格)?)?的?视频(?:数据|素材|链接)?\s*$","",clause)
        for name in re.split(r"、|/|以及|和|与|\s+and\s+",clause,flags=re.I):
            try:
                topic=_topic(name)
            except ValueError:
                continue
            if len(topic)>100:
                raise ValueError("每个分类的名称最多 100 字")
            if topic not in topics:
                topics.append(topic)
    return normalized,topics


def parse_intent(text: str) -> dict:
    if not isinstance(text,str) or not text.strip() or len(text.strip())>800:
        raise ValueError("请用 1 至 800 字描述视频主题与要求")
    result=dict(topic="",scope=text.strip(),platforms=[],count=0,total_seconds=0,min_seconds=0,max_seconds=0,
                loops=3,facets=[],languages=[],max_per_author=0,exclude=[],warnings=[])
    body=re.sub(r"[^\S\n]+"," ",unicodedata.normalize("NFKC",text.strip()))
    body=re.sub(r"(?<=\d),(?=\d{3}(?!\d))","",body)
    body=re.sub(r"(?<=\d) (?=[千万亿])","",body)
    body=re.sub(r"([零〇一二两三四五六七八九十百]+)点([零〇一二三四五六七八九]+)(?=[千万亿]|小时|分钟|秒|美元|美金)",
                lambda m:f"{_number(m[1])}."+ "".join(str(_DIGITS[d]) for d in m[2]),body)
    body=re.sub(rf"\b(a|{_NUM}) (hundred|thousand)\b",
                lambda m:str((1 if m[1].lower()=="a" else _number(m[1]))*
                             (100 if m[2].lower()=="hundred" else 1000)),body,flags=re.I)
    body=_budget(body,result)
    # A leading "不限平台" is neither a topic nor a named platform restriction.
    body=re.sub(r"不(?:限(?:制)?|指定)平台|平台(?:不(?:限(?:制)?|指定)|都可以)|全平台|"
                r"(?:什么|哪家|哪个)(?:网站|平台)都(?:行|可以)|"
                r"\b(?:any platform|all platforms|no platform restrictions?)\b"," ",body,flags=re.I)
    body=re.sub(r"half an hour","half hour",body,flags=re.I)
    body=re.sub(r"中英日(?:三语)?","中文、英文、日语",body)
    body=re.sub(r"中英(?:双语|文|语)?","中文、英文",body)
    unsupported=re.search(r"(?:只在|仅在|仅限|限定在|only on)\s*(抖音|小红书|快手|tiktok|instagram|facebook)",body,re.I)
    if unsupported:
        raise ValueError("暂不支持指定平台 "+unsupported[1])
    body=_labels(body,result,"platforms",_PLATFORMS)
    body=_labels(body,result,"languages",_LANGS)
    found={}
    def take(key,pattern):
        nonlocal body
        def matched(m):
            value=_integer(m[1])
            if key in found and found[key]!=value:
                raise ValueError("存在重复且不同的数量要求，请明确每项的目标")
            result[key]=found[key]=value
            return " "
        body=re.sub(pattern,matched,body,flags=re.I)
    author=r"(?:作者|博主|up主|频道|账号|帐号|发布者|创作者|人)"
    take("max_per_author",rf"(?:每|同一)(?:一)?(?:个|位|名|家)?{author}\s*(?:最多|至多|不超过|只取|上限(?:为)?|限)?\s*({_NUM})\s*(?:条|部|段|个)?")
    take("max_per_author",rf"(?:at most|up to|max(?:imum)?(?: of)?)?\s*({_NUM})\s*(?:videos?|clips?)?\s*per\s+(?:author|creator|channel|uploader)\b")
    loop=r"(?:分支|loops?\b|branches\b|agents?\b|线程|并发|并行)"
    take("loops",rf"(?:开启?|启动|使用|设置|用|use|run|with)?\s*({_NUM})\s*(?:个|路|条)?\s*(?:并行|并发|parallel)?\s*{loop}")
    take("loops",rf"{loop}\s*(?:数(?:量)?|设置)?\s*(?:为|是|[:=])?\s*({_NUM})")
    if result["loops"]>10:
        raise ValueError("分支数应在 1 到 10 之间")
    body,topics=_category_targets(body)
    body=_duration(body,result)
    if 0<result["max_seconds"]<result["min_seconds"]:
        raise ValueError("单条时长下限不能超过上限")
    take("count",rf"(?:至少|共计|合计|总共|一共|共|目标|约|at least)?\s*({_NUM})\s*(?:条|个(?!\s*(?:tokens?|关键词|{_KIND}|方向|作者|频道|平台|分支))|段|部|支|集|则|份|videos?\b|clips?\b|links?\b|results?\b)")
    take("count",rf"(?:find|get|need|want|collect|show|search for)\s+(?:me\s+)?({_NUM})\b(?=[^,;]{{0,80}}\b(?:videos?|links?|clips?))")
    # Preserve a literal example topic before the generic “比如” preference parser.
    example=re.search(r"(?:比如说?)?(?:我这里)?(?:如果)?(?:输入的?是|关键词是)\s*([^,;。!?\n]{1,100})",body)
    if example and style_intent.profile(example[1]):
        body=example[1]+","+body[:example.start()]+","+body[example.end():]
    body=_lists(body,result)
    if len(topics)>1 and result["total_seconds"]:
        result["topics"]=topics
        result["facets"]=[x for x in result["facets"] if x not in topics and not
                          any(x.endswith("收集"+name) for name in topics)]
        seconds=result["total_seconds"]
        amount=f"{seconds//3600} 小时" if seconds%3600==0 else f"{seconds} 秒"
        _append(result,"warnings",f"共 {len(topics)} 类，按类独立计时，每类累计目标为 {amount}。")
        topic=topics[0]
    else:
        topic=_topic(body)
    if len(topic)>100:
        _append(result,"warnings","主关键词截取前 100 字，完整要求保留在范围说明中")
    result["topic"]=topic[:100]
    result["count"]=result["count"] or (1 if result["total_seconds"] else 5)
    if not result.get("topics") and (style:=style_intent.for_request(result)):
        label=style.name+"风格" if style.alias else style.name
        result["intent_hint"]=label+"的动画成片。优先正片与剧情片段，排除教学、作画过程、纯静图与讲解。"
    return result
