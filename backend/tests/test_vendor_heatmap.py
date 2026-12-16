from datetime import datetime, timedelta

import httpx
import pytest

from app.bus import Hub
from app.services.vendor_heatmap import VendorHeatmap, archive
from app.sources.nightwatch import BudgetExhausted, ForbiddenEndpoint, NightwatchClient
from app.timeutil import ET

OPEN = datetime(2026, 12, 10, 9, 30, tzinfo=ET)


def setup_market(settings):
    s = settings.model_copy(update=dict(NIGHTWATCH_ENABLED=True, DEALER_GEX_API_KEY="mock",
                                        HEATMAP_ENABLED=True, HEATMAP_CORE_TICKERS="SPX",
                                        HEATMAP_WATCHLIST_TICKERS="SPX,AAPL,NDX", NDX_ENABLED=False))
    clock, paths = [OPEN], []

    def response(req):
        paths.append(req.url.path)
        ticker = req.url.path.split("/")[-2]
        data = dict(ticker=ticker, session_date_et="2026-12-10", generated_at=OPEN.isoformat(),
                    expirations=["2026-12-10", "2026-12-11"], strikes_usd=[[7000], [7000]],
                    net_usd=[[20], [-5]], cells=[dict(strike_usd=200, net_dealer_gex_usd=2)])
        return httpx.Response(200, json={"data": data})

    client = NightwatchClient(s, transport=httpx.MockTransport(response), now_fn=lambda: clock[0])
    return VendorHeatmap(s, Hub(), client, now_fn=lambda: clock[0]), clock, paths


async def test_cadence_cost_and_dedup(settings):
    v, clock, paths = setup_market(settings)
    assert v.watch == ["AAPL"]
    clock[0] = OPEN - timedelta(minutes=6)
    await v.tick()
    assert not paths
    clock[0] += timedelta(minutes=1)
    await v.tick()
    await v.tick()
    assert len(paths) == 1 and paths[0].endswith("/AAPL/snapshot")
    clock[0] = OPEN
    await v.tick()
    assert v.profiles["AAPL"]["partial"] and "strike" not in v.profiles["AAPL"]
    assert v.profiles["SPX"]["gex_usd_1pct"] == [15]
    assert v.client.units_by_bucket == {"heatmap": 12}
    assert v.writes == 2 and not v.health()["errors"]
    clock[0] += timedelta(minutes=5)
    await v.tick()
    assert len(paths) == 4 and paths[-1].endswith("/SPX/live")
    v.hub.subscribe({"focus:AAPL"})
    await v.tick()
    assert len(paths) == 5 and v.writes == 2
    clock[0] = OPEN.replace(hour=16, minute=0)
    await v.tick()
    assert len(paths) == 5
    await v.client.aclose()


async def test_signal_refresh_only_for_fired_pin(settings):
    v, clock, paths = setup_market(settings)
    clock[0] = OPEN.replace(hour=14)
    await v.tick()
    clock[0] += timedelta(minutes=6)
    pin = {"status": "ok", "pin": {"score": 45}}
    v.signal("AAPL", {"5.3_charm_pin": pin})
    await v.tick()
    assert len(paths) == 3
    pin["signals"] = [{"signal": "EOD_HIGH_CONVICTION_PIN"}]
    for _ in range(2):
        v.signal("AAPL", {"5.3_charm_pin": pin})
        await v.tick()
        clock[0] += timedelta(minutes=6)
    assert sum("/AAPL/" in path for path in paths) == 2
    await v.client.aclose()


async def test_bucket_restore_and_window(settings):
    v, clock, paths = setup_market(settings)
    c = v.client
    assert (c.cap("heatmap"), c.cap("dealer_gex")) == (3200, 800)
    clock[0] = OPEN.replace(hour=9, minute=24)
    with pytest.raises(BudgetExhausted):
        await c.get("/derived/heatmap/SPX/live")
    for path in ("/stocks/bars/SPX", "/derived/heatmap/SPX/history", "/derived/dealer-gex/SPX/live"):
        with pytest.raises(ForbiddenEndpoint):
            await c.get(path, bucket="heatmap")
    assert not paths
    clock[0] = OPEN
    await c.get("/derived/heatmap/SPX/live", units=1)
    await c.aclose()
    other, _, _ = setup_market(settings)
    await other.client.restore()
    assert other.client.units_by_bucket == {"heatmap": 10}
    await other.client.aclose()


def test_reject_wrong_ticker(tmp_path):
    with pytest.raises(ValueError):
        archive(tmp_path, "SPX", OPEN, {"data": {"ticker": "AAPL"}}, False)
    assert not list(tmp_path.iterdir())


async def test_run_loop_survives_tick_errors_and_hangs():
    """tick 抛异常 / 卡死不能终结调度循环（审计 Codex 隐患：run() 无异常保护）。"""
    import asyncio
    from types import SimpleNamespace
    from app.services.vendor_heatmap import VendorHeatmap

    s = SimpleNamespace(heatmap_tiers=lambda: (["SPX"], []), HEATMAP_ENABLED=True)
    vh = VendorHeatmap(s, SimpleNamespace(_subs=[]), SimpleNamespace(state=SimpleNamespace(enabled=True)))
    vh.TICK_TIMEOUT_S = 0.05
    calls = []

    async def tick():
        calls.append(len(calls))
        if len(calls) == 1:
            raise RuntimeError("boom")
        if len(calls) == 2:
            await asyncio.sleep(5)              # 卡死 → 超时放弃
        if len(calls) >= 3:
            vh._stop.set()
    vh.tick = tick

    async def fast_wait(coro, timeout):          # 把 5s 休眠压缩，保持测试毫秒级
        return await asyncio.wait_for(coro, 0.05) if False else await real_wait_for(coro, timeout)
    real_wait_for = asyncio.wait_for
    orig = asyncio.wait_for
    asyncio.wait_for = lambda c, t: orig(c, min(t, 0.05))
    try:
        await vh.run()
    finally:
        asyncio.wait_for = orig
    assert len(calls) >= 3
