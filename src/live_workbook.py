"""Publish an atomic, read-only snapshot of a running job's accepted videos."""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory, TemporaryFile
from zipfile import ZipFile

from portable_export import MAX_DATA_ROWS, _jump, _times
from verify import identity
from xlsx_check import NS, _rows, _read


FILENAME = "阶段结果.xlsx"
HEADERS = ("序号|原视频标题|平台|时长（秒）|时分秒|直达链接|发布者|主题判断依据|核验方式|原页 URL|"
           "检索工具|命中词|详情核验时间|证据编号|画面判断依据|预览来源|命中帧|抽样帧|"
           "命中时间点（约）|首个命中位置|定位 URL").split("|")
WIDTHS = (10, 46, 14, 16, 16, 16, 25, 48, 30, 56, 19, 36, 31, 14, 46, 22, 12, 12, 44, 20, 61)
BAD_XML = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _capture(path, job, stream):
    # A WAL reader sees one committed point in time. Release that snapshot
    # before spending time on workbook formatting, compression and validation.
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=3)) as db:
        db.execute("BEGIN")
        checked, = db.execute("SELECT count(*) FROM results WHERE job=?", (job,)).fetchone()
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        usage = {False: (0, 0.), True: (0, 0.)}
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='calls'").fetchone():
            for held, tokens, usd in db.execute("""
                    SELECT status='reserved', sum(i+o), sum(usd)
                    FROM calls WHERE job=? GROUP BY status='reserved'""", (job,)):
                usage[bool(held)] = (tokens or 0, round(usd or 0., 10))
        # json_set compacts pretty-printed legacy JSON to a single line and
        # uses the database's primary key for the displayed evidence number.
        selected = db.execute("""SELECT json_set(data,'$.n',n) FROM results
            WHERE job=? AND json_extract(data,'$.status')='入选' ORDER BY n""", (job,))
        count = 0
        while batch := selected.fetchmany(256):
            count += len(batch)
            if count > MAX_DATA_ROWS:
                raise ValueError(f"阶段结果超过单表 {MAX_DATA_ROWS:,} 条数据上限")
            for data, in batch:
                stream.write(data+"\n")
    stream.seek(0)
    return checked, stamp, usage


def _literal(sheet, row, col, value, style):
    if value is not None:
        # Never pass untrusted page fields through write(), including {=...}.
        text = BAD_XML.sub("", str(value))[:32767]
        if len(text) > 16383:
            text = text.encode("utf-16-le")[:65534].decode("utf-16-le", "ignore")
        sheet.write_string(row, col, text, style)


def _points(values, duration):
    if not isinstance(values, list):
        return []
    return [t for t in values[:1024] if type(t) is int and 0 <= t < duration]


def _videos(book, sheet, stream, header):
    sheet.hide_gridlines(2)
    sheet.freeze_panes(1, 2)
    sheet.set_default_row(40)
    sheet.set_row(0, 28)
    sheet.write_row(0, 0, HEADERS, header)
    for col, width in enumerate(WIDTHS):
        sheet.set_column(col, col, width)
    styles = []
    for shade in ("#EDF6F6", "#FFFFFF"):
        base = dict(font_color="#183C4A", bg_color=shade, valign="vcenter", text_wrap=True)
        styles.append((book.add_format(base), book.add_format(dict(base, num_format="[h]:mm:ss")),
                       book.add_format(dict(base, font_color="#005FA8", underline=True))))
    seconds = count = 0
    for count, line in enumerate(stream, 1):
        row = json.loads(line)
        ref = identity(row.get("url")) if isinstance(row.get("url"), str) else None
        duration = row.get("seconds")
        if not ref or len(ref[2]) > 255 or type(duration) is not int or not 0 < duration <= 2147483647:
            raise ValueError(f"入选记录 {row['n']} 缺少可核对的原页或有效时长")
        platform, _, url = ref
        seconds += duration
        hits, samples = _points(row.get("hits"), duration), _points(row.get("samples"), duration)
        jump = _jump(dict(url=url, platform=platform, hits=hits))
        normal, elapsed, link = styles[count % 2]
        idx = count+1
        sheet.write_number(count, 0, count, normal)
        _literal(sheet, count, 1, row.get("title") or row.get("hint"), normal)
        _literal(sheet, count, 2, platform, normal)
        sheet.write_number(count, 3, duration, normal)
        sheet.write_formula(count, 4, f"=D{idx}/86400", elapsed, duration/86400)
        # Cell-reference formulas avoid storing external relationships in RAM
        # and the per-sheet limit of 65,530 hyperlink objects in Excel.
        sheet.write_formula(count, 5, f'=HYPERLINK(J{idx},"查看原页")', link, "查看原页")
        for col, value in enumerate((row.get("author") or "未列明", row.get("reason"), row.get("proof"),
                                     url, row.get("source"), row.get("query"), row.get("checked")), 6):
            _literal(sheet, count, col, value, normal)
        sheet.write_number(count, 13, row["n"], normal)
        _literal(sheet, count, 14, row.get("visual"), normal)
        _literal(sheet, count, 15, row.get("timeline"), normal)
        sheet.write_number(count, 16, len(hits), normal)
        sheet.write_number(count, 17, len(samples), normal)
        if hits:
            _literal(sheet, count, 18, _times(hits), normal)
        if jump:
            sheet.write_formula(count, 19, f'=HYPERLINK(U{idx},"查看命中位置")', link, "查看命中位置")
            _literal(sheet, count, 20, jump, normal)
    if count:
        sheet.autofilter(0, 0, count, len(HEADERS)-1)
    return count, seconds


def _overview(book, sheet, header, cfg, job, stamp, stats, usage):
    sheet.hide_gridlines(2)
    sheet.set_default_row(24)
    sheet.set_column("A:A", 3)
    sheet.set_column("B:B", 26)
    sheet.set_column("C:E", 21)
    title = book.add_format(dict(font_size=19, bold=True, font_color="#124452", valign="vcenter"))
    label = book.add_format(dict(font_color="#184455", bg_color="#E4F2F1", valign="vcenter"))
    text = book.add_format(dict(font_color="#163954", valign="vcenter", text_wrap=True))
    number = book.add_format(dict(num_format="#,##0", valign="vcenter"))
    money = book.add_format(dict(num_format='"$"0.00000000', valign="vcenter"))
    hours = book.add_format(dict(num_format='#,##0.000" 小时"', bold=True, font_color="#076553", valign="vcenter"))
    # These sheet names, B2 and the first three video headers allow the existing
    # importer to ignore arbitrary links embedded in the topic and titles.
    sheet.set_row(1, 36)
    sheet.merge_range("B2:E2", "视频主题寻源", title)
    sheet.merge_range("B3:E3", "阶段结果仅含快照时已提交的入选视频。点击「入选视频」中的「查看原页」核对。", text)
    sheet.set_row(2, 36)
    for idx, (key, value) in enumerate((("任务编号", job), ("检索主题", cfg.get("topic")),
                                       ("快照时间", stamp), ("已核验条数", stats["checked"])), 4):
        sheet.write_string(idx-1, 1, key, label)
        if key=="已核验条数":
            sheet.write_number(idx-1, 2, value, number)
        else:
            sheet.merge_range(idx-1, 2, idx-1, 4, "", text)
            _literal(sheet, idx-1, 2, value, text)
    sheet.write_row("B8", ["目标指标", "要求", "已入选", "仍缺"], header)
    last = max(2, stats["count"]+1)
    for idx, key, goal, op, actual in ((9, "视频条数", cfg.get("count"), "COUNT", stats["count"]),
                                      (10, "整片时长（秒）", cfg.get("total_seconds"), "SUM", stats["seconds"])):
        sheet.write_string(f"B{idx}", key, label)
        sheet.write_number(f"C{idx}", goal or 0, number)
        sheet.write_formula(f"D{idx}", f"={op}('入选视频'!D2:D{last})", number, actual)
        sheet.write_formula(f"E{idx}", f"=MAX(C{idx}-D{idx},0)", number, max((goal or 0)-actual, 0))
    sheet.write_string("B11", "累计整片时长", label)
    sheet.write_formula("D11", "=D10/3600", hours, stats["seconds"]/3600)
    plan = cfg.get("provider") == "codex-enterprise"
    sheet.write_row("B13", ["模型用量", "已回执", "待核预留", "本地目标" if plan else "任务上限"], header)
    for i, (name, fmt, field) in enumerate((("Token", number, "token_budget"),
                                            ("估算费用（美元）", money, "budget_usd"))):
        if plan and field=="budget_usd":continue
        sheet.write_string(13+i, 1, name, label)
        sheet.write_number(13+i, 2, usage[False][i], fmt)
        sheet.write_number(13+i, 3, usage[True][i], fmt)
        if cfg.get("uncapped"):
            sheet.write_string(13+i, 4, "本地不限", text)
        elif cfg.get(field) is not None:
            sheet.write_number(13+i, 4, cfg[field], fmt)
    note = "离线演示使用模拟视频和模拟用量。" if cfg.get("demo") else "最终费用以网关账单为准。"
    if plan:note = "Codex 使用企业工作区额度，在途请求可能超出目标。"
    sheet.merge_range("B17:E17", "预留包含在途请求及回执未知的估计用量。"+note, text)


def _validate(path, stats):
    with ZipFile(path) as book:
        if book.testzip() is not None:
            raise ValueError("阶段工作簿完整性检查失败")
        with closing(_rows(book, 2)) as rows:
            _, header = next(rows)
            if _read(header["J"], []) != "原页 URL":
                raise ValueError("阶段工作簿缺少原页列")
            if stats["count"]:
                _, cells = next(rows)
                if (cells["F"].findtext(NS+"f") != 'HYPERLINK(J2,"查看原页")' or
                        not identity(_read(cells["J"], []))):
                    raise ValueError("阶段工作簿原页链接无效")


def publish(folder, cfg, job):
    """Build in a private sibling staging area; readers see either complete version."""
    from xlsxwriter import Workbook

    folder = Path(folder)
    if folder.is_symlink() or (folder/FILENAME).is_symlink():
        raise OSError("阶段工作簿或任务目录不可为符号链接")
    with TemporaryDirectory(dir=folder, prefix=".scout-xlsx-") as staging:
        path = Path(staging)/FILENAME
        with TemporaryFile("w+", encoding="utf-8", dir=staging) as stream:
            checked, stamp, usage = _capture(folder.parent/"memory.sqlite3", job, stream)
            with Workbook(path, dict(tmpdir=staging, constant_memory=True, use_zip64=True,
                                     strings_to_urls=False, strings_to_formulas=False)) as book:
                head = book.add_format(dict(bold=True, font_color="#FFFFFF", bg_color="#145668",
                                            align="center", valign="vcenter"))
                overview = book.add_worksheet("达标概览")
                count, seconds = _videos(book, book.add_worksheet("入选视频"), stream, head)
                stats = dict(count=count, seconds=seconds, checked=checked)
                _overview(book, overview, head, cfg, job, stamp, stats, usage)
        _validate(path, stats)
        path.chmod(0o600)
        path.replace(folder/FILENAME)
    return stats
