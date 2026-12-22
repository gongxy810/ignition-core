from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest

from app.paper_trader.engine import Engine, Rejected, Snapshot, Strategy
from app.paper_trader.selector import quantity, quote_price, select
from app.paper_trader.store import Store
from app.timeutil import ET


def row(price=2, *, bid=None, ask=None, delta=.3, strike=600, right="CALL", expiry="2026-12-21"):
    return {"code": f"{expiry}:{right}:{strike}", "option_type": right, "option_strike_price": strike,
            "strike_time": expiry, "option_delta": delta, "last_price": price,
            "bid_price": bid, "ask_price": ask}


@pytest.fixture
def setup(tmp_path):
    now = [datetime(2026, 12, 21, 10, 0, tzinfo=ET)]
    store = Store(tmp_path / "paper_trades.db")
    store.initialize(Strategy().model_dump_json())
    engine = Engine(store, 360, now=lambda: now[0])
    engine.configure(Strategy(budget_per_trade=405))
    return engine, now


def snap(now, *rows):
    return {"SPY": Snapshot(list(rows), now[0])}


def test_selector_delta_price_budget_and_missing_quotes(setup):
    _, now = setup
    today = now[0].date()
    rows = [row(5, strike=599), row(2, delta=.31), row(1, delta=.5, strike=601),
            row(1, expiry="2026-12-22"), row(1, right="PUT", delta=-.29)]
    cfg = Strategy(budget_per_trade=400)
    assert select(rows, today, "CALL", cfg).strike == 600
    assert select(rows, today, "PUT", cfg).delta == -.29
    cfg = cfg.model_copy(update={"selection": "price", "target_price_min": .5, "target_price_max": 1.1})
    assert select(rows, today, "CALL", cfg).strike == 601
    assert select(rows, today, "CALL", cfg.model_copy(update={"budget_per_trade": 99})) is None
    assert quantity(29, .29) == 1
    assert quote_price(row(9, bid=1, ask=3)) == 2
    assert quote_price(row(9, bid=0, ask=3)) == 9
    assert quote_price(row(9, bid=4, ask=3)) is None


@pytest.mark.parametrize("mark,reason,pnl,roi,r", [(1.5, "sl", -100, -25, -1), (3, "tp", 200, 50, 2)])
def test_mid_fills_sl_tp_and_stats(setup, mark, reason, pnl, roi, r):
    engine, now = setup
    trade = engine.test_order(snap(now, row(99, bid=1.8, ask=2.2)), "CALL")
    assert (trade["entry_price"], trade["qty"], trade["cost"], trade["planned_rr"]) == (2, 2, 400, 2)
    now[0] += timedelta(seconds=5)
    engine.tick(snap(now, row(99, bid=mark - .1, ask=mark + .1)), {})
    state = engine.state()
    assert not state["positions"]
    history, stats = state["history"][0], state["stats"]
    assert history["exit_price"] == pytest.approx(mark)
    assert (history["exit_reason"], history["pnl_usd"], history["roi_pct"], history["realized_r"]) == (reason, pnl, roi, r)
    assert stats["cumulative_pnl_usd"] == pnl
    assert stats["win_rate_pct"] == (100 if pnl > 0 else 0)


def test_manual_zero_spread_concurrency_and_cooldown(setup):
    engine, now = setup
    quotes = snap(now, row(bid=1.8, ask=2.2))

    def open_once():
        try:
            return engine.test_order(quotes, "CALL")
        except Rejected as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: open_once(), range(8)))
    orders = [t for t in results if isinstance(t, dict)]
    assert len(orders) == 1
    trade = engine.manual_close(quotes, orders[0]["id"])
    assert trade["pnl_usd"] == 0
    assert trade["exit_price"] == trade["entry_price"]
    assert "冷却" in open_once()
    now[0] += timedelta(seconds=300)
    assert isinstance(open_once(), dict)


def test_trailing_stop_and_auto_distinct_event_receipts(setup):
    engine, now = setup
    engine.configure(Strategy(trail_pct=10, tp_pct=100, cooldown_s=0), enabled=True)
    now[0] += timedelta(minutes=1)
    event = {"ts": int(now[0].timestamp()), "signal": "bull", "payload": {"direction": "up"}}
    engine.tick(snap(now, row()), {"SPY": [event]})
    assert len(engine.state()["positions"]) == 1
    now[0] += timedelta(seconds=1)
    engine.tick(snap(now, row(2.5)), {"SPY": [event]})
    now[0] += timedelta(seconds=1)
    engine.tick(snap(now, row(2.25)), {"SPY": [event]})
    state = engine.state()
    assert not state["positions"]
    assert state["history"][0]["exit_reason"] == "trail"


def test_half_day_forced_close_uses_recent_in_session_quote(setup):
    engine, now = setup
    now[0] = datetime(2026, 11, 27, 12, 54, tzinfo=ET)
    quotes = snap(now, row(expiry="2026-11-27"))
    engine.test_order(quotes, "CALL")
    now[0] += timedelta(minutes=1)
    engine.tick({}, {})
    state = engine.state()
    assert not state["positions"]
    assert state["history"][0]["exit_reason"] == "eod"
    assert state["history"][0]["exit_quote_at"] == now[0].timestamp() - 60
    with pytest.raises(Rejected, match="强平"):
        engine.test_order(quotes, "CALL")


def test_signal_outcomes_are_logged_once(setup, caplog):
    engine, now = setup
    engine.configure(enabled=True)
    now[0] += timedelta(minutes=5)
    ts = int(now[0].timestamp())
    signals = {"SPY": [
        {"ts": ts - 600, "signal": "FLOW_TURN_UP", "payload": {"direction": "up"}},      # 过时
        {"ts": ts - 10, "signal": "no_dir", "payload": {}},                               # 无方向
        {"ts": ts - 10, "signal": "5.1_gamma_squeeze", "payload": {"direction": "up"}},   # 无链快照 → 拒绝
    ]}
    with caplog.at_level("INFO", logger="app.paper_trader.engine"):
        engine.tick({}, signals)
        engine.tick({}, signals)
    msgs = [r.getMessage() for r in caplog.records]
    assert sum("no_dir" in m and "无方向" in m for m in msgs) == 1
    assert sum("5.1_gamma_squeeze" in m and "拒绝开仓" in m for m in msgs) == 1
    assert not any("FLOW_TURN_UP" in m for m in msgs)  # 早于开启时刻的信号不记


def test_heartbeat_reports_signal_frames_when_names_empty(setup, caplog, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from app.paper_trader import service as svc
    from app.paper_trader.service import PaperService

    clock = [datetime(2026, 12, 21, 11, 0, tzinfo=ET)]
    monkeypatch.setattr(svc, "datetime", SimpleNamespace(now=lambda tz=None: clock[0]))

    engine, now = setup
    engine.configure(enabled=True)
    p = PaperService.__new__(PaperService)
    p.engine, p._ready, p._lane = engine, True, asyncio.Lock()
    p._pool = ThreadPoolExecutor(max_workers=1)
    analytics = SimpleNamespace(runs={"minute": 3})
    replay = SimpleNamespace(active=lambda: False)
    sig = {"SPY": [{"ts": int(now[0].timestamp()), "signal": "5.2_hiro_divergence"}]}

    async def go():
        runs = await p._heartbeat(analytics, replay, sig, None)
        await p._heartbeat(analytics, replay, sig, runs)  # minute 没变 → 报停滞
        clock[0] = datetime(2026, 12, 21, 17, 0, tzinfo=ET)
        await p._heartbeat(analytics, replay, sig, runs)  # 收盘后：分钟循环本就不跑，不判定

    with caplog.at_level("INFO", logger="app.paper_trader.service"):
        asyncio.run(go())
    msgs = [r.getMessage() for r in caplog.records]
    assert "当日信号帧 1 条" in msgs[0] and "5.2_hiro_divergence" in msgs[0] and "在推进" in msgs[0]
    assert "停滞" in msgs[1]
    assert "非交易时段不判定" in msgs[2]


def test_signal_name_prefix_match():
    from app.paper_trader.engine import name_allowed
    assert name_allowed("FLOW_TURN_UP", [])
    assert name_allowed("FLOW_TURN_UP", ["FLOW_*"])
    assert not name_allowed("GAMMA_SQUEEZE", ["FLOW_*"])
    assert name_allowed("GAMMA_SQUEEZE", ["FLOW_*", "GAMMA_SQUEEZE"])
    assert not name_allowed("FLOW_TURN_UP", ["FLOW_TURN"])


def _flow_event(now, name="FLOW_TURN_UP", direction="up", lag=70):
    """流向事件：ts = 分钟起点，confirmed_ts = 分钟末；lag 秒前确认。"""
    end = int(now[0].timestamp()) - lag
    return {"ts": end - 60, "confirmed_ts": end, "signal": name, "source": "flow_marker",
            "payload": {"direction": direction}}


def test_flow_marker_opens_tagged_trade_and_stats_split(setup):
    engine, now = setup
    engine.configure(enabled=True)
    now[0] += timedelta(minutes=5)
    ev = _flow_event(now, lag=10)
    trade_snap = snap(now, row(99, bid=1.8, ask=2.2))
    engine.tick(trade_snap, {"SPY": [{**ev, "ts": int(now[0].timestamp()) - 130, "confirmed_ts": int(now[0].timestamp()) - 10}]})
    st = engine.state()
    assert st["positions"][0]["source"] == "flow_marker" and st["positions"][0]["signal"] == "FLOW_TURN_UP"
    now[0] += timedelta(seconds=5)
    engine.tick(snap(now, row(99, bid=2.9, ask=3.1)), {})  # 止盈
    st = engine.state(source="flow_marker")
    assert len(st["history"]) == 1 and st["stats"]["trades"] == 1
    assert st["stats_by_source"]["flow_marker"]["trades"] == 1 and st["stats_by_source"]["module5"]["trades"] == 0
    assert engine.state(source="module5")["history"] == []


def test_sources_switch_and_prefix_filter_gate_flow_markers(setup):
    engine, now = setup
    engine.configure(Strategy(budget_per_trade=405, sources=["module5"]), True)
    now[0] += timedelta(minutes=5)
    engine.tick(snap(now, row(99, bid=1.8, ask=2.2)), {"SPY": [_flow_event(now, lag=10)]})
    assert engine.state()["positions"] == []  # flow_marker 来源关闭
    engine.configure(Strategy(budget_per_trade=405, signal_names=["FLOW_*"]), None)
    now[0] += timedelta(minutes=1)  # 改配置会重置 enabled_at，之前的信号不再处理
    m5 = {"ts": int(now[0].timestamp()) - 5, "signal": "GAMMA_SQUEEZE", "payload": {"direction": "up"}}
    engine.tick(snap(now, row(99, bid=1.8, ask=2.2)), {"SPY": [m5]})
    assert engine.state()["positions"] == []  # 只要 FLOW_*：模块 5 信号不开仓
    engine.tick(snap(now, row(99, bid=1.8, ask=2.2)), {"SPY": [_flow_event(now, name="FLOW_EXTREME_UP", lag=10)]})
    assert engine.state()["positions"][0]["source"] == "flow_marker"


def test_old_database_gets_source_column(tmp_path):
    import sqlite3
    p = tmp_path / "old.db"
    with sqlite3.connect(p) as c:
        c.executescript("""CREATE TABLE settings (id INTEGER PRIMARY KEY, config TEXT NOT NULL, enabled INTEGER NOT NULL,
            enabled_at REAL NOT NULL);
            CREATE TABLE trades (id INTEGER PRIMARY KEY, ticker TEXT NOT NULL, symbol TEXT NOT NULL, expiry TEXT NOT NULL,
            right TEXT NOT NULL, strike REAL NOT NULL, signal TEXT NOT NULL, qty INTEGER NOT NULL, entry_price REAL NOT NULL,
            entry_at REAL NOT NULL, cost REAL NOT NULL, sl_pct REAL NOT NULL, tp_pct REAL NOT NULL, trail_pct REAL,
            force_close_et TEXT NOT NULL, fill_mode TEXT NOT NULL, mark REAL NOT NULL, marked_at REAL NOT NULL,
            peak REAL NOT NULL, planned_rr REAL NOT NULL, closed_at REAL, exit_quote_at REAL, exit_price REAL,
            exit_reason TEXT, pnl_usd REAL, roi_pct REAL, realized_r REAL);
            INSERT INTO trades(ticker,symbol,expiry,right,strike,signal,qty,entry_price,entry_at,cost,sl_pct,tp_pct,
            force_close_et,fill_mode,mark,marked_at,peak,planned_rr,closed_at) VALUES
            ('SPY','x','2026-12-21','CALL',600,'manual_test',1,1,0,100,25,50,'15:55','mid',1,0,1,2,1),
            ('SPY','y','2026-12-21','CALL',600,'GAMMA',1,1,0,100,25,50,'15:55','mid',1,0,1,2,1);""")
    Store(p).initialize(Strategy().model_dump_json())
    with sqlite3.connect(p) as c:
        assert c.execute("SELECT signal, source FROM trades ORDER BY id").fetchall() == [
            ("manual_test", "manual"), ("GAMMA", "module5")]


def test_flow_markers_match_chart_events():
    from types import SimpleNamespace
    from app.paper_trader.service import PaperService
    from app.engine.flow_events import flow_events
    from app.timeutil import wall_to_utc
    import math
    base = 20_000 * 86400 + 9 * 3600 + 31 * 60
    series = [{"time": base + 60 * i, "hiro_usd": 1e6 * math.sin(i / 9) * (1 + i / 40)} for i in range(200)]
    flow = SimpleNamespace(snapshot=lambda t: {"status": "ok", "series": series})
    p = PaperService.__new__(PaperService)
    p._markers = {}
    marks = p.flow_markers(flow, "SPY")
    ref = flow_events(series)
    assert marks and len(marks) == len(ref)
    assert all(m["source"] == "flow_marker" and m["ts"] == wall_to_utc(e["time"]) - 60
               and m["confirmed_ts"] == m["ts"] + 60 for m, e in zip(marks, ref))
    assert p.flow_markers(flow, "SPY") is marks  # 同一分钟不重算
