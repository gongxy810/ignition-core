"""回放预览写入 / 一键清理：只动 signal_triggers 里带 replay_preview 标记的行（临时库，不碰真实 data/）。"""
import importlib.util
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

from app.engine.sweep_proxy import sweep_proxy_fills
from app.services.analytics_service import DDL, AnalyticsService

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load():
    sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("replay_preview_to_board", SCRIPTS / "replay_preview_to_board.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_clean_preview_deletes_only_marked_rows(tmp_path, capsys):
    m = _load()
    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    for d in DDL:
        con.execute(d)
    ins = "INSERT INTO signal_triggers(ticker,day,ts,uid,module,detector,signal,direction,key_label,key_value,price,payload) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)"
    con.execute(ins, ("SPY", "2026-12-15", 1, "replay_preview:5.1_gamma_squeeze:10", "5.1", "5.1_gamma_squeeze", "S", "up", "", 1.0, 1.0, "{}"))
    con.execute(ins, ("SPY", "2026-12-15", 2, "", "5.1", "5.1_gamma_squeeze", "REAL", "up", "", 1.0, 1.0, "{}"))
    con.execute("INSERT INTO tod_bucket VALUES('SPY','2026-12-15','m',1,1.0)")
    con.commit(); con.close()
    m.clean("http://127.0.0.1:1", db)                       # 服务地址不通 → 只提示，不报错
    con = sqlite3.connect(db)
    assert con.execute("SELECT signal FROM signal_triggers").fetchall() == [("REAL",)]
    assert con.execute("SELECT COUNT(*) FROM tod_bucket").fetchone()[0] == 1
    assert "已删除 1 条" in capsys.readouterr().out


def test_reload_triggers_picks_up_rows_written_by_another_process(tmp_path):
    from app.db.sqlite_store import SqliteStore
    store = SqliteStore(tmp_path / "t.sqlite").start()
    try:
        store.submit(lambda c: [c.execute(x) for x in DDL]).result(5)
        svc = AnalyticsService.__new__(AnalyticsService)
        from datetime import datetime
        from app.timeutil import ET
        svc.s, svc.store, svc.events, svc.triggers, svc._trig_day, svc.errors = SimpleNamespace(TICKERS=["SPY"]), store, {}, {}, {}, {}
        svc.now_fn = lambda: datetime(2026, 12, 15, 21, 0, tzinfo=ET)
        svc.reload_triggers()
        assert svc.triggers["SPY"] == []
        store.submit(lambda c: c.execute("INSERT INTO signal_triggers(ticker,day,ts,uid,module,detector,signal,direction,key_label,key_value,price,payload)"
                                         " VALUES('SPY','2026-12-15',100,'replay_preview:x','5.1','5.1_gamma_squeeze','S','up','Z',2.5,690,'{\"replay_preview\": true}')")).result(5)
        out = svc.reload_triggers()
        assert out["counts"] == {"SPY": 1} and svc.triggers["SPY"][0]["payload"]["replay_preview"] is True
        store.submit(lambda c: c.execute("DELETE FROM signal_triggers WHERE uid LIKE 'replay_preview:%'")).result(5)
        assert svc.reload_triggers()["counts"] == {"SPY": 0}
    finally:
        store.close()


def test_sweep_proxy_fills_derive_what_flow_has():
    row = {"contract_symbol": "SPY261218C00700000", "aggregate_id": "a1", "occurred_at": "2026-12-15T16:00:00Z", "side": "at_ask",
           "right": "C", "contracts": 500, "premium_usd": 250000, "nbbo_bid_usd": 1.0, "nbbo_ask_usd": 1.2, "avg_fill_usd": 1.2,
           "min_iv_pct": 0.2, "min_strike_usd": 700, "min_dte": 3, "underlying_price_usd": 697, "open_interest": 100, "session_volume": 600}
    fills, lack = sweep_proxy_fills([row, {**row, "aggregate_id": "a2", "side": "at_mid"}])
    assert len(fills) == 1 and lack and fills[0]["d_full"] == 1 and 0 < fills[0]["delta"] < 1
    assert fills[0]["prior_vol"] == 100 and abs(fills[0]["richness"] - 0.1) < 1e-9 and fills[0]["exchange"] is None
    spx, _ = sweep_proxy_fills([{**row, "underlying_price_usd": None}], lambda ts: 6900.0)   # SPX 行无标的价 → 由调用方提供
    assert spx[0]["delta"] is not None
