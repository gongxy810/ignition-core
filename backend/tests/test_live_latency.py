import asyncio
from app.bus import Hub
from app.services.spx_bars import IndexBarBuilder
from app.services.analytics_service import _cum_at


def test_index_rollover_and_late_tick():
    hub = Hub()
    sub = hub.subscribe({"bar:SPX"})
    builder = IndexBarBuilder(hub, None)
    for ts, price in [("30:58", 7000), ("30:59", 7001), ("31:04", 7002),
                      ("31:01", 6900), ("30:59", 6800)]:
        builder.on_tick("SPX", price, "2026-12-15T10:" + ts + "-05:00")
    assert builder.last_price == 7002
    assert [msg["bar"]["close"] for msg in asyncio.run(sub.next_batch(.1))] == [7001, 7002]


def test_last_cumulative_before_cutoff():
    rows = [{"time": t, "n": i} for i, t in enumerate([1, 2, 2, 4])]
    assert _cum_at(rows, lambda r: r["n"], 2) == 2
    assert _cum_at(rows, lambda r: r["n"], 0) == 0

def test_quote_backpressure():
    from app.sources.nightwatch_stream import quote_budget
    assert quote_budget(18, 30000) == 6
    assert quote_budget(6, 5000) == 6
    assert quote_budget(6, 2000) == 6
    assert quote_budget(6, 100) == 12
    assert quote_budget(198, 100) == 200

def test_cached_expiry_sessions_and_flow_delta():
    from app.engine.orderflow import OrderflowEngine
    from app.engine.greeks import greeks
    from app.engine.clock import tau_years, is_trading_day
    from app.timeutil import ET
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    now = datetime(2026, 12, 15, 12, 15, tzinfo=ET)
    engine = OrderflowEngine(r=.04, q=.015)
    for days in (0, 30, 300):
        expiry = now.date() + timedelta(days=days)
        tau = tau_years(expiry, now)
        sessions = sum(is_trading_day(now.date() + timedelta(days=i)) for i in range(1, days+1))
        assert abs(tau - (240 + sessions * 405) / 102060) < 1e-12
        for call in (True, False):
            p = SimpleNamespace(ts=now, expiry=expiry, spot=7000., strike=7010., iv=.2, is_call=call)
            expected = greeks(p.spot, p.strike, tau, p.iv, call, .04, .015)["delta"]
            assert abs(engine._delta(p)[0] - expected) < 1e-12

def test_live_flow_during_paged_replay(monkeypatch):
    import json
    import sqlite3
    from app.services import orderflow_service as of
    from app.timeutil import ET
    from datetime import datetime
    from types import SimpleNamespace
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    for sql in of.FLOW_DDL:
        db.execute(sql)
    day = datetime.now(ET).date().isoformat()
    for n, t in enumerate(["SPX", "SPY", "SPY"]):
        db.execute("INSERT INTO flow_live VALUES (?,?,?,?,?)", (str(n), day, t, "", json.dumps({"id": n})))
    svc = of.OrderflowService(Hub(), SimpleNamespace(query=lambda *a: db.execute(*a).fetchall()),
                              tickers=["SPX","SPY"], r=0, q_of=lambda t: 0, persist=False)
    monkeypatch.setattr(of, "REPLAY_CHUNK", 1)
    seen = []
    svc._process = lambda rows, persist: seen.extend(r["id"] for r in rows)
    svc.submit_rows([{"ticker":"SPY", "id":4}, {"ticker":"SPXW", "id":3}])
    svc._replay(["SPX"])
    assert seen == [0, 3, 1, 2, 4]
    db.close()

def test_flow_bulk_write_preserves_revision_order():
    import sqlite3
    from app.services import orderflow_service as of
    with sqlite3.connect(":memory:") as db:
        for sql in of.FLOW_DDL:
            db.execute(sql)
        rows = [(str(i), "2026-12-15", "SPX", "", str(i)) for i in range(257)]
        rows.append(("0", "2026-12-15", "SPX", "", "revision"))
        assert of.OrderflowService._write_flow(db, rows) == 258
        assert db.execute("SELECT count(*) FROM flow_live").fetchone()[0] == 257
        assert db.execute("SELECT payload FROM flow_live ORDER BY rowid DESC LIMIT 1").fetchone()[0] == "revision"
    db.close()

async def test_opend_memory_tail_without_db(settings, monkeypatch):
    from app.sources import moomoo_source as mm
    from app.timeutil import ET
    from datetime import datetime
    from types import SimpleNamespace
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    src = mm.MoomooSource(settings, hub, None)
    src.TICK_MAX_DEV = 100.0   # 本用例用 9/10/11 这类非真实价位演示时序，关闭离群过滤
    at = datetime(2026,12,15,13,5,1,tzinfo=ET)
    monkeypatch.setattr(mm,'time',SimpleNamespace(time=at.timestamp))
    for sym in ('SPY','QQQ'):
        code = 'US.' + sym
        src.on_ticker_rows([dict(code=code, time='2026-12-15 13:04:59.900', price=9),
                            dict(code=code, time='2026-12-15 13:05:00.050', price=10)])
        src.on_quote_rows([dict(code=code, data_date='2026-12-15', data_time='13:05:00.500', last_price=11)])
        src.on_kline_rows([dict(code=code,time_key='2026-12-15 13:06:00',open=9,high=10,low=8,close=10,volume=7)])
        src.on_ticker_rows([dict(code=code,time='2026-12-15 13:05:00.100',price=7)])
        src.on_kline_rows([dict(code=code,time_key='2026-12-15 12:58:00',open=6,high=6,low=6,close=6)])
        assert src.live_bars[sym]['close']==10
        await asyncio.sleep(0)
        b=hub.latest('bar:'+sym,'1m')['bar']
        assert (b['time_str'],b['open'],b['high'],b['low'],b['close'],b['volume'])==('13:06',9,10,8,10,7)
        assert b['event_ms']==int(at.timestamp()*1000)


async def test_dirty_tick_filtered_and_healed_by_official_kline(settings, monkeypatch):
    from app.sources import moomoo_source as mm
    from app.timeutil import ET
    from datetime import datetime
    from types import SimpleNamespace
    hub=Hub()
    hub.bind_loop(asyncio.get_running_loop())
    src=mm.MoomooSource(settings,hub,None)
    at=datetime(2026,12,15,15,52,30,tzinfo=ET)
    monkeypatch.setattr(mm,"time",SimpleNamespace(time=at.timestamp))
    official=dict(code="US.SPY",time_key="2026-12-15 15:53:00",open=732.75,high=732.84,low=732.71,close=732.81,volume=4407)
    src.on_kline_rows([official])
    before=dict(src.live_bars["SPY"])
    src.on_ticker_rows([dict(code="US.SPY",time="2026-12-15 15:52:29.900",price=732.5521,volume=2,type="ODD_LOT")])
    src.on_quote_rows([dict(code="US.SPY",data_date="2026-12-15",data_time="15:52:30",last_price=732.82)])
    assert src.live_bars["SPY"]==before
    src.on_kline_rows([{**official,"low":720,"close":721,"volume":5000}])
    assert src.live_bars["SPY"]["low"]==720  # A real fast move has no confirmation delay.
    src.on_kline_rows([{**official,"low":719,"volume":4000}])
    assert src.live_bars["SPY"]["low"]==720  # Older-volume snapshots cannot overwrite.
    src.on_kline_rows([{**official,"volume":6000}])
    assert src.live_bars["SPY"]["low"]==732.71  # Authoritative exchange correction is allowed.


def test_bar_owner_and_sequence_guard():
    hub=Hub()
    hub.bar_owner=lambda ticker:"moomoo"
    bar=dict(time=34260,open=100,high=101,low=99,close=100,volume=100,
             src="moomoo",msg_type="CurKline",authoritative=True,event_ms=100)
    def send(**updates):
        hub.publish("bar:SPY",{"type":"bar","ticker":"SPY","bar":{**bar,**updates}},key="1m")
    send()
    send(src="webull",low=80,event_ms=101)
    send(low=90,event_ms=99)
    send(msg_type="Ticker",authoritative=False,low=80,event_ms=102)
    assert hub.latest("bar:SPY","1m")["bar"]["low"]==99
    send(low=90,event_ms=103,volume=101)
    send(low=99,event_ms=104,volume=102)
    assert hub.latest("bar:SPY","1m")["bar"]["low"]==99
    assert hub.bar_rejected==3


async def test_pending_old_frame_cannot_replace_newer_and_provider_switch_hides_old_snapshot():
    hub=Hub()
    owner=["moomoo"]
    hub.bar_owner=lambda _:owner[0]
    hub.bind_loop(asyncio.get_running_loop())
    bar=dict(time=34260,open=100,high=101,low=99,close=100,volume=100,
             src="moomoo",msg_type="CurKline",authoritative=True,event_ms=100)
    hub.publish_threadsafe("bar:SPY",{"type":"bar","ticker":"SPY","bar":bar},key="1m")
    hub.publish_threadsafe("bar:SPY",{"type":"bar","ticker":"SPY","bar":{**bar,"low":80,"event_ms":99}},key="1m")
    await asyncio.sleep(0)
    assert hub.latest("bar:SPY","1m")["bar"]["low"]==99
    owner[0]="webull"
    assert hub.latest("bar:SPY","1m") is None
    sub=hub.subscribe({"bar:SPY"})
    assert await sub.next_batch(.001)==[]
