"""SQLite 热写：docs/specs/data-lake-windows.md §3。

PRAGMA：WAL、synchronous=NORMAL、cache_size=-65536、busy_timeout=5000、
journal_size_limit=67108864、temp_store=MEMORY、mmap_size=0、page_size 默认 4096；
写连接 wal_autocheckpoint=0，由专用线程每 90–120 s 做 PASSIVE checkpoint，关闭时 TRUNCATE。

锁隔离设计：
- 每个数据库文件只有一个写线程、一个写连接。调用方（采集回调、asyncio 循环、HTTP 处理）只往队列里放任务，
  `submit()` 永不阻塞；需要结果时 `await execute()` 拿到 asyncio Future，等待不占事件循环。
- 写线程把队列里的任务按时间窗/条数合批，一个事务提交，持锁时间最短。
- 读走独立的只读连接（每线程一个，`query_only`），通过 `asyncio.to_thread` 调用，WAL 下读不阻塞写。
- 绝不手动删除 -wal / -shm。
"""
from __future__ import annotations

import asyncio
import logging
import queue
import sqlite3
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

log = logging.getLogger(__name__)

COMMON_PRAGMAS = (
    "PRAGMA busy_timeout=5000",
    "PRAGMA cache_size=-65536",
    "PRAGMA temp_store=MEMORY",
    "PRAGMA mmap_size=0",
)
WRITER_PRAGMAS = (
    "PRAGMA journal_mode=WAL",
    "PRAGMA synchronous=NORMAL",
    "PRAGMA journal_size_limit=67108864",
    "PRAGMA wal_autocheckpoint=0",
)

_STOP = object()


@dataclass
class _Job:
    fn: Callable[[sqlite3.Connection], Any]
    fut: Future | None = None


@dataclass
class WriterStats:
    jobs_done: int = 0
    batches: int = 0
    errors: int = 0
    max_batch: int = 0
    last_checkpoint: tuple | None = None  # (busy, log_frames, checkpointed)
    last_checkpoint_at: float | None = None
    queue_high_water: int = 0
    last_error: str | None = None


class SqliteStore:
    """一个数据库文件 = 一个写线程 + 一个 checkpoint 线程 + 每线程只读连接。"""

    def __init__(self, path: Path, *, checkpoint_interval_s: float = 105.0,
                 batch_max: int = 500, batch_window_ms: float = 20.0, name: str | None = None):
        self.path = Path(path)
        self.name = name or self.path.name
        self.checkpoint_interval_s = checkpoint_interval_s
        self.batch_max = batch_max
        self.batch_window_s = batch_window_ms / 1000.0
        self.stats = WriterStats()
        self._q: queue.SimpleQueue = queue.SimpleQueue()
        self._local = threading.local()
        self._started = threading.Event()
        self._stop_evt = threading.Event()
        self._writer: threading.Thread | None = None
        self._ckpt: threading.Thread | None = None
        self._start_error: BaseException | None = None

    # ---------------- 生命周期 ----------------
    def start(self) -> "SqliteStore":
        if not self.path.parent.is_dir():  # §8.5：不自动建目录
            raise FileNotFoundError(f"数据库目录不存在: {self.path.parent}")
        self._writer = threading.Thread(target=self._writer_loop, name=f"sqlite-writer:{self.name}", daemon=True)
        self._writer.start()
        self._started.wait()
        if self._start_error:
            raise self._start_error
        self._ckpt = threading.Thread(target=self._checkpoint_loop, name=f"sqlite-ckpt:{self.name}", daemon=True)
        self._ckpt.start()
        return self

    def close(self, timeout: float | None = 30.0) -> None:
        """排空队列 → 写线程退出前 TRUNCATE checkpoint（§3：收盘后做一次 TRUNCATE）。"""
        self._stop_evt.set()
        if self._writer and self._writer.is_alive():
            self._q.put(_STOP)
            self._writer.join(timeout)
        if self._ckpt and self._ckpt.is_alive():
            self._ckpt.join(timeout)

    # ---------------- 写 ----------------
    def submit(self, fn: Callable[[sqlite3.Connection], Any]) -> Future:
        """非阻塞入队。返回 concurrent Future（调用方可以不管）。"""
        if self._stop_evt.is_set():
            raise RuntimeError(f"{self.name} 已关闭")
        fut: Future = Future()
        self._q.put(_Job(fn, fut))
        qs = self._q.qsize()
        if qs > self.stats.queue_high_water:
            self.stats.queue_high_water = qs
        return fut

    def submit_sql(self, sql: str, params: Iterable | None = None) -> Future:
        return self.submit(lambda c: c.execute(sql, tuple(params or ())).rowcount)

    def submit_many(self, sql: str, rows: list[tuple]) -> Future:
        return self.submit(lambda c: c.executemany(sql, rows).rowcount)

    async def execute(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        return await asyncio.wrap_future(self.submit(fn))

    def _open_writer(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=5.0)
        for p in COMMON_PRAGMAS + WRITER_PRAGMAS:
            con.execute(p)
        return con

    def _writer_loop(self) -> None:
        try:
            con = self._open_writer()
        except BaseException as e:  # noqa: BLE001
            self._start_error = e
            self._started.set()
            return
        self._started.set()
        stop = False
        while not stop:
            first = self._q.get()
            if first is _STOP:
                break
            batch = [first]
            deadline = time.monotonic() + self.batch_window_s
            while len(batch) < self.batch_max:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    item = self._q.get(timeout=remaining)
                except queue.Empty:
                    break
                if item is _STOP:
                    stop = True
                    break
                batch.append(item)
            self._run_batch(con, batch)
        # 排空残余
        rest = []
        while True:
            try:
                item = self._q.get_nowait()
            except queue.Empty:
                break
            if item is not _STOP:
                rest.append(item)
        if rest:
            self._run_batch(con, rest)
        try:
            self.stats.last_checkpoint = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            self.stats.last_checkpoint_at = time.time()
        except sqlite3.Error as e:
            log.warning("%s TRUNCATE checkpoint 失败: %s", self.name, e)
        con.close()

    def _run_batch(self, con: sqlite3.Connection, batch: list[_Job]) -> None:
        """一个事务跑完一批；单个任务失败用 SAVEPOINT 回滚自身，不连累同批其他任务。"""
        results: list[tuple[_Job, Any, BaseException | None]] = []
        try:
            con.execute("BEGIN IMMEDIATE")
            for job in batch:
                con.execute("SAVEPOINT j")
                try:
                    r = job.fn(con)
                    con.execute("RELEASE j")
                    results.append((job, r, None))
                except BaseException as e:  # noqa: BLE001
                    con.execute("ROLLBACK TO j")
                    con.execute("RELEASE j")
                    results.append((job, None, e))
            con.execute("COMMIT")
        except BaseException as e:  # noqa: BLE001 — 整批失败（如磁盘错误）
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            results = [(j, None, e) for j in batch]
        self.stats.batches += 1
        self.stats.max_batch = max(self.stats.max_batch, len(batch))
        for job, r, err in results:
            self.stats.jobs_done += 1
            if err is not None:
                self.stats.errors += 1
                self.stats.last_error = f"{type(err).__name__}: {err}"
                log.warning("%s 写任务失败: %s", self.name, err)
            if job.fut is not None and not job.fut.done():
                job.fut.set_exception(err) if err is not None else job.fut.set_result(r)

    # ---------------- checkpoint ----------------
    def checkpoint_passive(self) -> tuple | None:
        con = sqlite3.connect(self.path, isolation_level=None, timeout=5.0)
        try:
            con.execute("PRAGMA busy_timeout=5000")
            r = con.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            self.stats.last_checkpoint, self.stats.last_checkpoint_at = r, time.time()
            return r
        finally:
            con.close()

    def _checkpoint_loop(self) -> None:
        while not self._stop_evt.wait(self.checkpoint_interval_s):
            try:
                self.checkpoint_passive()
            except sqlite3.Error as e:
                log.warning("%s PASSIVE checkpoint 失败: %s", self.name, e)

    # ---------------- 读 ----------------
    def _reader(self) -> sqlite3.Connection:
        con = getattr(self._local, "con", None)
        if con is None:
            con = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=5.0)
            for p in COMMON_PRAGMAS:
                con.execute(p)
            con.execute("PRAGMA query_only=ON")
            con.row_factory = sqlite3.Row
            self._local.con = con
        return con

    def query(self, sql: str, params: Iterable | None = None) -> list[sqlite3.Row]:
        """同步读（在工作线程里调用）。"""
        return self._reader().execute(sql, tuple(params or ())).fetchall()

    def iter_query(self, sql: str, params: Iterable | None = None, chunk: int = 5000):
        """同步分块读（工作线程里调用，大表不一次性 fetchall）。"""
        cur = self._reader().execute(sql, tuple(params or ()))
        while True:
            rows = cur.fetchmany(chunk)
            if not rows:
                return
            yield from rows

    async def aquery(self, sql: str, params: Iterable | None = None) -> list[sqlite3.Row]:
        return await asyncio.to_thread(self.query, sql, params)

    def snapshot(self) -> dict:
        s = self.stats
        return {
            "path": str(self.path), "queue": self._q.qsize(), "queue_high_water": s.queue_high_water,
            "jobs_done": s.jobs_done, "batches": s.batches, "max_batch": s.max_batch, "errors": s.errors,
            "last_error": s.last_error, "last_checkpoint": list(s.last_checkpoint) if s.last_checkpoint else None,
            "last_checkpoint_at": s.last_checkpoint_at,
            "writer_alive": bool(self._writer and self._writer.is_alive()),
        }
