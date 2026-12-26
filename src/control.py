"""Local cross-window coordination. A live lock owns one launch, not a saved job ID."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time

from history_index import RUN

LOCK=".scout-running.lock"
STATE=".scout-running.json"


def _read(root):
    # SIGKILL releases the lock even if the last JSON file survives. A nonce
    # prevents a delayed click from controlling a later resume of the same ID.
    path=root/LOCK
    try:
        with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),"rb") as owner:
            try:
                fcntl.flock(owner,fcntl.LOCK_SH|fcntl.LOCK_NB)
                return None
            except BlockingIOError:pass
            launch=owner.read(64).decode("ascii")
            if not re.fullmatch("[0-9a-f]{32}",launch) or (root/STATE).is_symlink():return None
            state=json.loads((root/STATE).read_text())
            if state["launch"]!=launch or not RUN.fullmatch(state["job"]):return None
            return state
    except (OSError,ValueError,KeyError,TypeError):return None


def current(root):
    state=_read(root)
    if state:
        # A second server has no local Campaign instance. The single-job
        # dashboard still reflects the current job of the owning server.
        state["campaign"]=False
    return state


def request(root,job,launch):
    state=current(root)
    if not state or not launch or (state["job"],state["launch"])!=(job,launch):
        raise ValueError("任务已结束或启动批次已变化，请刷新")
    flag=root/(".scout-pause-"+launch)
    try:
        try:os.close(os.open(flag,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600))
        except FileExistsError:pass
        # Only report success once the actual owner has accepted the signal.
        for _ in range(60):
            if not flag.exists():return {"ok":True}
            observed=current(root)
            if not observed or observed["launch"]!=launch:break
            time.sleep(.04)
    except OSError:pass
    raise ValueError("暂停尚未得到确认，请查看任务状态")


@contextmanager
def publish(panel,stop):
    if panel.cfg.get("demo"):
        yield
        return
    root=panel.folder.parent
    root.mkdir(parents=True,exist_ok=True)
    launch=panel.launch
    flag=root/(".scout-pause-"+launch)
    path=root/STATE
    finished=threading.Event()
    def check():
        if flag.exists():
            stop.set()
            flag.unlink(missing_ok=True)
    def update():
        state=panel.snapshot()
        state.update(launch=launch,pausing=stop.is_set())
        # Never expose config, tokens for the web session, or private API fields.
        with tempfile.NamedTemporaryFile(dir=root,prefix=".scout-publish-",delete=False) as f:
            tmp=Path(f.name)
            try:
                f.write(json.dumps(state,ensure_ascii=False,allow_nan=False).encode())
                f.flush()
                os.replace(tmp,path)
            finally:tmp.unlink(missing_ok=True)
        return state["revision"],state["pausing"]
    def heartbeat():
        last=None
        stamp=0
        while not finished.wait(.15):
            try:
                check()
                with panel.lock:revision=panel.data["revision"]
                key=(revision,stop.is_set())
                if key!=last or time.monotonic()-stamp>=2:
                    last=update()
                    stamp=time.monotonic()
            except (OSError,ValueError,TypeError):
                # A display write cannot invalidate a SQLite commit or lose a pause.
                last=None
    with os.fdopen(os.open(root/LOCK,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600),"r+b") as owner:
        try:fcntl.flock(owner,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise RuntimeError("已有任务在其他窗口运行，请等待该任务完成") from None
        if os.fstat(owner.fileno()).st_nlink!=1:raise RuntimeError("运行状态文件路径异常")
        owner.truncate(0)
        owner.write(launch.encode("ascii"))
        owner.flush()
        update()
        worker=threading.Thread(target=heartbeat,name="scout-control",daemon=True)
        worker.start()
        try:yield
        finally:
            finished.set()
            worker.join()
            try:
                check()
                path.unlink(missing_ok=True)
                owner.truncate(0)
            except OSError:pass
