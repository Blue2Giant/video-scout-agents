"""Append-only CSV view of committed selections. SQLite is the source of truth."""
import codecs
import csv
import io
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
from contextlib import contextmanager

from verify import identity


# Keep the native audit column positions so re-import only uses the canonical
# link and ID, never a URL mentioned in a video title.
_COLUMNS = ("编号", "结果", "平台", "原页或搜索标题", "时长（秒）", "时分秒", "频道",
            "频道 ID", "命中时间点（约）", "规范链接", "页面标识", "Loop", "轮次",
            "检索工具", "核验时间")
_UNSAFE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ufeff]+")
_FORMULA = re.compile(r"^[\s\u200b-\u200f\u202a-\u202e\u2060-\u206f]*(?:[=+@＝＋＠－-]|\{\s*=)")
_PUBLISH = threading.Lock()


def csv_path(folder):
    return Path(folder) / "已入选.csv"


def _cell(value):
    if value is None:
        return ""
    text = _UNSAFE.sub(" ", str(value)[:32767]).strip()
    if _FORMULA.match(text):
        text = "'" + text
    # Excel counts UTF-16 units. Do not split a supplementary character.
    if len(text) > 16383:
        text = text.encode("utf-16-le", "replace")[:65534].decode("utf-16-le", "ignore")
    return text


def _line(values):
    buf = io.StringIO(newline="")
    csv.writer(buf, quoting=csv.QUOTE_ALL, lineterminator="\r\n").writerow(map(_cell, values))
    return buf.getvalue().encode("utf-8", "replace")


_HEADER = codecs.BOM_UTF8 + _line(_COLUMNS)


def _time(t):
    return f"{t//3600:02}:{t//60%60:02}:{t%60:02}"


def _entry(row):
    seconds = row.get("seconds")
    url = row.get("url")
    ref = identity(url) if isinstance(url, str) else None
    if not ref or type(seconds) is not int or not 0 < seconds <= 2147483647:
        raise OSError("入选记录缺少有效链接或时长，无法更新 CSV")
    platform, video_id, canonical = ref
    hits = row.get("hits")
    points = "  ".join(_time(t) for t in hits[:1024] if type(t) is int and 0 <= t < seconds
                       ) if isinstance(hits, (list, tuple)) else ""
    return _line((row["n"], "入选", platform, row.get("title") or row.get("hint"),
                  seconds, _time(seconds), row.get("author"), row.get("channel_id"), points,
                  canonical, row.get("uid") or f"{platform}:{video_id}", row.get("loop", 1),
                  row.get("round"), row.get("source"), row.get("checked")))


def _number(row):
    if row.get("status") != "入选":
        return None
    n = row.get("n")
    if type(n) is not int or n <= 0:
        raise OSError("入选记录缺少有效编号，无法更新 CSV")
    return n


def _open_existing(path, append=False):
    if path.parent.is_symlink():
        raise OSError("任务目录不可为符号链接")
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise OSError("CSV 必须是独立的普通文件")
    flags = os.O_WRONLY | os.O_APPEND if append else os.O_RDONLY
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        if not os.path.samestat(before, os.fstat(fd)):
            raise OSError("CSV 已被替换")
        return os.fdopen(fd, "ab" if append else "rb", buffering=0)
    except BaseException:
        os.close(fd)
        raise


class CsvProjection:
    """One job writer. Call reset on startup, then append after each SQLite commit.

    No open handles between calls. If Excel locks a file or the disk fills,
    let the owner log the OSError and reset from committed records on recovery.
    """
    def __init__(self, folder):
        self.path = csv_path(folder)
        self._seen = set()
        self._file = None
        self._lock = threading.Lock()

    def reset(self, records):
        with self._lock:
            folder = self.path.parent
            if folder.is_symlink() or self.path.is_symlink():
                raise OSError("CSV 或任务目录不可为符号链接")
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            seen = set()
            tmp = tempfile.NamedTemporaryFile(dir=folder, prefix=".selected-", delete=False)
            try:
                with tmp:
                    tmp.write(_HEADER)
                    for row in records:
                        n = _number(row)
                        if n is not None and n not in seen:
                            tmp.write(_entry(row))
                            seen.add(n)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    info = os.fstat(tmp.fileno())
                with _PUBLISH:
                    os.replace(tmp.name, self.path)
                    self._file, self._size, self._seen = info, info.st_size, seen
            finally:
                Path(tmp.name).unlink(missing_ok=True)

    def append(self, row):
        n = _number(row)
        with self._lock:
            if n is None or n in self._seen:
                return False
            data = _entry(row)
            with _PUBLISH, _open_existing(self.path, append=True) as out:
                info = os.fstat(out.fileno())
                if not self._file or not os.path.samestat(info, self._file) or info.st_size != self._size:
                    raise OSError("CSV 已变化，请从已提交的记录重建")
                try:
                    if out.write(data) != len(data):
                        raise OSError("CSV 行写入不完整")
                    out.flush()
                    os.fsync(out.fileno())
                except BaseException:
                    out.truncate(self._size)
                    os.fsync(out.fileno())
                    raise
            self._size += len(data)
            self._seen.add(n)
            return True


class _Prefix(io.RawIOBase):
    def __init__(self, src, size):
        self.src, self.left = src, size

    def readable(self):
        return True

    def readinto(self, buf):
        n = self.src.readinto(memoryview(buf)[:self.left])
        self.left -= n
        return n


def _complete_size(src):
    end = os.fstat(src.fileno()).st_size
    if src.read(len(_HEADER)) != _HEADER:
        raise OSError("无有效的入选 CSV 表头")
    while end > len(_HEADER):
        start = max(len(_HEADER), end - 65536)
        src.seek(start)
        last = src.read(end-start).rfind(b"\n")
        if last >= 0:
            return start + last + 1
        end = start
    return len(_HEADER)


@contextmanager
def snapshot(folder):
    """Yield (bounded binary stream, byte length). Downloading never locks out new rows."""
    with _PUBLISH:
        src = _open_existing(csv_path(folder))
        try:
            size = _complete_size(src)
            src.seek(0)
        except BaseException:
            src.close()
            raise
    with src, io.BufferedReader(_Prefix(src, size)) as stream:
        yield stream, size
