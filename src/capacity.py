"""Offline capacity estimates and routing. Hints never count as verified seconds."""
from math import ceil
from meter import is_uncapped
from sources import SOURCES, opencli_enabled

ALIASES = {"youtube":"YouTube","yt":"YouTube","b站":"B站","bilibili":"B站","bili":"B站",
           "央视":"央视","cctv":"央视","olympics":"Olympics","vimeo":"Vimeo"}
DIRECT={"B站":"OpenCLI","YouTube":"Agent Reach"}


def search_slots(source, loops):
    """Each parallel search channel gets half the Loop count, rounded down."""
    return max(1, loops // 2) if source in ("Agent Reach", "SearXNG") else 1


def platform_name(name):
    return ALIASES.get(name.casefold(),name)


def no_opencli():
    return not opencli_enabled()


def routes(platforms,channels):
    """Run independent searches for the same platform unless a tool was explicitly selected."""
    enabled=[s for s in SOURCES if not (s=="OpenCLI" and no_opencli())]
    allowed=({DIRECT.get(p) for p in platforms}|{"SearXNG"}) if platforms else set(enabled)
    if channels:
        incompatible=set(channels)-allowed.intersection(enabled)
        if incompatible:
            raise ValueError("所选工具在当前环境或站点不可用："+"、".join(sorted(incompatible)))
        return list(dict.fromkeys(channels))
    return [s for s in enabled if s in allowed]


def inherited(cfg):
    # Pre-dual-search releases persisted the automatic single route as well.
    explicit=cfg.get("channels_explicit",False)
    keep=[s for s in cfg.get("channels",[]) if not (s=="OpenCLI" and no_opencli())]
    return routes(cfg.get("platforms",[]),keep if explicit else None)


def forecast(cfg):
    avg=cfg.get("avg_minutes",15)*60
    rate=cfg.get("pass_rate",.15)
    avg=max(avg,cfg["min_seconds"],1)
    if cfg["max_seconds"]:avg=min(avg,cfg["max_seconds"])
    count=max(cfg["count"],ceil(cfg["total_seconds"]/avg))
    checks=ceil(count/rate)
    ceiling=cfg["max_checks"]
    if cfg.get("checks_per_round"):ceiling=min(ceiling,cfg["checks_per_round"]*cfg["rounds"])
    authors=ceil(count/cfg["max_per_author"]) if cfg.get("max_per_author") else None
    warning=[]
    if checks>ceiling:warning.append("按当前假设，预计核验次数超过本次上限")
    if cfg["max_seconds"] and cfg["total_seconds"]>ceiling*cfg["max_seconds"]:
        warning.append("按单条时长上限与可用核验名额计算，本次不可能完成时长目标")
    if cfg["vision"]=="strict" and cfg["platforms"] and not set(DIRECT).intersection(cfg["platforms"]):
        warning.append("这些站点没有已接入的时间轴，严格模式无法入选")
    uncapped=is_uncapped(cfg)
    return dict(target_seconds=cfg["total_seconds"],avg_seconds=avg,pass_rate=rate,uncapped=uncapped,
                expected_videos=count,expected_checks=checks,checks_limit=ceiling,
                avg_tokens_per_check=None if uncapped else round(cfg["token_budget"]/checks,2),
                min_authors=authors,single_site_pacing_hours=round((checks-1)*1.25/3600,2)
                if len(cfg["platforms"])==1 else None,warnings=warning)


def explain(cfg):
    f=forecast(cfg)
    print(f'主题 {cfg["topic"]} · 平台 {"、".join(cfg["platforms"]) or "全部"} · 工具 {"、".join(cfg["channels"])}')
    print(f'{cfg["loops"]} 个 Loop · 目标 {cfg["total_seconds"]/3600:,.2f} 小时 · 至少 {cfg["count"]:,} 条')
    print(f'假设入选均长 {f["avg_seconds"]/60:g} 分钟、核验通过率 {f["pass_rate"]:.1%}，'
          f'预计需要入选 {f["expected_videos"]:,} 条、核验 {f["expected_checks"]:,} 条。')
    if f["min_authors"]:print(f'按作者上限至少需要 {f["min_authors"]:,} 个可识别的作者账号。')
    if f["single_site_pacing_hours"] is not None:
        print(f'单站按每 1.25 秒启动一次详情核验，预计仅启动间隔就需 {f["single_site_pacing_hours"]:,.2f} 小时。')
    if f["uncapped"]:
        print(f'本次最多核验 {f["checks_limit"]:,} 条 · 本地不设 Token 和费用上限，实际费用以网关账单为准。')
    else:
        print(f'本次上限 {f["checks_limit"]:,} 次核验 · {cfg["token_budget"]:,} Token · ${cfg["budget_usd"]:,.4f}')
        print(f'若覆盖全部预计核验量，平均每条可用 {f["avg_tokens_per_check"]:,.2f} Token（含规划与复审）。')
    for w in f["warnings"]:print("注意",w)
    print("仅作容量测算，不访问网站、不调用模型、不代表实际可供量。")


def window(cfg,need,stock,cap,left):
    """Use a bounded buffer. A high-water stop always overrides demand for extra hours."""
    large=cfg.get("bulk",False)
    upper=cfg.get("queue_high") or min(960,max(80,cap*6,40*cfg["loops"]))
    # Do not fetch thousands of unreviewable candidates near the end of a run.
    high=min(upper,max(20,3*left))
    low=high//2
    known=stock["known"]
    pending=stock["pending"]
    # Unlabelled clips don't prove coverage. With poor coverage of duration hints,
    # query for additional length only while the buffer is below the low watermark.
    time_short=(need["short_seconds"]>0 and
                (stock["seconds"]<need["short_seconds"] or known<.5*pending))
    wants_more=pending<max(cap,3*need["missing"]) or time_short
    refill=large and pending<high and (wants_more or pending<low)
    return dict(high=high,low=low,refill=refill,time_short=time_short)
