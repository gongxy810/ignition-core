"""每日收盘自检：运行指标按日累计落盘，收盘后核对库内数据，判定当日能否计入样本外。

- 运行中每 TICK_S 把本进程的当日增量写进 data/cache/session_health/{日}.json 的 runs[启动时刻]；重启各记各的，读取时合并。
- 报告 = 运行指标 + 直接查库得到的缺失分钟（K 线 / 逐笔），写 {日}.report.json。服务没在跑也能用 scripts/session_check.py 生成。
判定：任一「不合格」条件成立即不计入；「提示」不影响判定。
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from app.engine.clock import is_trading_day
from app.services.feed_watchdog import rth_elapsed
from app.services.spx_gap_fill import ranges, session_minutes
from app.timeutil import ET, wall

log = logging.getLogger(__name__)
CORE = ("SPX", "SPY", "QQQ")
TICK_S = 30.0
SETTLE_MIN = 5              # 收盘后几分钟出报告
RETRY_S, RETRY_UNTIL_MIN = 600.0, 60   # 不合格时每 10 分钟重查，直到收盘后 60 分钟（K 线还在补）
BREAK_FAIL_S = 60.0         # 盘中逐笔中断 / 停机达到此长度 → 不合格
STALL_WARN_MS = 1500.0
WAL_WARN_BYTES = 512 * 1024 * 1024
PAGE = 20_000
VIEW_TTL_S = 300.0


def _close_wall(day: str) -> int | None:
    m = session_minutes(day)
    return m[-1] if m else None


def _clip(a: float, b: float, lo: float, hi: float) -> float:
    return max(0.0, min(b, hi) - max(a, lo))


# ---------------- 查库 ----------------
def missing_klines(query, t: str, day: str) -> list[int]:
    have = {r[0] for r in query("SELECT ts FROM prices WHERE symbol=? AND day=?", (t, day))}
    return [m for m in session_minutes(day) if m not in have]


def missing_flow(query, t: str, day: str, pause=time.sleep) -> tuple[list[int], int]:
    """没有任何逐笔的分钟（分钟末）与总行数。按 rowid 分页，每页是独立的短读事务，不钉住 WAL。"""
    seen, n, last = set(), 0, 0
    while True:
        r = query("SELECT MAX(id), COUNT(*), GROUP_CONCAT(DISTINCT substr(ts,1,16)||substr(ts,-6)) FROM "
                  "(SELECT rowid AS id, occurred_at AS ts FROM flow_live WHERE session_date=? AND ticker=? AND rowid>? "
                  "ORDER BY rowid LIMIT ?)", (day, t, last, PAGE))[0]
        if r[0] is None:
            break
        last, n = r[0], n + r[1]
        seen.update(str(r[2] or "").split(","))
        pause(0.005)
    have = set()
    for x in seen:
        try:
            have.add(wall(datetime.fromisoformat(f"{x[:16]}{x[16:]}")) + 60)
        except ValueError:
            continue
    return [m for m in session_minutes(day) if m not in have], n


# ---------------- 报告 ----------------
def merge_runs(rec: dict | None) -> dict | None:
    runs = list(((rec or {}).get("runs") or {}).values())
    if not runs:
        return None
    out: dict = {"runs": len(runs), "sum": {}, "max": {}, "pending": 0, "stalls": [], "flow_gaps": [], "opend": [], "watchdog": []}
    for r in sorted(runs, key=lambda x: x["started"]):
        for k, v in r["sum"].items():
            out["sum"][k] = out["sum"].get(k, 0) + v
        for k, v in r["max"].items():
            out["max"][k] = max(out["max"].get(k, 0), v)
        out["pending"] = r.get("pending", 0)   # 最后一个进程的现值；上一进程留下的由它启动补录
        for k in ("stalls", "flow_gaps", "opend", "watchdog"):
            out[k] += r.get(k) or []
    return out


def downtime(rec: dict, day: str, upto: float) -> list[tuple[float, float]]:
    """常规时段内服务没在运行的区间（epoch 秒），精度约 TICK_S。"""
    mins = session_minutes(day)
    d0 = datetime.fromisoformat(day).replace(tzinfo=ET)
    lo = d0.timestamp() + 570 * 60
    hi = min(upto, lo + len(mins) * 60)
    out, at = [], lo
    for r in sorted(rec["runs"].values(), key=lambda x: x["started"]):
        if r["started"] - at >= BREAK_FAIL_S and min(r["started"], hi) - at >= BREAK_FAIL_S:
            out.append((at, min(r["started"], hi)))
        at = max(at, r["last"])
    if hi - at >= BREAK_FAIL_S + TICK_S:
        out.append((at, hi))
    return out


def build_report(day: str, rec: dict | None, main_query, kline_query, *, tickers=CORE, now: datetime | None = None) -> dict:
    now = (now or datetime.now(ET)).astimezone(ET)
    close = _close_wall(day)
    if close is None:
        return {"day": day, "status": "not_trading_day", "qualified": None, "fails": [], "warns": []}
    complete = wall(now) >= close + 120
    kl = {t: missing_klines(kline_query, t, day) for t in tickers}
    fl = {t: missing_flow(main_query, t, day) for t in tickers}
    m = merge_runs(rec)
    fails, warns = [], []
    hm = lambda x: datetime.fromtimestamp(x, ET).strftime("%H:%M:%S")  # noqa: E731
    for t, x in kl.items():
        if x:
            fails.append(f"{t} K 线缺 {len(x)} 分钟：{'、'.join(ranges(x)[:6])}")
    for t, (x, _) in fl.items():
        if x:
            fails.append(f"{t} 逐笔缺 {len(x)} 分钟：{'、'.join(ranges(x)[:6])}")
    metrics = None
    if m is None:
        warns.append("没有运行指标记录（当日服务是旧版本或没有运行）：只核对了库内分钟是否齐全，写库丢行等情况无从判断")
    else:
        s, mx = m["sum"], m["max"]
        down = downtime(rec, day, now.timestamp())
        lo = datetime.fromisoformat(day).replace(tzinfo=ET).timestamp() + 570 * 60
        hi = lo + len(session_minutes(day)) * 60
        gaps = [g for g in m["flow_gaps"] if _clip(g[0], g[1], lo, hi) > 0]
        metrics = {"write_failed_rows": s.get("rows_failed", 0), "refilled_rows": s.get("rows_refilled", 0),
                   "pending_rows": m["pending"], "rejected_rows": s.get("rows_rejected", 0), "lost_rows": s.get("rows_lost", 0),
                   "dropped_frames": s.get("dropped_frames", 0), "kline_write_errors": s.get("kline_write_errors", 0),
                   "lock_retries": s.get("lock_retries", 0), "wal_peak_mb": round(mx.get("wal", 0) / 1e6, 1),
                   "checkpoint_yields": s.get("ckpt_yields", 0), "opend_reconnects": s.get("opend_reconnects", 0),
                   "opend_stale_dropped": s.get("stale_bars", 0), "opend_backlog_peak": mx.get("backlog", 0),
                   "loop_stall_max_ms": round(mx.get("loop_rth_ms", 0)), "loop_stall_max_all_day_ms": round(mx.get("loop_ms", 0)),
                   "loop_stalls": len(m["stalls"]), "watchdog_fired": s.get("watchdog_fired", 0),
                   "flow_interruptions": [[hm(a), hm(b)] for a, b in gaps], "downtime": [[hm(a), hm(b)] for a, b in down],
                   "processes": m["runs"], "worst_stalls": sorted(m["stalls"], key=lambda x: -x["ms"])[:5],
                   "opend_reconnect_log": m["opend"][-20:]}
        for k, label in (("pending_rows", "待补录"), ("lost_rows", "丢失"), ("rejected_rows", "被拒写入"), ("dropped_frames", "分发队列满而丢弃的帧")):
            if metrics[k]:
                fails.append(f"逐笔写库：{label} {metrics[k]}")
        fails += [f"盘中服务停机 {hm(a)}–{hm(b)}" for a, b in down]
        for a, b in gaps:
            (fails if b - a >= BREAK_FAIL_S else warns).append(f"逐笔流中断 {hm(a)}–{hm(b)}（{b - a:.0f} s）")
        if metrics["refilled_rows"]:
            warns.append(f"写库曾失败 {metrics['write_failed_rows']} 行，已补回 {metrics['refilled_rows']} 行")
        if metrics["wal_peak_mb"] * 1e6 > WAL_WARN_BYTES:
            warns.append(f"WAL 峰值 {metrics['wal_peak_mb']:.0f} MB")
        if metrics["opend_reconnects"]:
            warns.append(f"OpenD 重连 {metrics['opend_reconnects']} 次")
        if metrics["loop_stall_max_ms"] > STALL_WARN_MS:
            warns.append(f"盘中最大循环卡顿 {metrics['loop_stall_max_ms'] / 1000:.1f} s")
    if not complete:
        warns.append("当日尚未收盘（收盘后 2 分钟起才出判定）")
    return {"day": day, "status": "final" if complete else "intraday", "generated_at": now.isoformat(timespec="seconds"),
            "qualified": None if not complete else False if fails else True if metrics else None, "fails": fails, "warns": warns,
            "missing_kline_minutes": {t: len(x) for t, x in kl.items()}, "missing_flow_minutes": {t: len(x) for t, (x, _) in fl.items()},
            "flow_rows": {t: n for t, (_, n) in fl.items()}, "metrics": metrics}


def format_report(r: dict) -> str:
    if r["status"] == "not_trading_day":
        return f"{r['day']} 非交易日"
    head = {True: "合格，可计入样本外", False: "不合格，不计入样本外", None: "未定"}[r["qualified"]]
    out = [f"{r['day']} 数据自检：{head}"]
    out += [f"  [不合格] {x}" for x in r["fails"]] + [f"  [提示] {x}" for x in r["warns"]]
    j = lambda d: "  ".join(f"{k} {v:,}" for k, v in d.items())  # noqa: E731
    out += [f"  缺失分钟  K 线：{j(r['missing_kline_minutes'])} | 逐笔：{j(r['missing_flow_minutes'])}", f"  逐笔行数  {j(r['flow_rows'])}"]
    m = r["metrics"]
    if m:
        out += [f"  写库      失败 {m['write_failed_rows']:,} 行 / 补录 {m['refilled_rows']:,} / 待补 {m['pending_rows']:,} / 丢失 {m['lost_rows']:,}；锁重试 {m['lock_retries']} 次",
                f"  WAL 峰值  {m['wal_peak_mb']:,.0f} MB（checkpoint 让出 {m['checkpoint_yields']} 次）",
                f"  OpenD     重连 {m['opend_reconnects']} 次，丢弃过期 K 线推送 {m['opend_stale_dropped']:,}，回调积压峰值 {m['opend_backlog_peak']:,}",
                f"  循环卡顿  盘中最大 {m['loop_stall_max_ms'] / 1000:.2f} s，全天 {m['loop_stall_max_all_day_ms'] / 1000:.2f} s，>1.5 s 共 {m['loop_stalls']} 次",
                f"  看门狗    触发 {m['watchdog_fired']} 次；进程数 {m['processes']}"]
    return "\n".join(out)


def load_record(folder: Path, day: str) -> dict | None:
    try:
        d = json.loads((Path(folder) / f"{day}.json").read_text(encoding="utf-8"))
        return d if isinstance(d.get("runs"), dict) else None
    except (OSError, ValueError, AttributeError):
        return None


def _write(p: Path, d: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


class SessionHealth:
    def __init__(self, folder: Path, *, flow, main_db, kdb, moomoo, streams, loop, watchdog, gc_keeper=None, now_fn=None):
        self.dir = Path(folder)
        self.flow, self.main_db, self.kdb, self.moomoo, self.streams = flow, main_db, kdb, moomoo, streams
        self.loop, self.watchdog, self.gc_keeper = loop, watchdog, gc_keeper
        self.now_fn = now_fn or (lambda: datetime.now(ET))
        self.run_id = str(int(time.time() * 1000))
        self.day: str | None = None
        self.rec: dict | None = None
        self.origin: dict = {}
        self.started = time.time()
        self.reported: dict[str, dict] = {}
        self._report_at = 0.0
        self._view: dict[str, tuple[float, dict]] = {}
        self._view_lock = threading.Lock()

    def _sums(self) -> dict:
        w, d, k = self.flow.write_stats, self.main_db.stats, self.kdb.stats
        c = self.moomoo.counters
        return {**{x: w.get(x, 0) for x in ("rows_failed", "rows_refilled", "rows_rejected", "rows_lost", "batches_failed")},
                "lock_retries": d.lock_retries + k.lock_retries, "lock_exhausted": d.lock_exhausted + k.lock_exhausted,
                "ckpt_yields": d.ckpt_yields + k.ckpt_yields, "kline_write_errors": k.errors,
                "opend_reconnects": c["reconnects"], "stale_bars": c["stale_bars"], "health_fails": c["health_fails"],
                "dropped_frames": self.streams.dropped_frames.get("flow", 0), "watchdog_fired": self.watchdog.fired}

    def _roll(self, day: str) -> None:
        """首次 / 跨日：当日从零计；峰值类统计重新开始。"""
        self.origin = {} if self.day is None else self._sums()
        if self.day is not None:
            self.started = time.time()
            for db in (self.main_db, self.kdb):
                db.stats.wal_peak_bytes = db.wal_bytes()
            self.moomoo.counters["backlog_peak"] = 0
        self.day = day
        self.rec = load_record(self.dir, day) or {"day": day, "runs": {}}
        self.rec["runs"][self.run_id] = {"started": self.started, "last": self.started, "sum": {}, "max": {}, "stalls": []}

    def tick(self) -> None:
        """线程里调用。"""
        now = self.now_fn().astimezone(ET)
        day = now.date().isoformat()
        lag, stalls = self.loop.drain()
        if not is_trading_day(now.date()):
            return
        if day != self.day:
            self._roll(day)
        run, cur = self.rec["runs"][self.run_id], self._sums()
        run["last"] = time.time()
        run["sum"] = {k: v - self.origin.get(k, 0) for k, v in cur.items()}
        mx = run["max"]
        mx["loop_ms"] = round(max(mx.get("loop_ms", 0), lag), 1)
        if rth_elapsed(now) is not None:
            mx["loop_rth_ms"] = round(max(mx.get("loop_rth_ms", 0), lag), 1)
        mx["wal"] = max(self.main_db.stats.wal_peak_bytes, self.kdb.stats.wal_peak_bytes, self.main_db.wal_bytes())
        mx["backlog"] = self.moomoo.counters["backlog_peak"]
        run["pending"] = self.flow.write_stats.get("rows_pending", 0)
        run["stalls"] = [*run["stalls"], *stalls][-100:]
        t0 = self.started
        sup = self.streams.flow
        gaps = [[g["start"], g["end"]] for g in sup.gaps if g["end"] >= t0]
        if sup._gap_start is not None:
            gaps.append([sup._gap_start, time.time()])
        for e in self.watchdog.events:   # 连着但没数据：监督器不知道，由看门狗记
            if e["channel"] == "flow" and (e["to"] or time.time()) >= t0:
                gaps.append([e["from"], e["to"] or time.time()])
        run["flow_gaps"] = _union(gaps)
        run["opend"] = [x for x in self.moomoo.reconnect_log if x["at"] >= t0]
        run["watchdog"] = [e for e in self.watchdog.events if (e["to"] or time.time()) >= t0]
        _write(self.dir / f"{day}.json", self.rec)

    def report(self, day: str | None = None) -> dict:
        now = self.now_fn().astimezone(ET)
        day = day or now.date().isoformat()
        rec = self.rec if day == self.day else load_record(self.dir, day)
        return build_report(day, rec, self.main_db.query, self.kdb.query, now=now)

    def view(self, day: str | None = None) -> dict:
        """接口用：核对逐笔要翻整日数百万行（约 1 分钟磁盘读），同一天 VIEW_TTL_S 内复用，且同时只跑一个。"""
        day = day or self.now_fn().astimezone(ET).date().isoformat()
        with self._view_lock:
            at, r = self._view.get(day, (-1e9, None))
            if r is None or time.monotonic() - at > VIEW_TTL_S:
                r = self.report(day)
                self._view = {day: (time.monotonic(), r)}
            return r

    def maybe_report(self) -> dict | None:
        now = self.now_fn().astimezone(ET)
        day = now.date().isoformat()
        close = _close_wall(day) if is_trading_day(now.date()) else None
        if close is None:
            return None
        past = wall(now) - close
        done = self.reported.get(day)
        if past < SETTLE_MIN * 60 or time.monotonic() < self._report_at:
            return None
        if done is None and (old := _read_report(self.dir, day)) is not None and old.get("qualified"):
            done = self.reported[day] = old
        if done is not None and (done.get("qualified") or past > RETRY_UNTIL_MIN * 60):
            return None
        self._report_at = time.monotonic() + RETRY_S
        r = self.reported[day] = self.report(day)
        _write(self.dir / f"{day}.report.json", r)
        log.log(logging.INFO if r["qualified"] else logging.WARNING, "收盘自检\n%s", format_report(r))
        return r

    async def run(self) -> None:
        while True:
            for fn in (self.tick, self.maybe_report):
                try:
                    await asyncio.to_thread(fn)
                except Exception as e:  # noqa: BLE001
                    log.warning("数据自检 %s 失败: %s", fn.__name__, e, exc_info=True)
            if self.gc_keeper is not None and self.gc_keeper.due(self.now_fn().astimezone(ET)):
                await asyncio.to_thread(self.gc_keeper.collect)
            await asyncio.sleep(TICK_S)


def _read_report(folder: Path, day: str) -> dict | None:
    try:
        return json.loads((Path(folder) / f"{day}.report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _union(gaps: list[list[float]]) -> list[list[float]]:
    out: list[list[float]] = []
    for a, b in sorted(gaps):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


# ---------------- 离线（脚本）----------------
def offline_report(settings, day: str, now: datetime | None = None) -> dict:
    """只读打开两个库生成报告；服务运行与否都可用。"""
    cons = [sqlite3.connect(f"{Path(p).resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
            for p in (settings.sqlite_path, settings.chart_prices_path)]
    try:
        q = [lambda sql, a=(), c=c: c.execute(sql, a).fetchall() for c in cons]
        return build_report(day, load_record(settings.data_root / "cache" / "session_health", day), *q, now=now)
    finally:
        for c in cons:
            c.close()


def last_trading_day(now: datetime | None = None) -> str:
    d: date = (now or datetime.now(ET)).astimezone(ET).date()
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d.isoformat()
