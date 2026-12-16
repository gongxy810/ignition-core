from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np

from app.engine.exposures import Chain
from app.services.option_quote_fallback import OptionQuoteFallback
from app.timeutil import ET

NOW = datetime(2026, 12, 10, 11, tzinfo=ET)


def fallback():
    hub = SimpleNamespace(latest=lambda topic: {"quote": {"last_price": 700}})
    return OptionQuoteFallback(SimpleNamespace(hub=hub, now_fn=lambda: NOW,
        tickers=["SPX", "SPY", "QQQ"], watched=lambda: ["SPY"], in_session=lambda t, n: True))


def row(k=700, age=0):
    return dict(contract_symbol=f"O:SPY261210C{k*1000:08d}", bid_usd=1, ask_usd=1.1,
                quoted_at=(NOW - timedelta(seconds=age)).isoformat())


def test_targets_and_session():
    f = fallback()
    symbols = f.targets()
    assert [s[:3] for s in symbols[:6]] == ["SPX", "SPX", "SPY", "SPY", "QQQ", "QQQ"]
    assert len(set(symbols)) == len(symbols) == 196
    assert "SPXW261210P00700000" in symbols
    f.service.in_session = lambda t, n: False
    assert f.targets() == []


def test_only_today_valid_quotes_no_synthetic_positions():
    f, frames = fallback(), {}
    f.offer([row(), row(701, 31), row(702, -3), dict(row(703), bid_usd=2),
             dict(row(704), contract_symbol="SPY261211C00704000")])
    f.merge(frames)
    ch = frames["SPY"][0]
    assert ch.strike.tolist() == [700]
    assert np.isnan(ch.oi).all() and np.isnan(ch.volume).all() and ch.bid_sz is None
    assert f.used == 1


def test_primary_precedence_and_expiry(monkeypatch):
    f = fallback()
    clock = [100.]
    monkeypatch.setattr("app.services.option_quote_fallback.time", SimpleNamespace(monotonic=lambda: clock[0]))
    ch = Chain(np.array([700, 701]), np.ones(2, bool), [NOW.date()]*2, np.ones(2),
               np.array([42, 100]), np.ones(2), np.array([3., 0.]), np.array([3.1, 0.]))
    primary = ch, 700, NOW, "moomoo"
    f.offer([row(), row(701, 29)])
    frames = {"SPY": primary}
    f.merge(frames)
    assert "SPY261210C00700000" not in f.targets()
    assert "SPY261210C00701000" in f.targets()
    merged = frames["SPY"][0]
    assert merged.bid.tolist() == [3., 1.] and merged.oi[0] == 42 and np.isnan(merged.oi[1])
    clock[0] += 2
    frames["SPY"] = primary
    f.merge(frames)
    assert frames["SPY"] is primary


def test_delayed_packets_do_not_overwrite_newer_price():
    f, frames = fallback(), {}
    f.offer([row()])
    f.offer([dict(row(age=10), bid_usd=.5)])
    assert len(f.inbox) == 1
    f.merge(frames)
    assert frames["SPY"][0].bid.tolist() == [1]
