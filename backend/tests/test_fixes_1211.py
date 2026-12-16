"""12-11 修复：heatmap 全档 GEX 剖面 / 逐笔增量预热簿 / 链快照盘中回退。临时目录 + 随机端口，0 units。"""
from __future__ import annotations

import asyncio
import gzip
import json
import sqlite3
from datetime import datetime

import httpx
import uvicorn

from app.db.sqlite_store import SqliteStore
from app.engine.heatmap_profile import heatmap_profile, profile_from_data
from app.main import create_app
from app.services.tape_service import TapeService
from app.timeutil import ET

HM = {"ticker": "SPY", "metric": "gex", "session_date_et": "2026-12-10", "spot_usd": 700.0,
      "expirations": ["2026-12-10", "2026-12-11"],
      "strikes_usd": [[695, 700, 705], [700, 710]], "net_usd": [[1e6, -2e6, 3e6], [4e6, None]],
      "generated_at": "2026-12-10T20:59:58Z"}


def _write_hm(raw_dir, data=HM, name="001.json.gz"):
    d = raw_dir / data["session_date_et"] / data["ticker"] / "heatmap_live"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_bytes(gzip.compress(json.dumps({"fetched_at": 1, "body": {"data": data}}).encode()))


def test_heatmap_profile_units_and_sum(tmp_path):
    p = profile_from_data(HM)
    assert p["strike"] == [695.0, 700.0, 705.0]
    assert p["gex_usd_1pct"] == [1e6, 2e6, 3e6]          # 美元原值跨到期日求和（-2e6 + 4e6），不缩放
    assert p["gex_0dte_usd"] == [1e6, -2e6, 3e6]
    assert heatmap_profile(tmp_path, "SPY") is None
    _write_hm(tmp_path)
    assert heatmap_profile(tmp_path, "SPY")["session_date"] == "2026-12-10"


# ---------------- 逐笔增量簿 ----------------
def _row(i, strike=700.0, right="C", px=1.2, n=100):
    return {"aggregate_id": f"r{i}", "kind": "order", "occurred_at": f"2026-12-11T15:{i:02d}:05Z", "ticker": "SPY",
            "contract_symbol": f"O:SPY261218{right}00700000", "expiration": "2026-12-18", "right": right, "strike": strike,
            "contracts": n, "avg_fill_usd": px, "nbbo_bid_usd": 1.0, "nbbo_ask_usd": 1.2, "underlying_price_usd": 700.0,
            "min_iv_pct": 0.18, "max_iv_pct": 0.18}


class _Klines:
    def session_close(self, t, day):
        b = self.bars(t, day)
        return b[-1]["close"] if b else None

    def bars(self, t, day):
        return []


class _Replay:
    def __init__(self, db):
        self.db, self.day, self.klines = db, "2026-12-10", _Klines()

    def active(self):
        return False

    def _flow_rows(self, t, day):
        return []

    def meta(self, t):
        return None


def test_tape_book_incremental(tmp_path):
    path = tmp_path / "x.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE flow_live (aggregate_id TEXT PRIMARY KEY, session_date TEXT NOT NULL, ticker TEXT NOT NULL, "
                "occurred_at TEXT NOT NULL, payload TEXT NOT NULL)")
    ins = lambda rows: (con.executemany("INSERT INTO flow_live VALUES(?,?,?,?,?)",  # noqa: E731
                                        [(r["aggregate_id"], "2026-12-11", "SPY", r["occurred_at"], json.dumps(r)) for r in rows]),
                        con.commit())
    ins([_row(i) for i in range(5)])
    db = SqliteStore(path).start()
    try:
        tape = TapeService(_SettingsLite(), _Replay(db), None, now_fn=lambda: datetime(2026, 12, 11, 11, tzinfo=ET))
        lad = tape.strike_ladder("SPY", "day")
        assert lad["status"] == "ok" and lad["total_prints"] == 5 and lad["rows"][0]["call_vol"] == 500
        ins([_row(10, strike=705.0, right="P", px=6.0, n=100)])
        import app.services.tape_service as ts
        bk = tape._books[("SPY", "2026-12-11")]
        bk.refreshed -= ts.REFRESH_S + 1                               # 触发增量刷新：只读 rowid 游标之后
        lad = tape.strike_ladder("SPY", "day")
        assert lad["total_prints"] == 6 and {r["strike"] for r in lad["rows"]} == {700.0, 705.0}
        fd = tape.feed("SPY", limit=3)
        assert fd["status"] == "ok" and [r["uid"] for r in fd["rows"]][0] == "r10"
        big = tape.feed("SPY", limit=10, min_usd=50_000)
        assert [r["uid"] for r in big["rows"]] == ["r10"]
    finally:
        db.close()


class _SettingsLite:
    RATE_R = 0.04

    def div_yield(self, t):
        return 0.0

    def has_option_chain(self, t):
        return True


def test_tape_warming_never_hangs(tmp_path, monkeypatch):
    import app.services.tape_service as ts
    monkeypatch.setattr(ts, "WAIT_S", 0.01)

    class SlowDB:
        def iter_query(self, *a, **k):
            import time
            time.sleep(0.5)
            return iter(())

    tape = TapeService(_SettingsLite(), _Replay(SlowDB()), None, now_fn=lambda: datetime(2026, 12, 11, 11, tzinfo=ET))
    r = tape.feed("SPY")
    assert r["status"] == "warming" and r["rows"] == []


# ---------------- 端点：/api/exposures 用 heatmap 全档 ----------------
async def test_exposures_heatmap(settings):
    _write_hm(settings.raw_dir)
    app = create_app(settings, start_sources=False, analytics_loop=False, scanner_loop=False)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)
    port = srv.servers[0].sockets[0].getsockname()[1]
    assert port not in (8765, 8766)
    try:
        async with await asyncio.to_thread(httpx.AsyncClient, base_url=f"http://127.0.0.1:{port}", timeout=30) as c:
            ex = (await c.get("/api/exposures", params={"ticker": "SPY"})).json()
            assert ex["source"] == "nightwatch_heatmap_archive" and ex["by_strike"]["strike"] == [695.0, 700.0, 705.0]
            assert ex["totals"]["gex_usd_1pct"] == 6e6
    finally:
        srv.should_exit = True
        await asyncio.wait_for(task, 30)


# ---------------- 夜航社 REST 契约（httpx MockTransport，不发真实请求）----------------
import httpx as _hx
import pytest

from app.sources.nightwatch import BudgetExhausted, EndpointDegraded, NightwatchClient


def _nw(settings, handler):
    s = settings.model_copy(update={"NIGHTWATCH_ENABLED": True, "DEALER_GEX_API_KEY": "k",
                                    "DEALER_GEX_API_URL": "http://nw.test/v1", "DEALER_GEX_MAX_UNITS_DAY": 100,
                                    "SCANNER_GEX_DAILY_QUOTA": 100})
    slept = []

    async def sleep(x):
        slept.append(x)
    from app.timeutil import ET
    return NightwatchClient(s, transport=_hx.MockTransport(handler), sleep=sleep,
                            now_fn=lambda: datetime(2026, 12, 10, 11, tzinfo=ET)), slept


def _err(status, code, **kw):
    return _hx.Response(status, json={"error": {"code": code, **kw}})


async def test_rest_etag_304_free(settings):
    seen = []

    def h(req):
        seen.append(req.headers.get("If-None-Match"))
        if req.headers.get("If-None-Match") == '"e1"':
            return _hx.Response(304)
        return _hx.Response(200, json={"data": {"x": 1}}, headers={"etag": '"e1"'})
    c, _ = _nw(settings, h)
    assert (await c.get("/derived/dealer-gex/SPY/live", bucket="dealer_gex"))["data"]["x"] == 1
    assert (await c.get("/derived/dealer-gex/SPY/live", bucket="dealer_gex"))["data"]["x"] == 1
    assert seen == ['""', '"e1"'] and c.units_by_bucket["dealer_gex"] == 1 and c.not_modified == 1
    await c.aclose()


async def test_rest_202_429_503_branches(settings):
    plan = [_err(202, "MATERIALIZING", retry_after_seconds=2), _err(429, "RATE_LIMITED", retry_after_seconds=1),
            _err(503, "READ_MODEL_UNAVAILABLE"), _hx.Response(200, json={"ok": 1})]
    c, slept = _nw(settings, lambda req: plan.pop(0))
    assert (await c.get("/derived/dealer-gex/QQQ/live", bucket="dealer_gex")) == {"ok": 1}
    assert slept[:2] == [2.0, pytest.approx(1.0, abs=0.31)] and len(slept) == 3
    assert c.units_by_bucket["dealer_gex"] == 1                       # 只有最终 200 计费
    await c.aclose()


async def test_rest_quota_exhausted_halts_day(settings):
    calls = []

    def h(req):
        calls.append(1)
        return _err(429, "QUOTA_EXHAUSTED")
    c, _ = _nw(settings, h)
    with pytest.raises(BudgetExhausted):
        await c.get("/derived/dealer-gex/SPY/live", bucket="dealer_gex")
    with pytest.raises(BudgetExhausted):
        await c.get("/derived/dealer-gex/QQQ/live", bucket="dealer_gex")
    assert len(calls) == 1 and c.units_by_bucket["dealer_gex"] == 0
    await c.aclose()


async def test_rest_degrade_404_and_disabled(settings):
    calls = []

    def h(req):
        calls.append(req.url.path)
        return _err(404, "NOT_FOUND") if "AAA" in req.url.path else _err(503, "SERVICE_DISABLED")
    c, _ = _nw(settings, h)
    for path in ("/derived/dealer-gex/AAA/live", "/derived/dealer-gex/BBB/live"):
        for _ in range(2):
            with pytest.raises(EndpointDegraded):
                await c.get(path, bucket="dealer_gex")
    assert len(calls) == 2                                            # 降级后冷却期内不再请求，不死循环
    await c.aclose()


async def test_rest_concurrency_capped(settings):
    import asyncio as _a
    import app.sources.nightwatch as nwm
    live = {"n": 0, "max": 0, "flow": 0, "flow_max": 0}

    async def h(req):
        fl = req.url.path.startswith("/v1/flow")
        live["n"] += 1
        live["max"] = max(live["max"], live["n"])
        if fl:
            live["flow"] += 1
            live["flow_max"] = max(live["flow_max"], live["flow"])
        await _a.sleep(0.02)
        live["n"] -= 1
        if fl:
            live["flow"] -= 1
        return _hx.Response(200, json={})
    c, _ = _nw(settings, h)
    c.s = c.s.model_copy(update={"NIGHTWATCH_MAX_UNITS": 100})
    await _a.gather(*[c.get(f"/derived/dealer-gex/T{i}/live", bucket="dealer_gex") for i in range(8)],
                    *[c.get("/flow/recent", params={"i": i}) for i in range(4)])
    assert live["max"] <= nwm.MAX_IN_FLIGHT and live["flow_max"] <= 1
    await c.aclose()


async def test_rest_discover_free(settings):
    def h(req):
        assert req.url.path == "/v1/discover"
        return _hx.Response(200, json={"data": {"quota": {"monthly_remaining": 31608, "monthly_limit": 100000},
                                                "capabilities_detail": [
                                                    {"command": "darkpool.recent", "available": True},
                                                    {"command": "derived.dealer_gex_live", "available": True}]}})
    c, _ = _nw(settings, h)
    info = await c.discover()
    assert info["monthly_remaining"] == 31608 and info["darkpool"] == {"darkpool.recent": True}
    assert info["dealer_gex_live"] and c.units_used == 0
    await c.aclose()


def test_tape_aggregate_id_replace(tmp_path):
    """同一 aggregate_id 更新行：整行替换，成交额 / 张数按差值，FEED 不出现重复。"""
    from app.services.tape_service import _Book
    bk = _Book("SPY", "2026-12-11", False)
    bk.add(_row(1, n=100))
    bk.add(_row(2, n=50))
    bk.add({**_row(1, n=300)})                                   # r1 修订：100 → 300 张
    assert bk.n == 2 and bk.replaced == 1
    assert bk.agg[700.0]["call_vol"] == 350
    assert [x[0].uid for x in bk.snap("tail")] == ["r2", "r1"] and bk.snap("tail")[-1][0].size == 300
