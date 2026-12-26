"""Exact historical ID exclusion, before any model, search or preview request."""
import html
import json
import re
import sqlite3, time, os, tempfile
from contextlib import closing
from source_index import Inventory
from pathlib import Path

from import_rows import InputError, iter_rows
from verify import identity

RUN = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")
URL = re.compile(r"""(?<![\w./@-])(?:https?://|(?:www\.|m\.)?(?=youtu(?:be\.com|\.be)/|bilibili\.com/|vimeo\.com/))[^\s"'()<>，；。、【】（）,]+""",re.I)
UID = re.compile(r"(?:(YouTube):([\w-]{11})|B站:((?:BV[A-Za-z0-9]{10}|av\d{1,14})(?:\?p=[1-9]\d{0,3})?)|央视:(?:VID[A-Za-z0-9]+|[a-f0-9]{32})|Vimeo:\d+|Olympics:[a-zA-Z0-9_-]+)",re.ASCII)
HEADERS = {"youtubeid":"YouTube","youtubevideoid":"YouTube","ytid":"YouTube","youtube视频id":"YouTube",
           "bvid":"B站","bv号":"B站","b站id":"B站","vimeoid":"Vimeo","视频id":"auto","videoid":"auto"}


def sessions(root):
    if not root.is_dir():return
    for path in sorted(root.iterdir(),reverse=True):
        if not RUN.fullmatch(path.name) or path.is_symlink():continue
        try:
            if any((path/f).is_symlink() for f in ("config.json","report.json","checkpoint.json","trace.jsonl")):
                continue
            if (path/"config.json").is_file():
                config=json.loads((path/"config.json").read_text())
            elif (path/"checkpoint.json").is_file():
                config=json.loads((path/"checkpoint.json").read_text()).get("config")
                if not config:config=json.loads((path/"report.json").read_text())["config"]
            else:
                config=json.loads((path/"report.json").read_text())["config"]
            if config.get("demo") or not config.get("topic"):continue
            if "campaign" not in config and not config.get("campaign_topics") and config.get("scope"):
                # Early resume builds dropped the group flag. Require an exact
                # match with the saved launch event before proposing successors.
                try:
                    with (path/"trace.jsonl").open("rb") as trace:
                        start=json.loads(trace.readline(65536))
                    params=start.get("parameters",{})
                    if (start.get("event")=="start" and params.get("campaign") is True and
                            all(params.get(k)==config[k] for k in ("scope","topic"))):
                        config["campaign"]=True
                except (OSError,ValueError,AttributeError,TypeError):pass
            yield path.name,config
        except (ValueError,OSError,AttributeError,KeyError,TypeError):continue


def resolve(root,name):
    if name!="latest" and not RUN.fullmatch(name):raise ValueError("请输入任务 ID 或 latest")
    for job,config in sessions(root):
        if name in (job,"latest"):return job,config
    raise ValueError("未找到任务，请先用 --list-sessions 查看本机记录")


def list_sessions(root):
    found=False
    for job,c in sessions(root):
        found=True
        try:
            state=json.loads((root/job/"checkpoint.json").read_text())
            progress=state["progress"]
            detail=f'入选 {progress["count"]} 条 · {progress["seconds"]/3600:,.2f} 小时 · 第 {state["round"]}/{c["rounds"]} 轮'
        except (OSError,ValueError,KeyError,TypeError):detail="暂无进度摘要"
        kind="可续跑" if (root/job/"config.json").is_file() else "旧报告，可作增量基线"
        print(job,c["topic"],detail,kind)
    if not found:print("暂无可用历史任务。")


def valid_id(text):
    if UID.fullmatch(text):
        return text.removesuffix("?p=1") if text.startswith("B站:") else text


def row_ids(cells,columns):
    found=set()
    for i,cell in enumerate(cells):
        text=html.unescape(cell.strip())
        if not text:continue
        if ":" in text and (uid:=valid_id(text)):found.add(uid)
        if "/" in text:
            for match in URL.finditer(text):
                url=match[0].rstrip(".,;:!?]}")
                ref=identity(url if "://" in url else "https://"+url)
                if ref:found.add(ref[0]+":"+ref[1])
        if i in columns:
            platform=columns[i]
            if platform=="auto":
                if re.fullmatch(r"BV[A-Za-z0-9]{10}|av[0-9]{1,14}",text):platform="B站"
                elif re.fullmatch(r"[A-Za-z0-9_-]{11}",text):platform="YouTube"
            if uid:=valid_id(platform+":"+text):found.add(uid)
    return found


def imported_rows(source,token_env,inventory=None):
    tab=None
    own=False
    for sheet,n,cells in iter_rows(source,token_env):
        if sheet!=tab:
            tab,columns=sheet,{}
            audit=cells[:4]==["编号","结果","平台","原页或搜索标题"] and cells[9:11]==["规范链接","页面标识"]
        if inventory and not inventory.add(sheet,n,cells):
            yield set()
            continue
        if audit:
            # Selected alone (gid), or moved to the beginning of a workbook.
            if not own and cells[1:2]==["入选"]:yield row_ids(cells[9:11],{})
            continue
        # Do not index rejected rows or incidental URLs in our own audit reports.
        if sheet=="达标概览" and n==2 and cells[1:2]==["视频主题寻源"]:own=True
        if sheet=="入选视频" and cells[:3]==["序号","原视频标题","平台"]:own=True
        if own:
            if sheet in {"达标概览","核验记录","规划记忆","渠道记录","模型用量"}:continue
            if sheet=="入选视频" and len(cells)>=10:
                cells=[cells[5],cells[9],*cells[20:21]]
        if n<=10 and not columns:
            columns={i:HEADERS[key] for i,x in enumerate(cells)
                     if (key:=re.sub(r"[\s_-]+","",x.casefold())) in HEADERS}
        yield row_ids(cells,columns)


def session_rows(root,job):
    """Prefer durable committed results, even after interruption. Inherit previous baselines."""
    job,_=resolve(root,job)
    path=root/"memory.sqlite3"
    if path.is_file():
        db=sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)
        try:
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "existing_ids" in tables:
                for uid, in db.execute("SELECT uid FROM existing_ids WHERE job=?",(job,)):
                    yield {uid}
            if "results" in tables and db.execute("SELECT 1 FROM results WHERE job=? LIMIT 1",(job,)).fetchone():
                for data, in db.execute("SELECT data FROM results WHERE job=?",(job,)):
                    row=json.loads(data)
                    if row.get("status")=="入选":yield record_ids(row)
                return
        finally:db.close()
    try:
        report=json.loads((root/job/"report.json").read_text())
        for r in report["records"]:
            if r.get("status")=="入选":yield record_ids(r)
    except (ValueError,OSError,KeyError,TypeError):
        raise InputError("指定任务缺少已提交结果，请检查 SQLite 断点或 report.json") from None


def record_ids(row):
    return row_ids([row.get(k) or "" for k in ("url","uid","origin_uid","page_alias")],{})


def matches(mem,row):
    if not getattr(mem,"job",None):return False
    return bool(mem.db.execute("""SELECT 1 FROM existing_ids
        WHERE job=? AND uid IN (?,?,?) LIMIT 1""",
        (mem.job,row.get("uid"),row.get("origin_uid"),row.get("page_alias"))).fetchone())


def build(db,job,root,inputs,prior,log,*,cfg=None,details=False):
    """Caller owns the transaction. Never store paths, sheet contents, tokens or share URLs."""
    files,parents,token_env=inputs
    info={k:prior.get(k,0) for k in ("sources","rows","duplicates","unmatched","indexed")}
    cfg=cfg or {}
    if not (files or parents or prior):
        if cfg.get("work_filter") or cfg.get("channel_filter"):raise InputError("请先提供需要排除的历史清单")
        return {}
    inventory=Inventory(db,job)

    info["sources"]+=len(files)+len(parents)
    def announce(status):log("history_index",status=status,**info)
    announce("building")
    try:
        db.execute("CREATE TEMP TABLE IF NOT EXISTS incoming(uid TEXT PRIMARY KEY) WITHOUT ROWID")
        db.execute("DELETE FROM incoming")
        count=0
        for i,src in enumerate([*files,*parents],1):
            sheet=i<=len(files)
            inventory.start_file()
            iterator=imported_rows(src,token_env,inventory) if sheet else session_rows(root,src)
            before_items=inventory.hits,len(inventory.works.rows)
            if not sheet:
                # Reuse earlier exclusions along with the previous accepted IDs.
                db.execute("INSERT OR IGNORE INTO source_keys SELECT ?,kind,skey FROM source_keys WHERE job=?",(job,src))
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_revisions'").fetchone():
                    db.execute("INSERT OR IGNORE INTO work_rows SELECT ?,row_hash,work_hash FROM work_rows WHERE job=?",(job,src))
                    db.execute("INSERT OR IGNORE INTO work_aliases SELECT ?,term FROM work_aliases WHERE job=?",(job,src))
                    db.execute("INSERT OR REPLACE INTO work_revisions SELECT ?,revision FROM work_revisions WHERE job=?",(job,src))
            before=count
            try:
                for ids in iterator:
                    info["rows"]+=1
                    if not ids:info["unmatched"]+=1
                    count+=len(ids)
                    db.executemany("INSERT OR IGNORE INTO incoming VALUES(?)",((uid,) for uid in ids))
                    if info["rows"]%5000==0:
                        info["indexed"]=prior.get("indexed",0)+db.execute("SELECT count(*) FROM incoming").fetchone()[0]
                        announce("building")
            except InputError as exc:
                raise InputError(f"历史来源 {i} 读取失败，{exc}") from None
            if count==before and sheet:
                has_other=inventory.hits>before_items[0] or len(inventory.works.rows)>before_items[1]
                if has_other and (details or cfg.get("work_filter") or cfg.get("channel_filter")):continue
                if has_other:raise InputError("仅识别到作品、频道或播放列表，未找到视频 ID。请明确选择按作品或频道排重")
                raise InputError(f"历史来源 {i} 没有可识别的视频链接或 ID，已停止启动")
        added=db.execute("INSERT OR IGNORE INTO existing_ids SELECT ?,uid FROM incoming",(job,)).rowcount
        info["duplicates"]+=count-added
        info["indexed"]=db.execute("SELECT COUNT(*) FROM existing_ids WHERE job=?",(job,)).fetchone()[0]
        db.execute("DROP TABLE incoming")
        inventory.finish(info,details)
        if cfg.get("work_filter") and not info["works"]:raise InputError("未识别到可排重的作品名，已停止启动")
        if cfg.get("channel_filter"):
            if info["conflicts"]:raise InputError("频道 ID 与频道链接冲突，请核对输入")
            if not info["channels"]:raise InputError("未识别到可排重的 YouTube 频道 ID")
        return info
    except Exception:
        announce("error")
        raise


def take_inputs(cfg):
    return cfg.pop("existing",[]),cfg.pop("continue_from",[]),cfg.pop("google_token_env",None)


def preflight(root,cfg):
    """No search, model or live task database. Optional atomic local SQLite export."""
    start=time.monotonic()
    out=Path(cfg["index_output"]).expanduser() if cfg.get("index_output") else None
    if out and (out.exists() or out.is_symlink() or out.suffix!=".sqlite3"):
        raise InputError("请选择尚不存在的 .sqlite3 文件，避免覆盖原数据")
    with closing(sqlite3.connect("")) as db:
        with db:
            db.execute("CREATE TABLE existing_ids(job TEXT,uid TEXT,PRIMARY KEY(job,uid))")
            info=build(db,"preflight",root,take_inputs(dict(cfg)),{},lambda *a,**k:None,cfg=cfg,details=True)
        if out:
            with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
                source=Path(tmp)/"inventory.sqlite3"
                with closing(sqlite3.connect(source)) as dest:
                    db.backup(dest)
                    if dest.execute("PRAGMA integrity_check").fetchone()!=("ok",):raise InputError("索引完整性检查未通过")
                source.chmod(0o600)
                os.link(source,out)
    info["seconds"]=round(time.monotonic()-start,3)
    print(f'索引预检 · {info["sources"]} 个来源 · 读取 {info["rows"]:,} 行 · {info["data_rows"]:,} 行数据 · {info["seconds"]:g} 秒')
    for sheet in info["sheets"]:
        print(f'  {sheet["name"]} · {sheet["rows"]:,} 行，数据 {sheet["data_rows"]:,} 行')
    print(f'视频 ID {info["videos"]:,} 个，其中 YouTube {info["yt_videos"]:,} 个。'
          f'独立 YouTube 频道 {info["channels"]:,} 个，播放列表 {info["playlists"]:,} 个。')
    print(f'作品 {info["works"]:,} 个，规范名及变体 {info["aliases"]:,} 个。'
          f'来源 ID 跨行重复 {info["duplicate_rows"]:,} 次，频道冲突 {info["conflicts"]:,} 行。')
    print("已保存独立索引。" if out else "临时索引已关闭。","频道与播放列表未展开。未搜索视频，未调用模型。")
    return info
