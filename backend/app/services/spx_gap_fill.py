"""SPX 1m K 线连续性检查 + 缺口补齐（常规时段 09:30–16:00 ET）。无公式（聚合 / 搬运）。

触发：启动就绪后立即扫最近 KLINE_BACKFILL_DAYS 个交易日（任何时段，含盘后 / 周末）；IndexBarBuilder 检测到分钟跳号
（WS 断连 / 重启）时 kick()；盘中每 SCAN_S 秒扫当日，其余时段每 IDLE_SCAN_S 秒巡检。
只看「已走完且过了宽限期」的分钟（分钟末 ≤ now − SETTLE_S），正在进行的分钟不算缺口。

补齐顺序（只插缺的分钟，INSERT OR IGNORE，已有数据一律不动）：
1. 本地 0 units：raw 存档 index_price.jsonl.gz 的逐笔聚合 → lake spot_1m；
2. 当前激活的券商提供指数历史（IBKR / Webull；OpenD 没有 SPX 现金指数）→ 0 units；
3. 免费 Yahoo Finance ^GSPC，按交易日冷却。

补上的 K 线写库并推送 `klines:SPX`（整日重取，不丢中间的分钟），前端重新聚合各周期，图上缺口自动消失。
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import math
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from app.storage.klines import normalize_bar
from app.timeutil import ET, wall

log = logging.getLogger(__name__)
SYMBOL = "SPX"
YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC"
RAW_SOURCE = "夜航社 index-price（本地存档补齐）"
RTH_FIRST = 9 * 3600 + 31 * 60  # 第一根 09:30–09:31 标 09:31（分钟末）


def session_minutes(day: str) -> list[int]:
    """该交易日常规时段每分钟的分钟末挂钟秒（半日市按交易所收盘）。非交易日 []。"""
    from app.engine.clock import _calendar
    cal = _calendar()
    if not cal.is_session(day):
        return []
    close_et = cal.session_close(day).to_pydatetime().astimezone(ET)
    d0 = wall(datetime.fromisoformat(day).replace(tzinfo=ET))
    return list(range(d0 + RTH_FIRST, d0 + close_et.hour * 3600 + close_et.minute * 60 + 1, 60))


def missing_minutes(expected: list[int], have: set[int], upto_wall: int) -> list[int]:
    return [t for t in expected if t <= upto_wall and t not in have]


def ranges(ts: list[int]) -> list[str]:
    hm = lambda t: f"{(t % 86400) // 3600:02d}:{(t % 3600) // 60:02d}"  # noqa: E731
    out, a, b = [], None, None
    for t in ts:
        if a is None:
            a = b = t
        elif t == b + 60:
            b = t
        else:
            out.append(f"{hm(a)}–{hm(b)}" if a != b else hm(a))
            a = b = t
    if a is not None:
        out.append(f"{hm(a)}–{hm(b)}" if a != b else hm(a))
    return out


def _bar(t: int, o: float, h: float, l: float, c: float, src: str) -> dict:
    return {"time": t, "time_str": f"{(t % 86400) // 3600:02d}:{(t % 3600) // 60:02d}", "open": o, "high": h,
            "low": l, "close": c, "volume": None, "price_source": src}


def bars_from_ticks(path: Path, want: set[int]) -> list[dict]:
    """raw index_price.jsonl.gz 逐笔 → 指定分钟的 1m OHLC（按 as_of 的分钟末归桶）。"""
    agg: dict[int, list[float]] = {}
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            for line in f:
                try:
                    body = json.loads(line)["body"]
                    px = float(body["index_points"])
                    ts = datetime.fromisoformat(str(body["as_of"]).replace("Z", "+00:00")).astimezone(ET)
                except (ValueError, KeyError, TypeError):
                    continue
                t_end = (wall(ts) // 60 + 1) * 60
                if t_end not in want or not (math.isfinite(px) and px > 0):
                    continue
                a = agg.get(t_end)
                if a is None:
                    agg[t_end] = [px, px, px, px]
                else:
                    a[1], a[2], a[3] = max(a[1], px), min(a[2], px), px
    except (OSError, EOFError) as e:
        log.info("SPX 本地逐笔存档读取失败 %s: %s", path, e)
    return [_bar(t, *agg[t], RAW_SOURCE) for t in sorted(agg)]


def rows_from_yahoo(chart, want, now):
    """Unix minute starts to ET minute-end labels."""
    quote = chart["indicators"]["quote"][0]
    out = {}
    for i, ts in enumerate(chart.get("timestamp") or []):
        try:
            if ts % 60:
                continue
            end = datetime.fromtimestamp(ts + 60, timezone.utc)
            o, h, l, c = (float(quote[k][i]) for k in ("open", "high", "low", "close"))
        except (KeyError, IndexError, TypeError, ValueError, OverflowError, OSError):
            continue
        t = wall(end)
        if end <= now and t in want and all(math.isfinite(v) for v in (o, h, l, c)) and 0 < l <= min(o, c) <= max(o, c) <= h:
            out[t] = _bar(t, o, h, l, c, "Yahoo Finance ^GSPC")
    return [out[t] for t in sorted(out)]


async def fetch_yahoo(day, want, now, transport=None):
    start = datetime.fromisoformat(day).replace(tzinfo=ET)
    params = {"interval": "1m", "period1": int(start.timestamp()),
              "period2": int((start + timedelta(days=1)).timestamp()), "includePrePost": "false"}
    async with await asyncio.to_thread(lambda: httpx.AsyncClient(transport=transport, timeout=10)) as client:
        response = await client.get(YAHOO_URL, params=params, headers={"User-Agent": "Mozilla/5.0"})
        response.raise_for_status()
        chart = response.json()["chart"]["result"][0]
        return rows_from_yahoo(chart, want, now)


class SpxGapFiller:
    SCAN_S = 60.0
    IDLE_SCAN_S = 600.0
    SETTLE_S = 90.0  # 分钟末之后再等 90 s（WS 晚到的 tick / 正在 flush 的那根）

    def __init__(self, settings, hub, klines, *, yahoo_transport=None, now=None, providers=None):
        self.s, self.hub, self.klines, self._transport = settings, hub, klines, yahoo_transport
        self.providers = providers  # ProviderManager：非 OpenD 的券商可能有 SPX 指数历史
        self.listeners: list = []   # callable(ticker, day)：补齐写库后通知（回放 / 分析缓存失效）
        self._prov_next: dict[tuple[str, str], float] = {}
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._kick = asyncio.Event()
        self._stop = asyncio.Event()
        self._busy = asyncio.Lock()
        self._yahoo_next = {}
        self.state = {"last_scan": None, "missing": [], "filled_local": 0, "filled_provider": 0, "filled_yahoo": 0, "yahoo_requests": 0,
                      "days": {},
                      "last_error": None, "last_yahoo_at": None}

    def kick(self) -> None:
        self._kick.set()

    def force(self, day: str) -> None:
        """重连后立即补洞：跳过该日 Yahoo 的冷却（仍是 0 units 的免费源；调用方自带限频）。"""
        self._yahoo_next.pop(day, None)
        self._kick.set()

    def _write(self, day: str, bars: list[dict]) -> int:
        bars = [b for b in (normalize_bar(SYMBOL, x, "gapfill") for x in bars) if b]
        if not bars:
            return 0
        self.klines.insert_missing(SYMBOL, day, bars).result(timeout=30)
        return len(bars)

    def _provider_pass(self, day: str, miss: list[int]) -> int:
        """线程里：当前激活券商的 SPX 指数历史。OpenD 无此标的；券商不支持 / 失败 → 冷却 10 分钟，交给下一步。"""
        name = getattr(self.providers, "active_name", "moomoo")
        if name == "moomoo" or time.monotonic() < self._prov_next.get((name, day), 0.0):
            return 0
        self._prov_next[(name, day)] = time.monotonic() + 600.0
        p, want, rows = self.providers.providers[name], set(miss), []
        try:
            for r in p.history_bars(SYMBOL, day):
                t = wall(r["dt"])
                if t in want and all(r.get(k) is not None for k in ("open", "high", "low", "close")):
                    rows.append(_bar(t, r["open"], r["high"], r["low"], r["close"], p.label))
        except Exception as e:  # noqa: BLE001
            self.state["last_error"] = f"{name} 无 SPX 历史：{type(e).__name__}: {e}"
            return 0
        return self._write(day, rows)

    def _notify(self, day: str) -> None:
        self.hub.publish(f"klines:{SYMBOL}", {"type": "klines", "ticker": SYMBOL, "day": day}, lossless=True)
        for cb in self.listeners:
            try:
                cb(SYMBOL, day)
            except Exception as e:  # noqa: BLE001
                log.warning("SPX 补齐监听器失败: %s", e)

    def _local_pass(self, day: str) -> tuple[list[int], int]:
        """线程里：扫描 + 本地补齐。返回 (仍缺的分钟, 本地补上的根数)。"""
        now = self._now()
        upto = wall(now - timedelta(seconds=self.SETTLE_S))
        expected = session_minutes(day)
        have = {b["time"] for b in self.klines.bars(SYMBOL, day)}
        miss = missing_minutes(expected, have, upto)
        if not miss:
            return [], 0
        filled = 0
        raw = self.s.raw_dir / day / SYMBOL / "index_price.jsonl.gz"
        if raw.is_file():
            filled += self._write(day, bars_from_ticks(raw, set(miss)))
        lake = [b for b in self.klines._lake_bars(SYMBOL, day) if b["time"] in set(miss)]
        if lake:
            filled += self._write(day, [{**b, "price_source": b.get("price_source") or "lake spot_1m"} for b in lake])
        have = {b["time"] for b in self.klines.bars(SYMBOL, day)}
        return missing_minutes(expected, have, upto), filled

    async def scan_recent(self) -> None:
        """启动 / 休市巡检：最近 N 个交易日逐日核对并补齐。"""
        from app.services.kline_backfill import recent_sessions
        for day in recent_sessions(self._now().astimezone(ET), self.s.KLINE_BACKFILL_DAYS):
            if self._stop.is_set():
                return
            await self.check(day)

    async def check(self, day: str | None = None) -> dict:
        """一次连续性检查 + 补齐（默认当日）。返回本次结果（测试 / 状态接口用）。"""
        async with self._busy:
            now = self._now()
            day = day or now.astimezone(ET).date().isoformat()
            miss, local = await asyncio.to_thread(self._local_pass, day)
            self.state["filled_local"] += local
            prov = yahoo = 0
            if miss:
                prov = await asyncio.to_thread(self._provider_pass, day, miss)
                if prov:
                    self.state["filled_provider"] += prov
                    miss, _ = await asyncio.to_thread(self._local_pass, day)
            if miss and self.s.SPX_YAHOO_ENABLED and time.monotonic() >= self._yahoo_next.get(day, 0):
                yahoo = await self._yahoo_fill(day, miss, now)
                if yahoo:
                    miss, _ = await asyncio.to_thread(self._local_pass, day)
            self.state["days"][day] = ranges(miss)
            self.state["days"] = dict(sorted(self.state["days"].items())[-10:])
            self.state.update(last_scan=now.isoformat(), missing=[f"{d} {x}" for d, v in self.state["days"].items() for x in v])
            if local or prov or yahoo:
                self._notify(day)
            if miss or local or prov or yahoo:
                log.info("SPX 1m %s 仍缺 %s（本地补 %d，券商补 %d，Yahoo 补 %d）", day, ranges(miss) or "无", local, prov, yahoo)
            return {"day": day, "missing": miss, "filled_local": local, "filled_provider": prov, "filled_yahoo": yahoo}

    async def _yahoo_fill(self, day: str, miss: list[int], now: datetime) -> int:
        self._yahoo_next[day] = time.monotonic() + self.s.SPX_YAHOO_COOLDOWN_S
        self.state["yahoo_requests"] += 1
        self.state["last_yahoo_at"] = now.isoformat()
        try:
            rows = await fetch_yahoo(day, set(miss), now, self._transport)
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            self.state["last_error"] = f"Yahoo ^GSPC {day}: {type(exc).__name__}"
            return 0
        n = await asyncio.to_thread(self._write, day, rows)
        self.state["last_error"] = None
        self.state["filled_yahoo"] += n
        return n

    def in_session(self) -> bool:
        t = self._now().astimezone(ET)
        m = t.hour * 60 + t.minute
        return t.weekday() < 5 and 9 * 60 + 31 <= m <= 16 * 60 + 5

    async def run(self) -> None:
        last_full = None
        while not self._stop.is_set():
            try:
                if last_full is None or (not self.in_session() and time.monotonic() - last_full >= self.IDLE_SCAN_S):
                    last_full = time.monotonic()
                    await self.scan_recent()
                elif self.in_session():
                    await self.check()
            except Exception as e:  # noqa: BLE001
                self.state["last_error"] = f"{type(e).__name__}: {e}"
            stop, kick = asyncio.ensure_future(self._stop.wait()), asyncio.ensure_future(self._kick.wait())
            await asyncio.wait({stop, kick}, timeout=self.SCAN_S, return_when=asyncio.FIRST_COMPLETED)
            for f in (stop, kick):
                f.cancel()
            if self._kick.is_set():
                self._kick.clear()
                # 跳号刚发生：等缺口分钟过了宽限期再查，避免把还在 flush 的那根当缺口
                await asyncio.sleep(min(self.SETTLE_S, 5.0))

    def stop(self) -> None:
        self._stop.set()
