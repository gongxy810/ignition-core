"""flow_live 保留期：收盘后把「最近 N 个交易日」之前的逐笔原文导出为 lake parquet，校验行数一致后再分批删库。

背景（2026-12-22 审计 P0）：flow_live 每笔成交一行完整 JSON，8 个交易日 ≈ 50 GB（约 6 GB/天），无任何清理。

流程（每个 (日, 标的) 独立、可中断、可续跑）：
1. 导出：iter_query 分块流式读（每块独立短读事务，不钉 WAL）→ ParquetWriter 写临时文件 → 重读元数据行数，
   与写入行数、库内 COUNT(*) 三者一致才 os.replace 成正式文件
   lake/session_date_et={日}/symbol={T}/dataset=flow_events/flowlive-000.parquet（列：raw = payload 原文 + 结构化列；
   replay_service / flow_panel_service 读 raw 列，回放不受影响）。
2. 删除：删前再核对一次「正式文件行数 == 库内行数」；按 rowid 小批经 SqliteStore 单写线程删除（与实时写入交错，不长时间占写锁），
   删除总数必须等于导出行数，否则停在该 (日, 标的) 并告警。
3. 每处理完一天：wal_checkpoint(TRUNCATE)。
护栏：
- 只操作主库 flow_live；拒绝任何指向 paper_trades.db 的库（模拟账本与行情库物理隔离，这里也不 import paper_trader）。
- 目标目录已有别的 parquet（旧管线产物）→ 不覆盖、不删库，记入 state.skipped 等人工处理。
- 时间窗：交易日 16:30 ET 之后到次日 08:30 ET，或非交易日全天；窗外立即停手，下次续跑。
- 磁盘剩余 < MIN_FREE_BYTES 不导出。
已删页面进 SQLite 空闲页、由新写入复用（文件不缩小；要缩小需另行 VACUUM，未自动做）。
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import threading
import time
from datetime import datetime, time as dtime
from pathlib import Path

from app.engine.clock import is_trading_day
from app.services.kline_backfill import recent_sessions
from app.timeutil import ET

log = logging.getLogger(__name__)

FILE_NAME = "flowlive-000.parquet"
WINDOW_START, WINDOW_END = dtime(16, 30), dtime(8, 30)
MIN_FREE_BYTES = 5 * 1024 ** 3
READ_CHUNK = 20_000
DELETE_PAUSE_S = 0.05
CHECK_EVERY_S = 600.0

DAYS_SQL = ("WITH RECURSIVE d(x) AS (SELECT MIN(session_date) FROM flow_live UNION ALL "
            "SELECT (SELECT MIN(session_date) FROM flow_live WHERE session_date>d.x) FROM d WHERE d.x IS NOT NULL) "
            "SELECT x FROM d WHERE x IS NOT NULL AND x<?")
TICKERS_SQL = ("WITH RECURSIVE t(x) AS (SELECT MIN(ticker) FROM flow_live WHERE session_date=? UNION ALL "
               "SELECT (SELECT MIN(ticker) FROM flow_live WHERE session_date=? AND ticker>t.x) FROM t WHERE t.x IS NOT NULL) "
               "SELECT x FROM t WHERE x IS NOT NULL")


class ArchiveError(RuntimeError):
    pass


def in_window(now: datetime) -> bool:
    n = now.astimezone(ET)
    if not is_trading_day(n.date()):
        return True
    return n.time() >= WINDOW_START or n.time() < WINDOW_END


def _schema():
    import pyarrow as pa
    return pa.schema([("aggregate_id", pa.string()), ("session_date", pa.string()), ("ticker", pa.string()),
                      ("occurred_at", pa.string()), ("has_sweep", pa.int8()), ("raw", pa.string())])


class FlowArchiver:
    def __init__(self, settings, store, *, keep_days: int = 3, delete_batch: int = 5000, now_fn=None):
        if Path(store.path).name == "paper_trades.db":
            raise ValueError("flow 归档只允许操作主行情库，拒绝 paper_trades.db")
        self.s, self.store, self.keep_days, self.delete_batch = settings, store, max(1, int(keep_days)), int(delete_batch)
        self.now_fn = now_fn or (lambda: datetime.now(ET))
        self._stop = threading.Event()
        self.state = {"runs": 0, "last_run": None, "archived": [], "skipped": {}, "errors": {}, "rows_deleted": 0,
                      "last_checkpoint": None, "pending_days": None}

    def stop(self) -> None:
        self._stop.set()

    # ---------------- 判定 ----------------
    def cutoff(self) -> str:
        """保留最近 keep_days 个交易日（含当日）：早于返回值的日子归档。"""
        return min(recent_sessions(self.now_fn(), self.keep_days))

    def days_to_archive(self) -> list[str]:
        return [r[0] for r in self.store.query(DAYS_SQL, (self.cutoff(),))]

    def _dest(self, day: str, t: str) -> Path:
        return self.s.lake_dir / f"session_date_et={day}" / f"symbol={t}" / "dataset=flow_events"

    def _count(self, day: str, t: str) -> int:
        return int(self.store.query("SELECT COUNT(*) FROM flow_live WHERE session_date=? AND ticker=?", (day, t))[0][0])

    @staticmethod
    def _file_rows(p: Path) -> int:
        import pyarrow.parquet as pq
        return pq.ParquetFile(p).metadata.num_rows

    def _covered(self, final: Path, day: str, t: str) -> bool:
        """库内该 (日, 标的) 剩下的每个 aggregate_id 都在导出文件里。"""
        import pyarrow.parquet as pq
        ids = set(pq.read_table(final, columns=["aggregate_id"]).column(0).to_pylist())
        return all(r["aggregate_id"] in ids for r in self.store.iter_query(
            "SELECT aggregate_id FROM flow_live WHERE session_date=? AND ticker=?", (day, t), chunk=READ_CHUNK))

    # ---------------- 导出 ----------------
    def export(self, day: str, t: str) -> int:
        """导出一个 (日, 标的)，返回行数。已有本模块的正式文件且行数等于库内行数 → 直接复用（续跑）。"""
        import pyarrow as pa
        import pyarrow.parquet as pq
        d = self._dest(day, t)
        final = d / FILE_NAME
        foreign = [p.name for p in d.glob("*.parquet") if p.name != FILE_NAME] if d.is_dir() else []
        if foreign:
            raise ArchiveError(f"目标目录已有其他 parquet {foreign}，不覆盖，需人工合并")
        db_rows = self._count(day, t)
        if final.exists():
            file_rows = self._file_rows(final)
            if file_rows == db_rows:
                return db_rows
            if db_rows < file_rows and self._covered(final, day, t):
                return db_rows  # 上次删到一半中断：库里剩下的行都在文件里，续删
            raise ArchiveError(f"已有导出文件行数 {file_rows} ≠ 库内 {db_rows}，且库内有文件外的行，不删库")
        if shutil.disk_usage(self.s.lake_dir).free < MIN_FREE_BYTES:
            raise ArchiveError("磁盘剩余不足 5 GB，暂停导出")
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / (FILE_NAME + ".tmp")
        schema, written = _schema(), 0
        cols = {k: [] for k in schema.names}
        try:
            with pq.ParquetWriter(tmp, schema, compression="zstd") as w:
                def flush():
                    nonlocal written
                    if cols["raw"]:
                        w.write_batch(pa.record_batch([pa.array(cols[k], type=schema.field(k).type) for k in schema.names],
                                                      schema=schema))
                        written += len(cols["raw"])
                        for v in cols.values():
                            v.clear()
                for r in self.store.iter_query(
                        "SELECT aggregate_id, session_date, ticker, occurred_at, has_sweep, payload FROM flow_live "
                        "WHERE session_date=? AND ticker=?", (day, t), chunk=READ_CHUNK):
                    if self._stop.is_set():
                        raise ArchiveError("已停止")
                    cols["aggregate_id"].append(r["aggregate_id"])
                    cols["session_date"].append(r["session_date"])
                    cols["ticker"].append(r["ticker"])
                    cols["occurred_at"].append(r["occurred_at"])
                    cols["has_sweep"].append(int(r["has_sweep"] or 0))
                    cols["raw"].append(r["payload"])
                    if len(cols["raw"]) >= READ_CHUNK:
                        flush()
                flush()
            with open(tmp, "r+b") as f:  # Windows 上 fsync 需要可写句柄
                os.fsync(f.fileno())
            file_rows = self._file_rows(tmp)
            db_rows = self._count(day, t)
            if not (file_rows == written == db_rows):
                raise ArchiveError(f"行数校验失败：写入 {written} / 文件 {file_rows} / 库内 {db_rows}")
            os.replace(tmp, final)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return written

    # ---------------- 删除 ----------------
    def delete(self, day: str, t: str, expect: int) -> int:
        final = self._dest(day, t) / FILE_NAME
        if not final.exists() or self._file_rows(final) < expect or self._count(day, t) != expect:
            raise ArchiveError("删除前复核失败：导出文件与库内行数不一致")
        sql = ("DELETE FROM flow_live WHERE rowid IN "
               "(SELECT rowid FROM flow_live WHERE session_date=? AND ticker=? LIMIT ?)")
        total = 0
        while True:
            if self._stop.is_set() or not in_window(self.now_fn()):
                raise ArchiveError(f"删除中途停止（已删 {total}/{expect}），下次续跑")
            n = self.store.submit(lambda c: c.execute(sql, (day, t, self.delete_batch)).rowcount).result(timeout=300)
            total += n
            self.state["rows_deleted"] += n
            if n < self.delete_batch:
                break
            time.sleep(DELETE_PAUSE_S)
        if total != expect:
            raise ArchiveError(f"删除行数 {total} ≠ 导出 {expect}")
        return total

    # ---------------- 一轮 ----------------
    def run_once(self) -> dict:
        """线程里调用。处理所有待归档的日子，窗外 / 停止 / 出错即返回（下次续跑）。"""
        self.state["runs"] += 1
        self.state["last_run"] = self.now_fn().astimezone(ET).isoformat()
        days = self.days_to_archive()
        self.state["pending_days"] = days
        for day in days:
            for t in [r[0] for r in self.store.query(TICKERS_SQL, (day, day))]:
                if self._stop.is_set() or not in_window(self.now_fn()):
                    return self.state
                key = f"{day} {t}"
                if key in self.state["skipped"]:
                    continue
                t0 = time.monotonic()
                try:
                    n = self.export(day, t)
                    self.delete(day, t, n)
                except ArchiveError as e:
                    if "人工" in str(e):
                        self.state["skipped"][key] = str(e)
                    else:
                        self.state["errors"][key] = str(e)
                    log.warning("flow 归档 %s：%s", key, e)
                    continue
                self.state["errors"].pop(key, None)
                self.state["archived"] = [*self.state["archived"][-49:], {"day": day, "ticker": t, "rows": n}]
                log.info("flow 归档 %s %s：%d 行 → parquet，已校验并删库（%.0f s）", day, t, n, time.monotonic() - t0)
            r = self.store.checkpoint_truncate()
            self.state["last_checkpoint"] = {"day": day, "result": list(r) if r else None,
                                             "wal_bytes": self.store.wal_bytes()}
            log.info("flow 归档 %s 完成，wal_checkpoint(TRUNCATE)=%s，-wal %.0f MB", day, r, self.store.wal_bytes() / 1e6)
        self.state["pending_days"] = self.days_to_archive()
        return self.state

    async def run(self) -> None:
        while not self._stop.is_set():
            if in_window(self.now_fn()):
                try:
                    await asyncio.to_thread(self.run_once)
                except Exception as e:  # noqa: BLE001
                    self.state["errors"]["run"] = f"{type(e).__name__}: {e}"
                    log.exception("flow 归档失败")
            for _ in range(int(CHECK_EVERY_S)):
                if self._stop.is_set():
                    return
                await asyncio.sleep(1.0)

