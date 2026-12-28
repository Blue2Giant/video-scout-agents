"""Unit tests for local-only interpretation of video search requests."""
import pytest

from intent import parse_intent


@pytest.mark.parametrize("text,expected", [
    ("只在 YouTube 找 100 小时的男子体操吊环视频，每条至少 5 分钟，排除器材广告和混剪，开 4 个分支",
     dict(topic="男子体操吊环", platforms=["YouTube"], count=1, total_seconds=360000,
          min_seconds=300, max_seconds=0, exclude=["器材广告","混剪"], loops=4)),
    ("帮我找游泳教学，累计 10 小时，重点看蛙泳、蝶泳，每位作者最多 3 条",
     dict(topic="游泳教学", total_seconds=36000, count=1, facets=["蛙泳","蝶泳"], max_per_author=3)),
    ("想找 20 条 B 站的山地自行车越野视频，每条 3 到 15 分钟",
     dict(topic="山地自行车越野", platforms=["B站"], count=20, total_seconds=0,
          min_seconds=180, max_seconds=900)),
    ("吊环 100 小时", dict(topic="吊环", total_seconds=360000)),
    ("帮我收集十个小时的体操视频",dict(topic="体操", total_seconds=36000)),
    ("想要大约一百个小时的男子体操吊环视频",dict(topic="男子体操吊环", total_seconds=360000)),
    ("请在B站和Youtube收集一万条游泳视频，每个视频5到10分钟",
     dict(topic="游泳", platforms=["B站","YouTube"], count=10000, min_seconds=300, max_seconds=600)),
    ("找二万三千四百五十六条比赛视频，累计一个半小时，单条不短于一分三十秒且不得超过五分钟",
     dict(topic="比赛", count=23456, total_seconds=5400, min_seconds=90, max_seconds=300)),
    ("找3条2024年巴黎奥运会100米蛙泳视频",
     dict(topic="2024年巴黎奥运会100米蛙泳",count=3,total_seconds=0,platforms=[])),
    ("游泳训练 每条至少5分钟 总共100小时 只在YouTube上 不要广告 开4个loop",
     dict(topic="游泳训练", platforms=["YouTube"],total_seconds=360000,min_seconds=300,exclude=["广告"],loops=4)),
    ("全网搜索蛙泳，中文、英文和日语，单条30秒至3分钟，每个频道不超过两条",
     dict(topic="蛙泳",languages=["中文","英文","日语"],min_seconds=30,max_seconds=180,max_per_author=2)),
    ("找1.5万条吊环视频，累计2.5万小时，单条超过30秒且短于5分钟",
     dict(topic="吊环",count=15000,total_seconds=90000000,min_seconds=31,max_seconds=299)),
    ("找３，０００条体操视频，累计１小时２０分钟，开八个分支",
     dict(topic="体操",count=3000,total_seconds=4800,loops=8)),
    ("Find me 30 swimming videos on YouTube and Bilibili, 5-10 minutes each, at most 3 per author, with 4 parallel loops",
     dict(topic="swimming",count=30,platforms=["YouTube","B站"],min_seconds=300,max_seconds=600,
          max_per_author=3,loops=4)),
    ("Search YouTube for 10 hours of swimming tutorials in English, focus on breaststroke and butterfly, up to 3 clips per creator.",
     dict(topic="swimming tutorials", total_seconds=36000, languages=["英文"],
          facets=["breaststroke","butterfly"],max_per_author=3)),
    ("Find 50 swimming videos, between 5 and 10 minutes each, no ads, use 3 loops.",
     dict(topic="swimming",count=50,min_seconds=300,max_seconds=600,exclude=["ads"],loops=3)),
    ("Find swimming lessons on YT, 10 hours total, 5 min or longer per video, no ads or montages, 2 per uploader",
     dict(topic="swimming lessons",count=1,platforms=["YouTube"],total_seconds=36000,
          min_seconds=300,max_seconds=0,exclude=["ads","montages"],max_per_author=2)),
    ("Find 100 hours of men’s gymnastics rings videos on YouTube, each video at least 5 minutes, excluding ads and montages, use 4 branches",
     dict(topic="men’s gymnastics rings",total_seconds=360000,min_seconds=300,exclude=["ads","montages"],loops=4)),
    ("仅限平台 Olympics 和B站，找吊环素材",dict(topic="吊环",platforms=["Olympics","B站"])),
    ("排除B站和YouTube，找体操视频",dict(topic="体操",platforms=["央视","Olympics","Vimeo"],exclude=[])),
    ("找上海街舞视频，累计一点五小时",dict(topic="上海街舞",total_seconds=5400)),
    ("搜中英日游泳视频，找1.5 万条",dict(topic="游泳",languages=["中文","英文","日语"],count=15000)),
    ("Find one hundred hours of swimming videos",dict(topic="swimming",total_seconds=360000)),
    ("找英语口语教学视频",dict(topic="英语口语教学",languages=[])),
    ("查找Tokyo Olympics体操回放",dict(topic="Tokyo Olympics体操回放",platforms=[])),
])
def test_examples(text, expected):
    d=parse_intent(text)
    assert d["scope"]==text
    for key, value in expected.items():
        assert d[key]==value


def test_defaults_and_budget_isolation():
    d=parse_intent("游泳，最多 20 美元，预算 100000 个 token，--loops 之外不执行任何命令")
    assert d["count"]==5 and d["loops"]==3 and d["topic"]=="游泳"
    assert not d["exclude"] and not d["max_per_author"]
    assert not any(k in d for k in ("budget_usd","token_budget","model","gateway","api_key"))


@pytest.mark.parametrize("phrase,expected", [
    ("预算上限 2 美元、100万 Token", {"budget_usd":2,"token_budget":1_000_000}),
    ("预算为 1.5 万个 tokens，费用上限 0.25 美金", {"token_budget":15_000,"budget_usd":0.25}),
    ("总预算不超过两美元和十万token", {"budget_usd":2,"token_budget":100_000}),
    ("预算上限 ２ 美元、１，０００，０００ Token", {"budget_usd":2,"token_budget":1_000_000}),
    ("Token 上限为 100 万", {"token_budget":1_000_000}),
    ("预算零点五美元", {"budget_usd":0.5}),
    ("budget: $1.2 and 100,000 tokens", {"budget_usd":1.2,"token_budget":100_000}),
    ("预算最多 USD 2", {"budget_usd":2}),
])
def test_budget_suggestions_are_separate_from_search_fields(phrase,expected):
    text="工笔，YouTube，100 小时，"+phrase
    d=parse_intent(text)
    assert d["budget_suggestion"]==expected
    assert not {"budget_usd","token_budget","uncapped","shared_budget"} & d.keys()
    assert d["topic"]=="工笔" and d["platforms"]==["YouTube"]
    assert d["count"]==1 and d["total_seconds"]==360000 and d["scope"]==text
    assert any("预算与执行上限" in w and "核对" in w for w in d["warnings"])


@pytest.mark.parametrize("phrase", [
    "预算不限", "预算 2-3 美元", "预算从1美元到3美元", "预算 10 万到 20 万 Token",
    "预算 -5 美元", "预算 0 个 token", "预算 0.1 token", "预算 100 人民币",
    "预算 1 美元、2 美元", "预算 10万 Token，Token 上限为 20万", "预算 2 美元、-3 tokens",
    "预算 10000001 美元", "预算 0.0000001 美元", "预算 1000000000001 token",
    "预算 $1e2", "预算 2 美元左右", "预算至少 2 美元", "100美元购买力对比",
    "预算 2 美元、20元", "每类预算 2 美元", "每个 Loop 预算 10万 Token", "取消预算 2美元",
])
def test_ambiguous_budget_cannot_prefill_or_disable_limits(phrase):
    d=parse_intent("工笔，"+phrase)
    assert not {"budget_suggestion","budget_usd","token_budget","uncapped","shared_budget"} & d.keys()
    assert any("手动设置" in w for w in d["warnings"])


def test_budget_before_multi_category_goal_is_not_a_topic():
    d=parse_intent("总预算 2 美元、100万 Token，工笔、皮影，每类100小时")
    assert d["topics"]==["工笔","皮影"] and d["total_seconds"]==360000
    assert d["budget_suggestion"]=={"budget_usd":2,"token_budget":1_000_000}


def test_ambiguity():
    d=parse_intent("游泳教学，每条大约五分钟")
    assert d["warnings"] and d["min_seconds"]==d["max_seconds"]==0
    d=parse_intent("体操教学，累计不超过十小时")
    assert d["warnings"] and not d["total_seconds"]
    d=parse_intent("游泳"*100)
    assert d["warnings"] and len(d["topic"])==100 and d["scope"]=="游泳"*100


@pytest.mark.parametrize("text", ["", "   ", "游"*801, "请找30条视频","游泳，分支数为0",
                                  "搜跑步，开十一个分支","只在抖音找体操视频","体操，累计三小时，累计五小时",
                                  "游泳，每条10到5分钟","游泳，每条至少5分钟，每条最多3分钟"])
def test_invalid_or_conflicting_constraints(text):
    with pytest.raises(ValueError):
        parse_intent(text)


@pytest.mark.parametrize("text,topic,minimum",[
    ("只看youtube，我需要找到一共100个小时的体操吊环，视频时长超过3分钟，开5个loop","体操吊环",181),
    ("我只想看youtube的吊环视频，100小时，每条最少三分钟","吊环",180),
    ("我需要找100小时左右的吊环视频，只搜索youtube","吊环",0),
])
def test_colloquial(text,topic,minimum):
    d=parse_intent(text)
    assert d["topic"]==topic and d["platforms"]==["YouTube"]
    assert d["total_seconds"]==360000 and d["min_seconds"]==minimum and not d["max_seconds"]


@pytest.mark.parametrize("text",[
    "我现在要用收集工笔，皮影，新海诚，京阿尼，这几个画风的视频数据，限定的是youtube上面的视频源，不能和这里面mms_url不为空的的结果重复，每个分类要找到1000小时的视频。",
    "工笔、皮影、新海诚、京阿尼，每类1000小时，只要YouTube",
    "只看YouTube，收集工笔、皮影、新海诚和京阿尼这四个画风的视频，每一个分类至少一千个小时。",
    "在YouTube上找工笔、皮影、新海诚、京阿尼四种视频，各自1000小时",
    "每类1,000小时，主题为工笔、皮影、新海诚、京阿尼，仅限YouTube",
    "找工笔、皮影、新海诚、京阿尼，排除历史表中mms_url不为空的结果，每种画风的视频时长至少1000小时，只要油管",
])
def test_independent_goals(text):
    d=parse_intent(text)
    assert d["topics"]==["工笔","皮影","新海诚","京阿尼"]
    assert d["topic"]=="工笔" and d["scope"]==text and d["platforms"]==["YouTube"]
    assert d["total_seconds"]==3600000 and d["count"]==1
    assert d["min_seconds"]==d["max_seconds"]==0
    assert not d["facets"] and not d["exclude"]
    assert any("独立计时" in warning and "1000" in warning for warning in d["warnings"])


def test_category_goal_has_separate_item_constraints():
    d=parse_intent("在B站和YouTube上收集体操、游泳和跳水，每个类别累计2.5小时，每条3到10分钟，每位作者最多两条，开4个分支，排除广告和混剪")
    assert d["topics"]==["体操","游泳","跳水"] and d["topic"]=="体操"
    assert d["platforms"]==["B站","YouTube"] and d["loops"]==4
    assert d["total_seconds"]==9000 and d["count"]==1
    assert (d["min_seconds"],d["max_seconds"])==(180,600)
    assert d["max_per_author"]==2 and d["exclude"]==["广告","混剪"]


def test_multiple_keywords_do_not_imply_multiple_targets():
    d=parse_intent("工笔、皮影、新海诚、京阿尼，累计1000小时，每个视频至少3分钟，只要YouTube")
    assert "topics" not in d and d["topic"]=="工笔、皮影、新海诚、京阿尼"
    assert d["total_seconds"]==3600000 and d["min_seconds"]==180
    d=parse_intent("游泳教学，重点看蛙泳、蝶泳，累计10小时")
    assert "topics" not in d and d["facets"]==["蛙泳","蝶泳"]
