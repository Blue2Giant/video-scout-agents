"""Synthetic committed rows only. No requests, model, browser or user data."""
import codecs
import csv
import io
import os
import shutil
import socket
from concurrent.futures import ThreadPoolExecutor

import pytest

import history_index
import live_results as live


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("unexpected external traffic")
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)


def row(n, **fields):
    item = dict(n=n, status="入选", title='工笔，“示例” "A,B"', platform="YouTube",
                url=f"https://youtu.be/{n:011d}?t=4&secret=private", seconds=3661, hits=[0, 33, 3660],
                source="Agent Reach", loop=3, round=8, author="示例频道", channel_id="UC"+"b"*22,
                checked="2026-01-01T01:02:03+00:00", description="not public", _preview="private")
    return dict(item, **fields)


def rows(folder):
    with live.snapshot(folder) as (stream, size):
        data = stream.read()
        assert len(data) == size and not stream.read(1)
    assert data.startswith(codecs.BOM_UTF8) and data.endswith(b"\r\n")
    text = data.decode("utf-8-sig")
    parsed = list(csv.DictReader(io.StringIO(text, newline=""), strict=True))
    assert len(text.splitlines()) == len(parsed)+1
    return parsed


def test_lazy_start_committed_only_and_distinct_numbers(tmp_path):
    folder = tmp_path / "job"
    view = live.CsvProjection(folder)
    assert not folder.exists()
    view.reset([])
    assert rows(folder) == []
    assert not view.append(row(3, status="待核验"))
    assert view.append(row(3))
    assert view.append(row(1, seconds=100*3600+11, hits=[]))
    assert not view.append(row(3))
    first, second = rows(folder)
    assert first["编号"] == "3" and first["频道"] == "示例频道"
    assert first["原页或搜索标题"] == row(3)["title"]
    assert first["时长（秒）"] == "3661" and first["时分秒"] == "01:01:01"
    assert first["命中时间点（约）"] == "00:00:00  00:00:33  01:01:00"
    assert first["Loop"] == "3" and first["轮次"] == "8"
    assert first["规范链接"] == "https://www.youtube.com/watch?v=00000000003"
    assert second["时分秒"] == "100:00:11" and second["命中时间点（约）"] == ""
    raw = live.csv_path(folder).read_bytes()
    assert b"private" not in raw and b"not public" not in raw
    assert live.csv_path(folder).name == "已入选.csv"
    if os.name != "nt":
        assert not live.csv_path(folder).stat().st_mode & 0o077


def test_stable_download_while_more_rows_arrive(tmp_path):
    view = live.CsvProjection(tmp_path)
    view.reset([row(1)])
    before = live.csv_path(tmp_path).read_bytes()
    with live.snapshot(tmp_path) as (stream, size):
        assert size == len(before)
        with ThreadPoolExecutor(4) as workers:
            assert sum(workers.map(view.append, (row(n) for n in [3, 4, 3, 5, 2, 5]))) == 4
        dest = io.BytesIO()
        shutil.copyfileobj(stream, dest, length=11)
        assert dest.getvalue() == before
    assert {r["编号"] for r in rows(tmp_path)} == set("12345")


def test_resume_discards_duplicate_and_torn_tail(tmp_path):
    view = live.CsvProjection(tmp_path)
    view.reset([row(3), row(2)])
    path = live.csv_path(tmp_path)
    with path.open("ab") as f:
        f.write(b'"half row' + b'x'*90000 + b'\xe4\xb8')
    assert [r["编号"] for r in rows(tmp_path)] == ["3", "2"]
    with pytest.raises(OSError):
        view.append(row(7))
    repaired = live.CsvProjection(tmp_path)
    repaired.reset([row(2), row(2), row(4, status="重复"), row(3), row(7)])
    assert [r["编号"] for r in rows(tmp_path)] == ["2", "3", "7"]
    assert not repaired.append(row(7))
    assert repaired.append(row(6))
    assert b"half row" not in path.read_bytes()


@pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "\t\r\n=", "\x00\u200b@", "＝", "{="])
def test_excel_safe_text_and_only_canonical_id_is_reimported(tmp_path, prefix):
    title = prefix+'X("abc", 2)\r\n \u2029 https://youtu.be/22222222222'
    view = live.CsvProjection(tmp_path)
    view.reset([row(1, title=title, author=prefix+"channel", source=prefix+"tool")])
    first, = rows(tmp_path)
    for field in ("原页或搜索标题", "频道", "检索工具"):
        assert first[field].startswith("'")
    assert "\x00" not in first["原页或搜索标题"]
    info = history_index.preflight(tmp_path, dict(existing=[str(view.path)]))
    assert info["videos"] == info["yt_videos"] == 1


def test_long_cells_unicode_and_multi_part_urls(tmp_path):
    view = live.CsvProjection(tmp_path)
    view.reset([row(2, title="=😀"*25000, url="https://www.bilibili.com/video/BV1234567890?p=2&t=4")])
    first, = rows(tmp_path)
    assert first["平台"] == "B站" and first["规范链接"].endswith("BV1234567890/?p=2")
    title = first["原页或搜索标题"]
    assert title.startswith("'=😀") and "�" not in title and len(title.encode("utf-16-le")) <= 65534


def test_failed_reset_and_fsync_preserve_last_good_selection(tmp_path, monkeypatch):
    view = live.CsvProjection(tmp_path)
    view.reset([row(1)])
    before = view.path.read_bytes()
    def busy(*args):
        raise PermissionError("busy file")
    with monkeypatch.context() as m:
        m.setattr(live.os, "replace", busy)
        with pytest.raises(PermissionError):
            view.reset([row(9)])
    assert view.path.read_bytes() == before and list(tmp_path.iterdir()) == [view.path]
    with monkeypatch.context() as m:
        m.setattr(live.os, "fsync", busy)
        with pytest.raises(OSError):
            view.append(row(4))
    assert view.path.read_bytes() == before
    assert view.append(row(4)) and [r["编号"] for r in rows(tmp_path)] == ["1", "4"]


def test_invalid_data_and_link_substitution(tmp_path):
    view = live.CsvProjection(tmp_path)
    view.reset([row(1)])
    before = view.path.read_bytes()
    for item in (row(-2), row(3, url="file:///tmp/secrets"), row(4, seconds=-1)):
        with pytest.raises(OSError):
            view.append(item)
    assert view.path.read_bytes() == before
    other = tmp_path / "other"
    view.path.rename(other)
    try:
        view.path.symlink_to(other)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(OSError):
        view.append(row(9))
    with pytest.raises(OSError), live.snapshot(tmp_path):
        pytest.fail("unexpected linked CSV")
    assert other.read_bytes() == before


def test_append_never_rebuilds_the_existing_rows(tmp_path, monkeypatch):
    view = live.CsvProjection(tmp_path)
    view.reset(row(i) for i in range(1, 1501))
    old = view.path.stat()
    count = 0
    original = live._entry
    def measured(item):
        nonlocal count
        count += 1
        return original(item)
    monkeypatch.setattr(live, "_entry", measured)
    assert view.append(row(2000))
    assert count == 1 and os.path.samestat(old, view.path.stat())
    assert len(rows(tmp_path)) == 1501
