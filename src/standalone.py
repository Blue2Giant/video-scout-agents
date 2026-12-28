"""Export public dashboard snapshots to a self-contained, network-free replay."""
import json
from pathlib import Path
import funnel


_TEMPLATE = Path(__file__).resolve().parents[1] / "static" / "dashboard.html"
_DATA = '<script type="application/json" id="recording">'
_POLICY = ('<meta http-equiv="Content-Security-Policy" '
           'content="default-src \'none\'; connect-src \'none\'; script-src \'unsafe-inline\'; '
           'style-src \'unsafe-inline\'; base-uri \'none\'; form-action \'none\'">')


def _fields(mapping, fields):
    return {k: mapping[k] for k in fields.split() if k in mapping and
            isinstance(mapping[k], (str, int, float, bool))}


def public_stage_workers(queue):
    """Worker counts are scheduler measurements. Candidate and Loop counts are unrelated."""
    stages = queue.get("stage_workers")
    public = {}
    if isinstance(stages, dict):
        for name in ("link", "review", "visual"):
            item = stages.get(name)
            if not isinstance(item, dict):
                continue
            active, limit = item.get("active"), item.get("limit")
            if type(active) is int and type(limit) is int and 0 <= active <= limit:
                public[name] = dict(active=active, limit=limit)
    return public


def _public(frame):
    # Never serialize the source job config, model responses, or credentials.
    data = _fields(frame, "topic model provider job status stop round rounds elapsed vision retries last_retry isolated last_error adjustment")
    data["mode"] = "replay"
    if frame.get("mode") == "demo":
        data["provider"] = "offline-demo"
    data["goal"] = _fields(frame.get("goal", {}), "count total_seconds")
    if "funnel" in frame:
        data["funnel"] = funnel.public(frame["funnel"])
    data["progress"] = _fields(frame.get("progress", {}),
        "count seconds checked pending inflight duplicates resumed restoring previous_count previous_seconds added_count added_seconds")
    data["recent_win"] = _fields(frame.get("recent_win", {}), "n loop time platform seconds")
    limits = frame.get("limits", {})
    data["limits"] = _fields(limits, "min_seconds max_seconds max_checks max_per_author regulated")
    data["limits"]["platforms"] = [p for p in limits.get("platforms", []) if isinstance(p, str)]
    queue = frame.get("queue", {})
    data["queue"] = _fields(queue, "reserved known seconds facets high low reason remaining_checks active_checks")
    workers = public_stage_workers(queue)
    if workers and frame.get("status") == "running" and data.get("provider") != "offline-demo":
        data["queue"]["stage_workers"] = workers
    data["queue"]["platforms"] = {k: v for k, v in queue.get("platforms", {}).items()
                                    if isinstance(k, str) and isinstance(v, int)}
    data["diversity"] = _fields(frame.get("diversity", {}), "authors facets platforms")
    data["history"] = _fields(frame.get("history", {}), "status sources rows indexed duplicates hidden retrieval gate retained works aliases work_rows")
    data["queries"] = [_fields(q, "round loop source q page strategy status raw fresh duplicates history checked won seconds")
                       for q in frame.get("queries", [])[-60:]]
    data["query_count"] = frame.get("query_count", len(data["queries"]))
    data["planner"] = _fields(frame.get("planner", {}), "status focus action reason chars")
    data["loops"] = [dict(_fields(lane, "loop focus stage detail raw fresh checked won inflight running seconds added_seconds link_active review_active visual_active"),
                          searching=[s for s in lane.get("searching", []) if isinstance(s, str)],
                          queries=[q for q in lane.get("queries", []) if isinstance(q, str)])
                     for lane in frame.get("loops", [])]
    data["tools"] = [_fields(tool, "name active limit waiting loop q page busy_seconds busy_ratio idle_reason")
                     for tool in frame.get("tools", [])]
    usage = frame.get("usage", {})
    data["usage"] = _fields(usage, "tokens usd reserved reserved_tokens reserved_usd token_budget budget_usd uncapped")
    data["usage"]["roles"] = [_fields(r, "role calls input output cached write tokens usd")
                             for r in usage.get("roles", [])]
    if "lanes" in usage:
        data["usage"]["lanes"] = [_fields(r, "loop tokens usd reserved_tokens reserved_usd reserved calls")
                                 for r in usage["lanes"]]
    data["events"] = [_fields(e, "time loop text") for e in frame.get("events", [])[-30:]]
    return data


def build(frames, output, points=None):
    """Write a local 40-second HTML replay. Input is in event order, elapsed in seconds."""
    data = [_public(frame) for frame in frames]
    if not data:
        raise ValueError("离线回放至少需要一个状态快照")
    # Escape HTML parser delimiters even inside an application/json script.
    serialized = json.dumps(data, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    serialized = serialized.translate({60: r"\u003c", 62: r"\u003e", 38: r"\u0026"})
    template = _TEMPLATE.read_text(encoding="utf-8")
    start = template.index("// BEGIN LIVE POLLING")
    end = template.index("// END LIVE POLLING", start) + len("// END LIVE POLLING")
    page = template[:start] + template[end:]
    if _DATA + "</script>" not in page or "<!-- replay-policy -->" not in page:
        raise RuntimeError("回放页面模板缺少数据或安全策略占位符")
    page = page.replace("<!-- replay-policy -->", _POLICY, 1)
    page = page.replace("<title>Video Scout · 视频寻源", "<title>Video Scout · 离线回放", 1)
    page = page.replace(' href="/result.xlsx"', "", 1)
    page = page.replace(_DATA, _DATA + serialized, 1)
    # Keep closed rounds once for the entire recording, outside individual frames.
    history = '<script type="application/json" id="growthData">'
    page = page.replace(history, history + json.dumps(funnel.public_points(points), separators=(",", ":")), 1)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(page, encoding="utf-8")
    return output
