"""Module 5 integration with cached feeds only."""
import sqlite3
from datetime import timedelta
from types import SimpleNamespace

import numpy as np
import pytest

from app.engine import baseline as bl, signal_inputs as si
from app.engine.exposures import METRICS
from app.services.analytics_service import DDL
from tests.test_module5 import DAY, FRI, service, minute, fill, put_snapshot


def block(gex):
    a = np.zeros((len(METRICS), 2))
    for k, values in (("gex_usd_1pct", gex), ("chex_15m_usd", [8, 12]), ("vex_usd", [-7, -8])):
        a[METRICS.index(k)] = values
    return dict(status="ok", strikes=np.array([99, 100]), data={"naive:oi": a})


def test_spx_field_merge_and_pin(tmp_path):
    now = FRI.replace(hour=15)
    a = service(tmp_path, now)
    a.s.dealer_gex_tickers = lambda: ["SPX"]
    a.dealer = SimpleNamespace(levels=lambda t: dict(status="ok", totals={"gex_usd_1pct": 0}, call_wall=102))
    a.chain = SimpleNamespace(levels=lambda t: dict(status="ok", put_wall=98, totals=None))
    a.structure = SimpleNamespace(view=lambda t: dict(status="ok", volatility_trigger={"value": 97},
                                  call_wall_0dte=101, max_pain={"nearest": {"value": 100}}))
    ch = SimpleNamespace(strike=[99, 100], expiry=[now.date()]*2, oi=[10, 100])
    frame = dict(day=DAY, spot=100, inputs={"clean": ch}, scopes={"all": block([1, 2]), "0dte": block([-2, 5])})
    a.expo = SimpleNamespace(latest_frame=lambda t: frame)
    a.minute["SPX"] = minute()
    a._iv_hist["SPX"] = [dict(ts=now.timestamp(), atm_0dte=.2, atm_ref=None)]
    r = a._signal_work("SPX")
    i = r["inputs"]
    assert i["total_net_gex"] == 0 and i["vol_trigger"] == 97
    assert i["call_wall"] == 102 and i["put_wall"] == 98
    assert i["chex_15m_usd"] == 20 and i["vex_1vol_usd"] == -15
    assert i["k_pin"] == 100 and i["pin_score"] >= 70
    assert r["detectors"]["5.3_charm_pin"]["signal"]["aligned_with_max_pain"]


def test_grid_scope_and_freshness():
    raw = dict(strike=[99, 100], gex_usd_1pct=[1, -3], session_date=DAY)
    def levels(vendor, local=None):
        return si.merge_levels(FRI.date(), None, None, None, None, vendor, local)
    assert levels(raw)["totals"]["gex_usd_1pct"] == -2
    for bad in (dict(raw, partial=True), dict(raw, session_date="2026-12-10"),
                dict(raw, strike=[100]), dict(raw, gex_usd_1pct=[1, np.nan])):
        assert not levels(bad)["by_strike"]
    assert levels(None, raw)["by_strike"]["strike"] == [99, 100]
    assert levels(None, raw)["totals"]["gex_usd_1pct"] is None


def test_cold_start_tod():
    r = bl.tod_z(-7, [-3], log_transform=False)
    assert r["samples"] == 1 and r["need"] == 20 and r["raw_median"] == -3
    assert r["status"] == "insufficient_sample" and r["z"] is None
    assert bl.tod_z("bad", [1]*20, log_transform=True)["status"] == "unavailable"


def test_iv_restart_and_cadence(tmp_path):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    for stmt in DDL:
        db.execute(stmt)
    store = SimpleNamespace(submit_sql=db.execute, query=db.execute)
    a = service(tmp_path, FRI)
    a.store = store
    for minutes, val in [(30, .21), (15, .20), (0, .18)]:
        at = FRI - timedelta(minutes=minutes)
        surf = dict(status="ok", day=DAY, at=at.isoformat(),
                    slices=[dict(expiry=DAY, skew=dict(atm_iv=val))],
                    term={"tenors": {"30d": {"atm_iv": val}}})
        a.hub.latest = lambda k: {"surface": surf}
        a._refresh_iv("SPY", at)
        a._refresh_iv("SPY", at)
    assert len(a._iv_hist["SPY"]) == 3
    later = FRI + timedelta(seconds=299)
    b = service(tmp_path, later)
    b.store = store
    b.minute["SPY"] = minute()
    r = b._signal_work("SPY")["detectors"]
    assert r["5.4_vanna_crush"]["iv_15m_diff_pts"] == -2.0
    assert r["5.3_charm_pin"]["iv_30m_diff"] == pytest.approx(-.03)
    assert si.iv_pair(b._iv_hist["SPY"], FRI + timedelta(minutes=10), "atm_ref", 900, 360)[0] is None
    db.close()


@pytest.mark.parametrize("bad", [{"ts_ms": "123"}, fill(0, condition="S", richness=None),
                                  fill(0, condition="S", oi_t1="bad"), fill(0, exchange=None)])
def test_partial_feeds_do_not_break_other_detectors(tmp_path, bad):
    a = service(tmp_path, FRI)
    a.minute["SPY"] = minute()
    a.flow = SimpleNamespace(snapshot=lambda t: {"series": [{"time": int(FRI.replace(hour=6).timestamp())}]})
    put_snapshot(tmp_path, FRI, sweep_fills=[bad], occ={"trade_day": "2026-12-10", "oi_by_contract": []})
    r = a._signal_work("SPY")
    assert len(r["detectors"]) == 5 and r["detectors"]["5.4_whale_sweep"]["status"] == "unavailable"
    assert not r["new_events"]



def test_pending_oi_restored_without_occ(tmp_path):
    from tests.test_module5 import MON
    a = service(tmp_path, FRI)
    path, _ = a._ledger("SPY", DAY)
    pending = dict(contract="A", cluster_id="x", size=200, oi_t1=100, oi_status="PENDING")
    a._save_ledger(path, {"x": pending})
    b = service(tmp_path, MON)
    r = b._signal_work("SPY")
    assert r["oi_checks"] == [pending] and not r.get("new_events")


def test_iv_sources_and_tenors_not_spliced():
    pt = dict(ts=FRI.timestamp(), atm_ref=.2, atm_ref_label="30d", source="chain")
    for change in ({"source": "volsurf"}, {"atm_ref_label": "nearest:2026-12-18"}):
        prior = {**pt, **change, "ts": pt["ts"] - 900}
        assert si.iv_pair([prior, pt], FRI, "atm_ref", 900, 360) == (.2, None, "30d")
