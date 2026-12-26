"""Synthetic sheets and mock HTTP only. Never read actual credentials or Drive."""
import io
import json
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

import pytest

import import_rows as reader
from import_rows import iter_rows, InputError


URL = "https://docs.google.com/spreadsheets/d/demo_ABC-123/edit"
VIDEO = "https://www.youtube.com/watch?v=demo1234567"
VIDEO2 = "https://www.bilibili.com/video/BV1234567890/?p=2"


@pytest.fixture(autouse=True)
def http(monkeypatch):
    calls, queue = [], []
    class MockResponse:
        def __init__(self, buf, status=200, headers=None):
            self.buf = buf
            self.headers = headers or {}
            self.status_code = status
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def iter_content(self, chunk):
            yield self.buf[:5]
            yield self.buf[5:]

    def get(session, url, **options):
        assert not session.trust_env and not session.cookies
        assert options["allow_redirects"] is False and options["stream"]
        calls.append((url,options["headers"]))
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, tuple):
            return MockResponse(*reply)
        if isinstance(reply, dict):
            reply = json.dumps(reply).encode()
        return MockResponse(reply)
    monkeypatch.setattr(reader.requests.Session, "get", get)
    return calls, queue


def workbook(stream=False):
    xlsxwriter = pytest.importorskip("xlsxwriter")
    out = io.BytesIO()
    with xlsxwriter.Workbook(out, {"constant_memory": stream}) as wb:
        a = wb.add_worksheet("体操")
        a.write("A1", "标题")
        a.write("D1", "链接")
        a.write_rich_string("A3", "平衡", wb.add_format({"bold":True}), "木")
        a.write_url("D3", VIDEO, string="点此查看")
        a.write_formula("E3", '=HYPERLINK("'+VIDEO2+'","B 站")', None, "B 站")
        a.write_formula("F3", '=HYPERLINK("https://example.com/"&A3,"动态")', None, "动态")
        b = wb.add_worksheet("游泳")
        b.write("B1","泳池")
        b.write("C2", 123)
        b.write_string("G2", VIDEO)
    return out.getvalue()


@pytest.mark.parametrize("stream",[True,False])
def test_sparse_and_hyperlink(tmp_path,stream,http):
    path = tmp_path/"example.xlsx"
    path.write_bytes(workbook(stream))
    assert list(iter_rows(str(path))) == [
        ("体操",1,["标题","","","链接"]),("体操",3,["平衡木","","",VIDEO,VIDEO2,"动态"]),
        ("游泳",1,["","泳池"]),("游泳",2,["","","123","","","",VIDEO])]
    assert not http[0]


@pytest.mark.parametrize("encoding",["utf-8","utf-8-sig","gb18030","utf-16"])
@pytest.mark.parametrize("sep",[",","\t",";"])
def test_local_csv_encoding_alignment(tmp_path,encoding,sep):
    path = tmp_path/"花样游泳.CSV"
    path.write_bytes((sep.join(["标题","","链接"])+"\r\n"+sep.join(['"上下\n两行"',"",VIDEO])+"\r\n").encode(encoding))
    assert list(iter_rows(path, "IGNORED_FOR_LOCAL")) == [
        ("花样游泳",1,["标题","","链接"]), ("花样游泳",2,["上下\n两行","",VIDEO])]


def test_csv_static_formula_and_limits(tmp_path, monkeypatch):
    path = tmp_path/"foo.tsv"
    path.write_text('标题\t链接\nA\t=HYPERLINK("'+VIDEO+'";"点此查看")\n')
    assert list(iter_rows(path))[-1] == ("foo",2,["A",VIDEO])
    monkeypatch.setattr(reader, "MAX_ROWS", 1)
    with pytest.raises(InputError, match="拆分文件"):
        list(iter_rows(path))
    monkeypatch.setattr(reader, "MAX_FILE", 10)
    with pytest.raises(InputError, match="文件超过"):
        list(iter_rows(path))
    with pytest.raises(InputError, match="不存在"):
        list(iter_rows(tmp_path/"missing.csv"))
    with pytest.raises(InputError, match="不支持"):
        list(iter_rows(tmp_path/"book.xlsm"))


def test_bad_xml_and_oversized(tmp_path,monkeypatch):
    path = tmp_path/"bad.xlsx"
    normal = workbook()
    with ZipFile(io.BytesIO(normal)) as src, ZipFile(path, "w") as bad:
        for name in src.namelist():
            value = src.read(name)
            if name=="xl/workbook.xml":
                value = b"<!DOCTYPE foo>"+value
            bad.writestr(name,value)
    with pytest.raises(InputError, match="XML 声明"):
        list(iter_rows(path))
    monkeypatch.setattr(reader,"MAX_ZIP",128)
    with pytest.raises(InputError, match="压缩包"):
        list(iter_rows(path))
    path.write_bytes(b"corrupt")
    with pytest.raises(InputError,match="格式无效"):
        list(iter_rows(path))


def test_public_all_and_gid(http):
    calls, queue = http
    queue.extend([(b"",302,{"Location":"https://doc-abc-sheets.googleusercontent.com/ok"}), workbook()])
    assert [s for s,_,_ in iter_rows(URL+"?foo=secret")] == ["体操","体操","游泳","游泳"]
    assert calls[0][0].endswith("/export?format=xlsx")
    assert all("Authorization" not in h for _,h in calls)
    queue.extend(['<li id="sheet-button-0">体操</li><li id="sheet-button-392"><a>游泳</a></li>'.encode(), workbook()])
    assert [s for s,_,_ in iter_rows(URL+"?gid=392#gid=392")] == ["游泳","游泳"]
    assert "gid=392" in calls[2][0]
    queue.extend([b"no-tabs", b"col1,col2\n1,2"])
    assert list(iter_rows(URL+"#gid=0"))[-1] == ("gid=0",2,["1","2"])
    assert "gid=0" in calls[-1][0] and "format=csv" in calls[-1][0]


@pytest.mark.parametrize("url",[
    "http://docs.google.com/spreadsheets/d/foo", "https://docs.google.com./spreadsheets/d/key",
    "https://docs.google.com:8443/spreadsheets/d/foo", "https://evil@docs.google.com/spreadsheets/d/foo",
    "https://docs.google.com@localhost/spreadsheets/d/foo", "https://docs.google.com.evil.net/spreadsheets/d/key",
    "https://127.0.0.1/some.csv", "file:///tmp/something.csv", URL+"?gid=2#gid=3", URL+"#gid=-1",
    URL+"?resourcekey=abc%0a", URL+"#gid=22x", "https://docs.google.com/spreadsheets/d/%2F..%2Ffoo/edit"])
def test_no_untrusted_requests(url, http):
    with pytest.raises(InputError):
        list(iter_rows(url))
    assert not http[0]


def test_public_redirect_and_login_response_and_limit(http,monkeypatch):
    calls, queue = http
    queue.extend([(b"",302,{"Location":"https://evil.net/download"}),
                  b"<!DOCTYPE html><html>Login",
                  (b"",403,{}), b"X"*32])
    for message in ["不受信任","登录","403"]:
        with pytest.raises(InputError, match=message):
            list(iter_rows(URL))
    monkeypatch.setattr(reader,"MAX_FILE",10)
    with pytest.raises(InputError,match="响应超过"):
        list(iter_rows(URL))
    assert len(calls)==4


def test_private_scoped_multitab_paginated_and_sparse(http,monkeypatch):
    calls, queue = http
    token = "TEST-TOKEN_ONLY"
    monkeypatch.setenv("TEST_SHEETS_TOKEN",token)
    def meta(i,name,n):
        return {"properties":{"sheetId":i,"title":name,"gridProperties":{"rowCount":n,"columnCount":15}}}
    metadata = {"sheets":[meta(0,"X",1),meta(9,"A'B",2003)]}
    def data(i,offset,values):
        return {"sheets":[{"properties":{"sheetId":i},"data":[{"startRow":offset,"rowData":[{"values":values}]}]}]}
    a = data(0,0,[{"formattedValue":"A"}])
    b = data(9,0,[{"formattedValue":"B"},{},{"hyperlink":VIDEO,"formattedValue":"查看"}])
    c = data(9,2000,[{"userEnteredValue":{"formulaValue":'=HYPERLINK("'+VIDEO2+'","链接")'}}])
    queue.extend([metadata,a,b,c])
    assert list(iter_rows(URL,"TEST_SHEETS_TOKEN")) == [
        ("X",1,["A"]),("A'B",1,["B","",VIDEO]),("A'B",2001,[VIDEO2])]
    assert parse_qs(urlsplit(calls[-1][0]).query)["ranges"] == ["'A''B'!2001:2003"]
    queue.extend([metadata,b,c])
    assert [s for s,_,_ in iter_rows(URL+"?gid=9","TEST_SHEETS_TOKEN")] == ["A'B","A'B"]
    assert all(urlsplit(url).netloc=="sheets.googleapis.com" and token not in url
               and headers["Authorization"]=="Bearer "+token for url,headers in calls)


def test_missing_token_and_redirect_never_retries_or_echoes(http,monkeypatch):
    calls, queue = http
    monkeypatch.delenv("TEST_TOKEN", raising=False)
    with pytest.raises(InputError,match="环境变量"):
        list(iter_rows(URL,"TEST_TOKEN"))
    assert not calls
    tok = "secret_placeholder"
    monkeypatch.setenv("TEST_TOKEN",tok)
    queue.extend([(b"",302,{"Location":"https://evil.com/"+tok}),reader.requests.RequestException(tok)])
    for message in ("重定向","请求失败"):
        with pytest.raises(InputError,match=message) as e:
            list(iter_rows(URL,"TEST_TOKEN"))
        assert tok not in str(e.value)
    assert len(calls)==2 and all(urlsplit(u).netloc=="sheets.googleapis.com" for u,_ in calls)
