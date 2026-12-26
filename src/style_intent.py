"""Offline identification of animation as the requested medium, distinct from art lessons."""
from functools import lru_cache
import re
from typing import NamedTuple
import unicodedata


class Style(NamedTuple):
    name: str
    alias: str
    traits: str


# Descriptors are cues for the visual auditor, not hard title requirements.
_STYLES = (
    (r"工[笔筆]|\bgong[ -]?bi\b", Style("工笔", "gongbi", "细劲勾线、层层分染、精细造型，区别于泛水墨或普通古风")),
    (r"水墨|ink[ -]wash", Style("水墨", "ink wash", "水墨晕染、浓淡变化、写意留白")),
    (r"皮影|shadow puppets?", Style("皮影", "shadow puppetry", "透光幕布、彩色镂刻影偶、关节式动作")),
    (r"剪[纸紙]|paper[ -]cut", Style("剪纸", "paper cutout", "剪刻轮廓、镂空纹样、平面层次")),
    (r"水彩|watercolou?r", Style("水彩", "watercolor", "透明叠色和水彩笔触")),
    (r"油[画畫]|oil painting", Style("油画", "oil painting", "可辨油彩笔触、厚涂和色块塑形")),
    (r"新海[诚誠]|makoto shinkai", Style("新海诚", "Makoto Shinkai", "写实背景、细腻光影和通透色彩，不据此判断作者身份")),
    (r"京阿尼|京都[动動][画畫]|kyoani|kyoto animation", Style("京阿尼", "Kyoto Animation", "细腻的角色表演和柔和的环境光，不据此判断制作方")),
)
_MEDIA = re.compile(r"[动動][画畫]|[动動]漫|番[剧劇]|[动動][态態]漫|アニメ|\b(?:anime|animation|animations|animated)\b",re.I)
_NEGATIVE = re.compile(r"(?:排除|不要|不含|不想要|不看|剔除|过滤|不包括|excluding|without|except|\bno\s+)[^,。;!?\n]*",re.I)
_OTHER = re.compile(r"教程|[教敎][学學]|[课課]程|示[范範]|怎么[做画]|如何(?:画|制作)|[绘繪][画畫][过過]程|"
                    r"制作[过過]程|分解|[解讲講][说說解]|分析|影[评評]|幕后|花絮|静图|画集|幻灯|"
                    r"tutorial|how to |making[ -]of|behind the scenes|review|explained|slideshow",re.I)


@lru_cache(maxsize=256)
def profile(topic,scope=""):
    """Derive again from confirmed fields. No browser-supplied switches or session changes."""
    topic=_NEGATIVE.sub("",unicodedata.normalize("NFKC",topic or ""))
    brief=_NEGATIVE.sub("",unicodedata.normalize("NFKC",scope or ""))
    if _OTHER.search(topic) or _OTHER.search(brief):
        return None
    # Looking for a style alone, or excluding animation, should preserve the old behavior.
    # Allow a separate explicit medium clause but ignore incidental mentions like a file name.
    if not _MEDIA.search(re.sub(r"京都[动動][画畫]|kyoto animation","",topic,flags=re.I)) and not re.search(
            r"(?:只要|只看|我想找|想要|找|需要|限定|必须是|类型为|类型是)\s*(?:这种画风的|这种风格的|的)?动画",brief):
        return None
    for pattern,style in _STYLES:
        if re.search(pattern,topic,re.I):
            return style
    # For a named style outside the dictionary leave interpretation to the agents.
    if re.search(r"[画畫][风風]|[风風]格|\bstyle\b",topic,re.I):
        return Style("指定画风","","根据原始需求核对笔触、造型和色彩")
    return None


def for_request(cfg):
    return profile(cfg.get("topic",""),cfg.get("scope",""))


_EXCLUSIONS = (
    ("教学或绘画示范", r"教程|教[学學]|教你[画畫]|如何[画畫]|[绘繪][画畫]示[范範]|从零开始学|零基[础礎]|入[门門][课課]|"
                    r"[视視][频頻][课課]|[学學]工[笔筆][画畫]|[画畫]入[门門]|"
                    r"(?:工[笔筆]|[国國][畫画]).{0,14}(?:[课課]|示[范範]|[画畫]法|技法|[习習]作)|"
                    r"第[一二三四五六七八九十百0-9]+[课課]|\b(?:tutorials?|how to (?:draw|paint|animate)|"
                    r"(?:drawing|painting|animation|brush|gong[ -]?bi) (?:course|lessons?|class|exercise|techniques?|demo(?:nstration)?)|"
                    r"instructional demonstration|live workshop|online class|lesson \d+|painting for beginners|step[ -]by[ -]step)\b"),
    ("作画或制作过程", r"[绘繪作]?[画畫][过過]程|制作[过過]程|[绘繪][画畫][录錄]屏|[绘繪][画畫]延[时時]|"
                       r"\b(?:speed ?paint(?:ing)?|(?:drawing|painting) (?:full process|process|time[ -]?lapse)|making[ -]of|behind the scenes)\b"),
    ("静态作品展示", r"[静靜][态態][画畫]展|[画畫]作欣[赏賞]|[画畫][册冊]翻[页頁]|幻[灯燈]片|[图圖]片合集|"
                    r"\b(?:slide ?show|artbook flip ?through|selling books?|book (?:review|to share|gongbi)|"
                    r"(?:painting|gong[ -]?bi|drawing|instruction|outline) books?)\b"),
    ("讲解或评论", r"影[评評]|[动動][画畫]片?(?:[剧劇]情)?解[说說]|[电電]影解[说說]|分[钟鐘]看完|"
                   r"\b(?:movie recap|film review|anime review|plot explained)\b"),
)
_EXCLUSIONS = tuple((label,re.compile(pattern,re.I)) for label,pattern in _EXCLUSIONS)


def off_topic(title):
    """Conservative fast rejection. Missing style/media words alone never reject a title."""
    value=_NEGATIVE.sub("",unicodedata.normalize("NFKC",title))
    for reason,pattern in _EXCLUSIONS:
        if pattern.search(value):
            return reason
    return ""


# Rotate formats across lanes and waves. No assumed title, creator or URL.
_FORMS = (("动画短片","animated short film"),("动画正片","animated film"),
          ("动画剧集","animated series"),("动画电影片段","animated movie scene"),
          ("独立动画","independent animation"),("原创动画","original animation"),
          ("毕业动画","student animated film"),("手绘动画","hand drawn animation"))


def direction(style,index):
    zh,en=_FORMS[index%len(_FORMS)]
    return [style.name+" "+zh,style.alias+" "+en] if style.alias else [zh,en]


def anchored(query,style):
    """Reject obvious topic drift and keep the requested medium in each query."""
    if not query or not style:
        return query
    if off_topic(query) or re.search(
            r"\b(?:workshop|lesson|masterclass|course|demonstration|class|tutorial)s?\b|"
            r"示[范範]|[课課]程|入[门門]|技法|[画畫]法|[讲講]座|整幅(?:[临臨]摹|勾染|[绘繪]制)|[临臨]摹全程",query,re.I):
        return ""
    zh=bool(re.search(r"[\u3400-\u9fff]",query))
    if style.alias and not any(s==style and re.search(p,query,re.I) for p,s in _STYLES):
        query=(style.name if zh else style.alias)+" "+query
    if not _MEDIA.search(re.sub(r"京都[动動][画畫]|kyoto animation","",query,flags=re.I)):
        query+=(" 动画" if zh else " animation")
    return query
