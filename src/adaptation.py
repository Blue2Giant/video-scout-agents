"""Short, task-local feedback for the next bulk search. No new model calls."""
from collections import Counter, defaultdict

from funnel import page_passed


def assess(cfg, state, mem):
    """Compare completed rounds only. Never classify a pending item as a miss."""
    end = state.get("turn", 0)
    if not end or not cfg.get("bulk") or cfg.get("demo"):
        return {}
    first = max(1, end - 3)
    turns = range(first, end + 1)
    rounds, sources, lanes = (defaultdict(Counter) for _ in range(3))
    recent = defaultdict(list)
    origins, sites, trials = {}, Counter(), defaultdict(Counter)
    for probe, turn, src, loop, raw, valid, fresh, note, strategy in mem.db.execute(
            """SELECT id,turn,src,lane,raw,valid,fresh,note,strategy FROM probes
               WHERE job=? AND turn BETWEEN ? AND ?""", (mem.job, first, end)):
        origins[probe] = (src, loop)
        trial = (strategy or "").startswith("定向试搜")
        if src == "SearXNG":
            trials[trial].update(calls=1, fresh=fresh)
        if (note or "").startswith("渠道失败"):
            continue
        rounds[turn].update(valid=valid, fresh=fresh)
        for c in (sources[src], lanes[src, loop]):
            c.update(raw=raw, valid=valid, fresh=fresh)

    # Candidate numbers are allocated in wave order, even across restarts.
    for row in reversed(state["records"]):
        turn = row["round"]
        if turn < first:
            break
        if turn > end:
            continue
        won = row["status"] == "入选"
        rounds[turn].update(checked=1, won=won, seconds=row.get("seconds", 0) if won else 0)
        origin = origins.get(row.get("probe"))
        src = origin[0] if origin else row.get("source")
        page = page_passed(row)
        if not page and row["status"] in ("历史排除", "初审备选"):
            continue
        if len(recent[src]) < 60:
            recent[src].append(page)
        if src == "SearXNG" and won:
            sites[row.get("platform")] += 1
        for c in [sources[src]] + ([lanes[origin]] if origin else []):
            c.update(checked=1, page=page, won=won, topic_miss=row["status"] == "主题不符",
                     visual_miss=row["status"] in ("画面不符", "视觉待核验"),
                     login="LOGIN_REQUIRED" in str(row.get("reason", "")) and not page)

    # Distinguish smaller review batches from lower yield or exhausted search.
    hours = bool(cfg.get("total_seconds") and not cfg.get("count"))
    gains = [rounds[t]["seconds" if hours else "won"] for t in turns]
    checked = [rounds[t]["checked"] for t in turns]
    before, after = sum(gains[:2]), sum(gains[2:])
    samples, latest = sum(checked[:2]), sum(checked[2:])
    old, new = (sum((rounds[t] for t in group), Counter()) for group in (turns[:2], turns[2:]))
    drying = (min(old["valid"], new["valid"]) >= 20 and
              new["fresh"] * old["valid"] < .65 * old["fresh"] * new["valid"])
    slower = (len(gains) == 4 and before >= (600 if hours else 6) and after <= .65 * before
              and (drying or (min(samples, latest) >= 12 and after * samples < .85 * before * latest)))
    routes = {}
    healthy = {src for src in cfg["channels"] if len(recent[src]) >= 6
               and sum(recent[src]) >= len(recent[src]) * .5 and sources[src]["won"]}
    for src in cfg["channels"]:
        c, pages = sources[src], recent[src]
        if not c:
            continue
        route = {k: c[k] for k in ("raw", "valid", "fresh", "checked", "page", "won")}
        risks = []
        if c["raw"] >= 30 and c["valid"] < .4 * c["raw"]:
            risks.append("无效链接")
        if c["valid"] >= 12 and c["fresh"] < .4 * c["valid"]:
            risks.append("重复")
        if len(pages) >= 12 and sum(pages) < .5 * len(pages):
            risks.append("登录受限" if c["login"] * 2 >= c["checked"] else "原页失败")
        if c["page"] >= 10:
            if c["topic_miss"] >= .5 * c["page"]:
                risks.append("偏题")
            if c["visual_miss"] >= .5 * c["page"]:
                risks.append("画面损失")
        route["risks"] = risks
        previous = (state.get("plans") or [{}])[-1].get("growth", {}).get("routes", {}).get(src, {})
        if (healthy - {src} and (len(pages) >= 12 or previous.get("probe")) and sum(pages) <= .15 * len(pages)
                and sum(pages[:4]) < 2):
            route["probe"] = True
        # Only test a site already producing accepted results. Compare fresh
        # candidates per request with the broad searches, including outages.
        if src == "SearXNG" and "无效链接" in risks and sites:
            site, hits = sites.most_common(1)[0]
            test, base = trials[True], trials[False]
            worse = (test["calls"] >= 4 and base["calls"] >= 4 and
                     test["fresh"] * base["calls"] < base["fresh"] * test["calls"])
            if (site in ("B站", "YouTube") and hits >= 3 and hits * 2 >= sum(sites.values())
                    and (not cfg.get("platforms") or site in cfg["platforms"])
                    and set(cfg.get("platforms", [])) != {site} and not worse):
                route["target"] = site
        eligible = {i: m for (channel, i), m in lanes.items() if channel == src and m["raw"]}
        renew = {i for i, m in eligible.items() if
                 (m["valid"] >= 10 and m["fresh"] < .35 * m["valid"])
                 or (m["raw"] >= 20 and m["valid"] < .2 * m["raw"])
                 or (m["checked"] >= 8 and m["won"] == 0)}
        if eligible:
            ranked = sorted(eligible, key=lambda i: (eligible[i]["won"], eligible[i]["fresh"], i))
            if slower:
                renew.update(ranked[:max(1, len(ranked) // 3)])
            # Avoid abandoning every productive branch on a saturated source.
            if len(ranked) >= 3:
                renew.difference_update(i for i in ranked[-(len(ranked)//3):] if eligible[i]["won"] >= 2)
        route["renew"] = sorted(renew)
        routes[src] = route
    if not routes:
        return {}
    return dict(first=first, gains=gains, unit="秒" if hours else "条", checked=checked,
                slower=slower, routes=routes)


def apply(lanes, feedback, turn):
    """Control actual tickets after scheduling. Never remove the only route."""
    routes = feedback.get("routes", {})
    for src, route in routes.items():
        ready = [lane for lane in lanes if src in lane["scheduled"]]
        if not ready:
            continue
        if route.get("probe") and any(set(lane["scheduled"]) - {src} for lane in lanes):
            first = [lane for lane in ready if lane["scheduled"][src]["page"] == 1] or ready
            keep = first[(turn - 1) % len(first)]
            for lane in ready:
                lane.get("spares", {}).pop(src, None)
                if lane is keep:
                    lane["scheduled"][src].update(probe_only=True, strategy="原页恢复试探")
                else:
                    lane["scheduled"].pop(src)
            continue
        for lane in ready:
            primary = lane["scheduled"][src]
            spare = lane.get("spares", {}).get(src)
            if "重复" in route["risks"] or "无效链接" in route["risks"]:
                for query in (primary, spare):
                    if query:
                        query["selective"] = True
            if spare and route.get("target") and (lane["loop"] + turn) % 3 == 0:
                spare.update(target=route["target"], strategy="定向试搜·" + route["target"])


def summary(feedback):
    if not feedback:
        return ""
    notes = ["近%d轮入选 " % len(feedback["gains"])
             + " → ".join(map(str, feedback["gains"])) + " " + feedback["unit"]]
    if feedback["slower"]:
        notes.append("增量放缓，更新低产方向")
    for src, route in feedback["routes"].items():
        changes = list(route["risks"])
        if route.get("probe"):
            changes.append("少量试探")
        elif route.get("target"):
            changes.append("试搜" + route["target"])
        if route["renew"] and not route.get("probe"):
            changes.append("换词%d路" % len(route["renew"]))
        if changes:
            notes.append(src + " " + "、".join(changes))
    return " · ".join(notes)
