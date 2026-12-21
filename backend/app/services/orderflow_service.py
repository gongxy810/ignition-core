"""订单流服务：规格 2.3 §4「每 1 秒推送实时采样点」；计算在独立工作线程，事件循环只入队。

- 夜航社 flow 行 → SimpleQueue（非阻塞）→ 工作线程：规范化、分类、HIRO/Tide 累计（app.engine.orderflow）。
- 原始行按 aggregate_id upsert 到 ignition.db 的 flow_live（SqliteStore 写线程，合批）。
- 每 ORDERFLOW_PUBLISH_S 秒把每个标的的快照放进缓存并 publish_threadsafe(`flow:{T}`)。
- 跨日自动清零；启动时从 flow_live 回放当日已存行（工作线程里做）。
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import itertools
import json
import logging
import pickle
import queue
import shutil
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

from app.bus import Hub
from app.db.flow_spill import FlowSpill
from app.db.sqlite_store import SqliteStore
from app.engine.orderflow import OrderflowEngine, print_from_nightwatch
from app.timeutil import ET

log = logging.getLogger(__name__)

FLOW_DDL = ("CREATE TABLE IF NOT EXISTS flow_live (aggregate_id TEXT PRIMARY KEY, session_date TEXT NOT NULL, "
            "ticker TEXT NOT NULL, occurred_at TEXT NOT NULL, payload TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS ix_flow_live_day ON flow_live(session_date, ticker)",
            "CREATE TABLE IF NOT EXISTS flow_live_meta (k TEXT PRIMARY KEY, v TEXT)")
# has_sweep 列（扫单代理走索引，不再全表 LIKE）：旧库 ADD COLUMN 是瞬时的；部分索引 + 近日回填在后台写线程分块做
SWEEP_LIKE = '%"has_sweep": true%'
SWEEP_INDEX = "CREATE INDEX IF NOT EXISTS ix_flow_live_sweep ON flow_live(session_date, ticker) WHERE has_sweep=1"
SWEEP_BACKFILL_DAYS = 2      # 回填最近 N 个交易日（扫单代理只看当日 / 回放日）
SWEEP_BACKFILL_SPAN = 50_000  # 每个写任务覆盖的 rowid 跨度（单任务 ~1 s 内，不长时间占写锁）


def ensure_flow_schema(con) -> None:
    for sql in FLOW_DDL:
        con.execute(sql)
    cols = {r[1] for r in con.execute("PRAGMA table_info(flow_live)")}
    if "has_sweep" not in cols:
        con.execute("ALTER TABLE flow_live ADD COLUMN has_sweep INTEGER DEFAULT 0")


def sweep_ready_from(store) -> str | None:
    """has_sweep 列已可靠的最早交易日（>= 该日的行都已回填 / 写入时填好）；None = 迁移未完成，调用方退回 LIKE。"""
    try:
        r = store.query("SELECT v FROM flow_live_meta WHERE k='has_sweep_from'")
        return r[0]["v"] if r else None
    except Exception:  # noqa: BLE001
        return None


def migrate_has_sweep(store, *, build_index: bool = True) -> None:
    """后台：回填最近 SWEEP_BACKFILL_DAYS 个交易日的 has_sweep（按 rowid 分块，每块一个写任务），再建部分索引。
    回填期间 flow 写入照常（写线程串行，块与块之间插队）。完成后写 meta，扫单代理从此只走 has_sweep=1。"""
    if sweep_ready_from(store) is None:
        days = [r["d"] for r in store.query("SELECT DISTINCT session_date AS d FROM flow_live "
                                            "WHERE session_date >= date('now','-10 day') ORDER BY d DESC")][:SWEEP_BACKFILL_DAYS]
        for d in days:
            r = store.query("SELECT MIN(rowid) AS a, MAX(rowid) AS b FROM flow_live WHERE session_date=?", (d,))[0]
            if r["a"] is None:
                continue
            for lo in range(int(r["a"]), int(r["b"]) + 1, SWEEP_BACKFILL_SPAN):
                hi = lo + SWEEP_BACKFILL_SPAN - 1
                store.submit(lambda c, lo=lo, hi=hi, d=d: c.execute(
                    "UPDATE flow_live SET has_sweep=1 WHERE rowid BETWEEN ? AND ? AND session_date=? AND has_sweep=0 "
                    "AND payload LIKE ?", (lo, hi, d, SWEEP_LIKE))).result()
                time.sleep(0.05)
        start = min(days) if days else datetime.now(ET).date().isoformat()
        store.submit(lambda c: c.execute("INSERT OR REPLACE INTO flow_live_meta(k, v) VALUES('has_sweep_from', ?)", (start,))).result()
        log.info("flow_live.has_sweep 回填完成：%s 起", start)
    if build_index:
        t0 = time.monotonic()
        store.submit(lambda c: c.execute(SWEEP_INDEX)).result()
        log.info("flow_live 扫单部分索引就绪（%.1f s）", time.monotonic() - t0)
_STOP = object()


REPLAY_CHUNK = 1000
SNAPSHOT_S = 600.0  # 盘中每 10 分钟存一次核心标的引擎快照（另：停止时存）


def _engine_sig() -> str:
    """引擎快照的口径签名：orderflow 引擎源码一变，旧快照自动作废（绝不拿旧公式的累计值续算）。"""
    import app.engine.orderflow as m
    try:
        return hashlib.sha1(Path(m.__file__).read_bytes()).hexdigest()[:12]
    except OSError:
        return "nosig"


SNAPSHOT_KEEP_PREV = 1      # 保留前 1 个交易日的引擎快照（只读备查，不会被当日启动载入：_load_snapshot 校验 day）
WRITE_WARN_EVERY_S = 30.0   # flow_live 持续写失败时的日志限频
REFILL_EVERY_S = 15.0       # 有待补录而没有新写入时，单独发起补录的间隔
BOOT_REFILL_WAIT_S = 60.0   # 启动时等补录入库的上限
SNAP_CHUNK = 5000           # 引擎快照每块的条数
SNAP_YIELD_S = 0.001        # 块间让出 GIL
GAP_ALERT_S = 180.0   # 盘中全标的 3 分钟没有任何成交 = 断流（WS 断线 / 进程停摆 / 重启空窗），不是「真实 0 净流」



def run_sweep_migration(store, in_rth, stop=None, poll_s: float = 300.0) -> None:
    """后台线程：先回填（分块，盘中也可做），部分索引的一次性全表扫描只在非交易时段建（盘中会占写线程数分钟）。"""
    try:
        migrate_has_sweep(store, build_index=False)
        while in_rth():
            if stop is not None and stop.wait(poll_s):
                return
            if stop is None:
                time.sleep(poll_s)
        migrate_has_sweep(store, build_index=True)
    except Exception as e:  # noqa: BLE001
        log.warning("flow_live has_sweep 迁移失败（扫单代理继续用 LIKE）: %s", e)


class OrderflowService:
    def __init__(self, hub: Hub, store: SqliteStore | None, *, tickers: list[str], r: float, q_of,
                 delta_lookup=None, publish_s: float = 1.0, persist: bool = True, snapshot_dir: Path | None = None,
                 spill_dir: Path | None = None):
        self.hub, self.store, self.tickers = hub, store, tickers
        self.engine = OrderflowEngine(r=r, q=0.0, delta_lookup=delta_lookup, spot_lookup=self._latest_spot)
        self.q_of = q_of
        self.publish_s = publish_s
        self.persist = persist and store is not None
        self._q: queue.SimpleQueue = queue.SimpleQueue()
        self._th: threading.Thread | None = None
        self._day: str | None = None
        self._cache: dict[str, dict] = {}
        self._lock = threading.Lock()  # 只保护 _cache 的读写（O(1)）
        self.rows_processed = 0
        self.bad_rows = 0
        self._core: list[str] = []
        self.snapshot_dir = Path(snapshot_dir) if snapshot_dir else None  # None = 不用快照（测试默认）
        self.snap_stats = {"loaded": [], "saved_at": None, "replayed_rows": 0, "replay_s": None, "core_ready_s": None}
        self.core_ready = threading.Event()  # 核心标的当日回放完成（逐笔簿预热等它，避免两路同时抢 GIL）
        self.sink = None     # 规格 2.3 面板（FlowPanelService）：on_reset / on_seed / on_contrib，均为 O(1) 或一次性
        # flow_live 写库健康：锁竞争由 SqliteStore 退避重试；重试用尽的批次进补录文件，锁释放 / 重启后自动补回。
        # rows_failed = 曾经写失败的行；rows_refilled = 其中已补回；rows_pending = 还在补录文件 / 内存；rows_lost = 真正丢失
        self.write_stats = {"batches_ok": 0, "batches_failed": 0, "rows_ok": 0, "rows_failed": 0, "consecutive_failures": 0,
                            "rows_refilled": 0, "rows_pending": 0, "rows_rejected": 0, "rows_lost": 0, "last_refill_at": None,
                            "last_error": None, "last_error_at": None, "last_ok_at": None, "alerting": False}
        self.spill = FlowSpill(Path(spill_dir) if spill_dir else store.path.parent / "flow_spill") if self.persist else None
        self._refill_txn = 0               # 本事务已经做过补录（写线程内读写）
        self._refill_at = 0.0              # 上次单独发起补录（没有新成交时靠它补）
        self._write_warn_at = 0.0
        self.gaps: list[dict] = []        # 实时流断档记录（含重启空窗）：{from, to, secs, kind}，供 /api/feed-health 与运维排查
        self._boot_last = None
        self._live_last = None             # 全标的最新一笔成交时间（含启动回放的尾部），用来发现 ≥ GAP_ALERT_S 的断档
        self.on_live = None  # callable(ts)：实时（非回放）成交到达，用于回放 → 实盘无缝切换
        # 非核心标的按需加载（lazy）：启动只回放核心标的；其余标的的实时行照常入库但不进引擎，
        # 第一次 snapshot(t) 请求时在工作线程里分页回放当日（与实时处理交错），回放完成后转为实时累计。
        self.lazy = False
        self._hot: set[str] = set()
        self._want: set[str] = set()
        self._warming: dict[str, dict] = {}
        # 启动回放旁路（同一次 json.loads 喂给逐笔簿 / 异动扫描，不再各自全表重读）：
        # 监听者实现 replay_begin(day, t) -> 游标 | None、replay_page(day, t, [(rowid, row)])、replay_end(day, t, 末游标)
        self.replay_listeners: list = []

    def _latest_spot(self, ticker: str, ts) -> float | None:
        """成交行没带标的价（SPX）时：用最新指数 / 正股报价（hub quote:{T}，SPX 来自夜航社指数推送）。"""
        q = self.hub.latest(f"quote:{ticker}") if self.hub is not None else None
        try:
            v = float(q["quote"]["last_price"]) if q else None
        except (KeyError, TypeError, ValueError):
            return None
        return v if v and v > 0 else None

    def ensure_schema(self):
        return self.store.submit(ensure_flow_schema) if self.store else None

    def start(self, replay_today: bool = True, core: list[str] | None = None, lazy: bool = False) -> None:
        self._core = core or []
        self.lazy = bool(lazy and self._core)
        self._hot = set(self._core)
        self._th = threading.Thread(target=self._loop, args=(replay_today,), name="orderflow", daemon=True)
        self._th.start()

    def stop(self, timeout: float | None = 30.0) -> None:  # 停止时要存快照（核心标的全天约数秒）
        self._q.put(_STOP)
        if self._th:
            self._th.join(timeout)

    # 事件循环线程调用：O(1)
    def submit_rows(self, rows: list[dict]) -> None:
        self._q.put(rows)

    def snapshot(self, ticker: str) -> dict | None:
        self.ensure(ticker)
        with self._lock:
            return self._cache.get(ticker)

    def ensure(self, *tickers: str) -> None:
        """按需加载：冷标的登记到待预热集合（工作线程分页回放）。O(1)，任何线程可调。"""
        if self.lazy:
            for t in tickers:
                if t in self.tickers and t not in self._hot:
                    self._want.add(t)

    def is_hot(self, t: str) -> bool:
        return not self.lazy or t in self._hot

    # ---------------- 工作线程 ----------------
    def _roll_day(self, day: str) -> None:
        if day != self._day:
            self.engine.reset_day()
            self._day = day
            if self.sink is not None:
                self.sink.on_reset(day)

    def _process(self, rows: list[dict], persist: bool) -> None:
        if persist and self._live_last is None and getattr(self, "_boot_last", None) is None:
            # 第一批实时成交到达前，已回放 / 载入快照的最后一笔 = 重启前的最后成交时间
            lasts = [tf.last_ts for tf in self.engine.flows.values() if tf.last_ts is not None]
            self._boot_last = max(lasts) if lasts else None
        to_store = []
        for row in rows:
            p = print_from_nightwatch(row)
            if p is None or p.ticker not in self.tickers:
                self.bad_rows += p is None
                continue
            day = p.ts.astimezone(ET).date().isoformat()
            if self._day is None or day > self._day:
                self._roll_day(day)
            if day < self._day:
                continue
            if persist and self.lazy and p.ticker not in self._hot:
                w = self._warming.get(p.ticker)
                if w is not None:            # 正在预热：先排队，回放追平后按到达顺序处理（入库也在那时）
                    w["pending"].append(row)
                    continue
                self._note_live(p.ts)        # 冷标的：只入库，不进引擎
                if self.on_live is not None:
                    self.on_live(p.ts)
                to_store.append((p.uid, day, p.ticker, p.ts.isoformat(), json.dumps(row, default=str)))
                continue
            self.engine.q = self.q_of(p.ticker)
            if self.sink is None:
                self.engine.ingest(p)
            else:
                tf = self.engine.flows.get(p.ticker)
                old = tf.contrib.get(p.uid) if tf is not None else None
                self.engine.ingest(p)
                self.sink.on_contrib(p.ticker, old, self.engine.flows[p.ticker].contrib.get(p.uid), p.ts)
            self.rows_processed += 1
            if persist:
                self._note_live(p.ts)
            if persist and self.on_live is not None:
                self.on_live(p.ts)
            if persist:
                to_store.append((p.uid, day, p.ticker, p.ts.isoformat(), json.dumps(row, default=str)))
        if to_store and self.persist:
            self._submit_write(to_store)

    def _submit_write(self, rows: list[tuple]) -> None:
        """flow_live 的唯一写入口：进 store 的单写线程队列。失败不丢批次（见 _on_write_failed）。rows 为空 = 只补录。"""
        mark: list = [None]

        def job(con):
            mark[0] = None
            txn = self.store.txn
            try:
                if self.spill.pending and self._refill_txn != txn:   # 先补旧批、再写新批：同一 aggregate_id 的修订顺序不乱
                    self._refill_txn = txn
                    mark[0] = self.spill.refill(lambda chunk: self._write_flow(con, chunk))
                return self._write_flow(con, rows) if rows else 0
            except BaseException:
                if mark[0] is not None or self.spill.pending:
                    self._refill_txn = 0   # 本任务的补录随 SAVEPOINT 一起回滚了，让同批下一个任务重做
                raise

        try:
            fut = self.store.submit(job)
        except Exception as e:  # noqa: BLE001  （存储已关闭等）
            self._on_write_failed(rows, e)
            return
        fut.add_done_callback(lambda f: self._on_write_ok(len(rows), mark[0]) if f.exception() is None
                              else self._on_write_failed(rows, f.exception()))

    def _sync_spill(self) -> None:
        w, sp = self.write_stats, self.spill
        w.update(rows_pending=sp.pending, rows_rejected=sp.rejected, rows_lost=sp.lost,
                 alerting=bool(sp.pending or w["consecutive_failures"]))

    def _on_write_ok(self, n: int, mark) -> None:
        """写线程回调（事务已提交）。"""
        w = self.write_stats
        w["last_ok_at"] = time.time()
        if mark is not None:
            got = self.spill.committed(mark)
            w["rows_refilled"] += got
            w["last_refill_at"] = w["last_ok_at"]
            log.warning("flow_live 补录完成：%d 行已写回库，剩余 %d 行", got, self.spill.pending)
        if n:
            w["batches_ok"] += 1
            w["rows_ok"] += n
        w["consecutive_failures"] = 0
        self._sync_spill()

    def _on_write_failed(self, rows: list[tuple], err: BaseException) -> None:
        """写线程回调，严格先于下一批执行：行进补录文件（数据本身有问题的进 rejected.jsonl），限频告警。"""
        w, n, now = self.write_stats, len(rows), time.time()
        if rows:
            bad_data = isinstance(err, (sqlite3.IntegrityError, sqlite3.ProgrammingError, sqlite3.DataError, sqlite3.InterfaceError))
            if bad_data:
                self.spill.reject(rows)
            else:
                self.spill.add(rows)
            w["batches_failed"] += 1
            w["rows_failed"] += n
        w["consecutive_failures"] += 1
        w["last_error"] = f"{type(err).__name__}: {err}"[:200]
        w["last_error_at"] = now
        self._sync_spill()
        if now - self._write_warn_at >= WRITE_WARN_EVERY_S or w["consecutive_failures"] == 1:   # 首次立即报，之后每 30 s 一条汇总
            self._write_warn_at = now
            log.error("flow_live 写库失败，本批 %d 行转入补录（待补 %d 行，连续 %d 批，累计 %d 批 / %d 行）：%s",
                      n, w["rows_pending"], w["consecutive_failures"], w["batches_failed"], w["rows_failed"], w["last_error"])

    def _refill_tick(self) -> None:
        """没有新成交推动时（收盘后锁才释放），定期单独发起补录。"""
        if self.persist and self.spill.pending and time.monotonic() - self._refill_at >= REFILL_EVERY_S:
            self._refill_at = time.monotonic()
            self._submit_write([])

    def _boot_refill(self) -> list[tuple]:
        """启动：先把上次留下的补录写回库，再回放。库仍写不进去时返回当日这些行，直接喂引擎。"""
        if not self.persist or not self.spill.pending:
            return []
        n, ok0 = self.spill.pending, self.write_stats["rows_refilled"]
        log.warning("发现上次未入库的 flow_live %d 行，启动补录", n)
        self._refill_at = time.monotonic()
        self._submit_write([])
        deadline = time.monotonic() + BOOT_REFILL_WAIT_S
        while time.monotonic() < deadline:
            if self.write_stats["rows_refilled"] > ok0 or self.write_stats["consecutive_failures"]:
                break
            time.sleep(0.02)
        if self.write_stats["rows_refilled"] > ok0:
            return []
        today = datetime.now(ET).date().isoformat()
        return [r for chunk in self.spill.rows() for r in chunk if r[1] == today]

    def _note_live(self, ts) -> None:
        """实时成交到达：与上一笔（或启动回放的最后一笔）间隔过长且都在 RTH → 记为断档并告警。"""
        last = self._live_last if self._live_last is not None else self._boot_last
        if last is not None and ts > last:
            a, b = last.astimezone(ET), ts.astimezone(ET)
            lo, hi = (a.hour * 60 + a.minute), (b.hour * 60 + b.minute)
            gap = (ts - last).total_seconds()
            if gap >= GAP_ALERT_S and a.date() == b.date() and lo >= 570 and hi <= 960:
                kind = "restart" if self._live_last is None else "stream"
                self.gaps = [*self.gaps[-19:], {"from": a.isoformat(), "to": b.isoformat(), "secs": round(gap), "kind": kind}]
                log.warning("flow 断档 %s：%s → %s（%.0f 分钟无成交；断档内的逐笔无法补回，图上按断流标注）",
                            "重启空窗" if kind == "restart" else "上游断流", a.strftime("%H:%M:%S"), b.strftime("%H:%M:%S"), gap / 60)
        if self._live_last is None or ts > self._live_last:
            self._live_last = ts

    @staticmethod
    def _write_flow(con, rows):
        # One SQLite step per page, preserving arrival order for revisions.
        # has_sweep 由 payload 原文派生（与旧 LIKE 判据逐字一致；补录文件里的旧 5 元组同样适用）
        prefix = "INSERT OR REPLACE INTO flow_live(aggregate_id,session_date,ticker,occurred_at,payload,has_sweep) VALUES "
        for i in range(0, len(rows), 128):
            page = rows[i:i + 128]
            sql = prefix + ",".join(["(?,?,?,?,?,?)"] * len(page))
            vals = [value for row in page for value in (*row[:5], 1 if '"has_sweep": true' in row[4] else 0)]
            try:
                con.execute(sql, vals)
            except sqlite3.OperationalError as e:
                if "has_sweep" not in str(e):
                    raise
                ensure_flow_schema(con)          # 旧表还没迁移（未走 ensure_schema）：就地补列后重试
                con.execute(sql, vals)
        return len(rows)

    # ---------------- 引擎快照（核心标的）：启动时载入 + 只补 rowid 之后的增量 ----------------
    def _snap_path(self, day: str, t: str) -> Path:
        return self.snapshot_dir / day / f"{t}.pkl"

    def _load_snapshot(self, day: str, t: str) -> int | None:
        """载入成功返回游标 rowid；口径签名 / 日期不符或损坏 → None（全量回放）。"""
        if self.snapshot_dir is None:
            return None
        try:
            with self._snap_path(day, t).open("rb") as f:
                d = pickle.load(f)
                if d.get("sig") != _engine_sig() or d.get("day") != day or d.get("ticker") != t:
                    return None
                flow = d["flow"]
                for _ in range(int(d.get("chunks") or 0)):   # 0 / 缺省 = 旧格式，整块都在首帧里
                    name, part = pickle.load(f)
                    getattr(flow, name).update(part)
                    time.sleep(0)
            self.engine.flows[t] = flow
            return int(d["cursor"])
        except (OSError, pickle.UnpicklingError, EOFError, KeyError, TypeError, ValueError, AttributeError):
            return None

    @staticmethod
    def _dump_flow(f, head: dict, tf) -> None:
        """分块写：整体 pickle 全天百万笔贡献要 1.8–2.1 s 且全程占着 GIL（事件循环随之停摆）；
        按 SNAP_CHUNK 条一块，块间让出，单块约 10 ms。引擎只在本线程改，分块期间状态不会变。"""
        big = ("contrib", "last_diff_price")
        shell = copy.copy(tf)
        for name in big:
            setattr(shell, name, {})
        chunks = sum(-(-len(getattr(tf, name)) // SNAP_CHUNK) for name in big)
        pickle.dump({**head, "flow": shell, "chunks": chunks}, f, protocol=5)
        for name in big:
            it = iter(getattr(tf, name).items())
            while part := list(itertools.islice(it, SNAP_CHUNK)):
                f.write(pickle.dumps((name, dict(part)), protocol=5))
                time.sleep(SNAP_YIELD_S)

    def save_snapshots(self) -> int:
        """工作线程里调用（引擎只在本线程改，状态一致）。游标 = 当前库内最大 rowid：rowid ≤ 游标的行
        一定先被引擎处理过（_process 先 ingest 再入写队列）；之后的行重启时按同一 aggregate_id 幂等重放。"""
        if self.snapshot_dir is None or self._day is None or self.store is None:
            return 0
        try:
            cur = self.store.query("SELECT MAX(rowid) AS m FROM flow_live")[0]["m"] or 0
        except Exception:  # noqa: BLE001
            return 0
        day, sig, n = self._day, _engine_sig(), 0
        d = self.snapshot_dir / day
        try:
            d.mkdir(parents=True, exist_ok=True)
            # 当日 + 最近 SNAPSHOT_KEEP_PREV 个更早的日期目录；更早的才清理（12-15 事故：收盘后第一次保存就把前一日快照删光了）
            prev = sorted((x for x in self.snapshot_dir.iterdir() if x.is_dir() and x.name < day), key=lambda x: x.name, reverse=True)
            for old in prev[SNAPSHOT_KEEP_PREV:]:
                shutil.rmtree(old, ignore_errors=True)
        except OSError as e:
            log.warning("flow 快照目录不可写 %s: %s", d, e)
            return 0
        for t in self._core:
            tf = self.engine.flows.get(t)
            if tf is None:
                continue
            tmp = self._snap_path(day, t).with_suffix(".tmp")
            try:
                with tmp.open("wb") as f:
                    self._dump_flow(f, {"sig": sig, "day": day, "ticker": t, "cursor": cur}, tf)
                tmp.replace(self._snap_path(day, t))
                n += 1
            except OSError as e:
                log.warning("flow 快照写入失败 %s: %s", t, e)
            time.sleep(0)
        self.snap_stats["saved_at"] = time.time()
        return n

    def _safe_save(self) -> None:
        try:
            t0 = time.monotonic()
            n = self.save_snapshots()
            if n:
                log.info("flow 引擎快照已存 %d 个标的（%.1f s）", n, time.monotonic() - t0)
        except Exception as e:  # noqa: BLE001
            log.warning("flow 快照保存失败: %s", e)

    def _page(self, day, ticker, cursor) -> tuple[int | None, list[tuple[int, dict]]]:
        """一页 (末 rowid, [(rowid, row)])；一次 SQLite → Python 交接，而不是逐行抢 GIL。"""
        page = self.store.query(
            "SELECT max(id) AS last_id, json_group_array(json_array(id, payload)) AS batch FROM "
            "(SELECT rowid AS id, payload FROM flow_live WHERE session_date=? AND ticker=? "
            "AND rowid>? ORDER BY rowid LIMIT ?)", (day, ticker, cursor, REPLAY_CHUNK))[0]
        if page["last_id"] is None:
            return None, []
        out = []
        for rid, raw in json.loads(page["batch"]):
            try:
                out.append((rid, json.loads(raw)))
            except (TypeError, ValueError):
                continue
        return page["last_id"], out

    def _replay_batches(self, day, ticker, cursor, listeners=None):
        """listeners = [(监听者, 其游标)]：同一页解析结果按各自游标分发（游标之后的行），自身只处理 rowid > cursor 的行。"""
        own = cursor
        lo = min([cursor, *(c for _, c in listeners or ())])
        while True:
            last, rows = self._page(day, ticker, lo)
            if last is None:
                return
            lo = last
            for ln, c in listeners or ():
                part = [x for x in rows if x[0] > c]
                if part:
                    try:
                        ln.replay_page(day, ticker, part)
                    except Exception as e:  # noqa: BLE001
                        log.warning("回放旁路 %s 失败: %s", type(ln).__name__, e)
            yield [r for rid, r in rows if rid > own]

    def _drain_ready(self, ready, pending):
        # Never ingest a new print before its own ticker's historical tail.
        live = []
        for _ in range(128):
            try:
                rows = self._q.get_nowait()
            except queue.Empty:
                break
            if rows is _STOP:
                self._q.put(_STOP)
                break
            for row in rows:
                t = str(row.get("ticker") or "").upper()
                if t == "SPXW":
                    t = "SPX"
                if t in ready or (self.lazy and t not in self._hot):   # 冷标的：直接走「只入库」
                    live.append(row)
                else:
                    pending.setdefault(t, []).append(row)
        if live:
            self._process(live, persist=True)

    def _replay(self, core: list[str] | None = None) -> None:
        """启动回放当日 flow：按标的走 (session_date, ticker) 索引、rowid 顺序流式读（= 实盘到达顺序；
        不再 ORDER BY occurred_at —— 全天约 300 万行、1 KB/行要在 SQLite 临时排序 40–75 s，且一次性 fetchall ~3 GB）。
        核心标的（WARM_TICKERS）先算：有当日快照 → 载入后只补快照游标之后的增量；算完立即发布 HIRO，其余标的随后。
        每块之间让出 GIL，不卡事件循环。"""
        leftover = self._boot_refill()
        day = datetime.now(ET).date().isoformat()
        core = [t for t in (core or []) if t in self.tickers]
        order = core + ([] if self.lazy else [t for t in self.tickers if t not in core])
        total, t0 = 0, time.monotonic()
        ready, pending = set(), {}
        self._replay_pending = pending
        next_pub = t0
        for i, t in enumerate(order):
            cursor = self._load_snapshot(day, t) if t in core else None
            if cursor is not None:
                self._day = day
                self.snap_stats["loaded"].append(t)
                if self.sink is not None:
                    tf = self.engine.flows[t]
                    self.sink.on_seed(day, t, tf.contrib.values(), tf.last_ts)
            lns = []
            for ln in self.replay_listeners:
                try:
                    c = ln.replay_begin(day, t)
                except Exception as e:  # noqa: BLE001
                    log.warning("回放旁路 %s 启动失败: %s", type(ln).__name__, e)
                    c = None
                if c is not None:
                    lns.append((ln, int(c)))
            try:
                for buf in self._replay_batches(day, t, cursor or 0, lns):
                    self._process(buf, persist=False)
                    total += len(buf)
                    if ready:
                        self._drain_ready(ready, pending)
                        if time.monotonic() >= next_pub:
                            self._publish(ready)
                            next_pub = time.monotonic() + self.publish_s
                    time.sleep(0)
            finally:
                for ln, _ in lns:
                    with contextlib.suppress(Exception):
                        ln.replay_end(day, t)
            ready.add(t)
            if t in pending:
                self._process(pending.pop(t), persist=True)
            self._drain_ready(ready, pending)
            if i == len(core) - 1 or (not core and i == 0):
                self._publish()  # 核心标的就绪即推送，首屏 HIRO 不等全池
                self.core_ready.set()
                self.snap_stats["core_ready_s"] = round(time.monotonic() - t0, 2)
                log.info("回放当日 flow：核心 %s 就绪（%d 行，%.1f s，快照 %s）", ",".join(core) or t, total,
                         time.monotonic() - t0, ",".join(self.snap_stats["loaded"]) or "无")
        if leftover:   # 补录还没写进库：引擎先用上，入库由 _refill_tick 继续
            self._process([json.loads(r[4]) for r in leftover], persist=False)
        self.snap_stats.update(replayed_rows=total, replay_s=round(time.monotonic() - t0, 2))
        if total:
            log.info("回放当日 flow 完成 %d 行（%.1f s）", total, time.monotonic() - t0)

    def _publish(self, ready=None) -> None:
        for t in self.tickers:
            if ready is not None and t not in ready:
                continue
            snap = self.engine.snapshot(t)
            if snap.get("status") != "ok":
                continue
            snap["published_at"] = time.time()
            with self._lock:
                self._cache[t] = snap
            last = snap["series"][-1] if snap["series"] else None
            self.hub.publish_threadsafe(f"flow:{t}", {"type": "flow", "ticker": t, "hiro": snap["hiro"],
                                                      "tide": snap["tide"], "point": last, "published_at": snap["published_at"],
                                                      "tail": snap["series"][-2:],
                                                      "hiro_tail": {key: rows[-2:] for key, rows in snap.get("hiro_ohlc", {}).items()}})

    def _warm_step(self) -> bool:
        """按需预热推进一页（工作线程）。返回 True = 还有活要干（主循环不阻塞等队列）。"""
        if not self.lazy or self.store is None:
            return False
        if not self._warming:
            todo = sorted(self._want - self._hot)
            self._want.clear()
            if not todo:
                return False
            for t in todo:
                # 写屏障：本时刻之前进写队列的冷标的行全部提交后，才能以「读到空页」判定追平
                self._warming[t] = {"cursor": 0, "barrier": self.store.submit(lambda c: None), "pending": [], "t0": time.monotonic()}
        t, w = next(iter(self._warming.items()))
        day = self._day or datetime.now(ET).date().isoformat()
        try:
            last, rows = self._page(day, t, w["cursor"])
        except Exception as e:  # noqa: BLE001
            log.warning("按需预热 %s 读取失败: %s", t, e)
            last, rows = None, []
        if last is not None:
            w["cursor"] = last
            self._process([r for _, r in rows], persist=False)
            return True
        if not w["barrier"].done():
            with contextlib.suppress(Exception):
                w["barrier"].result(timeout=0.05)       # 写线程一个合批窗口（~20 ms），短等而不是空转
            if not w["barrier"].done():
                return True
        del self._warming[t]
        self._hot.add(t)
        if w["pending"]:
            self._process(w["pending"], persist=True)
        self._publish({t})
        log.info("按需预热 %s 完成（%.1f s）", t, time.monotonic() - w["t0"])
        return bool(self._warming or self._want)

    def _loop(self, replay_today: bool) -> None:
        if replay_today and self.store is not None:
            try:
                self._replay(getattr(self, "_core", None))
            except Exception as e:  # noqa: BLE001
                log.warning("flow 回放失败: %s", e)
        for rows in getattr(self, "_replay_pending", {}).values():
            self._process(rows, persist=True)
        self._replay_pending = {}
        self.core_ready.set()
        if self.snap_stats["replayed_rows"]:  # 刚全量 / 增量回放过：立即存一份，下次启动直接用
            self._safe_save()
        next_pub = time.monotonic() + self.publish_s
        next_snap = time.monotonic() + SNAPSHOT_S
        dirty = True
        snap_dirty = False
        while True:
            busy = self._warm_step()
            try:
                item = self._q.get(timeout=0.0 if busy else max(0.0, next_pub - time.monotonic()))
            except queue.Empty:
                item = None
            if item is _STOP:
                if snap_dirty:
                    self._safe_save()  # 停止时存快照：下次启动只补增量
                break
            if item is not None:
                try:
                    # Coalesce only already queued frames, never wait for a full batch.
                    batch = list(item)
                    while len(batch) < 256:
                        try:
                            more = self._q.get_nowait()
                        except queue.Empty:
                            break
                        if more is _STOP:
                            self._q.put(_STOP)
                            break
                        batch.extend(more)
                    self._process(batch, persist=True)
                    dirty = snap_dirty = True
                except Exception as e:  # noqa: BLE001
                    log.exception("flow 处理失败: %s", e)
            if time.monotonic() >= next_pub:
                if dirty:
                    self._publish()
                    dirty = False
                next_pub = max(next_pub + self.publish_s, time.monotonic() + 0.01)
            self._refill_tick()
            if snap_dirty and time.monotonic() >= next_snap:
                self._safe_save()
                snap_dirty = False
                next_snap = time.monotonic() + SNAPSHOT_S
        self._publish()
