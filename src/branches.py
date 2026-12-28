"""One global planning decision per wave, with bounded per-loop feedback."""
from copy import deepcopy

from pydantic import BaseModel, ConfigDict
from rapidfuzz.fuzz import ratio
from rapidfuzz.process import extractOne

from memory import KEYS, encode, norm
from searx_query import plain_query
import adaptation
import style_intent


class Branch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    focus: str
    zh: str
    en: str
    web: str
    alt_zh: str
    alt_en: str
    alt_web: str
    facet_zh: str
    facet_en: str
    facet_web: str


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    branches: list[Branch]


PROMPT = """你是本次请求唯一的全局检索规划员。只调用一次 final_answer，返回恰好 loops 个 branches，
顺序对应 Loop 1 到 Loop N。每个分支有不同的主题方向，focus 用 20 字内中文描述方向。
忠于 request.topic、scope、must、exclude 和时长、平台等约束。不能把范围扩大到上位或相邻类目。
scope 用于补充主题细节。只查当前 topic，忽略并列的其他分类。如与已确认的结构化条件冲突，以结构化条件为准。
zh 对应 OpenCLI，en 对应 Agent Reach，web 对应 SearXNG。给每个启用的渠道 1 个纯关键词查询
和 1 个明显不同的备用子类查询 alt_zh/alt_en/alt_web，每个查询不超过 60 字。不要网址、站点指令或命令。
只有 YouTube 时，en 用站内搜索词，web 用不同的作者、系列、细分类或语言，定向站点由程序添加。
facet_zh、facet_en、facet_web 分别用 15 字内中文标记具体子类。未启用渠道的字段填空字符串。
memory 是跨轮摘要，adaptive.branches 是各 Loop 近期收益。根据条数及秒数缺口、库存和平台健康度分配方向。
若有 adaptive.growth，gains 和 checked 按轮从旧到新排列。slower 表示实际增量与单位核验收益同时下降，即使仍有入选也要调整。
按 routes 区分渠道。raw→valid 损失大时改用可核验平台的原生标题用语，valid→fresh 损失大时换发布者、系列、赛事或语言。
checked→page 损失大时转向已验证可公开访问的来源，登录受限的渠道只给试探词。偏题时补充能区分同名内容的动作和场景，
画面损失大时找主体持续出现的内容。renew 列出该渠道须换方向的 Loop 编号。保留高产方向，备用词与主词要有实质差别。
累计时长缺口很大时优先寻找以该项目为主的完整单项比赛、长集锦、专项长课等，不能用混合主题凑时长。
正常时可让高产分支继续翻页，避开冷却词。标记 expand 的分支必须改用未覆盖的下级类目或同类不同场景，
禁止重复历史词、仅改词序或翻页。例如仅当主题为泛游泳时，可拆成蛙泳、蝶泳、仰泳等。
若限定为蛙泳，就在蛙泳内部细分距离、赛事、年份、训练动作或语言，不能切到其他泳姿。
按 directions 为每个 Loop 分配的子类和检索语言优先搜索。检索语言不限制视频语言。
inventory.seconds 仅是未核验整片时长提示。优先寻找还缺少的长视频、赛事年份和发布者。覆盖过于集中的账号和子类要降低优先级。
不同分支的主查询和备用查询也要错开。不要提供视频链接。"""


def payload(cfg, st, mem, base):
    """Augment the existing summary inside its original character budget."""
    base=dict(base)
    context = deepcopy(base["memory"]) if "memory" in base else mem.context(mem.history())
    context["adaptive"] = deepcopy(st.get("adaptive", {}))
    growth = adaptation.assess(cfg, st, mem)
    if growth:
        context["adaptive"]["growth"] = growth
    # Keep at least one example of each kind when possible. Full exclusion sets
    # stay in the local ledger even when the model only sees a few examples.
    if "inventory" in base:
        context["inventory"]=base.pop("inventory")
        context["coverage"]=base.pop("coverage")
    lists = ("recent", "strong", "cooldown", "covered")
    while len(encode(context)) > 4200:
        longest = max(lists, key=lambda name: len(context.get(name, [])))
        if not context.get(longest):
            if "coverage" in context:
                context.pop("coverage")
                continue
            if "inventory" in context:
                context.pop("inventory")
                continue
            if any("focus" in b for b in context["adaptive"].get("branches", [])):
                for b in context["adaptive"]["branches"]:
                    b.pop("focus", None)
                continue
            raise ValueError("规划摘要超过 4200 字符，请检查渠道和分支摘要")
        context[longest].pop()
    count=cfg.get("loops",1)
    result=dict(base,loops=count,memory=context)
    topics=cfg.get("facets") or []
    languages=cfg.get("languages") or []
    style=style_intent.for_request(cfg)
    if style:
        result["animation"]=dict(style=style.name,alias=style.alias)
    if topics or languages or style:
        directions=[]
        offset=(base.get("round",1)-1)*count
        for i in range(count):
            k=offset+i
            entry=dict(loop=i+1)
            if topics:entry["facet"]=topics[k%len(topics)]
            if languages:entry["language"]=languages[(k//max(1,len(topics))+k)%len(languages)] if len(topics)>1 else languages[k%len(languages)]
            if style:entry["examples"]=style_intent.direction(style,k)
            directions.append(entry)
        result["directions"]=directions
    return result


def _near(key, choices):
    return extractOne(key, choices, scorer=ratio, score_cutoff=92) is not None


def _keyword(value):
    if not isinstance(value,str):return ""
    text = value.strip()
    if not norm(text) or not plain_query(text):
        return ""
    return text


def _web_terms(branch):
    """Fill an older single-source plan with its own validated alternatives."""
    native=norm(_keyword(branch.get("en","")))
    terms=[]
    for key in ("web","alt_web","alt_en","en"):
        text=_keyword(branch.get(key,""))
        if text and not _near(norm(text),[norm(t) for t in terms]):terms.append(text)
    terms.sort(key=lambda term: _near(norm(term),[native]))
    if not terms:return branch
    chosen=terms[0]
    facet=branch.get("facet_web") if chosen==branch.get("web") else chosen[:15]
    return dict(branch,web=chosen,alt_web=terms[1] if len(terms)>1 else "",facet_web=facet or chosen[:15])


def schedule(cfg, st, mem, plan, hist, growth=None):
    """Allocate query pages once, before any workers start.

    A tool may serve several loops, but never the same normalized query twice
    in one wave. A forced expansion can only use a new query on that tool.
    """
    count = cfg.get("loops", 1)
    style = style_intent.for_request(cfg)
    def keyword(value):
        term=style_intent.anchored(_keyword(value),style)
        return _keyword(term)
    proposals = plan.get("branches", [plan])  # Also accept pre-upgrade cached decisions.
    if set(cfg.get("platforms",[]))=={"YouTube"} and {"Agent Reach","SearXNG"}<=set(cfg["channels"]):
        proposals=[_web_terms(branch) for branch in proposals]
    adaptive = st.get("adaptive", {})
    growth = growth or {}
    routes = growth.get("routes", {})
    refresh = {b["loop"] for b in adaptive.get("branches", []) if b.get("expand")}
    used = {src: [] for src in cfg["channels"]}
    history = {src: [h["key"] for h in hist if h["src"] == src] for src in used}
    result = []
    for i in range(count):
        branch = proposals[i] if i < len(proposals) else {}
        # A missing branch can use a distinct, unused alternative from an
        # existing branch. Never manufacture out-of-scope filler keywords.
        if not branch and 0 <= i - len(proposals) < len(proposals):
            donor = proposals[i - len(proposals)]
            branch = {k: donor.get("alt_" + k, "") for k in KEYS.values()}
        expand = i + 1 in refresh or (adaptive.get("action") == "expand" and not refresh)
        options = {}
        allowed = set()
        renew = {src for src, route in routes.items() if i + 1 in route["renew"]}
        for src, k in KEYS.items():
            if src not in used:
                continue
            for field in (k, "alt_" + k):
                q = keyword(branch.get(field, ""))
                key = norm(q)
                if not q or _near(key, used[src]) or ((expand or src in renew) and _near(key, history[src])):
                    continue
                options[field] = q
                allowed.add((src, key))
            options["facet_" + k] = branch.get("facet_" + k) or options.get(k, "")
        # Retain the existing backend checks for pagination, channel health,
        # platform restrictions and cooldown. Do not let a global top query
        # displace a different loop's assigned topic or undo an expansion.
        relevant = hist if count == 1 and not expand and not renew and not style else [
            h for h in hist if h["cool"] or (h["src"], h["key"]) in allowed
        ]
        scheduled = mem.schedule(options, relevant)
        for src, row in scheduled.items():
            used[src].append(row["key"])
            if src in renew:
                row["strategy"] = "低收益换词"
            elif expand:
                row["strategy"] = "子类扩词"
        focus = (branch.get("focus") or "").strip()[:40]
        if not focus:
            focus = next((q["facet"] for q in scheduled.values()), "无独立查询")
        result.append(dict(loop=i + 1, focus=focus, scheduled=scheduled))
    # Reserve a disjoint, unseen alternative on each source; only use it on demand.
    # Main choices are allocated first, so an alternate cannot starve another lane.
    if cfg.get("prefetch_pages",1)>1:
        for lane,branch in zip(result,proposals):
            spare={}
            for src in lane["scheduled"]:
                text=keyword(branch.get("alt_"+KEYS[src],""))
                key=norm(text)
                if not text or _near(key,used[src]) or _near(key,history[src]):continue
                spare[src]=dict(q=text,key=key,page=1,facet=text[:24],strategy="探索备用子类")
                used[src].append(key)
            if spare:lane["spares"]=spare
    adaptation.apply(result, growth, st.get("turn", 0) + 1)
    # Persist with the job checkpoint. Empty allocations differ from tools
    # failing after receiving work, including after a mid-wave restart.
    st["branch_round"] = [b["loop"] for b in result if b["scheduled"]]
    return result


def feedback(cfg, st, metrics, pending):
    """Record a bounded snapshot; only a completed wave may advance patience."""
    prior = st.get("adaptive", {})
    streak = prior.get("streak", 0)
    issued = st.pop("branch_round", None)
    # Wave patience follows real commits, including inventory from earlier
    # searches. Per-query performance below still follows the original probe.
    winners = sum(m.get("accepted", m["won"]) for m in metrics)
    checked = sum(m.get("executed", m["checked"]) for m in metrics)
    active = [] if st.get("reuse") else [m for m in metrics if issued is None or m["loop"] in issued]
    evidence = [m for m in active if not m["failed"]]
    patience = cfg.get("patience", 2)
    minimum = cfg.get("min_novelty", .2)
    prior_weak = {b["loop"] for b in prior.get("branches", []) if b.get("expand")}
    branches = []
    for m in metrics:
        low = not m["fresh"] or m["fresh"] < minimum * m["valid"]
        weak = m in evidence and (low or (m["checked"] and not m["won"]))
        retry = m["failed"] and m["loop"] in prior_weak
        branches.append(dict(loop=m["loop"], focus=m["focus"][:32],
            valid=m["valid"], fresh=m["fresh"], checked=m["checked"],
            won=m["won"], failed=bool(m["failed"] and m in active),
            expand=bool(weak or retry or m not in active)))

    if winners:
        streak = 0
    if active and not evidence:
        action, reason = "continue", "渠道检索失败，不计入低增量轮次"
    elif not active and issued is None:
        # A backlog-only round is not a failed query or an expansion trial.
        action = "expand" if checked and not winners else "continue"
        reason = "库存核验无入选，下轮换词" if action == "expand" else "本轮仅核验库存"
        # Keep actual past directions, rather than overwriting each loop's
        # topic and profitability with a generic 'reuse' label and zero URLs.
        branches = [dict(b, expand=action == "expand" or b["expand"])
                    for b in prior.get("branches", [])]
    elif winners:
        action, reason = "continue", f"本轮新增入选 {winners} 条，保留高产方向"
    elif evidence and not checked and any(m["fresh"] for m in evidence):
        action, reason = "continue", "已有新候选，等待核验"
    else:
        streak += 1
        for b in branches:
            if not b["failed"]:
                b["expand"] = True
        # Even patience=1 allows one replacement attempt. Stop only after
        # trying alternative directions, and never discard a nonempty queue.
        exhausted = patience and streak >= max(2, patience)
        if exhausted and not pending:
            action = "stop"
            reason = f"连续 {streak} 轮无新增入选，已尝试换词且无待核验候选，提前停止"
        elif exhausted:
            action, reason = "continue", f"先核验剩余 {pending} 条库存，再判断是否早停"
        else:
            action = "expand"
            reason = "无可用新查询，重新规划子类" if not evidence else "未新增入选，切换未覆盖子类或场景"
    st["adaptive"] = dict(action=action, reason=reason, streak=streak, branches=branches)
    return dict(action=action, reason=reason)
