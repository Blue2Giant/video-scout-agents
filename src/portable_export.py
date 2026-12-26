"""Portable six-sheet workbook, with cached formula results for non-Excel readers."""
from datetime import datetime
from functools import lru_cache
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import NamedTuple


ROLES = {"planner": "检索规划", "reviewer": "元数据初审", "auditor": "画面复审", "arbitrator": "重复仲裁"}
STATUS = {"done": "已回执", "reserved": "预留待核", "invalid": "响应异常"}
DATE = "yyyy-mm-dd hh:mm:ss"
CURRENCY = '"$"0.00000000'
INTEGER = "#,##0"
PERCENT = "0.0%"
STREAM_ROWS = 5_000
MAX_DATA_ROWS = 1_048_576 - 1  # Leave room for the header.


def should_stream(report):
    """Use the largest actual table, not the requested number of matches."""
    sizes = {
        "入选视频": len(report["selected"]),
        "核验记录": len(report["records"]),
        "渠道记录": len(report["channels"]),
        "规划记忆": len(report.get("plans", [])),
        "模型用量": len(report.get("usage", {}).get("calls", [])),
    }
    for name, count in sizes.items():
        if count > MAX_DATA_ROWS:
            raise ValueError(f"《{name}》有 {count:,} 条记录，超过 Excel 含表头时的数据上限 "
                             f"{MAX_DATA_ROWS:,} 条。报告、数据库及原 Excel 文件均保留。")
    return max(sizes.values()) >= STREAM_ROWS


def should_stream_file(folder):
    with (Path(folder) / "report.json").open(encoding="utf-8") as stream:
        return should_stream(json.load(stream))


class Formula(NamedTuple):
    text: str
    value: object
    style: str = ""
    number: str | None = None


def _ratio(row, i, column, key):
    value = row[key]/row["valid"] if row.get("valid") else "n.a."
    return Formula(f'=IF(H{i}=0,"n.a.",{column}{i}/H{i})', value, number=PERCENT)


def _date(s):
    return datetime.fromisoformat(s).replace(tzinfo=None) if s else None


def _times(points):
    return "  ".join(f"{t//3600:02}:{t//60%60:02}:{t%60:02}" for t in map(int, points or ()))


def _jump(r):
    if r.get("hits") and r.get("platform") in ("YouTube", "B站"):
        separator = "&" if "?" in r["url"] else "?"
        suffix = "s" if r["platform"] == "YouTube" else ""
        return f'{r["url"]}{separator}t={int(r["hits"][0])}{suffix}'


def _width(x):
    return sum(2 if ord(ch) > 255 else 1 for ch in str(x or ""))


def _text(value):
    return re.sub(r"[\x00-\x08\x0b-\x0c\x0e-\x1f]", "", value)


def _populate(wb, report):
    cfg = report["config"]
    plan = report.get("provider") == "codex-enterprise"
    records, channels = report["records"], report["channels"]
    by_id = {r["n"]: r for r in records}
    selected = [by_id[n] for n in report["selected"]]
    plans = report.get("plans", [])
    usage = report.get("usage", {})
    calls = usage.get("calls", [])
    s, v, a, c, p, u = (wb.add_worksheet(name) for name in
                       ("达标概览", "入选视频", "核验记录", "渠道记录", "规划记忆", "模型用量"))

    @lru_cache(None)
    def fmt(kind="", odd=False, number=None):
        style = dict(font_name="Helvetica Neue", font_size=10, font_color="#163754", valign="vcenter",
                     text_wrap=True, bg_color="#EFF6F8" if odd else "#FFFFFF")
        if number:
            style["num_format"] = number
        if kind == "head":
            style.update(bold=True, font_color="#FFFFFF", bg_color="#17546A", align="center")
        if kind == "band":
            style.update(bold=True, bg_color="#D9EBED")
        if kind == "title":
            style.update(font_size=16, bold=True, bottom=1, bottom_color="#70A8B8")
        if kind == "link":
            style.update(font_color="#0068BB", underline=True)
        return wb.add_format(style)

    highlight = wb.add_format({"bg_color": "#FFF1CC", "font_color": "#83430B"})

    def rows(ws, headers, widths, data, numbers=None):
        heads = headers.split("|")
        assert len(heads) == len(widths)
        ws.freeze_panes(1, 0)
        ws.hide_gridlines(2)
        ws.set_row(0, 28)
        ws.write_row(0, 0, heads, fmt("head"))
        for col, width in enumerate(widths):
            ws.set_column(col, col, width)
        last = 0
        for last, row in enumerate(data, 1):
            assert len(heads) == len(row)
            height = 36
            for col, value in enumerate(row):
                f = fmt("", last % 2 == 0, (numbers or {}).get(col))
                # constant_memory flushes previous rows. Emit formulas and their
                # cached answers before advancing to the next row.
                if isinstance(value, Formula):
                    ws.write_formula(last, col, value.text, fmt(value.style, last % 2 == 0, value.number),
                                     value.value)
                elif isinstance(value, str):
                    # Untrusted titles and page text must remain literal strings, including {=...}.
                    ws.write_string(last, col, _text(value), f)
                    lines = math.ceil(_width(value) / max(5, widths[col] * .87 - 2))
                    height = max(height, min(390, 10 + lines * 16))
                else:
                    ws.write(last, col, value, f)
            ws.set_row(last, height)
        if last:
            ws.autofilter(0, 0, last, len(heads) - 1)

    rows(v, "序号|原视频标题|平台|时长（秒）|时分秒|直达链接|发布者|主题判断依据|核验方式|原页 URL|检索工具|命中词|详情核验时间|证据编号|画面判断依据|预览来源|命中帧|抽样帧|命中时间点（约）|首个命中位置|定位 URL",
         [10,43,17,16,16,17,26,50,33,60,20,37,29,16,48,22,14,14,44,22,65],
         ([k, r["title"], r["platform"], r["seconds"],
           Formula(f"=D{k+1}/86400", r["seconds"]/86400, number="[h]:mm:ss"),
           Formula(f'=HYPERLINK(J{k+1},"查看原页")', "查看原页", "link"), r.get("author") or "未列明",
           r.get("reason"), r.get("proof"), r["url"], r.get("source"), r.get("query"), _date(r.get("checked")),
           r["n"], r.get("visual"), r.get("timeline"), len(r.get("hits") or []), len(r.get("samples") or []),
           _times(r.get("hits")), Formula(f'=HYPERLINK(U{k+1},"查看命中位置")', "查看命中位置", "link")
           if (jump := _jump(r)) else None, jump] for k, r in enumerate(selected, 1)), {3: INTEGER, 12: DATE})

    rows(a, "编号|结果|平台|原页或搜索标题|时长（秒）|HTTP|判断依据或异常|检索工具|搜索词|规范链接|页面标识|核验时间|轮次|画面结论或未通过原因|抽样时间点（约）|命中时间点（约）|疑似重复对象|近邻数|仲裁依据|Loop",
         [11,17,16,46,16,12,48,19,36,62,36,29,12,48,45,45,36,14,44,11],
         ([r["n"], r["status"], r.get("platform"), r.get("title") or r.get("hint"), r.get("seconds"),
           r.get("http"), r.get("reason"), r.get("source"), r.get("query"), r.get("url"), r.get("uid"),
           _date(r.get("checked")), r.get("round"), r.get("visual"), _times(r.get("samples")), _times(r.get("hits")),
           r.get("duplicate_of"), len(r.get("neighbors") or []),
           "。".join(x["why"] for x in r.get("arbitration") or []), r.get("loop")] for r in records), {11: DATE})
    if records:
        a.conditional_format(f"B2:B{len(records)+1}", {"type": "formula", "criteria": '=B2="待核验"', "format": highlight})

    historical = {(plan["round"], src): query.get("strategy") for plan in plans
                  for src, query in (plan.get("scheduled") or {}).items() if isinstance(query, dict)}
    rows(c, "轮次|检索工具|实际搜索词|返回条数|渠道状态|页码|方向|有效候选|首次发现|新增率|核验数|入选数|有效产出率|入选秒数|策略|Loop",
         [11,20,48,16,36,12,26,16,16,15,14,14,20,16,19,11],
         ([x["round"], x["source"], x.get("q"), x.get("rows"), x.get("note"), x.get("page"), x.get("facet"),
           x.get("valid"), x.get("fresh"), _ratio(x,i,"I","fresh"), x.get("checked"), x.get("won"),
           _ratio(x,i,"L","won"), x.get("seconds"),
           x.get("strategy") or historical.get((x["round"], x["source"])), x.get("loop")]
          for i, x in enumerate(channels, 2)))

    rows(p, "轮次|规划依据|轮前待核验|摘要字符数|本轮核验|累计入选|累计整片秒数|缺少条数|缺少秒数",
         [12,70,18,19,16,16,20,16,16],
         ([x["round"], x.get("focus"), x.get("backlog"), x.get("context_chars"), x.get("checked"),
           *((x.get("progress") or {}).get(k) for k in ("count", "seconds", "missing", "short_seconds"))] for x in plans))
    cost_title = "用量来源" if plan else "估算费用 (USD)"
    rows(u, f"轮次|环节|状态|输入 Token|输出 Token|合计 Token|缓存命中|缓存写入|图片数|{cost_title}|Loop",
         [12,20,19,19,19,20,18,18,14,24,11],
         ([x["round"], ROLES[x["role"]], STATUS[x["status"]], x["input"], x["output"],
           Formula(f"=D{i}+E{i}", x["input"]+x["output"], number=INTEGER), x["cached"],
           x["write"], x["images"], "Codex 企业额度" if plan else x["usd"], x.get("loop")]
          for i, x in enumerate(calls, 2)), {} if plan else {9: CURRENCY})

    s.hide_gridlines(2)
    s.set_default_row(23)
    for col, width in enumerate([3,30,26,19,19,23]):
        s.set_column(col, col, width)
    s.set_row(1, 38)
    s.merge_range("B2:F2", "视频主题寻源", fmt("title"))
    s.write("B3", "达标概览", fmt())
    s.write("B5", "检索主题", fmt())
    s.merge_range("C5:F5", "", fmt())
    s.write_string("C5", _text(cfg["topic"]), fmt())
    s.set_row(4, max(23, math.ceil(_width(cfg["topic"])/76) * 20))
    s.write("B6", "核验完成时间", fmt())
    s.write("C6", _date(report["completed"]), fmt(number=DATE))
    s.write_row("B8", ["目标指标", "要求", "入选合计", "仍缺", "结果"], fmt("head"))
    end = max(2, len(selected) + 1)
    for i, label, key, op, actual in ((9, "视频条数", "count", "COUNT", len(selected)),
                                      (10, "累计整片时长（秒）", "total_seconds", "SUM", sum(r["seconds"] for r in selected))):
        target = cfg[key]
        missing = max(0, target - actual)
        f = fmt(number=INTEGER)
        s.write(f"B{i}", label, fmt())
        s.write(f"C{i}", target, f)
        s.write_formula(f"D{i}", f"={op}('入选视频'!D2:D{end})", f, actual)
        s.write_formula(f"E{i}", f"=MAX(C{i}-D{i},0)", f, missing)
        s.write_formula(f"F{i}", f'=IF(C{i}=0,"未设要求",IF(E{i}>0,"有缺口","已达到"))', fmt(),
                        "未设要求" if target == 0 else ("有缺口" if missing else "已达到"))
    s.conditional_format("F9:F10", {"type": "formula", "criteria": '=F9="有缺口"', "format": highlight})
    s.write("B11", "单条时长要求", fmt())
    upper = f'{cfg["max_seconds"]} 秒' if cfg["max_seconds"] else "不限"
    s.merge_range("C11:F11", f'{cfg["min_seconds"]} 秒至{upper}', fmt())
    s.write("B12", "停止原因", fmt())
    s.merge_range("C12:F12", "", fmt())
    s.write_string("C12", _text(report["stop"]), fmt())
    s.set_row(11, max(23, math.ceil(_width(report["stop"])/76) * 20))
    s.merge_range("B14:F14", "寻源过程", fmt("band"))
    s.write_row("B15", ["原始候选条次", "重复条次", "站点未覆盖", "尝试核验", "检索轮数"], fmt("head"))
    s.write_formula("B16", f"=SUM('渠道记录'!D2:D{max(2,len(channels)+1)})", fmt(), sum(x["rows"] for x in channels))
    s.write("C16", report["stats"].get("duplicates", 0), fmt())
    s.write("D16", report["stats"].get("unsupported", 0), fmt())
    s.write_formula("E16", f"=COUNT('核验记录'!A2:A{max(2,len(records)+1)})", fmt(), len(records))
    s.write("F16", report["rounds"], fmt())
    s.merge_range("B18:F18", "如何理解结果", fmt("band"))
    notes = ["点击入选视频表中的“查看原页”可核查原视频。时长按整片统计。",
             "复审仅抽查公开时间轴预览，时间点为近似值。" if cfg.get("vision") == "strict" else "本次仅按元数据筛选，未检查视频画面。",
             "缺口仅表示本次检索未达到目标，无法据此估算全网总量。",
             "渠道记录列出查询和引擎故障。Loop 0 表示全局任务。",
             f'模型  {report["provider"]} / {report["model"]}']
    for i, msg in enumerate(notes, 19):
        s.merge_range(f"B{i}:F{i}", msg, fmt())
    s.merge_range("B25:F25", "模型消耗与预算", fmt("band"))
    s.write_row("B26", ["环节", "Token", "用量占比"] + ([] if plan else ["费用 (USD)", "费用占比"]), fmt("head"))
    last = max(2, len(calls) + 1)
    columns = (("C","D","F","tokens",INTEGER,"token_budget"), ("E","F","J","usd",CURRENCY,"budget_usd"))
    if plan:columns = columns[:1]
    totals = dict(tokens=0, usd=0.)
    by_role = {role: totals.copy() for role in ROLES}
    for x in calls:
        for key in totals:
            totals[key] += x[key]
            by_role[x["role"]][key] += x[key]
    for i, (role, label) in enumerate(ROLES.items(), 27):
        s.write(f"B{i}", label, fmt())
        for target, share, col, key, unit, budget in columns:
            part, total = by_role[role][key], totals[key]
            s.write_formula(f"{target}{i}", f"=SUMIF('模型用量'!$B$2:$B${last},$B{i},'模型用量'!${col}$2:${col}${last})",
                            fmt(number=unit), part)
            s.write_formula(f"{share}{i}", f'=IF({target}$31=0,"n.a.",{target}{i}/{target}$31)',
                            fmt(number=PERCENT), part/total if total else "n.a.")
    s.write("B31", "合计（含待核预留）", fmt("band"))
    for target, share, col, key, unit, budget in columns:
        s.write_formula(f"{target}31", f"=SUM({target}27:{target}30)", fmt("band", number=unit), totals[key])
        s.write_blank(f"{share}31", None, fmt("band"))
    s.write("B32", "本地 Token 目标" if plan else "任务上限", fmt())
    for target, share, col, key, unit, budget in columns:
        s.write(f"{target}32", "本地不限" if cfg.get("uncapped") else cfg.get(budget), fmt(number=unit))
    rates = usage.get("rates", {})
    pricing = "、".join(f"{label} {rates[k]:g}" for k, label in
                       (("input","输入"),("cached","命中"),("write","写入"),("output","输出")) if k in rates)
    note = ("Codex 使用企业工作区额度。在途请求可能超过本地目标，实际用量以企业账单为准。" if plan else
            "每百万 Token 单价（美元）  " + (pricing or "见任务配置") + "。最终费用以网关账单为准。")
    s.merge_range("B34:F34", note, fmt())
    s.merge_range("B35:F35", "新增率按首次发现量除以有效候选计算。有效产出率按入选量除以有效候选计算。", fmt())
    s.merge_range("B36:F36", "核验量包括该轮复用的历史库存。渠道记录仅展示本次实际发出的查询。", fmt())


def export(folder: Path, report=None):
    folder = Path(folder)
    if report is None:
        with (folder / "report.json").open(encoding="utf-8") as stream:
            report = json.load(stream)
    large = should_stream(report)
    from xlsxwriter import Workbook
    with TemporaryDirectory(dir=folder) as staging:
        path = Path(staging) / "视频寻源.xlsx"
        with Workbook(path, {"strings_to_formulas": False, "strings_to_urls": False, "tmpdir": staging,
                             "constant_memory": large, "use_zip64": large}) as wb:
            _populate(wb, report)
        path.replace(folder / path.name)
