"""K 线补齐：用**当前激活的券商 Provider**（moomoo / ibkr / webull）拉历史 1m，补最近交易日缺的分钟。无公式（数据搬运）。

统一时段口径（storage/klines.in_kline_session）：ETF / 正股 04:00–20:00 ET（盘前 + 常规 + 盘后），SPX 现金指数仅常规时段；
时间戳一律「美东挂钟、分钟末」。夜盘（20:00–04:00）与非交易日不入图。

何时拉（失败按标的 × 日指数退避）：
- 启动就绪后立即扫一轮，之后每 30 s 巡检：逐分钟核对时间戳连续性，缺一分钟也算断档。
- 已收盘的日子：没从券商完整拉过，或常规时段仍缺分钟 → 拉；
  盘前 / 盘后券商自己也没给的分钟记为「确认无成交」，不反复请求。
- 当日：已走完的分钟（含盘前 / 盘后）有缺 → 拉；20:00 后再定稿拉一次。
- 前端看某日 → request(ticker, day) 排队检查。
写库：缺的分钟插入；同一券商自己存过的分钟用历史接口的定稿值覆盖（进程中途启停留下的半根）；其他来源的分钟不动。
SPX 不在此处理：OpenD 无 SPX 现金指数，缺口由 spx_gap_fill 负责。绝不调用夜航社。
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, datetime, timedelta

from app.engine.clock import is_trading_day
from app.services.spx_gap_fill import ranges, session_minutes
from app.storage.klines import in_kline_session, normalize_bar
from app.timeutil import ET, wall

log = logging.getLogger(__name__)
PRE_OPEN_S, POST_CLOSE_S = 4 * 3600, 20 * 3600
DDL = ("CREATE TABLE IF NOT EXISTS kline_backfill(symbol TEXT, day TEXT, provider TEXT, bars INTEGER, checked REAL, "
       "PRIMARY KEY(symbol, day))")


def recent_sessions(now: datetime, n: int) -> list[str]:
    """最近 n 个交易日（含当日；当日 04:00 ET 之前不算），新的在前。"""
    t = now.astimezone(ET)
    d = t.date() if t.hour * 3600 + t.minute * 60 > PRE_OPEN_S else t.date() - timedelta(days=1)
    out: list[str] = []
    while len(out) < n:
        if is_trading_day(d):
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return out


class KlineBackfill:
    SETTLE_S = 120.0
    MAX_AGE_DAYS = 90  # 按需补齐只接受最近 90 天

    def __init__(self, settings, hub, klines, providers, *, now_fn=None):
        self.s, self.hub, self.klines, self.providers = settings, hub, klines, providers
        self.now_fn = now_fn or (lambda: datetime.now(ET))
        self._stop, self._kick = asyncio.Event(), asyncio.Event()
        self._want: dict[tuple[str, str], None] = {}        # 前端请求的 (标的, 日)
        self._next: dict[tuple[str, str, str], float] = {}  # (源, 标的, 日) → 最早下次请求（monotonic）
        self._fails: dict[tuple[str, str, str], int] = {}
        self.listeners: list = []  # callable(ticker, day)：补齐写库后通知（回放 / 分析缓存失效）
        self._empty: dict[tuple[str, str, str], set[int]] = {}  # (源, 标的, 日) → 券商也没有 K 线的分钟
        self.state = {"runs": 0, "requests": 0, "bars_written": 0, "last_scan": None, "scanned": 0, "missing": {},
                      "last_fill": None, "errors": {}}

    def ensure_schema(self):
        return self.klines.store.submit(lambda c: c.execute(DDL))

    # ---------------- 判定 ----------------
    def _final(self, day: str) -> bool:
        """该日盘后已结束（20:00 + 宽限）：历史接口返回的就是定稿。"""
        n = self.now_fn().astimezone(ET)
        return day < n.date().isoformat() or n.hour * 3600 + n.minute * 60 >= POST_CLOSE_S + self.SETTLE_S

    def gaps(self, t: str, day: str) -> list[int]:
        """逐分钟核对：已走完却没有 K 线的分钟（升序，分钟末）。已定稿的日子只看常规时段。"""
        upto = wall(self.now_fn() - timedelta(seconds=self.SETTLE_S))
        rth = session_minutes(day)
        if not rth:
            return []
        have = {b["time"] for b in self.klines.bars(t, day)}
        if self._final(day) and self.klines.store.query(
                "SELECT 1 FROM kline_backfill WHERE symbol=? AND day=?", (t, day)):
            expected = rth
        else:
            d0 = wall(datetime.fromisoformat(day).replace(tzinfo=ET))
            expected = range(d0 + PRE_OPEN_S + 60, d0 + POST_CLOSE_S + 1, 60)
        empty = self._empty.get((self.providers.active_name, t, day), ())
        return [m for m in expected if m <= upto and m not in have and m not in empty]

    def needs(self, t: str, day: str) -> bool:
        miss = self.gaps(t, day)
        key = f"{t} {day}"
        if miss:
            self.state["missing"][key] = ranges(miss)[:20]
            return True
        self.state["missing"].pop(key, None)
        return self._final(day) and not self.klines.store.query(
            "SELECT 1 FROM kline_backfill WHERE symbol=? AND day=?", (t, day))

    def _targets(self) -> list[tuple[str, str]]:
        core = [t for t in self.s.warm_order(self.s.TICKERS) if self.s.moomoo_code(t) is not None]
        pool = [t for t in self.s.scanner_tickers() if t not in core and self.s.moomoo_code(t) is not None]
        days = recent_sessions(self.now_fn(), self.s.KLINE_BACKFILL_DAYS)
        out = list(self._want)
        out += [(t, d) for d in days for t in core]
        out += [(t, d) for d in days[:2] for t in pool]
        return list(dict.fromkeys(out))

    def request(self, t: str, day: str) -> bool:
        """前端查看某日 K 线时调用（O(1)，不等待）：登记该日，由后台判断是否缺并补齐。"""
        try:
            d = date.fromisoformat(day)
        except ValueError:
            return False
        today = self.now_fn().astimezone(ET).date()
        if self.s.moomoo_code(t) is None or not is_trading_day(d) or not 0 <= (today - d).days <= self.MAX_AGE_DAYS:
            return False
        if (t, day) in self._want or time.monotonic() < self._next.get((self.providers.active_name, t, day), 0.0):
            return False
        self._want[(t, day)] = None
        self._kick.set()
        return True

    def force(self, tickers, day: str) -> None:
        """重连 / 断流恢复后立即补洞：跳过冷却与退避（只清这几个标的当日的）。调用方自带限频。"""
        for t in tickers:
            if self.s.moomoo_code(t) is None:
                continue
            key = (self.providers.active_name, t, day)
            self._next.pop(key, None)
            self._fails.pop(key, None)
            self._want[(t, day)] = None
        self._kick.set()

    # ---------------- 拉取 + 写库（线程）----------------
    def _fill(self, name: str, t: str, day: str) -> int:
        p = self.providers.providers[name]
        now = self.now_fn().astimezone(ET)
        final = self._final(day)
        bars = []
        for r in p.history_bars(t, day):
            dt = r["dt"].astimezone(ET)
            if dt > now or dt.date().isoformat() != day or dt.second:
                continue  # 未走完的分钟 / 其他日期 / 未对齐到分钟的行一律不要
            b = normalize_bar(t, {"time": wall(dt), "time_str": dt.strftime("%H:%M"), "volume": r.get("volume"),
                                  "open": r["open"], "high": r["high"], "low": r["low"], "close": r["close"],
                                  "price_source": p.label}, name)
            if b and in_kline_session(t, b["time"]):
                bars.append(b)
        if not bars:
            raise RuntimeError(f"{p.label} 未返回 {t} {day} 的 1m K 线")
        n = self.klines.fill_from_provider(t, day, bars, p.label).result(timeout=30)
        # 券商返回的区间内仍没有的盘前 / 盘后分钟 = 没有成交；常规时段的缺口不放过，退避后再试
        got, rth = {b["time"] for b in bars}, set(session_minutes(day))
        self._empty[(name, t, day)] = {m for m in self.gaps(t, day) if m not in rth and (final or m <= max(got))}
        if final and rth <= {b["time"] for b in self.klines.bars(t, day)}:
            self.klines.store.submit_sql("INSERT OR REPLACE INTO kline_backfill VALUES(?,?,?,?,?)",
                                         (t, day, name, len(bars), time.time())).result(timeout=30)
        return n

    async def check(self) -> int:
        """扫一轮，返回写入 / 更新的根数。单个标的失败只影响自己。"""
        wrote = 0
        targets = self._targets()
        self.state["scanned"] = len(targets)
        for t, day in targets:
            if self._stop.is_set():
                break
            self._want.pop((t, day), None)
            name = self.providers.active_name
            key = (name, t, day)
            if time.monotonic() < self._next.get(key, 0.0):
                continue
            try:
                if not await asyncio.to_thread(self.needs, t, day):
                    continue
                self.state["requests"] += 1
                if self.state["missing"].get(f"{t} {day}"):
                    log.info("K 线断档 %s %s：%s → 向 %s 补齐", t, day, self.state["missing"][f"{t} {day}"], name)
                n = await asyncio.to_thread(self._fill, name, t, day)
            except Exception as e:  # noqa: BLE001
                k = self._fails[key] = self._fails.get(key, 0) + 1
                self._next[key] = time.monotonic() + min(1800.0, 15.0 * 2 ** min(k - 1, 8))
                self.state["errors"][f"{t} {day}"] = f"{name}: {type(e).__name__}: {e}"
                log.info("K 线补齐 %s %s（%s）失败：%s", t, day, name, e)
                continue
            left = set(await asyncio.to_thread(self.gaps, t, day)) & set(session_minutes(day))
            if left and self._final(day):  # 券商历史也缺常规时段：指数退避，不每轮空拉
                k = self._fails[key] = self._fails.get(key, 0) + 1
                self._next[key] = time.monotonic() + min(6 * 3600.0, self.s.KLINE_BACKFILL_COOLDOWN_S * 2 ** min(k, 8))
            else:
                self._fails.pop(key, None)
                self._next[key] = time.monotonic() + self.s.KLINE_BACKFILL_COOLDOWN_S
            if not left:
                self.state["missing"].pop(f"{t} {day}", None)
            self.state["errors"].pop(f"{t} {day}", None)
            if not n:
                continue
            wrote += n
            self.state["bars_written"] += n
            self.state["last_fill"] = {"ticker": t, "day": day, "bars": n, "provider": name, "at": time.time()}
            log.info("K 线补齐 %s %s：%d 根（%s）", t, day, n, name)
            # 一天近千根：不逐根推 bar（状态类主题只留最新一根，会丢），只通知「该日已更新」，前端重取该日
            self.hub.publish(f"klines:{t}", {"type": "klines", "ticker": t, "day": day}, lossless=True)
            for cb in self.listeners:
                try:
                    cb(t, day)
                except Exception as e:  # noqa: BLE001
                    log.warning("K 线补齐监听器失败: %s", e)
        self.state["runs"] += 1
        self.state["last_scan"] = self.now_fn().astimezone(ET).isoformat()
        return wrote

    def _ready(self) -> bool:
        return self.providers.active_name != "moomoo" or getattr(self.providers.moomoo_source, "ctx", None) is not None

    def kick(self, *_a) -> None:  # 数据源切换后立即用新源检查一轮
        self._kick.set()

    async def run(self) -> None:
        while not self._stop.is_set():
            self._kick.clear()
            ready = self._ready()
            if ready:
                try:
                    await self.check()
                except Exception as e:  # noqa: BLE001
                    self.state["errors"]["run"] = f"{type(e).__name__}: {e}"
            stop = asyncio.ensure_future(self._stop.wait())
            kick = asyncio.ensure_future(self._kick.wait() if ready else asyncio.sleep(2.0))
            await asyncio.wait({stop, kick}, timeout=30.0, return_when=asyncio.FIRST_COMPLETED)
            for f in (stop, kick):
                f.cancel()

    def stop(self) -> None:
        self._stop.set()
