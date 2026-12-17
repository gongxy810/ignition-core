"""订单流服务：规格 2.3 §4「每 1 秒推送实时采样点」；计算在独立工作线程，事件循环只入队。

- 夜航社 flow 行 → SimpleQueue（非阻塞）→ 工作线程：规范化、分类、HIRO/Tide 累计（app.engine.orderflow）。
- 原始行按 aggregate_id upsert 到 ignition.db 的 flow_live（SqliteStore 写线程，合批）。
- 每 ORDERFLOW_PUBLISH_S 秒把每个标的的快照放进缓存并 publish_threadsafe(`flow:{T}`)。
- 跨日自动清零；启动时从 flow_live 回放当日已存行（工作线程里做）。
"""
from __future__ import annotations

import hashlib
import json
import pickle
import shutil
import logging
import queue
import threading
import time
from datetime import datetime
from pathlib import Path

from app.bus import Hub
from app.db.sqlite_store import SqliteStore
from app.engine.orderflow import OrderflowEngine, print_from_nightwatch
from app.timeutil import ET

log = logging.getLogger(__name__)

FLOW_DDL = ("CREATE TABLE IF NOT EXISTS flow_live (aggregate_id TEXT PRIMARY KEY, session_date TEXT NOT NULL, "
            "ticker TEXT NOT NULL, occurred_at TEXT NOT NULL, payload TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS ix_flow_live_day ON flow_live(session_date, ticker)")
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
GAP_ALERT_S = 180.0   # 盘中全标的 3 分钟没有任何成交 = 断流（WS 断线 / 进程停摆 / 重启空窗），不是「真实 0 净流」


class OrderflowService:
    def __init__(self, hub: Hub, store: SqliteStore | None, *, tickers: list[str], r: float, q_of,
                 delta_lookup=None, publish_s: float = 1.0, persist: bool = True, snapshot_dir: Path | None = None):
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
        # flow_live 写库健康：任何一批写失败都会让「引擎有、库没有」（12-15 事故）→ 计数 + 持续告警 + /api/feed-health 暴露
        self.write_stats = {"batches_ok": 0, "batches_failed": 0, "rows_ok": 0, "rows_failed": 0, "consecutive_failures": 0,
                            "last_error": None, "last_error_at": None, "last_ok_at": None, "alerting": False}
        self._write_warn_at = 0.0
        self.gaps: list[dict] = []        # 实时流断档记录（含重启空窗）：{from, to, secs, kind}，供 /api/feed-health 与运维排查
        self._boot_last = None
        self._live_last = None             # 全标的最新一笔成交时间（含启动回放的尾部），用来发现 ≥ GAP_ALERT_S 的断档
        self.on_live = None  # callable(ts)：实时（非回放）成交到达，用于回放 → 实盘无缝切换

    def _latest_spot(self, ticker: str, ts) -> float | None:
        """成交行没带标的价（SPX）时：用最新指数 / 正股报价（hub quote:{T}，SPX 来自夜航社指数推送）。"""
        q = self.hub.latest(f"quote:{ticker}") if self.hub is not None else None
        try:
            v = float(q["quote"]["last_price"]) if q else None
        except (KeyError, TypeError, ValueError):
            return None
        return v if v and v > 0 else None

    def ensure_schema(self):
        return self.store.submit(lambda c: [c.execute(s) for s in FLOW_DDL]) if self.store else None

    def start(self, replay_today: bool = True, core: list[str] | None = None) -> None:
        self._core = core or []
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
        with self._lock:
            return self._cache.get(ticker)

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
        """入写队列并盯住结果：失败（磁盘 / 锁 / 队列已关闭）不再静默。"""
        n = len(rows)
        try:
            fut = self.store.submit(lambda con: self._write_flow(con, rows))
        except Exception as e:  # noqa: BLE001  （存储已关闭等）
            self._on_write_done(n, e)
            return
        fut.add_done_callback(lambda f: self._on_write_done(n, f.exception()))

    def _on_write_done(self, n: int, err: BaseException | None) -> None:
        """写线程里回调：只做计数与限频日志，O(1)。"""
        w = self.write_stats
        now = time.time()
        if err is None:
            w["batches_ok"] += 1
            w["rows_ok"] += n
            w["last_ok_at"] = now
            if w["consecutive_failures"]:
                log.warning("flow_live 写库恢复（此前连续失败 %d 批，累计丢 %d 行；丢失的逐笔不会自动补回，见 /api/feed-health.orderflow.write）",
                            w["consecutive_failures"], w["rows_failed"])
            w["consecutive_failures"] = 0
            w["alerting"] = False
            return
        w["batches_failed"] += 1
        w["rows_failed"] += n
        w["consecutive_failures"] += 1
        w["last_error"] = f"{type(err).__name__}: {err}"[:200]
        w["last_error_at"] = now
        w["alerting"] = True
        if now - self._write_warn_at >= WRITE_WARN_EVERY_S or w["consecutive_failures"] == 1:   # 首次立即报，之后每 30 s 一条汇总
            self._write_warn_at = now
            log.error("flow_live 写库失败！本批 %d 行未入库（连续 %d 批，累计 %d 批 / %d 行）：%s —— 引擎内存仍在累计，但重启后这些成交会缺失",
                      n, w["consecutive_failures"], w["batches_failed"], w["rows_failed"], w["last_error"])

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
        prefix = "INSERT OR REPLACE INTO flow_live(aggregate_id,session_date,ticker,occurred_at,payload) VALUES "
        for i in range(0, len(rows), 128):
            page = rows[i:i + 128]
            con.execute(prefix + ",".join(["(?,?,?,?,?)"] * len(page)),
                        [value for row in page for value in row])
        return len(rows)

    # ---------------- 引擎快照（核心标的）：启动时载入 + 只补 rowid 之后的增量 ----------------
    def _snap_path(self, day: str, t: str) -> Path:
        return self.snapshot_dir / day / f"{t}.pkl"

    def _load_snapshot(self, day: str, t: str) -> int | None:
        """载入成功返回游标 rowid；口径签名 / 日期不符或损坏 → None（全量回放）。"""
        if self.snapshot_dir is None:
            return None
        p = self._snap_path(day, t)
        try:
            with p.open("rb") as f:
                d = pickle.load(f)
            if d.get("sig") != _engine_sig() or d.get("day") != day or d.get("ticker") != t:
                return None
            self.engine.flows[t] = d["flow"]
            return int(d["cursor"])
        except (OSError, pickle.UnpicklingError, EOFError, KeyError, TypeError, ValueError, AttributeError):
            return None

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
            blob = pickle.dumps({"sig": sig, "day": day, "ticker": t, "cursor": cur, "flow": tf}, protocol=5)
            tmp = self._snap_path(day, t).with_suffix(".tmp")
            try:
                tmp.write_bytes(blob)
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

    def _replay_batches(self, day, ticker, cursor):
        # One SQLite/Python handoff per page instead of one GIL reacquire per row.
        while True:
            page = self.store.query(
                "SELECT max(id) AS last_id, json_group_array(payload) AS batch FROM "
                "(SELECT rowid AS id, payload FROM flow_live WHERE session_date=? AND ticker=? "
                "AND rowid>? ORDER BY rowid LIMIT ?)", (day, ticker, cursor, REPLAY_CHUNK))[0]
            if page["last_id"] is None:
                return
            cursor = page["last_id"]
            batch = []
            for raw in json.loads(page["batch"]):
                try:
                    batch.append(json.loads(raw))
                except (TypeError, ValueError):
                    continue
            yield batch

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
                if t in ready:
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
        day = datetime.now(ET).date().isoformat()
        core = [t for t in (core or []) if t in self.tickers]
        order = core + [t for t in self.tickers if t not in core]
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
            for buf in self._replay_batches(day, t, cursor or 0):
                self._process(buf, persist=False)
                total += len(buf)
                if ready:
                    self._drain_ready(ready, pending)
                    if time.monotonic() >= next_pub:
                        self._publish(ready)
                        next_pub = time.monotonic() + self.publish_s
                time.sleep(0)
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
            with self._lock:
                self._cache[t] = snap
            last = snap["series"][-1] if snap["series"] else None
            self.hub.publish_threadsafe(f"flow:{t}", {"type": "flow", "ticker": t, "hiro": snap["hiro"],
                                                      "tide": snap["tide"], "point": last})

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
            try:
                item = self._q.get(timeout=max(0.0, next_pub - time.monotonic()))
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
            if snap_dirty and time.monotonic() >= next_snap:
                self._safe_save()
                snap_dirty = False
                next_snap = time.monotonic() + SNAPSHOT_S
        self._publish()
