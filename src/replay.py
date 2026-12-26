"""Synthetic inputs for the offline dashboard demo. No clients or API keys."""
from datetime import datetime
import math
import os
import threading
import time
from types import SimpleNamespace

import numpy as np
from PIL import Image

from memory import KEYS, encode
from meter import PRICES


# The first wave contains only announcements. The second has one eligible
# synthetic item per loop, plus a mirrored URL to exercise canonical ID dedup.
_BROAD = (
    ("游泳比赛", "swimming competition"), ("游泳教学", "swim lessons"),
    ("泳池训练", "pool training"), ("游泳公开赛", "swim open"),
    ("游泳技巧", "swimming techniques"), ("游泳锦标赛", "swim championships"),
    ("游泳备战", "swimmer preparation"), ("游泳动作解析", "stroke analysis"),
)
_FOCUSED = (
    ("蛙泳", "breaststroke"), ("蝶泳", "butterfly swimming"),
    ("仰泳", "backstroke"), ("自由泳", "freestyle swimming"),
    ("个人混合泳", "individual medley"), ("混合泳接力", "medley relay"),
    ("公开水域游泳", "open water swimming"), ("短池竞速", "short course sprint"),
)


def _plan(stage, loops):
    rows = []
    for i, (zh, en) in enumerate((_BROAD, _FOCUSED)[stage][:loops]):
        alt_zh, alt_en = _FOCUSED[i] if stage == 0 else (zh + " 决赛", en + " final")
        rows.append(dict(focus=zh, zh=zh, en=en, web=zh + " 现场",
                         alt_zh=alt_zh, alt_en=alt_en, alt_web=alt_zh + " 实录",
                         facet_zh=zh, facet_en=zh, facet_web=zh))
    return dict(branches=rows)


def demo(cfg):
    """Prepare two waves of isolated in-memory fixtures for scout.execute."""
    loops = cfg.get("loops", 3)
    speed = float(os.getenv("SCOUT_DEMO_SPEED", "1"))
    if not math.isfinite(speed) or speed < 0:
        raise ValueError("SCOUT_DEMO_SPEED 需为非负有限数，0 表示跳过等待")
    if not 1 <= loops <= len(_BROAD):
        raise ValueError("演示支持 1 至 8 个 Loop")
    # The two review slots are shared. Shorten artificial waits on larger
    # waves so that the complete demonstration stays around twenty seconds.
    speed *= max(1, (loops + 3) / 7)
    cfg.update(demo=True, topic="游泳", scope="离线演示，仅使用合成数据", loops=loops,
               fresh=True, resume=None, retry_unknown=False, vision="strict",
               must=[], exclude=[], platforms=[], channels=["Agent Reach","SearXNG"], rounds=2,
               count=loops, total_seconds=0, min_seconds=0, max_seconds=0,
               max_checks=4*loops, checks_per_round=2*loops, expand_each_round=False,
               min_novelty=.2, patience=2, token_budget=150000, budget_usd=.5,
               model="synthetic", provider="offline-demo", gateway="", rates=dict(PRICES))

    def delay(seconds):
        if speed:
            time.sleep(seconds / speed)

    class DemoTeam:
        def __init__(self, log):
            self.slots = threading.BoundedSemaphore(3)

        def decide(self, name, payload, images=()):
            with self.slots:
                key = self.meter.key(name, payload)
                cached = self.meter.cached(key)
                if cached is not None:
                    return cached
                request = encode(payload)
                limit = self.meter.reserve(key, name, request, len(images))
                if name == "planner":
                    delay(1.8)
                    adaptive = payload.get("memory", {}).get("adaptive", {})
                    answer = _plan(int(adaptive.get("action") == "expand"), loops)
                elif name == "reviewer":
                    delay(1.1)
                    answer = dict(results=[dict(n=r["n"],
                        verdict="yes" if r["description"] == "模拟比赛" else "no",
                        why="离线演示 · " + r["description"]) for r in payload["rows"]])
                elif name == "auditor":
                    delay(1.4)
                    answer = dict(verdict="yes", hits=list(range(1, payload["cells"]+1)),
                                  why="预设演示结果，样本为离线噪声")
                else:
                    raise RuntimeError("演示样本不应触发重复仲裁")
                # Exercise the same ledger and reservation limits with explicit
                # simulated counters. No bill or model request is generated.
                usage = SimpleNamespace(input_tokens=190 + len(request.encode())//3 + 128*len(images),
                                        output_tokens=min(limit, 10 + len(encode(answer).encode())//3))
                self.meter.receipt(key, name, usage, answer)
                return answer

    lookup = {row[k]: (stage, i, row["focus"])
              for stage in (0, 1)
              for i, row in enumerate(_plan(stage, loops)["branches"])
              for k in KEYS.values()}

    def fetch(plan, page, limit, channels=("Agent Reach","SearXNG")):
        rows, notes = [], []
        for source in channels:
            query = plan[KEYS[source]]
            stage, i, facet = lookup[query]
            delay((2.1 if source=="Agent Reach" else 1.6)/loops)
            base=2*(stage*len(_BROAD) + i)
            for serial in ([base+1] if source=="Agent Reach" else [base,base+1]):
                url=(f"https://youtu.be/DEMO_{serial:06d}" if source=="Agent Reach"
                     else f"https://www.youtube.com/watch?v=DEMO_{serial:06d}")
                rows.append(dict(url=url, source=source, query=query, engine="offline-demo",
                                 hint=f"离线演示 · {facet} · {serial:02d}", demo_id=serial))
            notes.append(dict(source=source, q=query, rows=1 if source=="Agent Reach" else 2, note="成功"))
        return rows, notes

    def verify(item):
        delay(.65)
        n = item["demo_id"]
        eligible = n >= 2*len(_BROAD) and n % 2
        # Durations differ by more than the visual index's 3% tolerance.
        return dict(item, checked=datetime.now().astimezone().isoformat(timespec="seconds"),
                    status="原页通过", seconds=int(80 * 1.07**n), title=item["hint"],
                    description="模拟比赛" if eligible else "模拟赛程公告",
                    author="离线演示", reason="合成样本")

    def sampler(row):
        delay(.8)
        rng = np.random.default_rng(17000 + row["demo_id"])
        frames = [(int(t*row["seconds"]), Image.fromarray(
            rng.integers(0, 256, (96, 160, 3), dtype=np.uint8))) for t in (.1, .35, .65, .9)]
        return frames, "演示用随机噪声"

    return dict(team_factory=DemoTeam, fetch=fetch, verify=verify, sampler=sampler)
