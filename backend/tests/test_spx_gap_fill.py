"""SPX 1m 连续性：重启首根合并、跳号检测、本地存档补齐、Yahoo 补齐。临时库 + MockTransport，0 units。"""
from __future__ import annotations

import asyncio
import gzip
import json
from datetime import datetime, timezone

import httpx
import pytest

from app.bus import Hub
from app.db.sqlite_store import SqliteStore
from app.services.spx_bars import IndexBarBuilder
from app.services.spx_gap_fill import SpxGapFiller, ranges, rows_from_yahoo, session_minutes
from app.storage.klines import KlineStore

DAY = "2026-12-11"  # 周五，常规交易日


def iso(hh, mm, ss=0):  # ET 挂钟 → UTC ISO（12 月 EST = UTC−5）
    return f"{DAY}T{hh + 5:02d}:{mm:02d}:{ss:02d}.000Z"


def wall_end(hh, mm):  # 分钟末挂钟秒
    d0 = int(datetime.fromisoformat(DAY).replace(tzinfo=timezone.utc).timestamp())
    return d0 + hh * 3600 + mm * 60


@pytest.fixture
async def store(settings):
    kdb = await asyncio.to_thread(SqliteStore(settings.chart_prices_path).start)
    k = KlineStore(kdb, settings.lake_dir)
    await asyncio.wrap_future(k.ensure_schema())
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    yield k, hub
    await asyncio.to_thread(kdb.close)


def test_session_minutes_and_ranges():
    m = session_minutes(DAY)
    assert len(m) == 390 and m[0] == wall_end(9, 31) and m[-1] == wall_end(16, 0)
    assert ranges([wall_end(10, 21), wall_end(10, 22), wall_end(10, 25)]) == ["10:21–10:22", "10:25"]


async def test_restart_first_bar_merges_instead_of_overwrite(store):
    k, hub = store
    old = IndexBarBuilder(hub, k)  # 旧进程：10:22 前半分钟
    old.on_tick("SPX", 7050.0, iso(10, 22, 5))
    old.on_tick("SPX", 7058.0, iso(10, 22, 20))
    old.close()
    new = IndexBarBuilder(hub, k)  # 新进程：同一分钟后半段才开始收 tick
    new.on_tick("SPX", 7052.0, iso(10, 22, 50))
    new.on_tick("SPX", 7053.0, iso(10, 22, 55))
    new.on_tick("SPX", 7054.0, iso(10, 23, 2))  # 跨分钟 → flush 10:22（首根：合并）
    await asyncio.sleep(0.2)
    b = next(x for x in await k.abars("SPX", DAY) if x["time"] == wall_end(10, 23))
    assert (b["open"], b["high"], b["low"], b["close"]) == (7050.0, 7058.0, 7050.0, 7053.0)


async def test_jump_detection_and_late_tick(store):
    k, hub = store
    seen = []
    b = IndexBarBuilder(hub, k)
    b.on_gap = lambda: seen.append(1)
    b.on_tick("SPX", 1.0, iso(10, 18, 30))
    b.on_tick("SPX", 2.0, iso(10, 19, 10))
    assert seen == []
    b.on_tick("SPX", 3.0, iso(10, 23, 1))  # 10:20–10:22 没 tick（断连）
    assert seen == [1] and b.gaps_seen == 1
    b.on_tick("SPX", 9.0, iso(10, 19, 50))  # 迟到旧 tick：不倒退
    assert b.cur["close"] == 3.0


def _chart(bars):
    return {"timestamp": [int(datetime.fromisoformat(iso(10, m)).timestamp()) for m, _ in bars],
            "indicators": {"quote": [{key: [px for _, px in bars] for key in ("open", "high", "low", "close")}]}}


class FakeYahoo(httpx.MockTransport):
    def __init__(self, bars):
        self.calls = []

        def handler(request):
            assert request.url.host == "query1.finance.yahoo.com"
            assert request.url.path.endswith("/^GSPC") and request.url.params["interval"] == "1m"
            self.calls.append(request)
            return httpx.Response(200, json={"chart": {"result": [_chart(bars)]}})

        super().__init__(handler)


async def _seed(k, minutes):
    await asyncio.wrap_future(k.insert_missing("SPX", DAY, [
        {"time": t, "time_str": "", "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": None} for t in minutes]))


async def test_local_archive_fill_first(store, settings):
    k, hub = store
    want = session_minutes(DAY)
    gap = [wall_end(10, 20), wall_end(10, 21)]
    await _seed(k, [t for t in want if t <= wall_end(10, 30) and t not in gap])
    raw = settings.raw_dir / DAY / "SPX"
    raw.mkdir(parents=True)
    with gzip.open(raw / "index_price.jsonl.gz", "wt", encoding="utf-8") as f:
        for ss, px in ((5, 7045.0), (40, 7040.0)):
            f.write(json.dumps({"at": 0, "body": {"ticker": "SPX", "as_of": iso(10, 19, ss), "index_points": px}}) + "\n")
            f.write(json.dumps({"at": 0, "body": {"ticker": "SPX", "as_of": iso(10, 20, ss), "index_points": px + 1}}) + "\n")
    mock = FakeYahoo([])
    now = datetime.fromisoformat(iso(10, 32).replace("Z", "+00:00"))
    s = settings.model_copy(update={"SPX_YAHOO_ENABLED": True})
    g = SpxGapFiller(s, hub, k, yahoo_transport=mock, now=lambda: now)
    r = await g.check()
    assert r["filled_local"] == 2 and r["missing"] == [] and mock.calls == []  # 本地补齐，0 units
    b = {x["time"]: x for x in await k.abars("SPX", DAY)}[wall_end(10, 20)]
    assert (b["open"], b["high"], b["low"], b["close"]) == (7045.0, 7045.0, 7040.0, 7040.0)


async def test_yahoo_fill_and_cooldown(store, settings):
    k, hub = store
    want = session_minutes(DAY)
    gap = {wall_end(10, 20), wall_end(10, 21), wall_end(10, 22)}
    await _seed(k, [t for t in want if t <= wall_end(10, 30) and t not in gap])
    mock = FakeYahoo([(19, 7045), (20, 7046), (25, 9999), (40, 1)])
    now = datetime.fromisoformat(iso(10, 32).replace("Z", "+00:00"))
    s = settings.model_copy(update={"SPX_YAHOO_ENABLED": True,
                                    "SPX_YAHOO_COOLDOWN_S": 600})
    g = SpxGapFiller(s, hub, k, yahoo_transport=mock, now=lambda: now)
    r = await g.check()
    assert len(mock.calls) == 1
    assert r["filled_yahoo"] == 2 and r["missing"] == [wall_end(10, 22)]  # 接口也没有的那分钟仍缺，不编造
    bars = {x["time"]: x for x in await k.abars("SPX", DAY)}
    assert bars[wall_end(10, 25)]["close"] == 1.0  # 已有分钟不被覆盖
    await g.check()
    assert len(mock.calls) == 1  # 冷却：不再请求


async def test_disabled_and_rate_limit(store, settings):
    k, hub = store
    now = datetime.fromisoformat(iso(10, 32))
    mock = FakeYahoo([])
    g = SpxGapFiller(settings, hub, k, yahoo_transport=mock, now=lambda: now)
    assert (await g.check())["missing"] and not mock.calls
    s = settings.model_copy(update={"SPX_YAHOO_ENABLED": True})
    g = SpxGapFiller(s, hub, k, yahoo_transport=httpx.MockTransport(lambda req: httpx.Response(429)), now=lambda: now)
    assert (await g.check())["missing"] and g.state["last_error"]
    await g.check()
    assert g.state["yahoo_requests"] == 1


def test_rows_from_yahoo_filters():
    chart = _chart([(20, 7000), (21, None), (22, 7001), (19, 5)])
    chart["indicators"]["quote"][0]["high"][-1] = 4
    rows = rows_from_yahoo(chart, set(session_minutes(DAY)), datetime.fromisoformat(iso(10, 22)))
    assert [r["time"] for r in rows] == [wall_end(10, 21)]


async def test_startup_scan_on_weekend_fills_last_session(store, settings):
    k, hub = store
    want = session_minutes(DAY)
    gap = [t for t in want if wall_end(10, 16) <= t <= wall_end(10, 22)]
    await _seed(k, [t for t in want if t not in gap])
    mock = FakeYahoo([(m, 7000.0 + m) for m in range(15, 22)])
    s = settings.model_copy(update={"SPX_YAHOO_ENABLED": True, "KLINE_BACKFILL_DAYS": 1})
    g = SpxGapFiller(s, hub, k, yahoo_transport=mock, now=lambda: datetime(2026, 12, 12, 17, 0, tzinfo=timezone.utc))  # 周六
    told, sub = [], hub.subscribe({"klines:SPX"})
    g.listeners.append(lambda t, d: told.append((t, d)))
    task = asyncio.create_task(g.run())
    for _ in range(100):
        if g.state["filled_yahoo"]:
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.1)
    g.stop()
    await task
    assert g.state["last_scan"] and g.state["missing"] == [] and g.state["filled_yahoo"] == 7
    assert len(mock.calls) == 1 and mock.calls[0].url.params["period1"] == str(int(datetime.fromisoformat(iso(0, 0)).timestamp())) and told == [("SPX", DAY)] and sub is not None
    assert not [t for t in want if t not in {b["time"] for b in await k.abars("SPX", DAY)}]


async def test_active_broker_index_history_before_yahoo(store, settings):
    import types
    from datetime import timedelta
    from app.timeutil import ET
    k, hub = store
    want = session_minutes(DAY)
    await _seed(k, want[:100] + want[103:])
    t0 = datetime.fromisoformat(f"{DAY}T09:31:00").replace(tzinfo=ET)
    p = types.SimpleNamespace(label="IBKR", history_bars=lambda t, d: [
        {"dt": t0 + timedelta(minutes=i), "open": 5.0, "high": 6.0, "low": 4.0, "close": 5.0} for i in range(390)])
    mock = FakeYahoo([])
    s = settings.model_copy(update={"SPX_YAHOO_ENABLED": True})
    g = SpxGapFiller(s, hub, k, yahoo_transport=mock, now=lambda: datetime(2026, 12, 12, 17, 0, tzinfo=timezone.utc),
                     providers=types.SimpleNamespace(active_name="ibkr", providers={"ibkr": p}))
    r = await g.check(DAY)
    assert r["filled_provider"] == 3 and r["missing"] == [] and mock.calls == []   # 0 units
