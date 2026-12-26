"""Read local CSV/XLSX or a Google spreadsheet without opening any embedded URL.

iter_rows yields (tab name, one-based row index, list of strings). External web
links replace their display text in-place. Formulas are never evaluated.
"""
import codecs
import csv
import io
import json
import os
import posixpath
import re
import time
from contextlib import contextmanager
from html.parser import HTMLParser
from pathlib import Path
from tempfile import SpooledTemporaryFile
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED, ZIP_STORED
from zlib import error as CompressionError

import requests

MIB = 1024 ** 2
MAX_FILE = 256 * MIB
MAX_ZIP = 1024 * MIB
MAX_ROWS = 2_000_000
MAX_COLS = 16_384
MAX_TABS = 512
MAX_LINKS = 100_000
MAX_STRINGS = 1_000_000
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
RID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
LINK = re.compile(r'^\s*=?\s*(?:_xlfn\.)?HYPERLINK\s*\(\s*"(https?://[^"\s]+)"\s*[,;)]', re.I)


class InputError(ValueError):
    """Input errors contain no cookies, bearer tokens, URL query strings or row contents."""


def _link(text):
    if m := LINK.match(text):
        return m[1]
    return text


def _encoding(src):
    prefix = src.read(4)
    src.seek(0)
    for mark, name in ((codecs.BOM_UTF8, "utf-8-sig"), (codecs.BOM_UTF32_LE, "utf-32"),
                       (codecs.BOM_UTF32_BE, "utf-32"), (codecs.BOM_UTF16_LE, "utf-16"),
                       (codecs.BOM_UTF16_BE, "utf-16")):
        if prefix.startswith(mark):
            return name
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        while data := src.read(64 * 1024):
            decoder.decode(data)
        decoder.decode(b"", final=True)
        return "utf-8"
    except UnicodeDecodeError:
        return "gb18030"
    finally:
        src.seek(0)


def _csv(src, tab, delimiter=None):
    wrapper = io.TextIOWrapper(src, encoding=_encoding(src), newline="")
    try:
        if delimiter is None:
            sample = wrapper.read(16384)
            wrapper.seek(0)
            try:
                delimiter = csv.Sniffer().sniff(sample, delimiters=",\t;|").delimiter
            except csv.Error:
                delimiter = ","
        # Bound multi-line fields and rows with an excessive number of separators.
        def lines():
            nonlocal left
            while line := wrapper.readline(left+1):
                left -= len(line)
                if left < 0:
                    raise InputError("CSV 单行内容过长，请将每条记录限制在 1 MiB 字符以内")
                if "\0" in line:
                    raise InputError("CSV 包含空字符，请另存为 UTF-8 CSV")
                yield line
        left = MIB
        for row, cells in enumerate(csv.reader(lines(), delimiter=delimiter, strict=True), 1):
            left = MIB
            if len(cells) > MAX_COLS:
                raise InputError(f"CSV 第 {row} 行超过 {MAX_COLS} 列")
            yield tab, row, [_link(x) for x in cells]
    except (csv.Error, UnicodeError):
        raise InputError("CSV 解析失败，请检查引号、字段长度及编码，支持 UTF-8、GB18030、带 BOM 的 UTF-16") from None
    finally:
        wrapper.detach()


class _XML:
    """Guard ElementTree against DTDs and XML entity expansion. OOXML uses UTF-8."""
    def __init__(self, file):
        self.file = file
        self.tail = b""

    def read(self, n):
        data = self.file.read(n)
        chunk = self.tail + data
        if b"<!DOCTYPE" in chunk or b"<!ENTITY" in chunk or b"\0" in chunk:
            raise InputError("XLSX 含不支持的 XML 声明或编码，请用 Excel 重新保存")
        self.tail = chunk[-10:]
        return data


def _elements(book, part, tag):
    with book.open(part) as src:
        stack = []
        for event, node in ET.iterparse(_XML(src), events=("start", "end")):
            if event == "start":
                stack.append(node)
                if len(stack) > 128:
                    raise InputError("XLSX XML 嵌套层数过大")
                continue
            stack.pop()
            if node.tag == tag:
                yield node
            elif stack and any(x.tag == tag for x in stack):
                continue
            if stack:
                stack[-1].remove(node)
            node.clear()


def _rels(book, part):
    parent, file = posixpath.split(part)
    rels = posixpath.join(parent, "_rels", file+".rels")
    if rels not in book.NameToInfo:
        return
    if book.getinfo(rels).file_size > 32 * MIB:
        raise InputError("XLSX 关系表过大")
    for rel in _elements(book, rels, "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"):
        kind, target = rel.get("Type", "").split("/")[-1], rel.get("Target", "")
        if rel.get("TargetMode") == "External":
            if kind == "hyperlink" and re.fullmatch(r"https?://\S+", target, re.I):
                yield rel.attrib["Id"], kind, target
        elif kind in ("worksheet", "sharedStrings"):
            path = posixpath.normpath(posixpath.join(parent, target)).lstrip("/")
            if not path.startswith("xl/") or path not in book.NameToInfo:
                raise InputError("XLSX 的工作表引用无效")
            yield rel.attrib["Id"], kind, path


def _coord(ref):
    m = re.fullmatch(r"\$?([A-Z]{1,3})\$?([1-9][0-9]{0,6})", ref.upper())
    if not m:
        raise InputError("XLSX 单元格地址无效")
    col = 0
    for letter in m[1]:
        col = col*26 + ord(letter)-64
    row = int(m[2])
    if col > MAX_COLS or row > 1_048_576:
        raise InputError("XLSX 行列超出 Excel 上限")
    return row, col-1


def _hyperlinks(book, part):
    refs = {key:url for key, kind, url in _rels(book, part) if kind=="hyperlink"}
    rows = {}
    if not refs:
        return rows
    remaining = MAX_LINKS
    # The hyperlinks block occurs *after* sheetData, so only sheets with
    # hyperlink relationships need a first pass before streaming their rows.
    for el in _elements(book, part, NS+"hyperlink"):
        url = refs.get(el.get(RID))
        if not url:
            continue
        start, _, stop = el.attrib["ref"].partition(":")
        r1, c1 = _coord(start)
        r2, c2 = _coord(stop or start)
        remaining -= (r2-r1+1)*(c2-c1+1)
        if r1>r2 or c1>c2 or remaining < 0:
            raise InputError("XLSX 超链接范围无效或超过 10 万个单元格")
        for row in range(r1, r2+1):
            entries = rows.setdefault(row, {})
            for col in range(c1, c2+1):
                entries[col] = url
    return rows


def _rich_text(node):
    return "".join(t.text or "" for t in node.iter(NS+"t"))


def _value(cell, strings):
    formula = cell.findtext(NS+"f", "")
    if m := LINK.match(formula):
        return m[1]
    if cell.get("t") == "inlineStr":
        return _rich_text(cell)
    value = cell.findtext(NS+"v", "")
    if cell.get("t") == "s":
        if not value.isdecimal() or int(value) >= len(strings):
            raise InputError("XLSX 共享字符串索引无效")
        return strings[int(value)]
    return value


def _rows(book, tab, part, strings):
    links = _hyperlinks(book, part)
    pending = iter(sorted(links))
    next_link = next(pending, None)
    previous = 0
    def with_links(row, cells):
        for col, url in links.pop(row).items():
            if col >= len(cells):
                cells.extend([""]*(col+1-len(cells)))
            cells[col] = url
        return tab, row, cells
    for node in _elements(book, part, NS+"row"):
        row = int(node.get("r", previous+1))
        if not previous < row <= 1_048_576:
            raise InputError("XLSX 行号超出范围或不递增")
        previous = row
        while next_link is not None and next_link < row:
            yield with_links(next_link, [])
            next_link = next(pending, None)
        cells = []
        for cell in node.iter(NS+"c"):
            cr, col = _coord(cell.get("r")) if cell.get("r") else (row, len(cells))
            if cr != row or col < len(cells) or col >= MAX_COLS:
                raise InputError("XLSX 单元格列号或行号无效")
            cells.extend([""]*(col-len(cells)))
            cells.append(_value(cell, strings))
        if next_link == row:
            yield with_links(row, cells)
            next_link = next(pending, None)
        else:
            yield tab, row, cells
    while next_link is not None:
        yield with_links(next_link, [])
        next_link = next(pending, None)


def _xlsx(src, title=None):
    with ZipFile(src) as book:
        parts = book.infolist()
        if (len(parts)>20_000 or len(parts)!=len(book.NameToInfo)
                or sum(part.file_size for part in parts)>MAX_ZIP):
            raise InputError("XLSX 压缩包包含重复条目、文件过多或解压后超过 1 GiB")
        if any(part.flag_bits & 1 for part in parts):
            raise InputError("不支持加密工作簿，请提供可读取的 XLSX")
        if any(part.compress_type not in (ZIP_STORED, ZIP_DEFLATED) for part in parts):
            raise InputError("XLSX 使用了不支持的压缩方式，请重新保存")
        root = "xl/workbook.xml"
        rels = list(_rels(book, root))
        sheets = {ref:part for ref, kind, part in rels if kind == "worksheet"}
        titles = [(tab.attrib["name"], sheets[tab.get(RID)]) for tab in _elements(book, root, NS+"sheet")
                  if tab.get(RID) in sheets]
        if not titles or len(titles)>MAX_TABS:
            raise InputError(f"XLSX 没有可读工作表或表数超过 {MAX_TABS}")
        if title is not None:
            titles = [pair for pair in titles if pair[0] == title]
            if len(titles) != 1:
                raise InputError("导出结果中未找到指定 gid 对应的工作表，请检查页签或提供本地 XLSX")
        sst = next((part for _,kind,part in rels if kind=="sharedStrings"), "xl/sharedStrings.xml")
        strings = []
        if sst in book.NameToInfo:
            if book.getinfo(sst).file_size > 128*MIB:
                raise InputError("XLSX 共享字符串表超过 128 MiB，请分批导入")
            for item in _elements(book, sst, NS+"si"):
                if len(strings) >= MAX_STRINGS:
                    raise InputError("XLSX 共享字符串数超过 100 万，请分批导入")
                strings.append(_rich_text(item))
        for tab, part in titles:
            yield from _rows(book, tab, part, strings)


def _source(url):
    if len(url)>4096 or any(ord(ch)<32 for ch in url) or "\\" in url:
        raise InputError("Google Sheet 地址无效")
    parsed = urlsplit(url)
    path = re.fullmatch(r"/spreadsheets/(?:u/\d+/)?d/([a-zA-Z0-9_-]{1,256})(?:/(?:edit|view|copy|preview|htmlview|export)?)?/?",
                        parsed.path)
    published = re.fullmatch(r"/spreadsheets/d/e/([a-zA-Z0-9_-]{1,256})/pub(?:html)?/?", parsed.path)
    if (parsed.scheme!="https" or parsed.netloc.lower()!="docs.google.com"
            or not (published or path and path[1]!="e")):
        raise InputError("仅接受本地 CSV/XLSX 或 https://docs.google.com/spreadsheets/d/… 的 Google Sheet 分享链接")
    args = [parse_qs(x, keep_blank_values=True, max_num_fields=64) for x in (parsed.query, parsed.fragment)]
    gids = {gid for p in args for gid in p.get("gid", [])}
    if len(gids)>1 or any(not re.fullmatch("[0-9]{1,10}", gid) or int(gid)>2_147_483_647 for gid in gids):
        raise InputError("Google Sheet 链接含无效或冲突的 gid")
    key = args[0].get("resourcekey", [""])[0]
    if key and not re.fullmatch("[a-zA-Z0-9_-]{1,256}", key):
        raise InputError("Google Sheet resourcekey 无效")
    return (published or path)[1], int(next(iter(gids))) if gids else None, key, bool(published)


def _allowed(url, private):
    p = urlsplit(url)
    host = p.netloc.lower()
    if p.scheme!="https" or len(url)>8192 or "\\" in url or any(ord(ch)<32 for ch in url):
        return False
    if private:
        return host=="sheets.googleapis.com"
    return host=="docs.google.com" or bool(re.fullmatch(r"(?:[a-z0-9-]+\.)+googleusercontent\.com", host))


@contextmanager
def _fetch(url, limit, token=None):
    """Never send cookies or ambient .netrc credentials. OAuth has no redirects."""
    # Public exports may spool to a short-lived file. API data stays in memory.
    sink = io.BytesIO() if token else SpooledTemporaryFile(max_size=8*MIB)
    with sink, requests.Session() as session:
        session.trust_env = False
        headers = {"Accept-Encoding":"identity"}
        if token:
            headers["Authorization"] = "Bearer " + token
        start = time.monotonic()
        try:
            for _ in range(4):
                if not _allowed(url, bool(token)):
                    raise InputError("已拒绝不受信任的 Google 导出跳转")
                session.cookies.clear()
                with session.get(url,headers=headers,stream=True,allow_redirects=False,timeout=(8, 30)) as response:
                    code = response.status_code
                    if code in (301,302,303,307,308):
                        target = response.headers.get("Location")
                        if token or not target:
                            raise InputError("已阻止 Google API 重定向，请检查访问权限")
                        url = urljoin(url, target)
                        if urlsplit(url).hostname == "accounts.google.com":
                            raise InputError("Google Sheet 需要登录，请通过 --google-token-env 指定 OAuth 令牌环境变量")
                        continue
                    if code!=200:
                        hint = "请检查文档权限和 OAuth 令牌" if code in (401,403,404) else "请稍后重试或使用本地 XLSX"
                        raise InputError(f"Google Sheet 读取失败（HTTP {code}），{hint}")
                    if int(response.headers.get("Content-Length","0")) > limit:
                        raise InputError(f"Google Sheet 响应超过 {limit//MIB} MiB，请分批导入")
                    for data in response.iter_content(64*1024):
                        if time.monotonic()-start>120:
                            raise InputError("Google Sheet 下载超时，请分批导入")
                        if sink.tell()+len(data)>limit:
                            raise InputError(f"Google Sheet 响应超过 {limit//MIB} MiB，请分批导入")
                        sink.write(data)
                    break
            else:
                raise InputError("Google Sheet 重定向次数过多")
        except requests.RequestException:
            raise InputError("Google Sheet 请求失败，请检查网络、访问权限及 OAuth 配置") from None
        sink.seek(0)
        yield sink


class _TabName(HTMLParser):
    """Match the public HTML sheet-button id, never guess from XLSX sheetId."""
    def __init__(self, gid):
        super().__init__()
        self.target = f"sheet-button-{gid}"
        self.tag = None
        self.has_tabs = False
        self.text = []

    def handle_starttag(self, tag, attrs):
        tab_id = dict(attrs).get("id") or ""
        if re.fullmatch("sheet-button-[0-9]+",tab_id):
            self.has_tabs = True
        if tab_id == self.target:
            self.tag = tag

    def handle_endtag(self, tag):
        if tag == self.tag:
            self.tag = None

    def handle_data(self, data):
        if self.tag:
            self.text.append(data)


def _public(key, gid, resource, published=False):
    base = "https://docs.google.com/spreadsheets/d/" + ("e/" if published else "") + key + "/"
    view = "pubhtml" if published else "htmlview"
    export = "pub" if published else "export"
    def download(kind):
        args = {**params, "output" if published else "format":kind}
        if published and kind=="csv":
            args["single"] = "true"
        return _fetch(base+export+"?"+urlencode(args), MAX_FILE)
    params = {"resourcekey":resource} if resource else {}
    title = None
    if gid is not None:
        params["gid"] = str(gid)
        parser = _TabName(gid)
        with _fetch(base+view+"?"+urlencode(params), 16*MIB) as src:
            parser.feed(src.read().decode("utf-8", errors="replace"))
            parser.close()
        title = "".join(parser.text).strip()
        if not title:
            if parser.has_tabs:
                raise InputError("Google Sheet 未找到指定 gid，请核对分享链接中的页签")
            # Google sometimes omits the switcher. Its CSV endpoint still
            # targets the requested gid and never merges other worksheets.
            with download("csv") as src:
                _check_public(src)
                yield from _csv(src, f"gid={gid}", ",")
            return
        del params["gid"]
    with download("xlsx") as src:
        _check_public(src)
        yield from _xlsx(src, title)


def _check_public(src):
    head = src.read(512).decode("utf-8-sig", errors="ignore").lstrip().lower()
    src.seek(0)
    if head.startswith(("<!doctype", "<html", "<head", "<script")):
        raise InputError("Google 返回登录页或错误页，请检查共享权限或使用 --google-token-env")


def _private(key, gid, env):
    if env=="CODEX_ACCESS_TOKEN":raise InputError("Codex 企业凭据不能用于 Google Sheets")
    if not re.fullmatch("[A-Za-z_][A-Za-z_0-9]*", env):
        raise InputError("--google-token-env 需要环境变量名")
    token = os.environ.get(env, "")
    if not re.fullmatch(r"[a-zA-Z0-9._~+/-]{1,8192}=*", token):
        raise InputError("Google OAuth 令牌环境变量为空或格式不正确")
    def api(**params):
        url = f"https://sheets.googleapis.com/v4/spreadsheets/{key}?"+urlencode(params)
        with _fetch(url, 16*MIB, token) as src:
            result = json.load(src)
        if not isinstance(result,dict):
            raise InputError("Google Sheets API 返回格式不正确")
        return result

    metadata = api(fields="sheets(properties(sheetId,title,gridProperties(rowCount,columnCount)))")
    all_tabs = [s["properties"] for s in metadata["sheets"] if "gridProperties" in s["properties"]]
    tabs = [s for s in all_tabs if gid is None or s["sheetId"]==gid]
    if not tabs or len(tabs)>MAX_TABS:
        raise InputError("未找到指定的 Google 工作表，或工作表超过读取上限")
    if sum(s["gridProperties"]["rowCount"] for s in tabs) > MAX_ROWS:
        raise InputError("Google Sheet 网格总行数过多，请缩减空行或分批导入")
    for tab in tabs:
        name, grid = tab["title"], tab["gridProperties"]
        if grid["columnCount"] > MAX_COLS:
            raise InputError(f"Google 工作表超过 {MAX_COLS} 列")
        size = min(2000, max(1, 100_000//max(1, grid["columnCount"])))
        quoted = "'" + name.replace("'", "''") + "'!"
        for start in range(1, grid["rowCount"]+1, size):
            end = min(grid["rowCount"], start+size-1)
            data = api(ranges=f"{quoted}{start}:{end}",
                       fields="sheets(properties(sheetId),data(startRow,rowData(values(hyperlink,formattedValue,userEnteredValue(formulaValue)))))")
            selected, = data["sheets"]
            if selected["properties"]["sheetId"]!=tab["sheetId"]:
                raise InputError("Google 工作表在读取期间发生变更，请重试")
            for block in selected.get("data", []):
                for i, row in enumerate(block.get("rowData", []), block.get("startRow", start-1)+1):
                    values = row.get("values", [])
                    if not start<=i<=end or len(values)>MAX_COLS:
                        raise InputError("Google 工作表数据超出请求范围")
                    cells = []
                    for cell in values:
                        link = cell.get("hyperlink", "")
                        formula = cell.get("userEnteredValue", {}).get("formulaValue","")
                        m = LINK.match(formula)
                        cells.append(link if link.lower().startswith(("http://","https://")) else
                                     m[1] if m else cell.get("formattedValue", ""))
                    yield name, i, cells


def _open(source, env):
    if "://" in source or source.startswith("//"):
        key, gid, resource, published = _source(source)
        if env is not None and not published:
            yield from _private(key, gid, env)
        else:
            yield from _public(key, gid, resource, published)
        return
    path = Path(source).expanduser()
    kind = path.suffix.lower()
    if kind not in (".csv",".tsv",".xlsx"):
        raise InputError("不支持此文件格式，请使用 XLSX、CSV、TSV 或 Google Sheet 分享链接")
    if not path.is_file():
        raise InputError("待导入文件不存在或不是普通文件")
    if path.stat().st_size > MAX_FILE:
        raise InputError(f"文件超过 {MAX_FILE//MIB} MiB，请分批导入")
    with path.open("rb") as src:
        if kind == ".xlsx":
            yield from _xlsx(src)
        else:
            yield from _csv(src, path.stem, "\t" if kind==".tsv" else None)


def iter_rows(source, token_env=None):
    """Yield tab, one-based row, string cells including headers. No model or video access."""
    try:
        for n, item in enumerate(_open(os.fspath(source), token_env), 1):
            if n>MAX_ROWS:
                raise InputError(f"待导入数据超过 {MAX_ROWS:,} 行，请拆分文件")
            yield item
    except InputError:
        raise
    except (BadZipFile, CompressionError, ET.ParseError, KeyError, IndexError, TypeError, ValueError, EOFError,
            NotImplementedError, OverflowError, OSError, AttributeError, RecursionError):
        raise InputError("文件或 Google 返回数据格式无效，请确认权限、文件完整性并重新导出 CSV 或 XLSX") from None
