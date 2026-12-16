"""SPX dealer-gex 调度（module3-5 §0 U4）：仅 SPX、仅盘中、300 s 间隔、独立配额桶；链/合约/Greeks 路径仍拒绝。
全部走 httpx.MockTransport（本机内存），0 真实 units。"""
from __future__ import annotations

from datetime import datetime

import httpx
import pytest

from app.bus import Hub
from app.services.dealer_gex_service import DealerGexService, in_session, in_warmup
from app.sources.nightwatch import BudgetExhausted, ForbiddenEndpoint, NightwatchClient
from app.timeutil import ET
from tests.test_signals import DGEX

IN = datetime(2026, 12, 10, 11, 0, tzinfo=ET)
PRE = datetime(2026, 12, 10, 9, 29, tzinfo=ET)
EARLY = datetime(2026, 12, 10, 8, 29, tzinfo=ET)
AFTER = datetime(2026, 12, 10, 16, 0, tzinfo=ET)
SAT = datetime(2026, 12, 12, 11, 0, tzinfo=ET)


def _mk(settings, now, **upd):
    calls = []

    def handler(req: httpx.Request):
        calls.append(req.url.path)
        return httpx.Response(200, json=DGEX)

    s = settings.model_copy(update={"NIGHTWATCH_ENABLED": True, "DEALER_GEX_API_KEY": "k", "DEALER_GEX_TICKERS": "SPX",
                                    "DEALER_GEX_INTERVAL_S": 300, **upd})
    client = NightwatchClient(s, transport=httpx.MockTransport(handler), now_fn=lambda: now)
    svc = DealerGexService(s, Hub(), client, now_fn=lambda: now)
    return svc, client, calls


def test_session_gate():
    assert in_warmup(PRE) and not in_warmup(EARLY) and not in_warmup(IN) and not in_warmup(SAT)
    assert in_session(IN) and not in_session(PRE) and not in_session(AFTER) and not in_session(SAT)


async def test_schedule_only_spx_in_session_every_300s(settings):
    svc, client, calls = _mk(settings, IN)
    await svc.tick(0.0)
    await svc.tick(10.0)     # 间隔未到
    await svc.tick(299.0)
    assert calls == ["/v1/derived/dealer-gex/SPX/live"]  # 基址 /v1 由 httpx 拼接
    await svc.tick(300.0)
    assert len(calls) == 2 and client.units_by_bucket == {"dealer_gex": 2}
    lv = svc.levels("SPX")
    assert lv["labels"]["MAG"]["value"] == 7300 and lv["labels"]["CW"]["value"] == 7310
    assert svc.hub.latest("levels:SPX")["levels"]["source"] == "nightwatch_dealer_gex"
    await client.aclose()


@pytest.mark.parametrize("now", [EARLY, AFTER, SAT])
async def test_no_request_outside_session(settings, now):
    svc, client, calls = _mk(settings, now)
    for t in range(0, 3000, 300):
        await svc.tick(float(t))
    assert calls == [] and client.units_used == 0
    await client.aclose()


async def test_premarket_warmup_once_per_day(settings):
    """08:30–09:30 ET：每标的当日只预热 1 次，不循环；09:30 后恢复正常频率。"""
    now = {"t": PRE}
    svc, client, calls = _mk(settings, PRE)
    svc.now_fn = client.now = lambda: now["t"]
    for t in range(0, 3000, 300):
        await svc.tick(float(t))
    assert calls == ["/v1/derived/dealer-gex/SPX/live"] and svc.levels("SPX")["status"] == "ok"
    now["t"] = IN
    await svc.tick(5000.0)
    assert len(calls) == 2
    await client.aclose()


async def test_daily_cap_and_disabled(settings):
    svc, client, calls = _mk(settings, IN, DEALER_GEX_MAX_UNITS_DAY=1)
    await svc.tick(0.0)
    await svc.tick(300.0)
    assert len(calls) == 1 and "上限" in svc.last_error["SPX"]
    with pytest.raises(BudgetExhausted):
        await client.get("/derived/dealer-gex/SPX/live", bucket="dealer_gex")
    await client.aclose()
    svc2, client2, calls2 = _mk(settings, IN, DEALER_GEX_TICKERS="")  # 未配置 → 不请求
    await svc2.tick(0.0)
    assert calls2 == []
    await client2.aclose()


async def test_chain_paths_still_forbidden(settings):
    _, client, calls = _mk(settings, IN, DEALER_GEX_MAX_UNITS_DAY=100)
    for p in ("/options/SPX/chain", "/option-chain/SPX", "/contracts/SPX", "/greeks/SPX", "/option-quotes/SPX",
              "/expirations/SPX", "/stocks/bars/SPX"):
        with pytest.raises(ForbiddenEndpoint):
            await client.get(p, bucket="dealer_gex")
    assert calls == [] and client.units_used == 0
    await client.aclose()


async def test_core_three_every_60s_shared_bucket(settings):
    """12/11：核心三标的 SPX/SPY/QQQ 每 60 s；与扫描器共用 dealer_gex 桶，上限 min(两项配置)。"""
    svc, client, calls = _mk(settings, IN, DEALER_GEX_TICKERS="SPX,SPY,QQQ", DEALER_GEX_INTERVAL_S=60,
                             TICKERS=["SPX", "SPY", "QQQ"], SCANNER_PAID_GEX=True, SCANNER_GEX_DAILY_QUOTA=5)
    await svc.tick(0.0)
    await svc.tick(59.0)
    assert len(calls) == 3
    await svc.tick(60.0)                                         # 第 4、5 次成功，第 6 次超配额
    assert len(calls) == 5 and client.cap("dealer_gex") == 5
    assert svc.levels("SPY")["status"] == "ok"
    await client.aclose()
