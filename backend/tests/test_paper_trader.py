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


from app.paper_trader.quotes import Quote

SYM = "2026-12-21:CALL:600"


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


def live(now, bid, ask, symbol=SYM, age=1.0):
    """≤ 15 s 的实时买卖价（OpenD 快照口径）。"""
    return {symbol: Quote(bid, ask, now[0].timestamp() - age)}


def opened(engine, now, bid=1.8, ask=2.2, **kw):
    return engine.test_order(snap(now, row(99, bid=bid, ask=ask, **kw)), "CALL", live(now, bid, ask))


def test_selector_delta_price_budget_and_missing_quotes(setup):
    _, now = setup
    today = now[0].date()
    rows = [row(bid=4.9, ask=5.1, strike=599), row(bid=1.9, ask=2.1, delta=.31), row(bid=.9, ask=1.1, delta=.5, strike=601),
            row(bid=.9, ask=1.1, expiry="2026-12-22"), row(bid=.9, ask=1.1, right="PUT", delta=-.29)]
    cfg = Strategy(budget_per_trade=400)
    assert select(rows, today, "CALL", cfg).strike == 600
    assert select(rows, today, "PUT", cfg).delta == -.29
    cfg = cfg.model_copy(update={"selection": "price", "target_price_min": .5, "target_price_max": 1.1})
    assert select(rows, today, "CALL", cfg).strike == 601
    assert select(rows, today, "CALL", cfg.model_copy(update={"budget_per_trade": 99})) is None
    assert select(rows, today, "CALL", cfg, budget=99) is None
    assert quantity(29, .29) == 1
    assert quote_price(row(9, bid=1, ask=3)) == 2
    assert quote_price(row(9, bid=0, ask=3)) is None      # 不再回退 last_price
    assert quote_price(row(9)) is None                    # 只有 last_price → 不可选
    assert quote_price(row(9, bid=4, ask=3)) is None


def test_mid_fill_and_hard_stop_with_gap(setup):
    engine, now = setup
    trade = opened(engine, now)
    assert (trade["entry_price"], trade["qty"], trade["cost"], trade["planned_rr"], trade["stop_price"]) == (2, 2, 400, 2, 1.5)
    now[0] += timedelta(seconds=5)
    engine.tick({}, {}, live(now, 1.2, 1.4))  # 跳空穿过止损：按实时 mid 1.3 成交
    state = engine.state()
    assert not state["positions"]
    h = state["history"][0]
    assert (h["exit_reason"], h["exit_price"], h["exit_quote_source"]) == ("sl", pytest.approx(1.3), "live")
    assert h["pnl_usd"] == pytest.approx(-140) and h["realized_r"] == pytest.approx(-1.4)
    assert state["stats"]["cumulative_pnl_usd"] == pytest.approx(-140) and state["stats"]["win_rate_pct"] == 0
    assert state["account"]["current_equity"] == pytest.approx(4860)


def test_tp1_partial_then_tp2_at_breakeven(setup):
    engine, now = setup
    trade = opened(engine, now)
    now[0] += timedelta(seconds=5)
    engine.tick({}, {}, live(now, 2.9, 3.1))  # TP1：floor(2×0.8)=1 张 @3，尾仓 1 张，止损锁到开仓价
    pos = engine.state()["positions"][0]
    assert (pos["qty_open"], pos["realized_usd"], pos["stop_price"]) == (1, 100, 2)
    assert pos["tp1_at"] is not None and pos["unrealized_usd"] == pytest.approx(100)
    now[0] += timedelta(seconds=5)
    engine.tick({}, {}, live(now, 2.05, 2.15))  # 2.1 > 保本：不动
    assert engine.state()["positions"]
    now[0] += timedelta(seconds=5)
    engine.tick({}, {}, live(now, 1.7, 1.9))  # 跳空到保本以下：TP2 按 mid 1.8 成交（方案 2，允许滑点）
    h = engine.state()["history"][0]
    assert h["exit_reason"] == "tp2" and h["pnl_usd"] == pytest.approx(100 - 20)
    assert h["exit_price"] == pytest.approx(2.4)  # 出场 VWAP：(3 + 1.8) / 2
    with engine.store.connection() as c:
        fills = [tuple(r) for r in c.execute("SELECT side, qty, price, reason FROM fills WHERE trade_id=? ORDER BY id",
                                             (trade["id"],))]
    assert fills == [("open", 2, 2, "open"), ("close", 1, 3, "tp1"), ("close", 1, 1.8, "tp2")]


def test_tp1_sizes_and_trailing_tail(setup):
    engine, now = setup
    engine.configure(Strategy(budget_per_trade=5000, trail_pct=10, tp_pct=25))
    t = opened(engine, now, bid=.95, ask=1.05)  # 上限 12%×5000=600 → 6 张 @1
    assert (t["qty"], t["cost"]) == (6, 600)
    now[0] += timedelta(seconds=5)
    engine.tick({}, {}, live(now, 1.25, 1.25))  # TP1：floor(6×0.8)=4 张，留 2
    pos = engine.state()["positions"][0]
    assert pos["qty_open"] == 2 and pos["stop_price"] == pytest.approx(max(1, 1.25 * .9))
    now[0] += timedelta(seconds=5)
    engine.tick({}, {}, live(now, 2, 2))  # 峰值 2 → 追踪止损 1.8
    assert engine.state()["positions"][0]["stop_price"] == pytest.approx(1.8)
    now[0] += timedelta(seconds=5)
    engine.tick({}, {}, live(now, 1.79, 1.79))
    h = engine.state()["history"][0]
    assert h["exit_reason"] == "tp2" and h["pnl_usd"] == pytest.approx(4 * 25 + 2 * 79)


def test_tp1_single_contract_only_moves_stop(setup):
    engine, now = setup
    engine.configure(Strategy(budget_per_trade=250))
    opened(engine, now)
    now[0] += timedelta(seconds=5)
    engine.tick({}, {}, live(now, 3, 3))
    pos = engine.state()["positions"][0]
    assert (pos["qty_open"], pos["realized_usd"], pos["stop_price"]) == (1, 0, 2) and pos["tp1_at"]
    now[0] += timedelta(seconds=5)
    engine.tick({}, {}, live(now, 2, 2))
    h = engine.state()["history"][0]
    assert (h["exit_reason"], h["pnl_usd"]) == ("tp2", 0)


def test_open_requires_fresh_two_sided_tight_quote(setup):
    engine, now = setup
    chain = snap(now, row(bid=1.8, ask=2.2))
    with pytest.raises(Rejected, match="实时报价"):
        engine.test_order(chain, "CALL")                                   # 无实时报价、无拉取器
    with pytest.raises(Rejected, match="实时报价"):
        engine.test_order(chain, "CALL", live(now, 1.8, 2.2, age=20))     # 20 s 前：过期
    with pytest.raises(Rejected, match="点差过宽"):
        engine.test_order(chain, "CALL", live(now, 1.2, 2.8))             # 点差 80%
    with pytest.raises(Rejected, match="双边"):
        engine.test_order(chain, "CALL", live(now, 0, 2.2))
    calls = []
    engine.fetch_quotes = lambda codes: calls.append(codes) or live(now, 1.9, 2.1)
    t = engine.test_order(chain, "CALL")                                   # 缓存没有 → 现拉
    assert calls == [[SYM]] and t["entry_price"] == 2


def test_position_cap_shrinks_with_equity_and_daily_breaker(setup):
    engine, now = setup
    engine.configure(Strategy(budget_per_trade=5000, cooldown_s=0))
    t = opened(engine, now)
    assert (t["qty"], t["cost"]) == (3, 600)  # 12% × 5000
    now[0] += timedelta(seconds=5)
    engine.tick({}, {}, live(now, .45, .55))  # 跳空：-450 > 6%×5000=300
    acct = engine.state()["account"]
    assert acct["current_equity"] == pytest.approx(4550) and acct["halted"]
    with pytest.raises(Rejected, match="熔断"):
        opened(engine, now)
    now[0] = datetime(2026, 12, 22, 10, 0, tzinfo=ET)  # 次日：熔断解除，上限按新权益 12%×4550=546
    t = engine.test_order(snap(now, row(bid=1.8, ask=2.2, expiry="2026-12-22")), "CALL",
                          live(now, 1.8, 2.2, symbol="2026-12-22:CALL:600"))
    assert t["qty"] == 2 and not engine.state()["account"]["halted"]


def test_manual_zero_spread_concurrency_and_cooldown(setup):
    engine, now = setup
    chain, quotes = snap(now, row(bid=1.8, ask=2.2)), live(now, 2, 2)

    def open_once():
        try:
            return engine.test_order(chain, "CALL", quotes)
        except Rejected as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: open_once(), range(8)))
    orders = [t for t in results if isinstance(t, dict)]
    assert len(orders) == 1
    trade = engine.manual_close(chain, orders[0]["id"], quotes)
    assert trade["pnl_usd"] == 0 and trade["exit_quote_source"] == "live"
    assert trade["exit_price"] == trade["entry_price"]
    assert "冷却" in open_once()
    now[0] += timedelta(seconds=300)
    quotes = live(now, 2, 2)
    assert isinstance(open_once(), dict)


def test_manual_close_without_quote_uses_last_mark(setup):
    engine, now = setup
    t = opened(engine, now)
    now[0] += timedelta(seconds=5)
    engine.tick({}, {}, live(now, 2.3, 2.5))  # 盯市 2.4
    now[0] += timedelta(minutes=3)
    engine.fetch_quotes = lambda codes: {}   # OpenD 拉不到
    out = engine.manual_close({}, t["id"], {})
    assert (out["exit_reason"], out["exit_quote_source"], out["exit_price"]) == ("manual", "mark", pytest.approx(2.4))
    assert out["pnl_usd"] == pytest.approx(80)


def test_expiry_settlement_without_quote_intrinsic_then_unblocks(setup):
    engine, now = setup
    engine.underlying_close = lambda ticker, day: 603.25 if (ticker, day) == ("SPY", "2026-12-21") else None
    opened(engine, now)
    now[0] = datetime(2026, 12, 21, 16, 1, tzinfo=ET)
    engine.tick({}, {})                      # 收盘后 1 分钟：等最后一根 K 线
    assert engine.state()["positions"]
    now[0] = datetime(2026, 12, 21, 16, 2, tzinfo=ET)
    engine.tick({}, {})                      # 全天无实时报价 → 按收盘内在价值结算
    h = engine.state()["history"][0]
    assert (h["exit_reason"], h["exit_quote_source"], h["exit_price"]) == ("expired", "intrinsic", pytest.approx(3.25))
    assert h["pnl_usd"] == pytest.approx(250)
    now[0] = datetime(2026, 12, 22, 10, 0, tzinfo=ET)  # 唯一索引不再被占：次日能开新仓
    t = engine.test_order(snap(now, row(bid=1.8, ask=2.2, expiry="2026-12-22")), "CALL",
                          live(now, 1.8, 2.2, symbol="2026-12-22:CALL:600"))
    assert t["symbol"] == "2026-12-22:CALL:600"


def test_expiry_settlement_falls_back_to_last_mark_and_otm_put(setup):
    engine, now = setup
    t = engine.test_order(snap(now, row(bid=1.8, ask=2.2, right="PUT", delta=-.3)), "PUT",
                          live(now, 1.8, 2.2, symbol="2026-12-21:PUT:600"))
    now[0] += timedelta(seconds=5)
    engine.tick({}, {}, live(now, 2.3, 2.5, symbol="2026-12-21:PUT:600"))
    now[0] = datetime(2026, 12, 23, 9, 0, tzinfo=ET)  # 机器停了两天：到期早已过去
    engine.tick({}, {})                               # 无拉取器、无收盘价 → 最后盯市价
    h = engine.state()["history"][0]
    assert (h["id"], h["exit_reason"], h["exit_quote_source"], h["exit_price"]) == (t["id"], "expired", "mark", pytest.approx(2.4))
    from app.paper_trader.engine import intrinsic
    assert intrinsic("PUT", 600, 603) == 0 and intrinsic("PUT", 600, 590) == 10 and intrinsic("CALL", 600, 590) == 0


def test_settlement_spot_requires_bar_near_close():
    from types import SimpleNamespace
    from app.paper_trader.quotes import settlement_spot
    from app.timeutil import wall
    close = wall(datetime(2026, 12, 21, 16, 0, tzinfo=ET))
    full = [{"time": close - 60 * i, "close": 600 + i} for i in range(1, 30)][::-1] + [{"time": close + 60, "close": 1}]
    spot = settlement_spot(SimpleNamespace(bars=lambda t, d: full))
    assert spot("SPY", "2026-12-21") == 601                         # 15:59 那根，不取盘后
    cut = settlement_spot(SimpleNamespace(bars=lambda t, d: [b for b in full if b["time"] < close - 900]))
    assert cut("SPY", "2026-12-21") is None                         # 尾部缺 15 分钟 → 不当收盘价


def test_forced_close_waits_for_live_quote_half_day(setup):
    engine, now = setup
    now[0] = datetime(2026, 11, 27, 12, 54, tzinfo=ET)
    sym = "2026-11-27:CALL:600"
    engine.test_order(snap(now, row(bid=1.8, ask=2.2, expiry="2026-11-27")), "CALL", live(now, 1.8, 2.2, symbol=sym))
    now[0] += timedelta(minutes=1)
    engine.tick({}, {})                                       # 到强平点但没有实时报价：不按旧价平
    assert engine.state()["positions"]
    engine.tick({}, {}, live(now, 2, 2, symbol=sym, age=3))
    h = engine.state()["history"][0]
    assert h["exit_reason"] == "eod" and h["exit_quote_at"] == now[0].timestamp() - 3
    with pytest.raises(Rejected, match="强平"):
        engine.test_order(snap(now, row(bid=1.8, ask=2.2, expiry="2026-11-27")), "CALL", live(now, 1.8, 2.2, symbol=sym))


def test_trailing_stop_and_auto_distinct_event_receipts(setup):
    engine, now = setup
    engine.configure(Strategy(trail_pct=10, tp_pct=25, cooldown_s=0), enabled=True)
    now[0] += timedelta(minutes=1)
    event = {"ts": int(now[0].timestamp()), "signal": "bull", "payload": {"direction": "up"}}
    engine.tick(snap(now, row(bid=1.9, ask=2.1)), {"SPY": [event]}, live(now, 1.9, 2.1))
    assert len(engine.state()["positions"]) == 1
    for px in (2.5, 3, 2.7):
        now[0] += timedelta(seconds=1)
        engine.tick(snap(now, row(bid=1.9, ask=2.1)), {"SPY": [event]}, live(now, px, px))
    state = engine.state()
    assert not state["positions"] and len(state["history"]) == 1  # 同一信号帧不重复开仓
    assert state["history"][0]["exit_reason"] == "tp2"
    assert state["history"][0]["pnl_usd"] == pytest.approx(50 + 70)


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
    engine.tick(trade_snap, {"SPY": [{**ev, "ts": int(now[0].timestamp()) - 130, "confirmed_ts": int(now[0].timestamp()) - 10}]},
                live(now, 1.8, 2.2))
    st = engine.state()
    assert st["positions"][0]["source"] == "flow_marker" and st["positions"][0]["signal"] == "FLOW_TURN_UP"
    now[0] += timedelta(seconds=5)
    engine.tick({}, {}, live(now, 2.9, 3.1))  # TP1
    now[0] += timedelta(seconds=5)
    engine.tick({}, {}, live(now, 1.9, 1.9))  # TP2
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
    engine.tick(snap(now, row(99, bid=1.8, ask=2.2)), {"SPY": [_flow_event(now, name="FLOW_EXTREME_UP", lag=10)]},
                live(now, 1.8, 2.2))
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
        assert c.execute("SELECT side, count(*) FROM fills GROUP BY side ORDER BY side").fetchall() == [("close", 2), ("open", 2)]
    Store(p).initialize(Strategy().model_dump_json())  # 再次初始化不重复补
    with sqlite3.connect(p) as c:
        assert c.execute("SELECT count(*) FROM fills").fetchone()[0] == 4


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
