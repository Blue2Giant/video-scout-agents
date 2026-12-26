"""Read back streamed and ordinary XLSX files without materializing sheet XML."""
import json
import math
import re
import sys
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
ORDER = ("hyperlinks", "printOptions", "pageMargins", "pageSetup", "drawing")


def shared_strings(book):
    # Streaming workbooks do not have a shared-string table.
    if "xl/sharedStrings.xml" not in book.namelist():
        return []
    result = []
    with book.open("xl/sharedStrings.xml") as src:
        xml = ET.iterparse(src, events=("start", "end"))
        _, root = next(xml)
        for event, element in xml:
            if event == "end" and element.tag == NS+"si":
                result.append("".join(element.itertext()))
                root.clear()
    return result


def _read(cell, strings):
    typ = cell.get("t")
    if typ == "inlineStr":
        return "".join(node.text or "" for node in cell.iter(NS+"t"))
    value = cell.findtext(NS+"v", "")
    return strings[int(value)] if typ == "s" else value


def _rows(book, sheet):
    """Yield ephemeral cells. Only the current row may be accessed by the caller."""
    blocks = []
    sheet_data = None
    with book.open(f"xl/worksheets/sheet{sheet}.xml") as src:
        for event, node in ET.iterparse(src, events=("start", "end")):
            if event == "start":
                if node.tag == NS+"sheetData":
                    sheet_data = node
                continue
            if node.tag == NS+"row":
                index = int(node.attrib["r"])
                cells = {cell.attrib["r"].rstrip("0123456789"):cell for cell in node.iter(NS+"c")}
                assert not any(c.get("t") == "e" for c in cells.values()), (sheet, index, "单元格错误")
                yield index, cells
                # Clearing each row alone leaves an empty Element per row in its parent.
                node.clear()
                sheet_data.clear()
            elif node.tag == NS+"sheetView":
                assert len(node.findall(NS+"pane")) <= 1, (sheet, "重复冻结窗格")
            elif node.tag == NS+"sheetData":
                sheet_data = None
            elif sheet_data is None:
                local = node.tag.rsplit("}", 1)[-1]
                if local in ORDER:
                    blocks.append(local)
    assert blocks == sorted(set(blocks), key=ORDER.index), (sheet, "工作表元素顺序错误")


def iter_links(folder):
    """Iterate original URL, title and seconds for independent page verification."""
    with ZipFile(Path(folder)/"视频寻源.xlsx") as book:
        strings = shared_strings(book)
        for number, cells in _rows(book, 2):
            if number > 1 and "J" in cells and (url := _read(cells["J"], strings)):
                yield url, _read(cells["B"], strings), int(float(_read(cells["D"], strings)))


def _match_video(cells, strings, idx, item):
    def read(col):
        return _read(cells[col], strings)
    assert read("J") == item["url"], (idx, "链接")
    title = re.sub(r"[\x00-\x08\x0b-\x0c\x0e-\x1f]", "", item["title"])
    assert read("B").lstrip("'") == title.lstrip("'"), (idx, "标题")
    assert int(float(read("D"))) == item["seconds"], (idx, "时长")
    assert cells["F"].findtext(NS+"f") == f'HYPERLINK(J{idx},"查看原页")', idx
    assert read("F") == "查看原页", idx
    if item.get("hits"):
        assert int(float(read("Q"))) == len(item["hits"]), idx
        assert int(float(read("R"))) == len(item["samples"]), idx
        assert read("U").startswith(item["url"]) and read("T") == "查看命中位置", idx
        assert cells["T"].findtext(NS+"f") == f'HYPERLINK(U{idx},"查看命中位置")', idx


def check(folder):
    folder = Path(folder)
    with (folder/"report.json").open(encoding="utf-8") as src:
        report = json.load(src)
    by_id = {r["n"]:r for r in report["records"]}
    selected = report["selected"]
    usage = report.get("usage", {})
    calls = usage.get("calls", [])
    expected = {2:len(selected), 3:len(report["records"]), 4:len(report["channels"]),
                5:len(report.get("plans", [])), 6:len(calls)}
    totals = {"D9":len(selected), "D10":sum(by_id[n]["seconds"] for n in selected)}
    plan = report.get("provider") == "codex-enterprise"
    if usage:
        totals.update(C31=usage["tokens"])
        if not plan:totals.update(E31=usage["usd"])
    with ZipFile(folder/"视频寻源.xlsx") as book:
        strings = shared_strings(book)
        sheets = ET.fromstring(book.read("xl/workbook.xml")).find(NS+"sheets")
        assert len(sheets) >= (6 if usage else 4), "缺少工作表"
        # Every worksheet is read to EOF (ZipExtFile checks the CRC). Test the
        # remaining zip members separately rather than decompressing sheets twice.
        scanned = {"xl/workbook.xml","xl/sharedStrings.xml"}
        for sheet in range(1, 1+len(sheets)):
            scanned.add(f"xl/worksheets/sheet{sheet}.xml")
            matched = 0
            for i, cells in _rows(book, sheet):
                if sheet == 1:
                    for col in ("D", "C", "E"):
                        addr = f"{col}{i}"
                        if addr in totals:
                            actual = float(_read(cells[col], strings))
                            assert math.isclose(actual, totals.pop(addr), abs_tol=1e-8, rel_tol=1e-12), addr
                elif i > 1 and sheet in expected and i <= expected[sheet]+1:
                    assert i == matched+2, (sheet, i, "记录行号不连续")
                    matched += 1
                    if sheet == 2:
                        _match_video(cells, strings, i, by_id[selected[i-2]])
                    elif sheet == 6:
                        call = calls[i-2]
                        assert int(float(_read(cells["F"], strings))) == call["tokens"], (sheet, i)
                        if plan:assert _read(cells["J"], strings) == "Codex 企业额度", (sheet,i)
                        else:assert abs(float(_read(cells["J"], strings))-call["usd"]) < 1e-9, (sheet, i)
                elif i > 1 and sheet in expected and "A" in cells:
                    assert not _read(cells["A"], strings), (sheet,i,"多余记录")
            if sheet in expected:
                assert matched == expected[sheet], (sheet, matched, expected[sheet])
        assert not totals, ("缺少概览指标", totals)
        for entry in book.namelist():
            if entry not in scanned:
                with book.open(entry) as src:
                    while src.read(1 << 20):
                        pass


if __name__ == "__main__":
    check(Path(sys.argv[1]))
    print("XLSX 链接、标题、时长、公式和结构已验证")
