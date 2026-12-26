"""Live files are replaceable projections. Only SQLite decides what was committed."""
from contextlib import contextmanager
import os
import shutil
import threading
from time import monotonic

import live_results
import live_workbook


def available(folder):
    def regular(path):return not path.is_symlink() and path.is_file()
    return dict(csv=regular(live_results.csv_path(folder)),stage=regular(folder/live_workbook.FILENAME))


@contextmanager
def download(folder,kind):
    if folder.is_symlink():raise FileNotFoundError
    if kind=="csv":
        if live_results.csv_path(folder).is_symlink():raise FileNotFoundError
        with live_results.snapshot(folder) as source:yield source
    elif kind=="stage":
        path=folder/live_workbook.FILENAME
        if not path.is_file() or path.is_symlink():raise FileNotFoundError
        with path.open("rb") as f:yield f,os.fstat(f.fileno()).st_size
    else:raise FileNotFoundError


def serve(handler,folder,kind):
    csv=kind=="csv"
    mime="text/csv; charset=utf-8" if csv else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    suffix="csv" if csv else "xlsx"
    started=False
    try:
        with download(folder,kind) as (stream,size):
            started=True
            handler.send_response(200)
            handler.send_header("Content-Type",mime)
            handler.send_header("Content-Disposition",f'attachment; filename="video-scout-{folder.name}.{suffix}"')
            handler.send_header("Content-Length",str(size))
            handler.send_header("Cache-Control","no-store")
            handler.send_header("Cross-Origin-Resource-Policy","same-origin")
            handler.send_header("X-Content-Type-Options","nosniff")
            handler.end_headers()
            shutil.copyfileobj(stream,handler.wfile)
    except OSError:
        if not started:handler.send_error(404)


class Outputs:
    """One CSV writer and one coalescing XLSX worker per active task."""
    interval=30
    batch=25
    cooldown=5

    def __init__(self,folder,cfg,records,log):
        self.folder,self.cfg,self.records,self.log=folder,cfg,records,log
        self.csv=live_results.CsvProjection(folder)
        self.csv_ok=False
        self.retry_csv=0
        self.count=sum(row.get("status")=="入选" for row in records)
        self.cv=threading.Condition()
        self.closing=False
        self.thread=None
        self._csv()
        if self.count:self._start()

    def _csv(self,row=None):
        if row is not None and monotonic()<self.retry_csv:return
        try:
            if self.csv_ok and row is not None:self.csv.append(row)
            else:self.csv.reset(self.records)
        except Exception:
            if self.csv_ok or row is None:
                self.log("item_error",role="export",code="csv_write",reason="CSV 写入失败，已保留数据库记录，将重建文件")
            self.csv_ok=False
            self.retry_csv=monotonic()+self.cooldown
        else:self.csv_ok=True
        self.log("projection",csv=self.csv_ok,csv_count=self.count if self.csv_ok else 0)

    def _start(self):
        if self.thread is not None:return
        t=threading.Thread(target=self._worker,name="scout-workbook",daemon=True)
        try:t.start()
        except RuntimeError:
            self.log("item_error",role="export",code="stage_worker",reason="阶段工作簿线程启动失败，保留已提交结果")
        else:self.thread=t

    def accepted(self,row):
        # Called on the coordinator thread, only after the durable commit.
        self.count+=1
        self._csv(row)
        self._start()
        with self.cv:self.cv.notify()

    def _worker(self):
        published=-1
        last=None
        failed=False
        while True:
            with self.cv:
                while not self.closing:
                    if self.count==published:
                        self.cv.wait()
                        continue
                    if last is None:break
                    interval=self.cooldown if not failed and self.count-published>=self.batch else self.interval
                    wait=last+interval-monotonic()
                    if wait<=0:break
                    self.cv.wait(timeout=wait)
                final=self.closing
            try:
                stats=live_workbook.publish(self.folder,self.cfg,self.folder.name)
                published=stats["count"]
                self.log("projection",stage=True,stage_count=published,stage_checked=stats["checked"])
                failed=False
            except Exception:
                if not failed:
                    self.log("item_error",role="export",code="stage_write",
                             reason="阶段工作簿更新失败，保留上一版，已提交数据仍可恢复")
                failed=True
            last=monotonic()
            if final:return

    def close(self):
        if not self.csv_ok:self._csv()
        with self.cv:
            self.closing=True
            self.cv.notify()
        if self.thread:self.thread.join()
