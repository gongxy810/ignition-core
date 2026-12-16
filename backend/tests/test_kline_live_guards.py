import asyncio
from datetime import datetime

from app.bus import Hub
from app.services.spx_bars import IndexBarBuilder
from app.storage.klines import overlay_live_bar
from app.timeutil import ET, wall


def _t(h, m):  # 2026-12-15 分钟末挂钟秒
    return wall(datetime(2026, 12, 15, h, m, tzinfo=ET))


def _bar(t, c, v=None):
    return {"time": t, "open": c, "high": c, "low": c, "close": c, "volume": v}


def test_hub_snapshot_never_regresses_to_older_bar():
    hub = Hub()
    hub.publish("bar:SPY", {"bar": _bar(_t(10, 6), 2)}, key="1m")
    hub.publish("bar:SPY", {"bar": _bar(_t(10, 5), 1)}, key="1m")  # 迟到的旧分钟
    assert hub.latest("bar:SPY", "1m")["bar"]["close"] == 2
    sub = hub.subscribe({"bar:SPY"})
    assert [m["bar"]["close"] for m in asyncio.run(sub.next_batch(.1))] == [2]


def test_index_builder_publishes_even_if_store_fails():
    class Boom:
        def upsert(self, *a): raise RuntimeError("closed")
        merge_upsert = upsert
    hub = Hub()
    sub = hub.subscribe({"bar:SPX"})
    b = IndexBarBuilder(hub, Boom())
    b.on_tick("SPX", 7000, "2026-12-15T10:30:10-05:00")
    b.on_tick("SPX", 7001, "2026-12-15T10:31:10-05:00")  # 滚分钟 → flush 抛错
    assert [m["bar"]["close"] for m in asyncio.run(sub.next_batch(.1))] == [7000, 7001]


def test_overlay_live_bar_appends_replaces_and_ignores_older():
    t5, t6 = _t(10, 5), _t(10, 6)
    day = "2026-12-15"
    live = {"bar": _bar(t6, 9)}
    assert overlay_live_bar([_bar(t5, 1)], live, day, "SPY")[-1]["close"] == 9
    out = overlay_live_bar([_bar(t5, 1), _bar(t6, 3, 100)], live, day, "SPY")
    assert out[-1]["close"] == 9 and out[-1]["volume"] == 100 and len(out) == 2
    assert overlay_live_bar([_bar(t6, 3)], {"bar": _bar(t5, 9)}, day, "SPY")[-1]["close"] == 3  # 不倒退
    assert overlay_live_bar([_bar(t5, 1)], live, "2026-12-14", "SPY") == [_bar(t5, 1)]  # 别的交易日
    assert overlay_live_bar([], None, day, "SPY") == []
