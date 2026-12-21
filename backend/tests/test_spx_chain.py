"""SPX 数据源解耦：现价走夜航社 index-price（hub quote:SPX），期权链走 OpenD（候选代码探测）。假 SDK，0 units。"""
from __future__ import annotations

import types
from datetime import date

import pandas as pd

from app.bus import Hub
from app.services.chain_service import ChainService
from tests.test_server_stage2 import fake_chain_rows


class Ctx:
    def __init__(self, good: str):
        self.good, self.calls = good, []

    def get_option_expiration_date(self, code):
        self.calls.append(("exp", code))
        return (0, pd.DataFrame({"strike_time": ["2026-12-18"]})) if code == self.good else (-1, "unknown stock")

    def get_option_chain(self, code, start, end):
        self.calls.append(("chain", code))
        return 0, pd.DataFrame({"code": [f"OPT{i}" for i in range(34)]})

    def get_market_snapshot(self, codes):
        self.calls.append(("snap", tuple(codes)))
        assert "US..SPX" not in codes or len(codes) > 1, "不应向 OpenD 请求 SPX 现价快照"
        _, rows = fake_chain_rows(spot=7000.0)
        return 0, pd.DataFrame(rows[: len(codes)])


def _svc(settings, good):
    hub = Hub()
    hub.publish("quote:SPX", {"type": "quote", "ticker": "SPX", "quote": {"last_price": 7012.5}})
    ctx = Ctx(good)
    mm = types.SimpleNamespace(ctx=ctx, sdk=types.SimpleNamespace(RET_OK=0))
    s = settings.model_copy(update={"MOOMOO_OPTION_CODE_MAP": "SPX:US..SPX|US.SPX"})
    return ChainService(s, hub, mm), ctx, s


def test_option_code_candidates(settings):
    s = settings.model_copy(update={"MOOMOO_OPTION_CODE_MAP": "SPX:US..SPX|US.SPX"})
    assert s.option_code_candidates("SPX") == ["US..SPX", "US.SPX"] and s.has_option_chain("SPX")
    assert s.moomoo_code("SPX") is None                                     # 现价仍不走 OpenD
    assert s.option_code_candidates("SPY") == ["US.SPY"]
    assert not settings.model_copy(update={"MOOMOO_OPTION_CODE_MAP": "SPX:-"}).has_option_chain("SPX")


def test_spx_chain_from_opend_spot_from_index(settings, monkeypatch):
    monkeypatch.setattr("app.services.chain_service.chain_date", lambda _: date(2026, 12, 18))
    svc, ctx, _ = _svc(settings, "US.SPX")
    spot, rows = svc._fetch_moomoo("SPX")
    assert spot == 7012.5 and len(rows) == 34
    assert svc.option_code["SPX"] == "US.SPX"
    assert [c for c in ctx.calls if c[0] == "exp"] == [("exp", "US..SPX"), ("exp", "US.SPX")]
    ctx.calls.clear()
    svc._fetch_moomoo("SPX")                                                # 命中缓存：先试已知代码
    assert [c for c in ctx.calls if c[0] == "exp"] == [("exp", "US.SPX")]
    assert svc.levels("SPX")["status"] == "pending"                         # 不再 no_source
