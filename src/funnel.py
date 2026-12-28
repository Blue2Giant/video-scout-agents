"""Committed candidate counts, attributed to the original search, not the reviewer."""
from contextlib import closing
from functools import lru_cache
import json
import sqlite3
from threading import Lock

STAGES = ("raw", "valid", "fresh", "checked", "page", "initial",
          "frames", "distinct", "visual", "accepted")
LANES = frozenset(str(i) for i in range(11))


def public(rows):
    """Allow only complete numeric counters from a checkpoint or replay."""
    if not isinstance(rows, dict):
        return {}
    return {key: {stage: row[stage] for stage in STAGES}
            for key, row in rows.items()
            if key in LANES and isinstance(row, dict)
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


def public_points(points):
    """Compact per-lane snapshots in STAGES order. No raw search or video fields."""
    if not isinstance(points, list):
        return []
    return [{key: list(values) for key, values in point.items()
             if key in LANES and isinstance(values, (tuple, list)) and len(values) == len(STAGES)
             and all(type(n) is int and n >= 0 for n in values)}
            for point in points if isinstance(point, dict)]


class _History:
    """Cache only closed rounds. The live funnel supplies the mutable last point."""
    def __init__(self):
        self.lock = Lock()
        self.points = []
        self.last_probe = self.last_n = 0
        self.origins = {}

    def read(self, path, job, vision, through):
        with self.lock:
            if through > len(self.points):
                wal = path.with_name(path.name + "-wal")
                opts = "?mode=ro" if wal.is_file() and wal.stat().st_size else "?mode=ro&immutable=1"
                with closing(sqlite3.connect(path.as_uri() + opts, uri=True, timeout=2)) as db:
                    db.execute("BEGIN")
                    self._extend(db, job, vision, through)
            return self.points[:through]

    def _extend(self, db, job, vision, through):
        # A later wave cannot start until all work in the preceding one has
        # settled. Probe IDs and candidate numbers increase across waves.
        probes = iter(db.execute("""SELECT id,turn,lane,raw,valid,fresh FROM probes
            WHERE job=? AND id>? AND turn<=? ORDER BY id""", (job, self.last_probe, through)))
        records = (json.loads(blob) for blob, in db.execute(
            "SELECT data FROM results WHERE job=? AND n>? ORDER BY n", (job, self.last_n)))
        probe, row = next(probes, None), next(records, None)
        totals = Funnel(vision)
        totals.origins = self.origins
        if self.points:
            totals.rows = {k: dict(zip(STAGES, v)) for k, v in self.points[-1].items()}
        for turn in range(len(self.points) + 1, through + 1):
            last_probe, last_n = self.last_probe, self.last_n
            while probe and probe[1] == turn:
                last_probe, _, lane, raw, valid, fresh = probe
                totals.search(last_probe, lane, raw, valid, fresh)
                probe = next(probes, None)
            while row and row["round"] == turn:
                # Attribute reviews to the round of processing, even when
                # this candidate was discovered by another Loop much earlier.
                last_n = row["n"]
                totals.submit(row)
                row = next(records, None)
            self.points.append({key: tuple(values[k] for k in STAGES)
                                for key, values in totals.rows.items() if key in LANES})
            self.last_probe, self.last_n = last_probe, last_n


@lru_cache(maxsize=8)
def _history(path, inode, job, vision):
    return _History()


def growth(folder, vision, current):
    """Return one point per prior round, shared by Studio, CLI and offline replay."""
    path = (folder.parent / "memory.sqlite3").resolve()
    if type(current) is not int or not 1 < current <= 1_000_000:
        return []
    try:
        cache = _history(path, path.stat().st_ino, folder.name, vision)
        return cache.read(path, folder.name, vision, current - 1)
    except (sqlite3.Error, OSError, KeyError, ValueError, TypeError):
        return []  # A legacy archive can still show its last measured totals.
