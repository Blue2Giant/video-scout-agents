"""Committed candidate counts, attributed to the original search, not the reviewer."""

STAGES = ("raw", "valid", "fresh", "checked", "page", "initial",
          "frames", "distinct", "visual", "accepted")


def public(rows):
    """Allow only complete numeric counters from a checkpoint or replay."""
    if not isinstance(rows, dict):
        return {}
    return {key: {stage: row[stage] for stage in STAGES}
            for key, row in rows.items()
            if key in {str(i) for i in range(11)} and isinstance(row, dict)
            and all(type(row.get(stage)) is int and row[stage] >= 0 for stage in STAGES)}


class Funnel:
    """One absolute row per originating Loop. Row 0 represents earlier jobs' stock."""
    def __init__(self, vision, queries=(), records=()):
        self.strict = vision == "strict"
        self.origins = {}
        self.rows = {}
        for q in queries:
            self.search(q["id"], q["loop"], q["rows"], q["valid"], q["fresh"])
        for row in records:
            self.submit(row)

    def search(self, probe, loop, raw, valid, fresh):
        key = str(loop)
        self.origins[probe] = key
        totals = self.rows.setdefault(key, dict.fromkeys(STAGES, 0))
        totals["raw"] += raw
        totals["valid"] += valid
        totals["fresh"] += fresh
        return {key: totals.copy()}

    def submit(self, row):
        key = self.origins.get(row.get("probe"), "0")
        totals = self.rows.setdefault(key, dict.fromkeys(STAGES, 0))
        totals["checked"] += 1
        accepted = row["status"] == "入选"
        advanced = row.get("initial") == "yes" or (self.strict and row.get("initial") == "unsure")
        # Older jobs predate page_passed. Failed title/duration checks can
        # already have a duration, so seconds alone cannot establish a pass.
        page = row.get("page_passed", "preview_available" in row or "initial" in row
                       or row.get("model_pending") or row["status"] in
                       ("时长不符", "主题不符", "原页通过", "入选", "视觉待核验")
                       or ("proof" in row and row["status"] != "待核验"))
        totals["page"] += int(bool(page))
        totals["initial"] += int(advanced)
        if self.strict:
            frames = row.get("samples") or []
            # Every early exit for a close match records duplicate_of.
            # An ID collision at final commit can still follow a visual pass.
            distinct = bool(frames) and "neighbors" in row and "duplicate_of" not in row
            passed = accepted or (row.get("verdict") == "yes" and row["status"] != "视觉待核验"
                                  and len(row.get("hits") or []) * 2 > len(frames))
            totals["frames"] += int(bool(frames))
            totals["distinct"] += int(distinct)
            totals["visual"] += int(passed)
        totals["accepted"] += int(accepted)
        return {key: totals.copy()}
