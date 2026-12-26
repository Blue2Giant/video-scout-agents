"""Offline XLSX tests. The synthetic report never enters real search storage."""
import json
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest

import portable_export as portable
from xlsx_check import NS, check, iter_links


def fixture_report(count=7):
    records = [
        dict(n=10+3*i, title=f'{{=UNTRUSTED({i})}}', status="入选", platform="YouTube",
             url=f"https://www.youtube.com/watch?v={i:011d}", seconds=150+i,
             hits=[11, 22], samples=[11, 22, 33], loop=(i % 3)+1)
        for i in range(count)]
    calls = [
        dict(round=i+1, role=role, status="done", input=10+i, output=2, cached=0, write=0, images=0,
             tokens=12+i, usd=.001*(i+1), loop=i)
        for i, role in enumerate(portable.ROLES)]
    return dict(
        config=dict(topic="体操", count=count, total_seconds=100, min_seconds=0, max_seconds=0, vision="strict",
                    token_budget=1000, budget_usd=.25),
        provider="offline", model="demo", completed="2026-01-01T12:00:00+08:00",
        stop="完成", stats={}, rounds=3, selected=[r["n"] for r in reversed(records)], records=records,
        channels=[dict(round=i, source="synthetic", rows=4, valid=4 if i!=2 else 0,
                       fresh=2, won=1, loop=i) for i in range(1,4)],
        plans=[dict(round=i, focus=f"第{i}轮", scheduled={"synthetic": {"strategy": "子类扩词"}})
               for i in range(1,4)],
        usage=dict(tokens=sum(x["tokens"] for x in calls), usd=sum(x["usd"] for x in calls), calls=calls))


def test_size_threshold_and_limits(tmp_path):
    report = fixture_report()
    for key in ("records", "selected", "channels", "plans", "calls"):
        container = report["usage"] if key == "calls" else report
        before = container[key]
        container[key] = range(4999)
        assert not portable.should_stream(report)
        container[key] = range(5000)
        assert portable.should_stream(report)
        container[key] = range(1_048_575)
        assert portable.should_stream(report)
        container[key] = range(1_048_576)
        for name in ("report.json", "memory.sqlite", "视频寻源.xlsx"):
            (tmp_path/name).write_bytes(b"existing")
        with pytest.raises(ValueError, match="1,048,575"):
            portable.export(tmp_path, report)
        assert all(file.read_bytes() == b"existing" for file in tmp_path.iterdir())
        container[key] = before


@pytest.mark.parametrize("stream", [True, False])
def test_row_order_preserves_formulas_and_links(monkeypatch, tmp_path, stream):
    pytest.importorskip("xlsxwriter")
    report = fixture_report()
    (tmp_path/"report.json").write_text(json.dumps(report), encoding="utf-8")
    if stream:
        monkeypatch.setattr(portable, "STREAM_ROWS", 4)
    assert portable.should_stream_file(tmp_path) is stream
    portable.export(tmp_path)
    check(tmp_path)
    assert list(iter_links(tmp_path)) == [(r["url"],r["title"],r["seconds"]) for r in reversed(report["records"])]
    with ZipFile(tmp_path/"视频寻源.xlsx") as book:
        assert ("xl/sharedStrings.xml" not in book.namelist()) is stream
        if not stream:
            return
        def cells(sheet):
            tree = ET.fromstring(book.read(f"xl/worksheets/sheet{sheet}.xml"))
            return {c.get("r"):c for c in tree.iter(NS+"c")}

        summary, selected, channel, calls = map(cells, [1, 2, 4, 6])
        for addr, expected in {"B2":"视频主题寻源", "C5":"体操", "B14":"寻源过程", "B18":"如何理解结果",
                               "B25":"模型消耗与预算"}.items():
            assert summary[addr].findtext(f"{NS}is/{NS}t") == expected
        for row, call in enumerate(report["usage"]["calls"], 27):
            for col, val in zip("CDEF", [call["tokens"], call["tokens"]/report["usage"]["tokens"],
                                         call["usd"], call["usd"]/report["usage"]["usd"]]):
                c = summary[f"{col}{row}"]
                assert c.find(NS+"f") is not None
                assert float(c.findtext(NS+"v")) == pytest.approx(val)
            n = row-25
            assert calls[f"F{n}"].findtext(NS+"f") == f"D{n}+E{n}"
            assert int(calls[f"F{n}"].findtext(NS+"v")) == call["tokens"]
        for addr, value in {"C31":54, "E31":.01, "C32":1000, "E32":.25}.items():
            assert float(summary[addr].findtext(NS+"v")) == pytest.approx(value)
        for i, item in enumerate(reversed(report["records"]), 2):
            assert selected[f"B{i}"].get("t") == "inlineStr"
            assert selected[f"B{i}"].find(NS+"f") is None
            assert selected[f"E{i}"].findtext(NS+"f") == f"D{i}/86400"
            assert float(selected[f"E{i}"].findtext(NS+"v")) == pytest.approx(item["seconds"]/86400)
            assert selected[f"F{i}"].findtext(NS+"f") == f'HYPERLINK(J{i},"查看原页")'
            assert selected[f"T{i}"].findtext(NS+"f") == f'HYPERLINK(U{i},"查看命中位置")'
        for i in (2,3,4):
            for col, value in (("J","0.5"),("M","0.25")):
                assert channel[f"{col}{i}"].find(NS+"f") is not None
                assert channel[f"{col}{i}"].findtext(NS+"v") == ("n.a." if i==3 else value)
            assert channel[f"O{i}"].findtext(f"{NS}is/{NS}t") == "子类扩词"


def test_actual_large_table_streams(tmp_path):
    pytest.importorskip("xlsxwriter")
    report = fixture_report(5001)
    (tmp_path/"report.json").write_text(json.dumps(report), encoding="utf-8")
    portable.export(tmp_path, report=report)
    with ZipFile(tmp_path/"视频寻源.xlsx") as book:
        assert "xl/sharedStrings.xml" not in book.namelist()
    check(tmp_path)
    assert sum(1 for _ in iter_links(tmp_path)) == 5001
