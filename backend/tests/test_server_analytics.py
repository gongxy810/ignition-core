"""阶段 2 剩余部分端到端（module3-5）：uvicorn 随机端口 + 合成多到期日链 + 临时副本 30 日 K 线 + dealer-gex MockTransport。
0 真实 units；夜航社推送门控关闭；不碰正式 data/。"""
from __future__ import annotations

import asyncio
import sqlite3
from datetime import date, datetime, timedelta

import httpx
import pytest
import uvicorn

from app.engine.clock import is_trading_day
from app.main import create_app
from app.timeutil import ET
from tests.conftest import FAKE_SDK, FakeCtx
from tests.synth import make_chain, chain_rows
from tests.test_feed import _Tok
from tests.test_signals import DGEX

IN = datetime(2026, 12, 10, 11, 0, tzinfo=ET)  # 分析 / dealer 时钟固定在盘中


@pytest.fixture
def hist_root(data_root, chart_copy):
    """在临时副本里补 30 个交易日的 SPY/SPX 1m K 线（来源：正式库的临时复制件）。"""
    src = sqlite3.connect(chart_copy)
    days = [r[0] for r in src.execute("SELECT DISTINCT day FROM prices WHERE symbol='SPY' AND day<='2026-12-10' "
                                      "ORDER BY day DESC LIMIT 31")]
    rows = src.execute(f"SELECT symbol,day,ts,payload FROM prices WHERE symbol IN ('SPY','SPX') AND day IN "
                       f"({','.join('?' * len(days))})", days).fetchall()
    src.close()
    dst = sqlite3.connect(data_root / "klines" / "chart-prices.sqlite")
    dst.executemany("INSERT OR REPLACE INTO prices VALUES(?,?,?,?)", rows)
    dst.commit()
    dst.close()
    return data_root, len(days)


def _synthetic_fetch():
    now = datetime.now(ET)
    today = now.date()
    exps = []
    for x in (1, 2, 3, 7, 35, 66, 98):  # 落在非交易日的顺延到下一交易日（否则周末运行时到期日不够）
        d = today + timedelta(days=x)
        while not is_trading_day(d) or d in exps:
            d += timedelta(days=1)
        exps.append(d)
    ch, _ = make_chain(now, exps, sizes=True)
    rows = chain_rows(ch)
    return lambda t: (700.0, rows)


@pytest.fixture
async def server(settings, hist_root):
    calls = []

    def nw_handler(req: httpx.Request):
        calls.append(req.url.path)
        return httpx.Response(200, json=DGEX)

    opend = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    s = settings.model_copy(update={"SPX_YAHOO_ENABLED": False, 
        "TICKERS": ["SPX", "SPY"], "MOOMOO_ENABLED": True, "OPEND_PORT": opend.sockets[0].getsockname()[1],
        "NIGHTWATCH_ENABLED": True, "DEALER_GEX_API_KEY": "k", "DEALER_GEX_TICKERS": "SPX",
        "CHAIN_INTERVAL_S": 3600, "SIGNAL_EVAL_S": 0.2})
    ctx = FakeCtx()
    app = create_app(s, moomoo_kwargs={"sdk": FAKE_SDK, "ctx_factory": lambda h, p: ctx},
                     chain_kwargs={"fetch": _synthetic_fetch()},
                     nightwatch_kwargs={"transport": httpx.MockTransport(nw_handler), "now_fn": lambda: IN},
                     dealer_kwargs={"now_fn": lambda: IN}, analytics_kwargs={"now_fn": lambda: IN},
                     stream_kwargs={"token": _Tok("ws://127.0.0.1:9"), "gate": lambda: False}, replay_flow=False)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)
    yield f"127.0.0.1:{srv.servers[0].sockets[0].getsockname()[1]}", app, calls, hist_root[1]
    srv.should_exit = True
    await asyncio.wait_for(task, 15)
    opend.close()


async def _until(pred, timeout=20.0):
    t0 = asyncio.get_running_loop().time()
    while asyncio.get_running_loop().time() - t0 < timeout:
        if pred():
            return True
        await asyncio.sleep(0.1)
    return False


async def test_analytics_end_to_end(server):
    addr, app, calls, ndays = server
    a = app.state
    assert await _until(lambda: (a.analytics.surface.get("SPY") or {}).get("status") == "ok")
    assert await _until(lambda: "SPY" in a.analytics.minute and a.analytics.signals.get("SPY", {}).get("status") == "ok")
    assert await _until(lambda: a.dealer.levels("SPX") is not None)
    # Run the HTTP client on its own loop so its first-use imports and JSON
    # decoding do not block the server whose scheduling latency we measure.
    await asyncio.to_thread(asyncio.run, _check_endpoints(addr, ndays))
    assert [x for x in calls if x != "/v1/discover"] == ["/v1/derived/dealer-gex/SPX/live"]  # 计费路径只有 dealer-gex（discover 免费）
    rows = a.main_db.query("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('tod_bucket','signal_events')")
    assert {r["name"] for r in rows} == {"tod_bucket", "signal_events"}


async def _check_endpoints(addr, ndays):
    c = httpx.AsyncClient(base_url=f"http://{addr}", trust_env=False)
    async with c:
        sf = (await c.get("/api/surface", params={"ticker": "SPY"})).json()
        good = [x for x in sf["slices"] if x["status"] == "ok"]
        assert len(good) >= 4 and "chain" not in sf
        assert all(x["skew"]["rr25"] < 0 for x in good)
        assert sf["term"]["atm_30d"] == pytest.approx(0.18, abs=1e-3)
        assert sf["nearest"]["liquidity"]["status"] == "ok"
        assert any("去美式化" in d for d in sf["degradations"])
        # 12/11：SPX 期权链走 OpenD（现价走夜航社指数），曲面不再 no_source
        assert (await c.get("/api/surface", params={"ticker": "SPX"})).json()["status"] != "no_source"

        em = (await c.get("/api/em", params={"ticker": "SPY"})).json()
        assert em["status"] == "ok" and set(em["horizons"]) == {"today_close", "week_friday"}

        cone = (await c.get("/api/vol-cone", params={"ticker": "SPY"})).json()
        assert cone["status"] == "ok" and cone["cone"]["days"] >= ndays - 4  # 感恩节/周日只有夜盘 K 线，不成日线
        w5 = cone["cone"]["windows"]["5d"]
        assert w5["yz"] is not None and w5["status"] == "insufficient_sample"  # 样本 < 1 年，必须如实标注
        assert cone["vrp"]["overnight"] is not None

        nz = (await c.get("/api/noise", params={"ticker": "SPY"})).json()
        assert nz["status"] == "ok" and nz["days"] == 14 and nz["series"] and nz["quarantine"] is False
        assert nz["vwap"]["status"] == "ok"
        nspx = (await c.get("/api/noise", params={"ticker": "SPX"})).json()
        assert nspx["vwap"].get("basis") == "time_weighted" or nspx["vwap"]["status"] == "unavailable"  # SPX 无成交量：时间加权均价顶替

        q = (await c.get("/api/qscore", params={"ticker": "SPY"})).json()
        assert q["volatility"]["status"] == "insufficient_sample" and q["option"]["status"] == "unavailable"

        sig = (await c.get("/api/signals", params={"ticker": "SPY"})).json()
        det = sig["detectors"]
        assert sig["min_of_day"] == 90 and sig["quarantine"] is False
        assert set(det) == {"5.1_gamma_squeeze", "5.2_hiro_divergence", "5.3_charm_pin", "5.4_vanna_crush",
                            "5.4_whale_sweep"}
        assert det["5.1_gamma_squeeze"]["status"] in ("unavailable", "insufficient_sample")
        assert det["5.4_whale_sweep"]["status"] == "unavailable"
        assert all(d.get("signal") is None for d in det.values())  # 无 flow、无基线：不得凭空触发

        spx = (await c.get("/api/levels", params={"ticker": "SPX"})).json()
        assert spx["source"] == "nightwatch_dealer_gex" and spx["labels"]["MAG"]["value"] == 7300
        spy = (await c.get("/api/levels", params={"ticker": "SPY"})).json()
        assert spy["labels"]["MAG"]["value"] == spy["abs_gamma"] and "status" not in spy["labels"]["SUP"]

        h = (await c.get("/api/health")).json()
        assert h["nightwatch_units"]["by_bucket"] == {"dealer_gex": 1}
        assert h["loop_lag_ms"]["max"] < 250, h["loop_lag_ms"]
