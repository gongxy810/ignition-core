"""行情 / 期权链数据源抽象（Moomoo / IBKR / Webull）+ 运行时切换接口。

全部用 httpx.MockTransport（不连任何真实券商 / 行情服务），服务端走临时副本 + 随机端口，0 units。
"""
from __future__ import annotations

import asyncio
import json
import types
from pathlib import Path

import httpx
import pytest
import uvicorn

from app.bus import Hub
from app.main import create_app
from app.providers.base import ProviderError, num
from app.providers.ibkr import IbkrProvider
from app.providers.manager import ProviderManager
from app.providers.webull import WebullProvider
from app.services.chain_service import ChainService

PROV_DIR = Path(__file__).resolve().parents[1] / "app" / "providers"


# ---------------- 假 IBKR CP Gateway ----------------
def ibkr_transport(calls: list, *, authed=True):
    def h(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        p, q = req.url.path, req.url.params
        if p.endswith("/iserver/auth/status"):
            return httpx.Response(200, json={"authenticated": authed})
        if p.endswith("/iserver/secdef/search"):
            return httpx.Response(200, json=[{"conid": 756733, "symbol": q["symbol"],
                                              "sections": [{"secType": "STK"}, {"secType": "OPT", "months": "DEC26;JAN27"}]}])
        if p.endswith("/iserver/marketdata/snapshot"):
            out = []
            for c in q["conids"].split(","):
                if c == "756733":
                    out.append({"conid": 756733, "31": "C600.50", "84": "600.4", "86": "600.6", "87": "1,234", "7741": "598"})
                else:
                    out.append({"conid": int(c), "31": "2.5", "84": "2.4", "86": "2.6", "87": "100",
                                "7308": "0.45" if int(c) % 2 else "-0.4", "7633": "18.5%", "7638": "5000"})
            return httpx.Response(200, json=out)
        if p.endswith("/iserver/marketdata/history"):
            return httpx.Response(200, json={"data": [{"t": 1765463400000, "o": 600, "h": 601, "l": 599, "c": 600.5, "v": 10}]})
        if p.endswith("/iserver/secdef/strikes"):
            return httpx.Response(200, json={"call": [590, 600, 610], "put": [590, 600, 610]})
        if p.endswith("/iserver/secdef/info"):
            k, r = float(q["strike"]), q["right"]
            cid = int(k * 10) * 2 + (1 if r == "C" else 0)
            return httpx.Response(200, json=[{"conid": cid, "strike": k, "right": r, "maturityDate": "20991218"},
                                             {"conid": cid + 100000, "strike": k, "right": r, "maturityDate": "20000101"}])
        return httpx.Response(404)
    return httpx.MockTransport(h)


# ---------------- 假 Webull 本地代理 ----------------
def webull_transport(calls: list, *, healthy=True):
    def h(req: httpx.Request) -> httpx.Response:
        calls.append((str(req.url), dict(req.headers)))
        p = req.url.path
        if p == "/health":
            return httpx.Response(200, json={"ok": healthy})
        if p == "/quote":
            return httpx.Response(200, json={"last_price": 601.25, "bid": 601.2, "ask": 601.3, "volume": 5, "prev_close_price": 598})
        if p == "/bars":
            return httpx.Response(200, json=[{"time": "2026-12-11T09:30:00-05:00", "open": 600, "high": 602, "low": 599.5,
                                              "close": 601, "volume": 1000}])
        if p == "/option-chain":
            return httpx.Response(200, json={"spot": 601.25, "rows": [
                {"type": "CALL", "strike": 600, "expiry": "2099-12-18", "iv": 0.185, "oi": 10, "volume": 3, "bid": 5, "ask": 5.2, "delta": 0.52},
                {"type": "PUT", "strike": 600, "expiry": "2099-12-18", "iv": 19.0, "oi": 12, "volume": 4, "bid": 4.8, "ask": 5.0, "delta": -0.48},
                {"type": "BAD", "strike": 1, "expiry": "x"}]})
        return httpx.Response(404)
    return httpx.MockTransport(h)


def test_num_parsing():
    assert num("C600.50") == 600.5 and num("18.5%") == 18.5 and num("1,234") == 1234
    assert num("") is None and num(None) is None and num("nan") is None and num(True) is None


def test_ibkr_quote_bars_chain(settings):
    calls: list = []
    s = settings.model_copy(update={"IBKR_API_URL": "https://gw.local:5000/v1/api", "CHAIN_MAX_EXPIRIES": 3})
    p = IbkrProvider(s, transport=ibkr_transport(calls))
    assert p.probe_sync()["ok"]
    q = p.quote("SPY")
    assert q["last_price"] == 600.5 and q["volume"] == 1234 and q["prev_close_price"] == 598
    b = p.bars("SPY", "1m")
    assert b[0]["dt"].strftime("%H:%M") == "09:31"  # IBKR t 是 K 线起点 → 转成分钟末
    spot, rows = p.option_chain("SPY")
    assert spot == 600.5
    assert len(rows) == 6 and {r["strike_time"] for r in rows} == {"2099-12-18"}  # 过期合约被剔除
    c = next(r for r in rows if r["option_type"] == "CALL" and r["option_strike_price"] == 600)
    assert c["option_implied_volatility"] == 18.5 and c["option_open_interest"] == 5000 and c["option_delta"] == 0.45
    assert all(u.startswith("https://gw.local:5000/v1/api/") for u in calls)


def test_ibkr_unauthenticated_and_unreachable(settings):
    p = IbkrProvider(settings, transport=ibkr_transport([], authed=False))
    r = p.probe_sync()
    assert not r["ok"] and "未登录" in r["detail"]

    def boom(req):
        raise httpx.ConnectError("refused")
    p2 = IbkrProvider(settings, transport=httpx.MockTransport(boom))
    assert not p2.probe_sync()["ok"]
    with pytest.raises(ProviderError):
        p2.quote("SPY")


def test_webull_proxy_contract(settings):
    calls: list = []
    s = settings.model_copy(update={"WEBULL_API_URL": "http://wb.local:8899", "WEBULL_APP_KEY": "appkey1234",
                                    "WEBULL_TOKEN": "tok-abcdef"})
    p = WebullProvider(s, transport=webull_transport(calls))
    assert p.probe_sync()["ok"]
    assert p.quote("spy")["last_price"] == 601.25
    assert p.bars("SPY")[0]["dt"].strftime("%H:%M") == "09:31"
    spot, rows = p.option_chain("SPY")
    assert spot == 601.25 and len(rows) == 2
    assert [r["option_implied_volatility"] for r in rows] == [18.5, 19.0]  # 小数 → 百分数，百分数保持
    hdr = calls[0][1]
    assert hdr["x-app-key"] == "appkey1234" and hdr["authorization"] == "Bearer tok-abcdef"
    cfg = p.config()
    assert "tok-abcdef" not in json.dumps(cfg) and cfg["token"].endswith("cdef")
    # 回显的打码值不会覆盖真实密钥
    assert p.apply_config({"api_url": "http://wb.local:8899", "token": cfg["token"]}) is False


def test_webull_unconfigured(settings):
    p = WebullProvider(settings)
    r = p.probe_sync()
    assert not r["ok"] and "WEBULL_API_URL" in r["detail"]


def _mgr(settings, *, ibkr_auth=True, webull_ok=True):
    src = types.SimpleNamespace(muted=False, state=types.SimpleNamespace(status="idle"), ctx=None,
                                reconnected=0)

    async def reconnect():
        src.reconnected += 1
    src.reconnect = reconnect
    s = settings.model_copy(update={"WEBULL_API_URL": "http://wb.local:8899"})
    m = ProviderManager(s, Hub(), src, transports={"ibkr": ibkr_transport([], authed=ibkr_auth),
                                                   "webull": webull_transport([], healthy=webull_ok)})
    return m, src


async def test_manager_switch_rules(settings):
    m, src = _mgr(settings, ibkr_auth=False)
    assert m.active_name == "moomoo" and src.muted is False
    with pytest.raises(ProviderError):
        await m.switch("nightwatch")  # 夜航社不是可选数据源
    seen = []
    m.listeners.append(seen.append)
    st = await m.switch("ibkr")  # 未登录 → 不切
    assert st["active"] == "moomoo" and st["last_switch"]["ok"] is False and seen == []
    st = await m.switch("ibkr", force=True)  # 强切
    assert st["active"] == "ibkr" and st["last_switch"]["forced"] and src.muted is True and seen == ["ibkr"]
    st = await m.switch("webull", {"api_url": "http://wb.local:8899"})
    assert st["active"] == "webull" and st["providers"]["webull"]["probe"]["ok"]
    st = await m.switch("moomoo", {"host": "127.0.0.1", "port": 1}, force=True)  # 地址变了 → 重连
    assert st["active"] == "moomoo" and src.muted is False
    m.stop()


async def test_manager_poll_publishes_quote_and_bar(settings):
    m, _ = _mgr(settings)
    await m.switch("webull")
    hub = m.hub
    hub.bind_loop(asyncio.get_running_loop())
    n = await asyncio.to_thread(m._poll_once, "webull")
    await asyncio.sleep(0.05)
    assert n == 3  # SPY / QQQ / NVDA；SPX 现价仍走夜航社 index-price，不重复写
    assert hub.latest("quote:SPY")["quote"]["source"] == "webull"
    assert hub.latest("quote:SPX") is None
    m.stop()


async def test_chain_service_uses_active_provider(settings):
    m, _ = _mgr(settings)
    await m.switch("webull")
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    cs = ChainService(settings, hub, types.SimpleNamespace(ctx=None, state=types.SimpleNamespace(status="idle")))
    cs.providers = m
    assert cs._has_chain("NVDA")
    lv = await cs.refresh("SPY")
    assert lv["source"] == "webull" and lv["contracts"] == 2 and lv["option_code"] is None
    m.stop()


def test_providers_never_touch_nightwatch():
    for f in PROV_DIR.glob("*.py"):
        src = f.read_text(encoding="utf-8")
        assert "import nightwatch" not in src and "from app.sources.nightwatch" not in src, f.name
        assert "yehangshe" not in src.lower(), f.name


async def test_provider_endpoints(settings):
    s = settings.model_copy(update={"WEBULL_API_URL": "http://wb.local:8899"})
    app = create_app(s, start_sources=False, replay_flow=False, analytics_loop=False, replay_closed=False,
                     scanner_loop=False, provider_kwargs={"transports": {"webull": webull_transport([]),
                                                                         "ibkr": ibkr_transport([], authed=False)}})
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on"))
    task = asyncio.create_task(srv.serve())
    for _ in range(300):
        if srv.started:
            break
        await asyncio.sleep(0.02)
    port = srv.servers[0].sockets[0].getsockname()[1]
    assert port not in (8765, 8766)
    try:
        async with await asyncio.to_thread(httpx.AsyncClient, base_url=f"http://127.0.0.1:{port}", timeout=10) as c:
            st = (await c.get("/api/provider/status")).json()
            assert st["active"] == "moomoo" and set(st["providers"]) == {"moomoo", "ibkr", "webull"}
            r = await c.post("/api/provider/switch", json={"provider": "ibkr"})
            assert r.status_code == 200 and r.json()["active"] == "moomoo"  # 未登录 → 保持原源
            r = await c.post("/api/provider/switch", json={"provider": "webull", "config": {"api_url": "http://wb.local:8899"}})
            assert r.json()["active"] == "webull" and app.state.moomoo.muted is True
            assert (await c.post("/api/provider/switch", json={"provider": "x"})).status_code == 400
            pr = (await c.post("/api/provider/probe", json={"provider": "ibkr"})).json()
            assert pr["probe"]["ok"] is False
            assert (await c.get("/api/health")).status_code == 200
    finally:
        srv.should_exit = True
        await asyncio.wait_for(task, 15)
