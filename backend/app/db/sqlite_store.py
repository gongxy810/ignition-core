"""SQLite 热写：docs/specs/data-lake-windows.md §3。

PRAGMA：WAL、synchronous=NORMAL、cache_size=-65536、busy_timeout=5000、
journal_size_limit=67108864、temp_store=MEMORY、mmap_size=0、page_size 默认 4096；
写连接 wal_autocheckpoint=0，由专用线程每 90–120 s 做 PASSIVE checkpoint，关闭时 TRUNCATE。

锁隔离设计：
- 每个数据库文件只有一个写线程、一个写连接。调用方（采集回调、asyncio 循环、HTTP 处理）只往队列里放任务，
  `submit()` 永不阻塞；需要结果时 `await execute()` 拿到 asyncio Future，等待不占事件循环。
- 写线程把队列里的任务按时间窗/条数合批，一个事务提交，持锁时间最短。
- 读走独立的只读连接（每线程一个，`query_only`），通过 `asyncio.to_thread` 调用，WAL 下读不阻塞写。
- 写遇到 BUSY / LOCKED：整批回滚后指数退避重试（顺序不变，后面的任务在内存队列里等），绝不因一次锁超时丢批次；
  重试用尽才把异常交给调用方（flow_live 由 OrderflowService 落补录文件）。任务函数因此可能被执行多次，只应写库、不应有别的副作用。
- checkpoint 永远让路：常态 PASSIVE（不拿写锁、不等读者）；WAL 超过紧急线且已基本追平时，才用 RESTART_BUSY_MS 的极短等待试一次
  RESTART，拿不到立刻放弃、下一轮再试。
- 绝不手动删除 -wal / -shm。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import queue
import random
import re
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

# 单表 "SELECT cols FROM t WHERE ... [ORDER BY rowid]" 可改写成按 rowid 分页的短读事务（见 iter_query）。
_PAGEABLE = re.compile(r"^\s*SELECT\s+(?P<cols>.+?)\s+FROM\s+(?P<tbl>\w+)\s+WHERE\s+(?P<where>.+?)"
                       r"(?:\s+ORDER\s+BY\s+rowid\s*)?$", re.I | re.S)
# -wal 超过此大小 → 紧急 checkpoint(RESTART)；2026-12-16 事故：WAL 被长读事务钉住涨到 33GB
WAL_EMERGENCY_BYTES = 256 * 1024 * 1024
READ_DRAIN_S = 0.25           # 紧急 checkpoint 前最多等本库读者（分页读块）退场的时间；期间新读块排队，checkpoint 后放行
RESTART_BUSY_MS = 50          # 紧急 checkpoint 等读者 / 写者的上限：期间会占写锁，必须远小于写线程的 busy_timeout
RESTART_MAX_BACKLOG = 4000    # PASSIVE 之后仍未回写的帧数超过此值（约 16 MB）→ 读者还钉着，RESTART 没有意义
EMERGENCY_RETRY_S = 10.0      # WAL 超线期间的重试间隔
WAL_SAMPLE_S = 15.0           # WAL 大小采样（峰值统计）

# 写重试：每次 BEGIN IMMEDIATE 自身还会等 busy_timeout；关闭过程中只多试 STOP_RETRIES 次，避免拖住退出
LOCK_RETRIES = 10
STOP_RETRIES = 2
LOCK_BACKOFF_S, LOCK_BACKOFF_CAP_S = 0.05, 2.0


def is_lock_error(e: BaseException | None) -> bool:
    """SQLITE_BUSY / SQLITE_LOCKED（含扩展码）：锁竞争，重试即可。"""
    if not isinstance(e, sqlite3.OperationalError):
        return False
    code = getattr(e, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    msg = str(e).lower()
    return "is locked" in msg or "busy" in msg


class _ReadGate:
    """本库只读查询的闸门：紧急 checkpoint 时短暂（<= READ_DRAIN_S + checkpoint 时长）挡住新读块，
    让 PASSIVE 能把 WAL 全部回写、RESTART 能复位 WAL。12-18 实测：多个线程背靠背分页读，任何时刻总有读快照在，
    WAL 永远复位不了（峰值 32.7GB、checkpoint 让路 2225 次）。同线程嵌套读不排队（避免自锁）。"""

    def __init__(self):
        self._c = threading.Condition()
        self._n = 0
        self._closing = False
        self._local = threading.local()

    @contextlib.contextmanager
    def read(self):
        depth = getattr(self._local, "depth", 0)
        with self._c:
            while self._closing and depth == 0:
                self._c.wait()
            self._n += 1
        self._local.depth = depth + 1
        try:
            yield
        finally:
            self._local.depth = depth
            with self._c:
                self._n -= 1
                if self._n == 0:
                    self._c.notify_all()

    def drain(self, timeout: float) -> bool:
        with self._c:
            self._closing = True
            if self._c.wait_for(lambda: self._n == 0, timeout):
                return True
            self._closing = False
            self._c.notify_all()
            return False

    def release(self) -> None:
        with self._c:
            self._closing = False
            self._c.notify_all()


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
    lock_retries: int = 0            # 因锁重试的次数（每次退避 +1）
    lock_retried_batches: int = 0    # 发生过重试的批次
    lock_exhausted: int = 0          # 重试用尽仍失败的批次
    last_lock_at: float | None = None
    wal_peak_bytes: int = 0
    ckpt_yields: int = 0             # 紧急 checkpoint 拿不到锁、主动让出的次数
    ckpt_restarts: int = 0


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
        self.wal_emergency_bytes = WAL_EMERGENCY_BYTES
        self.lock_retries = LOCK_RETRIES
        self.lock_backoff_s = LOCK_BACKOFF_S
        self.busy_timeout_ms = 5000
        self._gate = _ReadGate()
        self.txn = 0  # 写事务序号（含重试）：任务函数据此判断自己是否处在同一个事务里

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
        con.execute(f"PRAGMA busy_timeout={int(self.busy_timeout_ms)}")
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

    def _attempt(self, con: sqlite3.Connection, batch: list[_Job]) -> list[tuple[_Job, Any, BaseException | None]]:
        """一个事务跑完一批；单个任务失败用 SAVEPOINT 回滚自身，不连累同批其他任务。锁错误 / 事务级错误直接抛出（整批回滚）。"""
        results: list[tuple[_Job, Any, BaseException | None]] = []
        self.txn += 1
        try:
            con.execute("BEGIN IMMEDIATE")
            for job in batch:
                con.execute("SAVEPOINT j")
                try:
                    r = job.fn(con)
                    con.execute("RELEASE j")
                    results.append((job, r, None))
                except BaseException as e:  # noqa: BLE001
                    if is_lock_error(e) or not con.in_transaction:  # 后者：磁盘满等错误已让 SQLite 自行回滚整个事务
                        raise
                    con.execute("ROLLBACK TO j")
                    con.execute("RELEASE j")
                    results.append((job, None, e))
            con.execute("COMMIT")
            return results
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                con.execute("ROLLBACK")
            raise

    def _run_batch(self, con: sqlite3.Connection, batch: list[_Job]) -> None:
        attempt, delay, t0 = 0, self.lock_backoff_s, time.monotonic()
        while True:
            try:
                results = self._attempt(con, batch)
                if attempt:
                    log.warning("%s 锁已释放：%d 个写任务第 %d 次重试成功（共等 %.1f s）", self.name, len(batch), attempt,
                                time.monotonic() - t0)
                break
            except BaseException as e:  # noqa: BLE001
                limit = min(self.lock_retries, STOP_RETRIES) if self._stop_evt.is_set() else self.lock_retries
                if is_lock_error(e):
                    self.stats.last_lock_at = time.time()
                    if attempt < limit:
                        if attempt == 0:
                            self.stats.lock_retried_batches += 1
                            log.warning("%s 写库遇锁（%s），保留 %d 个任务退避重试", self.name, e, len(batch))
                        attempt += 1
                        self.stats.lock_retries += 1
                        self._stop_evt.wait(delay * random.uniform(0.75, 1.25))
                        delay = min(LOCK_BACKOFF_CAP_S, delay * 2)
                        continue
                    self.stats.lock_exhausted += 1
                results = [(j, None, e) for j in batch]
                break
        errs = [e for _, _, e in results if e is not None]
        if errs:   # 整批失败时每个任务都带同一个异常：合并成一条
            log.warning("%s 写任务失败 %d / %d 个: %s", self.name, len(errs), len(batch), errs[0])
        self.stats.batches += 1
        self.stats.max_batch = max(self.stats.max_batch, len(batch))
        for job, r, err in results:
            self.stats.jobs_done += 1
            if err is not None:
                self.stats.errors += 1
                self.stats.last_error = f"{type(err).__name__}: {err}"
            if job.fut is not None and not job.fut.done():
                # 回调在本线程同步执行、严格先于下一批：补录文件依赖这一顺序
                job.fut.set_exception(err) if err is not None else job.fut.set_result(r)

    # ---------------- checkpoint ----------------
    def wal_bytes(self) -> int:
        try:
            return os.path.getsize(str(self.path) + "-wal")
        except OSError:
            return 0

    def _note_wal(self) -> int:
        n = self.wal_bytes()
        if n > self.stats.wal_peak_bytes:
            self.stats.wal_peak_bytes = n
        return n

    def checkpoint_passive(self) -> tuple | None:
        """PASSIVE checkpoint：不拿写锁、不等读者。-wal 超过紧急线时再尝试一次极短等待的 RESTART（让写线程下次从头复用 WAL）；
        有读者钉着 / 写者正忙就立刻让出，由 _checkpoint_loop 在 EMERGENCY_RETRY_S 后重试，绝不阻塞实时写入。"""
        size = self._note_wal()
        gated = size > self.wal_emergency_bytes and self._gate.drain(READ_DRAIN_S)
        con = sqlite3.connect(self.path, isolation_level=None, timeout=RESTART_BUSY_MS / 1000)
        try:
            con.execute(f"PRAGMA busy_timeout={RESTART_BUSY_MS}")
            r = tuple(con.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone())
            if size > self.wal_emergency_bytes:
                backlog = r[1] - r[2]
                r2 = None
                if not r[0] and backlog <= RESTART_MAX_BACKLOG:
                    r2 = tuple(con.execute("PRAGMA wal_checkpoint(RESTART)").fetchone())
                if r2 is not None and not r2[0]:
                    r = r2
                    self.stats.ckpt_restarts += 1
                    log.warning("%s -wal=%.0fMB 超过紧急线，RESTART checkpoint 成功: %s", self.name, size / 1e6, r)
                else:
                    self.stats.ckpt_yields += 1
                    log.warning("%s -wal=%.0fMB 超过紧急线，但有读者 / 写者占用（未回写 %d 帧），让出，%.0f s 后再试", self.name,
                                size / 1e6, max(0, backlog), EMERGENCY_RETRY_S)
            self.stats.last_checkpoint, self.stats.last_checkpoint_at = r, time.time()
            return r
        finally:
            con.close()
            if gated:
                self._gate.release()

    def checkpoint_truncate(self, drain_s: float = 1.0, busy_ms: int = 2000) -> tuple | None:
        """TRUNCATE checkpoint（工作线程调用）：先挡住新读块、等现有读者退场，再回写全部 WAL 并把 -wal 截到 0。
        写线程照常工作（TRUNCATE 只在回写末尾短暂等写锁，busy_ms 封顶）。返回 (busy, log, checkpointed)；拿不到锁时 busy=1。"""
        gated = self._gate.drain(drain_s)
        con = sqlite3.connect(self.path, isolation_level=None, timeout=busy_ms / 1000)
        try:
            con.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
            r = tuple(con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())
            self.stats.last_checkpoint, self.stats.last_checkpoint_at = r, time.time()
            return r
        finally:
            con.close()
            if gated:
                self._gate.release()
            self._note_wal()

    def _checkpoint_loop(self) -> None:
        due = time.monotonic() + self.checkpoint_interval_s
        while not self._stop_evt.wait(max(0.01, min(WAL_SAMPLE_S, due - time.monotonic()))):
            yields = self.stats.ckpt_yields
            if self._note_wal() <= self.wal_emergency_bytes and time.monotonic() < due:
                continue
            try:
                self.checkpoint_passive()
            except sqlite3.Error as e:
                log.warning("%s checkpoint 失败（下一轮再试）: %s", self.name, e)
            # RESTART 成功后 -wal 文件要等写线程下一次提交才会截短，这里同样隔一会儿再看，不空转
            over = self.stats.ckpt_yields != yields or self.wal_bytes() > self.wal_emergency_bytes
            due = time.monotonic() + (min(EMERGENCY_RETRY_S, self.checkpoint_interval_s) if over else self.checkpoint_interval_s)
            if over and self._stop_evt.wait(max(0.0, due - time.monotonic())):
                return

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
        with self._gate.read():
            return self._reader().execute(sql, tuple(params or ())).fetchall()

    def iter_query(self, sql: str, params: Iterable | None = None, chunk: int = 5000):
        """同步分块读（工作线程里调用，大表不一次性 fetchall）。

        关键：**每个分块是独立的短读事务**。旧实现把一个游标拖过整日百万行（消费方还会 sleep 让出 GIL），
        整个遍历期间读快照一直钉住 WAL，PASSIVE checkpoint 追不上、WAL 无法复位，-wal 涨到 33GB。
        现在单表 `SELECT .. FROM t WHERE ..[ORDER BY rowid]` 会被改写成 `rowid>? ORDER BY rowid LIMIT ?` 逐块取，
        块与块之间不持有任何读事务；结果多一列 `__rid`。无法改写的 SQL 退回单游标流式（不建议再用于大表）。"""
        params = tuple(params or ())
        m = _PAGEABLE.match(sql)
        if not m or re.search(r"\bLIMIT\b|\bGROUP\s+BY\b|\bJOIN\b|\bORDER\s+BY\b", m["where"], re.I):
            with self._gate.read():
                cur = self._reader().execute(sql, params)
                while True:
                    rows = cur.fetchmany(chunk)
                    if not rows:
                        return
                    yield from rows
        paged = (f"SELECT rowid AS __rid, {m['cols']} FROM {m['tbl']} WHERE ({m['where']}) AND rowid>? "
                 f"ORDER BY rowid LIMIT ?")
        last = -1
        while True:
            with self._gate.read():
                rows = self._reader().execute(paged, params + (last, chunk)).fetchall()
            if not rows:
                return
            last = rows[-1]["__rid"]
            yield from rows
            if len(rows) < chunk:
                return

    async def aquery(self, sql: str, params: Iterable | None = None) -> list[sqlite3.Row]:
        return await asyncio.to_thread(self.query, sql, params)

    def snapshot(self) -> dict:
        s = self.stats
        return {
            "path": str(self.path), "queue": self._q.qsize(), "queue_high_water": s.queue_high_water,
            "jobs_done": s.jobs_done, "batches": s.batches, "max_batch": s.max_batch, "errors": s.errors,
            "last_error": s.last_error, "last_checkpoint": list(s.last_checkpoint) if s.last_checkpoint else None,
            "last_checkpoint_at": s.last_checkpoint_at,
            "wal_bytes": self.wal_bytes(), "wal_peak_bytes": s.wal_peak_bytes,
            "lock_retries": s.lock_retries, "lock_retried_batches": s.lock_retried_batches,
            "lock_exhausted": s.lock_exhausted, "last_lock_at": s.last_lock_at,
            "ckpt_yields": s.ckpt_yields, "ckpt_restarts": s.ckpt_restarts,
            "writer_alive": bool(self._writer and self._writer.is_alive()),
        }
