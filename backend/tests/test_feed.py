"""P1 采集健康测试：p1-feed-health.md 公式转写表（等效超时逐值）、退避、日历门控、租约、断连码处理（本机回环 WS）。"""
from __future__ import annotations

import asyncio
import contextlib
import json
import random
from contextlib import asynccontextmanager
from datetime import datetime

import pytest
import websockets

from app.feed.health import (D_BASE, D_CAP, PHI_STALE, PHI_SUSPECT, HawkesPhiWatchdog, LeaderLease,
                             decorrelated_backoff, mu_cal, session_of, timeout_for)
from app.feed.supervisor import UpstreamSupervisor
from app.sources.nightwatch_stream import NightwatchStreams
from app.sources.router import SourceState
from app.timeutil import ET


@pytest.mark.parametrize("mu,suspect,stale", [(0.08, 115.129, 172.694), (0.03, 307.011, 460.517),
                                              (0.01, 921.034, 1381.551)])
def test_equivalent_timeouts_match_p1_table(mu, suspect, stale):
    assert timeout_for(PHI_SUSPECT, mu, 0.0) == pytest.approx(suspect, abs=1e-3)
    assert timeout_for(PHI_STALE, mu, 0.0) == pytest.approx(stale, abs=1e-3)


def test_hawkes_recursion_and_suspend():
    w = HawkesPhiWatchdog(0.02)
    w.on_event(100.0)
    w.on_event(100.2)
    import math
    assert w.r_last == pytest.approx(2 + 2 * math.exp(-5 * 0.2))
    assert w.phi(100.2, 0.02) == 0.0
    assert w.phi(110.0, 0.02) > 0
    w.suspend()
    assert w.last_event_ts is None and w.r_last == 0


def test_mu_calendar():
    at = lambda s: datetime.fromisoformat(s).replace(tzinfo=ET)  # noqa: E731
    assert session_of(at("2026-12-10T10:00")) == "rth"
    assert session_of(at("2026-12-10T05:00")) == "pre"
    assert session_of(at("2026-12-10T20:30")) == "maintenance"
    assert session_of(at("2026-12-11T22:00")) == "closed"      # 周五晚不开
    assert session_of(at("2026-12-13T21:30")) == "overnight"   # 周日 21:00 起
    assert session_of(at("2026-12-25T12:00")) == "closed"
    assert mu_cal(0.02, at("2026-12-10T09:45")) == pytest.approx(0.10)
    assert mu_cal(0.02, at("2026-12-10T15:45")) == pytest.approx(0.06)
    assert mu_cal(0.02, at("2026-12-10T12:00")) == pytest.approx(0.01)
    assert mu_cal(0.05, at("2026-12-10T05:00")) == pytest.approx(0.03)
    assert mu_cal(0.05, at("2026-12-10T23:00")) == pytest.approx(0.01)
    assert mu_cal(0.05, at("2026-12-25T12:00")) == 0.0


def test_backoff_bounds():
    rng, d = random.Random(1), D_BASE
    for _ in range(2000):
        d = decorrelated_backoff(d, rng)
        assert D_BASE <= d <= D_CAP


def test_lease_single_instance(tmp_path):
    a, b = LeaderLease(tmp_path), LeaderLease(tmp_path)
    assert a.acquire() and a.epoch == 1
    assert not b.acquire()
    a.release()
    assert b.acquire() and b.epoch == 2
    b.release()
    with pytest.raises(FileNotFoundError):
        LeaderLease(tmp_path / "missing").acquire()


# ---------------- 本机回环 WS：flow / index 会话 + 断连码 ----------------
class FakeUpstream:
    """脚本化服务端：每次连接按 plan 中的下一项行为执行。"""

    def __init__(self, plan):
        # plan：list（所有连接共用）或 {channel: list}（按频道编排）
        self.plan = plan if isinstance(plan, dict) else {"*": list(plan)}
        self.connections = 0
        self.subs = []
        self.reject: set[str] = set()

    async def handler(self, ws):
        self.connections += 1
        await ws.send(json.dumps({"type": "hello"}))
        sub = json.loads(await ws.recv())
        self.subs.append(sub)
        q = self.plan.get(sub.get("channel")) or self.plan.get("*") or []
        step = q.pop(0) if q else "idle"
        await ws.send(json.dumps({"type": "subscribed", "id": sub.get("id"), "channel": sub.get("channel")}))
        await ws.send(json.dumps({"type": "ping"}))
        while True:  # 同一连接可能还有后续 subscribe（stock-trades）；直到收到 pong
            m = json.loads(await ws.recv())
            if m == {"type": "pong"}:
                break
            assert m.get("type") == "subscribe" and m.get("type") != "ping"   # 客户端绝不主动发 ping
            self.subs.append(m)
            if m.get("channel") in self.reject:
                await ws.send(json.dumps({"type": "subscribe_rejected", "id": m.get("id"), "channel": m.get("channel"),
                                          "reason": "scripted"}))
            else:
                await ws.send(json.dumps({"type": "subscribed", "id": m.get("id"), "channel": m.get("channel")}))
        if sub.get("channel") == "flow":
            await ws.send(json.dumps({"type": "resync", "channel": "flow"}))
            await ws.send(json.dumps({"type": "flow", "rows": [{"aggregate_id": f"r{self.connections}"}]}))
        else:
            await ws.send(json.dumps({"type": "data", "channel": "index-price",
                                      "rows": [{"ticker": "SPX", "index_points": 7000.5, "as_of": "2026-12-10T15:00:01Z"},
                                               {"ticker": "VIX", "index_points": 17.4, "as_of": "2026-12-10T15:00:01Z"}]}))
            await ws.send(json.dumps({"type": "data", "channel": "stock-trades", "rows": [
                {"ticker": "NVDA", "price_usd": 180.5, "size": 10, "reported_at": "2026-12-10T15:00:01Z"},
                {"ticker": "NVDA", "price_usd": 1.0, "size": 5, "condition": 115, "reported_at": "2026-12-10T15:00:02Z"}]}))
        if isinstance(step, int):
            await ws.close(step, "scripted")
            return
        await asyncio.sleep(30)


@pytest.fixture
async def upstream():
    servers = []

    async def make(plan):
        fu = FakeUpstream(plan)
        srv = await websockets.serve(fu.handler, "127.0.0.1", 0, subprotocols=["dataplus-v1"])
        servers.append(srv)
        return fu, f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}"
    yield make
    for s in servers:
        s.close()
        await s.wait_closed()


class _Tok:
    def __init__(self, url):
        self.url, self.cleared = url, 0

    async def get(self):
        return {"token": "t", "flow_url": self.url, "url": self.url}

    def clear(self):
        self.cleared += 1


async def _until(pred, t=5.0):
    for _ in range(int(t / 0.02)):
        if pred():
            return True
        await asyncio.sleep(0.02)
    return False


async def test_streams_flow_and_index_with_1013_resync(settings, tmp_path, upstream):
    fu, url = await upstream({"flow": [1013], "index-price": []})
    s = settings.model_copy(update={"NIGHTWATCH_ENABLED": True, "DEALER_GEX_API_KEY": "k"})
    rows, ticks, resyncs = [], [], []

    async def on_resync():
        resyncs.append(1)

    from websockets.asyncio.client import connect
    ns = NightwatchStreams(s, LeaderLease(tmp_path), on_flow_rows=rows.extend,
                           on_index_tick=lambda t, p, a: ticks.append((t, p)), token=_Tok(url), gate=lambda: True,
                           on_resync=on_resync,
                           connect=lambda u, tok: connect(u, subprotocols=["dataplus-v1", tok]))
    ns.start()
    try:
        ok = await _until(lambda: len(rows) >= 2 and resyncs, 8)  # 1013 → 退避 → 重连 → 订阅成功 → 补缺
        assert ok, (len(rows), resyncs, fu.connections, fu.plan, ns.flow.fsm, ns.flow_state.detail, ns.index.fsm, ns.index_state.detail)
        assert await _until(lambda: ticks, 3)
        assert ticks[0] == ("SPX", 7000.5)
        flow_sub = next(x for x in fu.subs if x["channel"] == "flow")
        assert flow_sub["filter"]["tickers"] == ["SPX", "SPXW", "SPY", "QQQ", "NVDA"]
        idx_sub = next(x for x in fu.subs if x["channel"] == "index-price")
        assert idx_sub["tickers"] == ["SPX", "VIX"]
        assert ("VIX", 17.4) in ticks
        assert {x["channel"] for x in fu.subs} == {"flow", "index-price"}  # 未给 on_stock_trades → 不订阅；永不订 option-quotes
        assert ns.resyncs >= 1                                             # resync 只记状态，不清表
        snap = ns.snapshot()
        assert snap["flow"]["last_close"] == 1013 and snap["flow"]["gaps"]
        assert snap["flow"]["lease"]["held"]
        assert ns.flow_state.status == "connected"
    finally:
        await ns.stop()


def _scripted_sup(url, tmp_path, **kw):
    from websockets.asyncio.client import connect

    @asynccontextmanager
    async def conn():
        async with connect(url, subprotocols=["dataplus-v1", "t"]) as ws:
            yield ws

    async def session(ws, sup):
        await ws.recv()
        await ws.send(json.dumps({"type": "subscribe", "id": "x", "channel": "flow"}))
        while True:
            m = json.loads(await ws.recv())
            if m["type"] == "ping":
                await ws.send('{"type":"pong"}')
            elif m["type"] == "subscribed":
                await sup.resynced()

    st = SourceState("t", True)
    lease = LeaderLease(tmp_path)
    return UpstreamSupervisor("t", st, lease, conn, session, **kw), st, lease


async def _run_until(sup, pred, t=8):
    task = asyncio.create_task(sup.run())
    try:
        return await _until(pred, t)
    finally:
        sup.stop()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(task, 5)
        sup.lease.release()


async def test_4409_alerts_and_stops_blind_reconnect(tmp_path, upstream):
    fu, url = await upstream([4409, 4409, 4409])
    sup, st, _ = _scripted_sup(url, tmp_path)
    assert await _run_until(sup, lambda: sup.fsm == "CONFLICT_4409")
    assert fu.connections == 1 and st.status == "error" and sup.alerts[-1]["code"] == 4409


async def test_4001_refreshes_token_and_reconnects(tmp_path, upstream):
    fu, url = await upstream([4001])
    cleared = []
    sup, st, _ = _scripted_sup(url, tmp_path, on_auth_expired=lambda: cleared.append(1))
    assert await _run_until(sup, lambda: fu.connections >= 2 and st.status == "connected")
    assert cleared == [1]


async def test_4009_waits_until_next_day(tmp_path, upstream):
    fu, url = await upstream([4009])
    sup, st, _ = _scripted_sup(url, tmp_path, daily_cap_code=4009, until_next_day=lambda: 3600)
    assert await _run_until(sup, lambda: sup.fsm == "DAILY_CAP")
    assert fu.connections == 1


async def test_1011_backoff_then_resubscribe(tmp_path, upstream):
    fu, url = await upstream([1011])
    sup, st, _ = _scripted_sup(url, tmp_path)
    assert await _run_until(sup, lambda: fu.connections >= 2 and st.status == "connected")
    assert len([x for x in fu.subs if x["channel"] == "flow"]) >= 2     # 重连后重新 subscribe


async def test_token_permission_denied_stops(tmp_path):
    @asynccontextmanager
    async def conn():
        raise PermissionError("HTTP 403 无推送权限")
        yield

    st = SourceState("t", True)
    sup = UpstreamSupervisor("t", st, LeaderLease(tmp_path), conn, None)
    await asyncio.wait_for(sup.run(), 5)                                 # 直接返回：停止重连
    assert sup.fsm == "STOPPED_NO_PERMISSION" and sup.alerts
    sup.lease.release()


async def test_stock_trades_and_reject_isolated(settings, tmp_path, upstream):
    fu, url = await upstream({"flow": [], "index-price": []})
    s = settings.model_copy(update={"NIGHTWATCH_ENABLED": True, "DEALER_GEX_API_KEY": "k",
                                    "SCANNER_TICKERS": "SPX,SPY,NVDA,TSLA"})
    trades, ticks = [], []
    from websockets.asyncio.client import connect
    lease = LeaderLease(tmp_path)
    ns = NightwatchStreams(s, lease, on_flow_rows=lambda r: None,
                           on_index_tick=lambda t, p, a: ticks.append(t), on_stock_trades=trades.extend,
                           token=_Tok(url), gate=lambda: True,
                           connect=lambda u, tok: connect(u, subprotocols=["dataplus-v1", tok]))
    assert ns.flow_filter == ["SPX", "SPXW", "SPY", "QQQ", "NVDA", "TSLA"]   # TICKERS ∪ 扫描池
    ns.start()
    try:
        assert await _until(lambda: trades and ns.stock_state == "subscribed", 8)
        st_sub = next(x for x in fu.subs if x["channel"] == "stock-trades")
        assert st_sub["tickers"] == ["SPY", "NVDA", "TSLA"]                # 除 SPX
        assert [r["price_usd"] for r in trades] == [180.5]                 # 零股（115）剔除
    finally:
        await ns.stop()
        lease.release()
    fu.reject = {"stock-trades"}
    lease2 = LeaderLease(tmp_path)
    ns2 = NightwatchStreams(s, lease2, on_flow_rows=lambda r: None,
                            on_index_tick=lambda t, p, a: ticks.append(t), on_stock_trades=lambda r: None,
                            token=_Tok(url), gate=lambda: True,
                            connect=lambda u, tok: connect(u, subprotocols=["dataplus-v1", tok]))
    ns2.start()
    try:
        assert await _until(lambda: ns2.stock_state == "rejected", 8)
        assert ns2.index_state.status == "connected"                       # 指数价不受影响
    finally:
        await ns2.stop()
        lease2.release()


async def test_no_lease_no_connect(tmp_path, upstream):
    fu, url = await upstream(["idle"])
    holder = LeaderLease(tmp_path)
    assert holder.acquire()
    st = SourceState("t", True)

    @asynccontextmanager
    async def conn():
        raise AssertionError("没有租约不应连接")
        yield

    sup = UpstreamSupervisor("t", st, LeaderLease(tmp_path), conn, None, gate_poll_s=0.05)
    task = asyncio.create_task(sup.run())
    try:
        assert await _until(lambda: sup.fsm == "NO_LEASE", 3)
        assert fu.connections == 0
    finally:
        sup.stop()
        await asyncio.wait_for(task, 5)
        holder.release()
