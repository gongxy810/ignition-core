"""规格 2.3 面板服务：HIRO / Market Tide 分钟序列、指数篮子、滚动窗与 HIRO Signal Gauge。0 units。

- 实盘：OrderflowService 的工作线程每处理一笔就把同一笔贡献交给 on_contrib（O(1)），本服务不读库、不重复算 Δ。
- 推送：每秒一次，只推有人订阅的 `flowpanel:{标的或篮子}`，内容是当前分钟的累计采样点。
- 历史：完整交易日的分钟序列存 cache/flow_panel/{日期}/{标的}.json，供回放与 30 / 5 日量程。缺的由后台从本地
  flow_live / lake 重算（与实盘同一引擎）；成交有缺口的日子记为不完整，不进量程。
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections import Counter
from datetime import datetime, time as dtime
from pathlib import Path

from app.engine import flow_panel as fp
from app.engine.clock import is_trading_day
from app.timeutil import ET, wall

log = logging.getLogger(__name__)
FINAL_T = dtime(16, 20)
DEGRADED = [
    "无 OPRA 条件码：捆绑正股用上游标记剔除；交叉盘 c/d/h 无法识别",
    "非交易时段码用 09:30–16:15 近似",
    "Δ 优先取期权链，缺失用 BSM；回放日没有当时的链 Δ，全部为 BSM",
]


def _sig() -> str:
    import app.engine.orderflow as of
    h = hashlib.sha1(Path(of.__file__).read_bytes())
    h.update(Path(fp.__file__).read_bytes())
    return h.hexdigest()[:12]


class FlowPanelService:
    def __init__(self, settings, hub, db, replay, flow, tickers: list[str], *, now_fn=None):
        self.s, self.hub, self.db, self.replay, self.flow = settings, hub, db, replay, flow
        self.tickers = list(tickers)
        self.core = [t for t in settings.WARM_TICKERS if t in self.tickers]
        self.now_fn = now_fn or (lambda: datetime.now(ET))
        self.push_s = max(0.2, settings.FLOW_PANEL_PUSH_S)
        self._lock = threading.Lock()                    # 保护 _books / _days；持锁均为毫秒级
        self._books: dict[str, fp.FlowBook] = {}
        self.day: str | None = None                      # 实盘簿所属交易日
        self._days: dict[tuple[str, str], dict] = {}     # (日期, 标的) → 归档
        self._sent: dict[str, tuple] = {}
        self._hist: tuple[float, str, list[str]] | None = None   # (monotonic, 今日, 可补算日) —— DISTINCT 扫 flow_live 千万行，必须缓存
        self._view_cache: dict[tuple, tuple[float, dict]] = {}   # view 结果 TTL 缓存（毫秒级响应）
        self._view_lock = threading.Lock()
        self.view_ttl = 1.0
        self.hist_ttl = 300.0
        self._stop = threading.Event()
        self._ths: list[threading.Thread] = []
        self.sig = _sig()
        self.stats = {"pushed": 0, "errors": 0, "last_error": None, "backfilled": 0, "incomplete_days": 0, "backfilling": None}

    # ---------------- OrderflowService 工作线程回调 ----------------
    def on_reset(self, day: str) -> None:
        with self._lock:
            old_day, old = self.day, self._books
            self.day, self._books = day, {}
        if old_day and old_day != day and old:
            self._archive_live(old_day, old)

    def on_seed(self, day: str, t: str, contribs, last_ts) -> None:
        """引擎从快照恢复：把已有贡献一次并入。"""
        bk = fp.FlowBook()
        for c in contribs:
            bk.apply_engine(None, c)
            bk.n += 1
        bk.last_ts = last_ts.timestamp() if last_ts is not None else None
        with self._lock:
            self.day = day
            self._books[t] = bk

    def on_contrib(self, t: str, old, new, ts: datetime) -> None:
        with self._lock:
            bk = self._books.get(t)
            if bk is None:
                bk = self._books[t] = fp.FlowBook()
            bk.apply_engine(old, new)
            bk.touch(ts)

    # ---------------- 线程 ----------------
    def start(self, after: threading.Event | None = None, backfill: bool = True) -> None:
        self._ths = [threading.Thread(target=self._push_loop, name="flow-panel", daemon=True)]
        if backfill:
            self._ths.append(threading.Thread(target=self._backfill_loop, args=(after,), name="flow-panel-hist", daemon=True))
        for t in self._ths:
            t.start()

    def stop(self, timeout: float = 15.0) -> None:
        self._stop.set()
        for t in self._ths:
            t.join(timeout)

    def _fail(self, what: str, e: Exception) -> None:
        self.stats["errors"] += 1
        self.stats["last_error"] = f"{what}: {e}"[:200]
        log.warning("对冲流面板 %s 失败: %s", what, e)

    def keys(self) -> list[str]:
        return [*self.tickers, *fp.BASKETS, "ALL"]

    def members(self, key: str) -> tuple[str, ...]:
        return tuple(self.tickers) if key == "ALL" else fp.BASKETS.get(key, (key,))

    def subscribed(self) -> list[str]:
        pats = {p for sub in list(self.hub._subs) for p in tuple(sub.patterns)}
        if "flowpanel:*" in pats or "*" in pats:
            return self.keys()
        return [k for k in self.keys() if f"flowpanel:{k}" in pats]

    def tick(self) -> int:
        n = 0
        want = self.subscribed()
        if not want or self.replay.active():
            return 0
        for key in want:
            cols, _ = self._live_cols(key)
            if cols is None:
                continue
            point = {"time": cols["time"][-1], **{k: None if cols[k] is None else cols[k][-1] for k in fp.FIELDS}}
            mark = (self.day, *point.values())
            if self._sent.get(key) == mark:
                continue
            self._sent[key] = mark
            self.hub.publish_threadsafe(f"flowpanel:{key}", {"type": "flowpanel", "ticker": key, "day": self.day, "point": point,
                                                             "ts": self.now_fn().timestamp()})
            n += 1
        self.stats["pushed"] += n
        return n

    def _push_loop(self) -> None:
        nxt = time.monotonic()
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001
                self._fail("推送", e)
            nxt = max(nxt + self.push_s, time.monotonic())
            self._stop.wait(nxt - time.monotonic())

    def _live_cols(self, key: str) -> tuple[dict | None, list[str]]:
        with self._lock:  # 持锁只做浅拷贝（≤406 个分钟桶），累计列在锁外算，不阻塞逐笔工作线程
            snaps = {t: {m: list(v) for m, v in self._books[t].by_min.items()} for t in self.members(key)
                     if t in self._books and self._books[t].by_min}
        cols = {}
        for t, by_min in snaps.items():
            bk = fp.FlowBook()
            bk.by_min = by_min
            cols[t] = bk.columns()
        return fp.combine(list(cols.values())), sorted(cols)

    # ---------------- 归档与历史补算 ----------------
    def _path(self, day: str, t: str) -> Path:
        return self.s.data_root / "cache" / "flow_panel" / day / f"{t}.json"

    def _read(self, day: str, t: str) -> dict | None:
        with self._lock:
            d = self._days.get((day, t))
        if d is not None:
            return d
        try:
            d = json.loads(self._path(day, t).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if d.get("sig") != self.sig:
            return None
        with self._lock:
            self._days[(day, t)] = d
        return d

    def _write(self, day: str, t: str, cols: dict | None, complete: bool, n: int) -> dict:
        d = {"sig": self.sig, "day": day, "ticker": t, "complete": complete, "rows": n, "cols": cols, "range": fp.day_range(cols)}
        with self._lock:
            self._days[(day, t)] = d
        with self._view_lock:
            self._view_cache.clear()
        p = self._path(day, t)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(d), encoding="utf-8")
            tmp.replace(p)
        except OSError as e:
            log.warning("对冲流归档写入失败 %s: %s", p, e)
        return d

    def _archive_live(self, day: str, books: dict[str, fp.FlowBook]) -> None:
        """跨日时归档。实盘簿不记录每半小时笔数：用分钟点数判断缺口。"""
        for t, bk in books.items():
            cols = bk.columns()
            cnt = Counter(fp.minute_of_day(m - 60) // 30 for m in cols["time"])
            if cols["time"] and fp.minute_of_day(cols["time"][-1]) >= fp.CLOSE_MIN:
                self._write(day, t, cols, fp.is_complete_day(cnt), bk.n)

    def compute_day(self, day: str, t: str) -> dict | None:
        """从本地成交重算一天（与实盘同一引擎）。没有成交 → None。"""
        from app.engine.orderflow import OrderflowEngine, print_from_nightwatch
        closes = {b["time"]: b["close"] for b in self.replay.klines.bars(t, day)}

        def spot_at(_t, ts):
            m = (wall(ts.astimezone(ET)) // 60 + 1) * 60
            return closes.get(m) or closes.get(m - 60)

        eng = OrderflowEngine(r=self.s.RATE_R, q=self.s.div_yield(t), spot_lookup=spot_at)
        counts: Counter = Counter()
        n = 0
        for row in self._rows(day, t):
            p = print_from_nightwatch(row)
            if p is None or p.ticker != t:
                continue
            eng.ingest(p)
            e = p.ts.astimezone(ET)
            counts[(e.hour * 60 + e.minute) // 30] += 1
            n += 1
            if n % 500 == 0:
                time.sleep(0.001)  # 让出 GIL
                if self._stop.is_set():
                    return None
        if not n:
            return None
        bk = fp.FlowBook()
        for i, c in enumerate(eng.flows[t].contrib.values()):
            bk.apply_engine(None, c)
            if i % 5000 == 0:
                time.sleep(0)
        return self._write(day, t, bk.columns(), fp.is_complete_day(counts), n)

    def _rows(self, day: str, t: str):
        n = 0
        try:
            for r in self.db.iter_query("SELECT payload FROM flow_live WHERE session_date=? AND ticker=? ORDER BY rowid", (day, t)):
                n += 1
                try:
                    yield json.loads(r["payload"])
                except (TypeError, ValueError):
                    continue
        except Exception as e:  # noqa: BLE001  （表不存在等）
            log.debug("flow_live 读取失败 %s %s: %s", t, day, e)
        if n:
            return
        import pyarrow.parquet as pq
        d = self.s.lake_dir / f"session_date_et={day}" / f"symbol={t}" / "dataset=flow_events"
        for f in sorted(d.glob("*.parquet")) if d.is_dir() else []:
            pf = pq.ParquetFile(f)
            if "raw" not in pf.schema_arrow.names:
                continue
            for b in pf.iter_batches(20_000, columns=["raw"]):
                for raw in b.column(0).to_pylist():
                    try:
                        yield json.loads(raw)
                    except (TypeError, ValueError):
                        continue

    def _history_days(self) -> list[str]:
        """可补算的已收盘交易日（新 → 旧，最多 31 个）。"""
        now = self.now_fn().astimezone(ET)
        today = now.date().isoformat()
        h = self._hist
        if h is not None and h[1] == today and time.monotonic() - h[0] < self.hist_ttl:
            return list(h[2])
        out = self._history_days_uncached(now, today)
        self._hist = (time.monotonic(), today, out)
        return list(out)

    def _history_days_uncached(self, now, today: str) -> list[str]:
        out = []
        for d in sorted(set(self.replay._candidates()), reverse=True):
            if d > today or (d == today and now.time() < FINAL_T):
                continue
            try:
                if is_trading_day(datetime.fromisoformat(d).date()):
                    out.append(d)
            except ValueError:
                continue
        return out[:fp.GAUGE_LONG + 1]

    def _backfill_loop(self, after) -> None:
        end = time.monotonic() + 1200
        while after is not None and not after.is_set() and time.monotonic() < end and not self._stop.wait(0.5):
            pass
        while not self._stop.is_set():
            while getattr(self.replay, "status", "") == "loading" and not self._stop.wait(1.0):
                pass
            try:
                self.backfill()
            except Exception as e:  # noqa: BLE001
                self._fail("历史补算", e)
            self.stats["backfilling"] = None
            self._stop.wait(600)

    def backfill(self) -> None:
        for day in self._history_days():
            for t in self.core:
                if self._stop.is_set():
                    return
                if self._read(day, t) is not None:
                    continue
                self.stats["backfilling"] = f"{day} {t}"
                d = self.compute_day(day, t)
                if d is not None:
                    self.stats["backfilled"] += 1
        with self._lock:
            self.stats["incomplete_days"] = len({k[0] for k, d in self._days.items() if not d["complete"]})

    # ---------------- 查询 ----------------
    def _day_cols(self, key: str, day: str) -> tuple[dict | None, list[str], bool]:
        """回放日：归档优先；没有 → 已有回放快照（缺分项股数）。返回 (累计列, 有数据的成员, 是否为临时数据)。"""
        cols, got, partial = [], [], False
        for t in self.members(key):
            a = self._read(day, t)
            c = a["cols"] if a else None
            if c is None:
                rp = self.replay.data.get(t) or {}
                c = fp.from_flow_snapshot(rp.get("flow")) if rp.get("day") == day else None
                partial = partial or c is not None
            if c is not None:
                cols.append(c)
                got.append(t)
        return fp.combine(cols), got, partial

    def _gauge(self, got: list[str], day: str, cols: dict, unit: str) -> dict:
        tot = fp._sum(cols[f"call_{unit}"], cols[f"put_{unit}"])
        cur = next((v for t, v in zip(reversed(cols["time"]), reversed(tot)) if fp.minute_of_day(t) <= fp.CLOSE_MIN), None) if tot else None
        days = []
        for d in sorted(x for x in self._history_days() if x < day):
            arch = [self._read(d, t) for t in got]  # 成员必须与当前一致，否则篮子极值不可比
            if not arch or not all(a is not None and a["complete"] for a in arch):
                continue
            if len(arch) == 1:
                days.append((d, (arch[0]["range"] or {}).get(unit)))
            else:
                days.append((d, (fp.day_range(fp.combine([a["cols"] for a in arch])) or {}).get(unit)))
        return fp.gauge(cur, days)

    def view(self, key: str, *, window: int = 0, otm_only: bool = False) -> dict:
        ensure = getattr(self.flow, "ensure", None)
        if ensure is not None:          # 订单流非核心标的按需加载：打开面板即触发成员标的预热
            ensure(*self.members(key))
        ck = (key, window, otm_only, self.day, self.replay.active(), self.replay.day)
        with self._view_lock:
            hit = self._view_cache.get(ck)
        if hit is not None and time.monotonic() - hit[0] < self.view_ttl:
            return hit[1]
        out = self._view(key, window=window, otm_only=otm_only)
        with self._view_lock:
            if len(self._view_cache) > 64:
                self._view_cache.clear()
            self._view_cache[ck] = (time.monotonic(), out)
        return out

    def _view(self, key: str, *, window: int = 0, otm_only: bool = False) -> dict:
        base = {"ticker": key, "basket": key not in self.tickers, "members": list(self.members(key)), "window": window, "otm_only": otm_only,
                "cap_usd": fp.TIDE_CAP_USD, "degradations": DEGRADED}
        is_rp = self.replay.active()
        cols, got, partial, day = None, [], False, self.day
        today = self.now_fn().astimezone(ET).date().isoformat()
        if not is_rp:
            if self.day == today:
                cols, got = self._live_cols(key)
            day = today
        elif self.replay.day:
            day = self.replay.day
            cols, got, partial = self._day_cols(key, day)
        if cols is None:
            return {**base, "status": "waiting", "day": day, "missing": base["members"], "series": None, "gauge": None, "replay": None,
                    "detail": "等待当日期权成交" if not is_rp else "本地没有该日期权成交，或仍在补算"}
        def last(minutes: int, c: list[float] | None):
            r = fp.rolling(cols["time"], c, minutes)
            return r[-1] if r else None
        p = fp.panel_series(cols, otm_only=otm_only)
        return {**base, "status": "ok", "day": day, "missing": [t for t in base["members"] if t not in got],
                "replay": {"day": day} if is_rp else None, "partial": partial,
                "series": fp.panel_series(cols, window=window, otm_only=otm_only) if window else p,
                "latest": {k: (v[-1] if v else None) for k, v in p.items()},
                "windows": {f"{w}m": {k: last(w, p[k]) for k in ("total_usd", "total_sh", "ncp", "npp", "net")} for w in fp.WINDOWS_MIN},
                "gauge": {"usd": self._gauge(got, day, cols, "usd"), "shares": self._gauge(got, day, cols, "sh")}}

    def health(self) -> dict:
        with self._lock:
            live = {t: b.n for t, b in self._books.items() if b.n}
            arch = len({k[0] for k in self._days})
        return {**self.stats, "day": self.day, "live_rows": sum(live.values()), "live_tickers": len(live), "archived_days": arch,
                "subscribed": self.subscribed()}
