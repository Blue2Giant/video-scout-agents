"""Disposable offline ledger tests for the running task's lightweight XLSX."""
from contextlib import closing
import json
import sqlite3
from zipfile import ZipFile

import pytest

import history_index
import live_workbook as live
from import_rows import iter_rows
from xlsx_check import NS, _read, _rows

CFG = dict(topic="=https://youtu.be/AAAAAAAAAAA", count=5, total_seconds=3600,
           token_budget=3000, budget_usd=.5)


@pytest.fixture
def folder(tmp_path):
    pytest.importorskip("xlsxwriter")
    with closing(sqlite3.connect(tmp_path/"memory.sqlite3")) as db:
        db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE results(job TEXT,n INTEGER,data TEXT,PRIMARY KEY(job,n));
            CREATE TABLE calls(job TEXT,status TEXT,i INTEGER,o INTEGER,usd REAL);
            INSERT INTO calls VALUES ('job','done',100,25,.01),('job','invalid',60,15,.001),
                                     ('job','reserved',400,20,.03),('other','done',900,9,.9);
        """)
    directory = tmp_path/"job"
    directory.mkdir()
    for file in ("report.json", "视频寻源.xlsx"):
        (directory/file).write_bytes(b"untouched")
    yield directory
    for file in ("report.json", "视频寻源.xlsx"):
        assert (directory/file).read_bytes()==b"untouched"
    assert not list(directory.glob(".scout-xlsx-*"))


def insert(db, n, job="job", **overrides):
    data = dict(n=n, status="入选", title="样本", seconds=60+n,
                url=f"https://youtu.be/{n:011d}?t=500", platform="YouTube")
    data.update(overrides)
    db.execute("INSERT INTO results VALUES(?,?,?)", (job, n, json.dumps(data, indent=2)))


def rows(folder):
    return {(tab, n):cells for tab, n, cells in iter_rows(folder/live.FILENAME)}


def test_publish_empty_and_republish_selected_only_in_order(folder):
    with closing(sqlite3.connect(folder.parent/"memory.sqlite3")) as db, db:
        insert(db, 1, status="待核验")
        insert(db, 2, job="other")
    assert live.publish(folder, CFG, "job")==dict(count=0, seconds=0, checked=1)
    assert not any(tab=="入选视频" and n>1 for tab, n in rows(folder))
    with closing(sqlite3.connect(folder.parent/"memory.sqlite3")) as db, db:
        insert(db, 5, author=None, samples=None, hits=None, checked=None, title=None)
        insert(db, 3, title='{=HYPERLINK("https://youtu.be/BBBBBBBBBBB","x")}',
               reason="=1+2", query="@测试\x00", samples=[5, 10, 30], hits=[10,30])
    assert live.publish(folder, CFG, "job")==dict(count=2, seconds=128, checked=3)
    data = rows(folder)
    assert data["达标概览", 4][2]=="job"
    assert data["达标概览", 7][2]=="3"
    assert data["达标概览", 9][2:5]==["5","2","3"]
    assert data["达标概览", 10][2:5]==["3600","128","3472"]
    assert data["达标概览", 14][2:5]==["200","420","3000"]
    assert data["达标概览", 15][2:5]==["0.011","0.03","0.5"]
    assert [data["入选视频", n][13] for n in (2,3)]==["3","5"]
    assert data["入选视频", 2][11]=="@测试"
    assert data["入选视频", 2][20]=="https://www.youtube.com/watch?v=00000000003&t=10s"
    with ZipFile(folder/live.FILENAME) as book:
        assert not any(x.endswith(("sheet2.xml.rels","sharedStrings.xml")) for x in book.namelist())
        for n, cells in _rows(book, 2):
            if n<2:continue
            assert cells["F"].findtext(NS+"f")==f'HYPERLINK(J{n},"查看原页")'
            if n==2:
                assert cells["T"].findtext(NS+"f")=='HYPERLINK(U2,"查看命中位置")'
                assert _read(cells["B"], []).startswith("{=")
                assert cells["B"].find(NS+"f") is None and cells["H"].find(NS+"f") is None
    ids = set().union(*history_index.imported_rows(folder/live.FILENAME, None))
    assert ids=={"YouTube:00000000003", "YouTube:00000000005"}


def test_concurrent_commit_does_not_mix_snapshots_or_pin_wal_during_write(folder,monkeypatch):
    with closing(sqlite3.connect(folder.parent/"memory.sqlite3")) as db:
        with db:insert(db, 1)
        capture = live._capture
        class Stream:
            def __init__(self, stream):
                self.stream=stream
            def write(self, line):
                with db:
                    insert(db,2)
                    db.execute("INSERT INTO calls VALUES('job','done',100,0,.02)")
                self.stream.write(line)
            def seek(self, offset):self.stream.seek(offset)
        def concurrent(path,job,stream):
            result=capture(path,job,Stream(stream))
            assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]==0
            return result
        with monkeypatch.context() as patch:
            patch.setattr(live,"_capture",concurrent)
            assert live.publish(folder, CFG, "job")==dict(count=1, seconds=61, checked=1)
        assert rows(folder)["达标概览",14][2]=="200"
        assert live.publish(folder, CFG, "job")==dict(count=2, seconds=123, checked=2)
        assert rows(folder)["达标概览",14][2]=="300"


def test_failed_validation_preserves_previous_and_rejects_unsafe_url(folder,monkeypatch):
    live.publish(folder, CFG, "job")
    target=folder/live.FILENAME
    old=target.read_bytes()
    with closing(sqlite3.connect(folder.parent/"memory.sqlite3")) as db, db:
        insert(db,1)
    def fail(path,stats):
        assert target.read_bytes()==old and stats["count"]==1
        raise ValueError("invalid archive")
    with monkeypatch.context() as patch:
        patch.setattr(live,"_validate",fail)
        with pytest.raises(ValueError,match="invalid archive"):live.publish(folder,CFG,"job")
    assert target.read_bytes()==old
    with closing(sqlite3.connect(folder.parent/"memory.sqlite3")) as db, db:
        insert(db,2,url="file:///tmp/untrusted")
    with pytest.raises(ValueError,match="有效时长"):live.publish(folder,CFG,"job")
    assert target.read_bytes()==old


def test_multiple_batches_without_usage_table_and_excel_row_limit(folder,monkeypatch):
    with closing(sqlite3.connect(folder.parent/"memory.sqlite3")) as db, db:
        db.execute("DROP TABLE calls")
        for n in range(700,0,-1):insert(db,n)
    cfg=dict(CFG, uncapped=True)
    assert live.publish(folder,cfg,"job")==dict(count=700,seconds=700*60+700*701//2,checked=700)
    data=rows(folder)
    assert data["达标概览",14][2:5]==["0","0","本地不限"]
    assert data["入选视频",701][13]=="700"
    monkeypatch.setattr(live,"MAX_DATA_ROWS",699)
    with pytest.raises(ValueError,match="699"):live.publish(folder,cfg,"job")
    assert rows(folder)["入选视频",701][13]=="700"


def test_long_text_timestamps_and_symlink_guard(folder):
    with closing(sqlite3.connect(folder.parent/"memory.sqlite3")) as db, db:
        insert(db,1,title="🎞"*20000,hits=[False,-2,61,None,39])
    live.publish(folder,CFG,"job")
    video=rows(folder)["入选视频",2]
    assert video[1]=="🎞"*16383 and video[20].endswith("&t=39s")
    target=folder/live.FILENAME
    target.unlink()
    target.symlink_to(folder/"视频寻源.xlsx")
    with pytest.raises(OSError,match="符号链接"):live.publish(folder,CFG,"job")
    assert target.is_symlink()
