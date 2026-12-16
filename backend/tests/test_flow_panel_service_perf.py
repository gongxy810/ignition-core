"""对冲流面板服务：历史日缓存（避免每次 view 都 DISTINCT 扫 flow_live）+ view TTL 缓存。全程 fake，无真实库 / 网络。"""
from datetime import datetime
from types import SimpleNamespace

from app.services.flow_panel_service import FlowPanelService
from app.timeutil import ET


def _svc(calls):
    s = SimpleNamespace(WARM_TICKERS=["SPX"], FLOW_PANEL_PUSH_S=1.0, data_root=None)
    replay = SimpleNamespace(active=lambda: False, day=None, data={},
                             _candidates=lambda: calls.append(1) or ["2026-12-10", "2026-12-11"])
    now = datetime(2026, 12, 14, 11, 0, tzinfo=ET)
    return FlowPanelService(s, SimpleNamespace(_subs=[]), None, replay, None, ["SPX"], now_fn=lambda: now), now


def test_history_days_cached():
    calls: list = []
    svc, _ = _svc(calls)
    a = svc._history_days()
    b = svc._history_days()
    assert a == b and len(calls) == 1


def test_view_ttl_cache_and_live_columns_outside_lock():
    calls: list = []
    svc, now = _svc(calls)
    svc.on_reset("2026-12-14")
    svc.view_ttl = 60
    r1 = svc.view("SPX")
    r2 = svc.view("SPX")
    assert r1 is r2 and r1["status"] == "waiting"
    svc.view_ttl = 0
    assert svc.view("SPX") is not r1


def test_heatmap_bridge_interpolates_and_carries_forward():
    import numpy as np
    from app.services.heatmap_service import BRIDGED, HeatmapService
    out = np.full((2, 3, 4, 20), np.nan)
    base = np.full((4, 20), np.nan)
    src = np.zeros(20, dtype=np.int8)
    out[..., 2], out[..., 6] = 0.0, 4.0
    base[:, 2], base[:, 6] = 0.0, 4.0
    have = np.array([2, 6])
    HeatmapService._bridge(out, base, src, have, 9)
    assert list(src[3:6]) == [BRIDGED] * 3 and out[0, 0, 0, 4] == 2.0 and base[0, 4] == 2.0   # 内部缺口线性插值
    assert list(src[7:10]) == [BRIDGED] * 3 and out[0, 0, 0, 9] == 4.0                       # 末尾沿用
    assert src[10] == 0 and np.isnan(out[0, 0, 0, 10])                                        # 前瞻区不动
    far = np.full((1, 1, 1, 200), np.nan)
    s2 = np.zeros(200, dtype=np.int8)
    far[..., 0], far[..., 150] = 1.0, 2.0
    HeatmapService._bridge(far, np.full((1, 200), np.nan), s2, np.array([0, 150]), 150)
    assert s2[10] == 0                                                                        # > 60 分钟缺口如实留空


def test_chain_refresh_times_out_and_supervisor_survives():
    import asyncio
    import threading
    import time as _t
    from app.services.chain_service import ChainService
    s = SimpleNamespace(TICKERS=["SPY"], CHAIN_INTERVAL_S=0.05, has_option_chain=lambda t: True)
    block = threading.Event()
    svc = ChainService(s, SimpleNamespace(publish=lambda *a: None), None, fetch=lambda t: (block.wait(5), (1.0, []))[1])
    svc.fetch_timeout_s = 0.2

    async def go():
        t0 = _t.monotonic()
        try:
            await svc.refresh("SPY")
        except TimeoutError:
            pass
        else:
            raise AssertionError("应超时")
        assert _t.monotonic() - t0 < 2 and svc.timeouts == 1
        block.set()

        calls = {"n": 0}

        async def boom():
            calls["n"] += 1
            if calls["n"] == 1:
                raise ValueError("x")
            svc._stop.set()
        svc._run = boom
        await asyncio.wait_for(svc.run(), 10)
        assert svc.restarts == 1 and calls["n"] == 2
    asyncio.run(go())


def test_call_with_timeout():
    import time as _t
    import pytest
    from app.providers.opend_limit import call_with_timeout
    assert call_with_timeout(lambda: 7, 1) == 7
    with pytest.raises(TimeoutError):
        call_with_timeout(lambda: _t.sleep(2), 0.1)
