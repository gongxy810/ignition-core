"""SPX 补洞脚本：缺口扫描、接口行转换、只补不覆盖。全部在临时库上，不发请求（0 units）。"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location("bf", Path(__file__).resolve().parents[1] / "scripts" / "backfill_spx_klines.py")
bf = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bf)

DAY = "2026-12-10"


def _db(tmp_path, minutes):
    p = tmp_path / "chart-prices.sqlite"
    with sqlite3.connect(p) as db:
        db.execute("CREATE TABLE prices(symbol TEXT, day TEXT, ts INTEGER, payload TEXT, PRIMARY KEY(symbol,ts))")
        db.executemany("INSERT INTO prices VALUES (?,?,?,?)",
                       [("SPX", DAY, t, json.dumps({"time": t, "close": 1.0, "src": "orig"})) for t in minutes])
    return p


def test_session_minutes_full_and_half_day():
    assert len(bf.session_minutes(DAY)) == 390
    assert len(bf.session_minutes("2026-11-27")) == 210
    assert bf.session_minutes("2026-12-12") == []  # 周六


def test_scan_counts_gaps(tmp_path):
    want = bf.session_minutes(DAY)
    p = _db(tmp_path, want[:100] + want[110:])
    r = bf.scan(p, days=[DAY])[0]
    assert (r["expected"], r["missing"]) == (390, 10)
    assert r["missing_ranges"] == ["11:11–11:20"]


async def test_yahoo_session_and_invalid_prices():
    import httpx
    def handler(req):
        assert req.url.path.endswith("/^GSPC")
        times = [int(datetime.fromisoformat(DAY + "T" + hm + "Z").timestamp())
                 for hm in ["14:30", "21:00", "15:00"]]
        quote = dict(open=[7000, 1, 5], high=[7001, 1, 4], low=[6999, 1, 3], close=[7000.5, 1, 5])
        chart = dict(timestamp=times, indicators=dict(quote=[quote]))
        return httpx.Response(200, json={"chart": {"result": [chart]}})
    rows = await bf.fetch_yahoo(DAY, set(bf.session_minutes(DAY)), datetime(2026, 12, 11, tzinfo=timezone.utc),
                                httpx.MockTransport(handler))
    assert len(rows) == 1
    assert rows[0]["time"] % 86400 == 9 * 3600 + 31 * 60 and rows[0]["volume"] is None


def test_write_missing_never_overwrites(tmp_path):
    want = bf.session_minutes(DAY)
    p = _db(tmp_path, want[:2])
    rows = [{"time": t, "open": 2, "high": 2, "low": 2, "close": 2, "volume": None} for t in want[:4]]
    assert bf.write_missing(p, DAY, rows) == 2
    with sqlite3.connect(p) as db:
        kept = json.loads(db.execute("SELECT payload FROM prices WHERE ts=?", (want[0],)).fetchone()[0])
    assert kept["src"] == "orig"


def test_option_chain_paths_are_refused():
    from app.sources.nightwatch import ForbiddenEndpoint, NightwatchClient
    with pytest.raises(ForbiddenEndpoint):
        NightwatchClient.check_path("/stocks/bars/SPX")
    with pytest.raises(ForbiddenEndpoint):
        NightwatchClient.check_path("/options/chain/SPX")
