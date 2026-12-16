"""K 线存储：无公式（数据搬运）。读历史 data/klines/chart-prices.sqlite，缺日回退 data/lake 的 spot_1m parquet；
新的 1m K 线经 SqliteStore 写线程 upsert 回 chart-prices.sqlite（与历史库同表同口径）。

成交量口径（修复前端 Volume 显示 0.00）：
- 上游给了数字才是数字；缺失一律 None，不当 0；SPX 现金指数没有成交量，恒为 None。
- 前端据 `volume is None` 不画量柱，而不是画 0。
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone
from pathlib import Path

import pyarrow.parquet as pq

from app.db.sqlite_store import SqliteStore
from app.engine.clock import is_trading_day
from app.timeutil import wall_to_utc

log = logging.getLogger(__name__)

NO_VOLUME_TICKERS = {"SPX"}

PRICES_DDL = (
    "CREATE TABLE IF NOT EXISTS prices(symbol TEXT, day TEXT, ts INTEGER, payload TEXT, PRIMARY KEY(symbol,ts))",
    "CREATE TABLE IF NOT EXISTS price_chunks(symbol TEXT,day TEXT,status TEXT,checked REAL,pages INTEGER,PRIMARY KEY(symbol,day))",
)


# 统一时段口径（分钟末标注）：ETF / 正股 04:01–20:00（盘前 + 常规 + 盘后），现金指数 09:31–16:00；夜盘与非交易日不算
EXT_SESSION = (4 * 3600 + 60, 20 * 3600)
RTH_SESSION = (9 * 3600 + 31 * 60, 16 * 3600)


def in_kline_session(symbol: str, t_wall: int) -> bool:
    lo, hi = RTH_SESSION if symbol.upper() in NO_VOLUME_TICKERS else EXT_SESSION
    return lo <= int(t_wall) % 86400 <= hi


def _is_session_day(day: str) -> bool:
    try:
        return is_trading_day(date.fromisoformat(day))
    except ValueError:
        return False


def _num(v):
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None  # NaN → None


def normalize_bar(symbol: str, raw: dict, source: str) -> dict | None:
    o, h, l, c = (_num(raw.get(k)) for k in ("open", "high", "low", "close"))
    t = raw.get("time")
    if t is None or None in (o, h, l, c):
        return None
    vol = _num(raw.get("volume"))
    if symbol.upper() in NO_VOLUME_TICKERS:
        vol = None
    t = int(t)
    return {
        "time": t,  # 美东挂钟秒（分钟末）
        "ts_utc": wall_to_utc(t),
        "time_str": raw.get("time_str"),
        "open": o, "high": h, "low": l, "close": c,
        "volume": int(vol) if vol is not None else None,
        "vwap": _num(raw.get("vwap")),
        "price_source": raw.get("price_source"),
        "src": source,
    }


def overlay_live_bar(bars: list[dict], live: dict | None, day: str, symbol: str) -> list[dict]:
    """把内存里最新的实时 bar（hub 快照，尚未必已落库）叠到 REST 历史快照上：
    快照只可能落后于内存，绝不能让前端因 REST 而丢掉 / 回退最新分钟。仅当该 bar 属于 `day` 且在统一时段内。"""
    b = (live or {}).get("bar") if isinstance(live, dict) else None
    if not b or b.get("time") is None:
        return bars
    try:
        t = int(b["time"])
        if datetime.fromtimestamp(t - 1, timezone.utc).date().isoformat() != day or not in_kline_session(symbol, t):
            return bars
    except (TypeError, ValueError, OverflowError, OSError):
        return bars
    if bars and int(bars[-1]["time"]) > t:
        return bars
    live_bar = {k: b.get(k) for k in ("time", "ts_utc", "time_str", "open", "high", "low", "close", "volume", "vwap",
                                      "price_source", "src")}
    if bars and int(bars[-1]["time"]) == t:
        old = bars[-1]
        if live_bar.get("volume") is None:
            live_bar["volume"] = old.get("volume")
        if live_bar.get("vwap") is None:
            live_bar["vwap"] = old.get("vwap")
        return [*bars[:-1], live_bar]
    return [*bars, live_bar]


class KlineStore:
    def __init__(self, store: SqliteStore, lake_dir: Path):
        self.store = store
        self.lake_dir = Path(lake_dir)

    def ensure_schema(self):
        return self.store.submit(lambda c: [c.execute(s) for s in PRICES_DDL])

    # ---------- 读 ----------
    def bars(self, symbol: str, day: str) -> list[dict]:
        """某交易日的 1m K 线，按统一时段口径过滤（库里的夜盘行只是不返回，不删除）。"""
        return [b for b in self._raw_bars(symbol, day) if in_kline_session(symbol, b["time"])]

    def _raw_bars(self, symbol: str, day: str) -> list[dict]:
        symbol = symbol.upper()
        # Bound the read to one session and cross the SQLite boundary once.
        rows = self.store.query("SELECT json_group_array(payload) AS batch FROM "
                                "(SELECT payload FROM prices WHERE symbol=? AND day=? ORDER BY ts)", (symbol, day))
        payloads = json.loads(rows[0]["batch"]) if rows else []
        out = [b for raw in payloads if (b := normalize_bar(symbol, json.loads(raw), "sqlite"))]
        if out:
            return out
        return self._lake_bars(symbol, day)

    def _lake_bars(self, symbol: str, day: str) -> list[dict]:
        d = self.lake_dir / f"session_date_et={day}" / f"symbol={symbol}" / "dataset=spot_1m"
        files = sorted(d.glob("part-*.parquet")) if d.is_dir() else []
        out: dict[int, dict] = {}
        for f in files:
            for raw in pq.read_table(f).to_pylist():
                b = normalize_bar(symbol, raw, "lake")
                if b:
                    out[b["time"]] = b
        return [out[k] for k in sorted(out)]

    def session_close(self, symbol: str, day: str) -> float | None:
        """该日常规时段最后一根的收盘（收盘价 / 昨收统一用它，不用盘后最后一笔）；还没开盘则用盘前最后一根。"""
        bars = self.bars(symbol, day)
        rth = [b for b in bars if RTH_SESSION[0] <= b["time"] % 86400 <= RTH_SESSION[1]]
        pick = rth or bars
        return float(pick[-1]["close"]) if pick else None

    def days(self, symbol: str) -> list[str]:
        rows = self.store.query("SELECT DISTINCT day FROM prices WHERE symbol=? ORDER BY day", (symbol.upper(),))
        days = {r["day"] for r in rows}
        for p in self.lake_dir.glob(f"session_date_et=*/symbol={symbol.upper()}/dataset=spot_1m"):
            days.add(p.parts[-3].split("=", 1)[1])
        return sorted(d for d in days if _is_session_day(d))  # 假日 / 周日夜盘的行不算交易日

    async def abars(self, symbol: str, day: str) -> list[dict]:
        import asyncio
        return await asyncio.to_thread(self.bars, symbol, day)

    async def adays(self, symbol: str) -> list[str]:
        import asyncio
        return await asyncio.to_thread(self.days, symbol)

    # ---------- 写（非阻塞）----------
    @staticmethod
    def _payload(bar: dict) -> dict:
        p = {k: bar.get(k) for k in ("time", "time_str", "price_source", "volume", "open", "high", "low", "close")}
        if bar.get("turnover") is not None:
            p["turnover"] = bar["turnover"]
        return p

    def insert_missing(self, symbol: str, day: str, bars: list[dict]):
        """缺口补齐：只插没有的分钟（INSERT OR IGNORE），已有数据一律不动。"""
        rows = [(symbol.upper(), day, int(b["time"]), json.dumps(self._payload(b))) for b in bars]
        return self.store.submit_many("INSERT OR IGNORE INTO prices(symbol,day,ts,payload) VALUES(?,?,?,?)", rows)

    def fill_from_provider(self, symbol: str, day: str, bars: list[dict], label: str):
        """券商历史补齐：缺的分钟插入；该券商自己存过的分钟（price_source 以 label 开头）以历史定稿为准；
        其他来源的分钟不动。返回 Future[实际新增 / 改动的根数]。"""
        sym = symbol.upper()

        def fn(c):
            old = {r[0]: r[1] for r in c.execute("SELECT ts, payload FROM prices WHERE symbol=? AND day=?", (sym, day))}
            rows = []
            for b in bars:
                new, prev = self._payload(b), old.get(int(b["time"]))
                if prev is not None:
                    o = json.loads(prev)
                    if not str(o.get("price_source") or "").startswith(label):
                        continue
                    if all(o.get(k) == new.get(k) for k in ("open", "high", "low", "close", "volume")):
                        continue
                rows.append((sym, day, int(b["time"]), json.dumps(new)))
            c.executemany("INSERT OR REPLACE INTO prices(symbol,day,ts,payload) VALUES(?,?,?,?)", rows)
            return len(rows)
        return self.store.submit(fn)

    def merge_upsert(self, symbol: str, day: str, bar: dict):
        """重启后的第一根（分钟中途开始收 tick）：与库里同一分钟的旧 K 线合并——开盘取旧的，高低取极值，收盘取新的。
        避免新进程只收到后半分钟 tick 却整根覆盖掉旧进程已存的前半分钟。"""
        sym, new = symbol.upper(), self._payload(bar)

        def fn(c):
            row = c.execute("SELECT payload FROM prices WHERE symbol=? AND ts=?", (sym, int(bar["time"]))).fetchone()
            out = dict(new)
            if row:
                try:
                    old = json.loads(row[0])
                    if all(isinstance(old.get(k), (int, float)) for k in ("open", "high", "low")):
                        out["open"] = old["open"]
                        out["high"] = max(old["high"], new["high"])
                        out["low"] = min(old["low"], new["low"])
                except (ValueError, TypeError):
                    pass
            c.execute("INSERT INTO prices(symbol,day,ts,payload) VALUES(?,?,?,?) ON CONFLICT(symbol,ts) DO UPDATE SET "
                      "payload=excluded.payload, day=excluded.day", (sym, day, int(bar["time"]), json.dumps(out)))
            return out
        return self.store.submit(fn)

    def upsert(self, symbol: str, day: str, bar: dict):
        payload = {k: bar.get(k) for k in ("time", "time_str", "price_source", "volume", "open", "high", "low", "close")}
        if bar.get("turnover") is not None:
            payload["turnover"] = bar["turnover"]
        sql = "INSERT INTO prices(symbol,day,ts,payload) VALUES(?,?,?,?) ON CONFLICT(symbol,ts) DO UPDATE SET payload=excluded.payload, day=excluded.day"
        return self.store.submit_sql(sql, (symbol.upper(), day, int(bar["time"]), json.dumps(payload)))
