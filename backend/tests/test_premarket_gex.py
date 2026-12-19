"""盘前 GEX 扫描：计算边界、假 OpenD 端到端、TV 配置校验、Discord（本地 MockTransport，0 真实请求）、API。"""
from __future__ import annotations

import asyncio
import json
import math
from datetime import date, datetime
from types import SimpleNamespace

import httpx
import pandas as pd
import pytest
import uvicorn

from app.main import create_app
from app.timeutil import ET
from premarket_gex import calculator as C
from premarket_gex import discord_pusher, engine, planner as P, report, tvconfig
from premarket_gex.fetcher import Fetcher, pick_expiry, quote_ref
from premarket_gex.service import PremarketService, apply_live, persist


def _chain(spot, walls: dict, base_oi=300, iv=0.35, lo=0.8, hi=1.2, step=1.0):
    """walls = {(strike, is_call): oi}。"""
    out, k = [], math.ceil(spot * lo)
    while k <= spot * hi:
        for call in (True, False):
            oi = base_oi + walls.get((float(k), call), 0)
            out.append(C.Contract(f"X{k:g}{'C' if call else 'P'}", float(k), call, oi, iv, 0, 0, None, "2026-12-18"))
        k += step
    return out


def _finite_tree(x):
    if isinstance(x, float):
        assert math.isfinite(x), x
    elif isinstance(x, dict):
        for v in x.values():
            _finite_tree(v)
    elif isinstance(x, list):
        for v in x:
            _finite_tree(v)


@pytest.fixture(autouse=True)
def _fast_chain_limit(monkeypatch):
    """假 OpenD 不需要真实限频窗口（真实是每 30.5 s 9 次）。"""
    import app.providers.opend_limit as ol
    monkeypatch.setattr(ol, "MAX_CALLS", 10_000)


# ---------------- 计算 ----------------

def test_bs_gamma_invalid_inputs_are_zero_not_nan():
    for args in ((0, 100, 0.01, 0.3), (100, 100, 0, 0.3), (100, 100, 0.01, 0), (100, -1, 0.01, 0.3), (math.nan, 100, 0.1, 0.3)):
        assert C.bs_gamma(*args) == 0.0
    assert C.year_frac(0) == 1 / 252


def test_normal_structure_has_flip_between_walls():
    st = C.analyze(_chain(100, {(105.0, True): 5000, (95.0, False): 6000}), 100.0, 1)
    assert st.step == 1.0
    assert st.nodes["CALL"] == 105 and st.nodes["PUT"] == 95
    assert 95 < st.nodes["FLIP"] < 105 and not st.flags["no_reliable_flip"]
    assert not st.flags["pw_inverted"] and not st.flags["above_cw"]
    assert st.regime["label"] in ("POSITIVE", "MIXED", "NEGATIVE")


def test_pw_inverted_hides_defend_call():
    st = C.analyze(_chain(100, {(101.0, True): 4000, (102.0, False): 20000}, base_oi=50), 100.0, 1)
    assert st.nodes["PUT"] == 102 and st.flags["pw_inverted"]
    legs = {o["kind"]: o for o in P.opportunities(st)}
    assert legs["defend_call"]["visible"] is False
    card = P.plan_card(st, "PRE")
    assert "下方无 PW 托底" in P.open_branches(st, card)[2] and "倒挂在上方" not in P.open_branches(st, card)[2]
    tv = tvconfig.symbol_block({"symbol": "X", "date": "2026-12-18", "expiry": "2026-12-18", "spot": 100.0, "step": st.step,
                                "quote_source": "PRE", "nodes": st.nodes, "flags": st.flags, "regime": st.regime,
                                "vol": st.vol, "card": card, "watch_low": P.watch_low(st)})
    assert tvconfig.validate(tv) == []


def test_no_reliable_flip_when_all_negative():
    st = C.analyze(_chain(100, {}, base_oi=0) + [C.Contract("P", 100.0, False, 5000, 0.4, 0, 0, None, "e"),
                                                  C.Contract("P2", 98.0, False, 3000, 0.4, 0, 0, None, "e")], 100.0, 1)
    assert st.nodes["FLIP"] is None and st.flags["no_reliable_flip"]
    assert st.regime["label"] == "NEGATIVE" and st.flags["mag_label"] == "NODE"
    card = P.plan_card(st, "PRE")
    _finite_tree(card)


def test_above_cw_long_entry_above_wall():
    st = C.analyze(_chain(100, {(97.0, True): 30000, (90.0, False): 20000}, base_oi=20), 100.0, 1)
    assert st.nodes["CALL"] == 97 and st.flags["above_cw"]
    card = P.plan_card(st, "PRE")
    sg = 1 if card["direction"] == "LONG" else -1
    assert sg * (card["entry"] - 100) > 0   # 入场严格在现价外侧，绝不用已越过的 CW + 1 步
    assert card["tp2"] != card["tp1"]


def test_cw_never_equals_pw_with_atm_gamma_spike():
    # 平值行权价 Call / Put 持仓都很大（0DTE 平值 Gamma 极大）：旧口径 CW == PW == 100
    st = C.analyze(_chain(100, {(100.0, True): 9000, (100.0, False): 8000, (103.0, True): 3000, (97.0, False): 4000}), 100.0, 0)
    assert st.nodes["CALL"] != st.nodes["PUT"]
    assert st.nodes["CALL"] >= 100 and st.nodes["PUT"] is not None
    assert st.nodes["PUT"] not in st.nodes["ACC"]


def test_long_entry_above_spot_and_tp2_structural():
    st = C.analyze(_chain(137.77, {(135.0, True): 30000, (125.0, False): 9000, (141.0, True): 8000}, base_oi=20), 137.77, 0)
    card = P.plan_card(st, "PRE")
    if card["direction"] == "LONG":
        assert card["entry"] == 138 and card["tp1"] == 139
        assert card["tp2"] > card["tp1"] and card["tp2"] <= card["entry"] + 4 * st.step
    else:
        assert card["entry"] == 137


def test_dip_call_uses_near_zone():
    st = C.analyze(_chain(7199.98, {(7200.0, True): 9000, (7100.0, False): 9000, (7000.0, False): 20000}, step=5), 7199.98, 0)
    leg = next(o for o in P.opportunities(st) if o["kind"] == "dip_call")
    assert (leg["entry"], leg["sl"], leg["tp1"], leg["tp2"]) == (7195, 7190, 7200, 7205)


def test_tv_config_pipe_format():
    st = C.analyze(_chain(100, {(105.0, True): 5000, (95.0, False): 6000}), 100.0, 1)
    card = P.plan_card(st, "PRE")
    it = {"symbol": "SPY", "date": "2026-12-18", "spot": 100.0, "step": st.step, "quote_source": "PRE", "nodes": st.nodes,
          "flags": st.flags, "card": card, "node_gex": {"105": {"net": 12_300_000, "call": 20_100_000, "put": -7_800_000}}}
    tv = tvconfig.symbol_block(it)
    lines = tv.splitlines()
    assert lines[0] == "META|SPY|12/18/26|100|GEX" and lines[1] == "REF|100|SPY 盘前报价"
    assert "ZONE|104.76|105.24|CALL|105 Call Wall|净 +12.3M，Call +20.1M，Put -7.8M" in lines
    assert any(l.startswith("PATH|多头接受|100>101>102|BULL|5分钟收于 101 上方") for l in lines)
    assert " | " not in tv and tvconfig.validate(tv) == []


def test_fallback_quote_disables_radar():
    st = C.analyze(_chain(100, {(97.0, True): 30000, (90.0, False): 20000}, base_oi=20), 100.0, 1)
    assert P.radar(st, "FALLBACK") == {"rocket": None, "drop": None}


def test_card_levels_ordered_and_contract_delta_band():
    cs = _chain(100, {(105.0, True): 5000, (95.0, False): 6000})
    st = C.analyze(cs, 100.0, 1)
    card = P.plan_card(st, "PRE")
    sg = 1 if card["direction"] == "LONG" else -1
    assert sg * (card["entry"] - card["sl"]) > 0 and sg * (card["tp1"] - card["entry"]) > 0
    assert sg * (card["tp2"] - card["tp1"]) >= 0
    con = P.pick_contract(cs, card["direction"], 100.0, C.year_frac(1))
    assert 0.35 <= abs(con["delta"]) <= 0.55 and con["liquidity_checked"] is False
    assert P.trigger_status(card, card["tp1"] + sg * 0.5) == "已越首目标·不追"
    assert P.trigger_status(card, card["entry"] - sg * 0.5) == "等待触发"


def test_bias_sums_to_100():
    for walls in ({(105.0, True): 5000, (95.0, False): 6000}, {(101.0, True): 4000, (102.0, False): 20000}):
        b = P.bias(C.analyze(_chain(100, walls), 100.0, 1))
        assert sum(b.values()) == 100 and min(b.values()) >= 0


def test_pick_expiry_rules():
    today = date(2026, 12, 17)   # 周四
    ds = [date(2026, 12, 16), date(2026, 12, 17), date(2026, 12, 18), date(2026, 12, 24)]
    assert pick_expiry(ds, "etf", today) == date(2026, 12, 17)
    assert pick_expiry(ds, "index", today) == date(2026, 12, 17)
    assert pick_expiry(ds, "stock", today) == date(2026, 12, 18)
    assert pick_expiry([date(2026, 12, 24)], "stock", today) == date(2026, 12, 24)


def test_plan_day_after_close_is_next_session():
    assert engine.plan_day(datetime(2026, 12, 17, 9, 12, tzinfo=ET)) == date(2026, 12, 17)
    assert engine.plan_day(datetime(2026, 12, 17, 21, 0, tzinfo=ET)) == date(2026, 12, 18)
    assert engine.plan_day(datetime(2026, 12, 18, 17, 0, tzinfo=ET)) == date(2026, 12, 21)   # 周五收盘后 → 周一


def test_quote_ref_sources():
    pre = datetime(2026, 12, 17, 9, 14, tzinfo=ET)
    q = {"pre_price": 101.0, "update_time": "2026-12-17 09:13:58", "prev_close": 100.0, "last": 100.0}
    assert quote_ref(q, pre) == (101.0, "PRE")
    assert quote_ref(dict(q, update_time="2026-12-16 19:59:00"), pre) == (100.0, "FALLBACK")
    assert quote_ref(dict(q, pre_price=None), pre) == (100.0, "FALLBACK")


# ---------------- 假 OpenD 端到端 ----------------

class FakeCtx:
    """35 只标的；每只按前收 100（SPY 600）生成 ±15% 的链，CW = +5、PW = −5。"""

    def __init__(self, today: date, pre=True):
        self.today, self.pre, self.calls = today, pre, []

    def _px(self, code):
        return 600.0 if code.endswith(".SPY") else 6020.0 if "SPX" in code else 100.0

    def get_market_snapshot(self, codes):
        self.calls.append(("snap", len(codes)))
        rows = []
        for c in codes:
            if c.startswith("OPT:"):
                _, und, typ, k = c.split(":")
                k = float(k)
                spot = self._px(und)
                if "SPX" in und:
                    spot = 600 * 1.002 * 10 + 20
                wall = (typ == "CALL" and k == round(spot * 1.05)) or (typ == "PUT" and k == round(spot * 0.95))
                rows.append({"code": c, "option_strike_price": k, "option_type": typ,
                             "option_open_interest": 8000 if wall else 400, "option_implied_volatility": 30.0,
                             "bid_price": 0.0, "ask_price": 0.0, "option_delta": 0.5})
            else:
                p = self._px(c)
                rows.append({"code": c, "last_price": p, "prev_close_price": p,
                             "pre_price": p * 1.002 if self.pre else 0.0,
                             "update_time": f"{self.today.isoformat()} 09:14:30"})
        return 0, pd.DataFrame(rows)

    def get_option_expiration_date(self, code):
        self.calls.append(("exp", code))
        return 0, pd.DataFrame({"strike_time": [self.today.isoformat(), "2026-12-18", "2026-12-24"]})

    def get_option_chain(self, code, start=None, end=None):
        self.calls.append(("chain", code))
        spot = self._px(code)
        rows = []
        for i in range(-20, 21):
            k = float(round(spot * (1 + i * 0.0075)))
            for typ in ("CALL", "PUT"):
                rows.append({"code": f"OPT:{code}:{typ}:{k:g}", "strike_price": k})
        return 0, pd.DataFrame(rows).drop_duplicates("code")


def _bars(sym, day):
    px = {"SPX": 6020.0, "SPY": 600.0}.get(sym)
    return [{"time": 86400 + 15 * 3600 + 55 * 60, "close": px}] if px else []


def _run(settings, now: datetime, pre=True):
    ctx = FakeCtx(now.date(), pre)
    f = Fetcher(ctx, SimpleNamespace(RET_OK=0), settings, now_fn=lambda: now, pace_s=0, sleep=lambda s: None)
    return engine.run_once(f, settings, bars_fn=_bars), ctx


def test_end_to_end_fake_opend(settings, tmp_path):
    now = datetime(2026, 12, 17, 9, 14, 35, tzinfo=ET)
    res, ctx = _run(settings, now)
    s = res["summary"]
    assert s["total"] == 35 and s["ok"] == 35, res["errors"]
    by = {i["symbol"]: i for i in res["items"]}
    assert by["SPXW"]["quote_source"] == "PRE"
    assert by["SPXW"]["spot"] == pytest.approx(600 * 1.002 * 10 + 20.0)   # SPY_pre×10 + 基差(6020 − 6000)
    assert by["SPY"]["expiry"] == "2026-12-17" and by["NVDA"]["expiry"] == "2026-12-18"
    snaps = [n for k, n in ctx.calls if k == "snap"]
    assert max(snaps) <= 400
    assert sum(1 for k, _ in ctx.calls if k == "chain") <= 36
    json.dumps(res, allow_nan=False, default=str)   # 无 NaN / Inf
    assert len(s["rocket"]) <= 5 and len(s["drop"]) <= 5
    assert all(i["card"]["grade"] != "A+" or i["card"]["radar"]["rocket"] or i["card"]["radar"]["drop"] for i in res["items"])
    for i in res["items"]:
        c = i["card"]
        assert (c["entry"] > i["spot"]) if c["direction"] == "LONG" else (c["entry"] < i["spot"])
        assert c["tp2"] != c["tp1"] and (i["nodes"]["CALL"] is None or i["nodes"]["CALL"] != i["nodes"]["PUT"])
    paths = persist(res, tmp_path / "premarket")
    assert res["tv_errors"] == []
    assert all(p.exists() for p in paths.values())
    tv = paths["txt"].read_text(encoding="utf-8")
    assert sum(ln.startswith("META|") for ln in tv.splitlines()) == 35 and tvconfig.validate(tv) == []
    m1, m2 = report.discord_messages(res)
    assert len(m1) <= 1900 and len(m2) <= 1900
    live = apply_live(res, {"SPY": 650.0})
    assert {i["symbol"]: i.get("status") for i in live["items"]}["SPY"] in ("已触发", "已越首目标·不追", "等待触发")


def test_no_premarket_trade_falls_back_and_skips_radar(settings):
    now = datetime(2026, 12, 17, 9, 14, 35, tzinfo=ET)
    res, _ = _run(settings, now, pre=False)
    for i in res["items"]:
        assert i["quote_source"] == "FALLBACK"
        assert i["card"]["radar"] == {"rocket": None, "drop": None}
    assert res["summary"]["rocket"] == [] and len(res["summary"]["fallback"]) == 35


# ---------------- Discord（本地 MockTransport）----------------

def test_discord_push_three_messages_two_attachments(tmp_path):
    md, txt = tmp_path / "gex.md", tmp_path / "tv.txt"
    md.write_text("# r", encoding="utf-8")
    txt.write_text("META | X", encoding="utf-8")
    seen = []

    def handler(req: httpx.Request):
        seen.append(req)
        return httpx.Response(204)
    cl = httpx.Client(transport=httpx.MockTransport(handler))
    r = discord_pusher.push("https://discord.invalid/api/webhooks/x/y", "a" * 1900, "b", [md, txt], client=cl)
    assert r["sent"] and len(seen) == 3
    assert len(json.loads(seen[0].content)["content"]) <= 2000
    body = seen[2].content
    assert b'name="files[0]"' in body and b'name="files[1]"' in body and b"gex.md" in body and b"tv.txt" in body
    assert discord_pusher.push("", "a", "b", [md, txt])["sent"] is False
    assert discord_pusher.push("https://discord.invalid/x", "a" * 2001, "b", [md, txt], client=cl)["sent"] is False


def test_discord_failure_does_not_leak_url(tmp_path, caplog):
    md = tmp_path / "a.md"
    md.write_text("x", encoding="utf-8")
    cl = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(500)))
    url = "https://discord.invalid/api/webhooks/SECRET/TOKEN"
    r = discord_pusher.push(url, "a", "b", [md], client=cl)
    assert r["sent"] is False and "SECRET" not in json.dumps(r) and "SECRET" not in caplog.text


# ---------------- 服务锁 + API ----------------

def test_service_lock_rejects_concurrent_run(settings):
    svc = PremarketService(settings, SimpleNamespace(ctx=None, sdk=None))
    svc.lock.acquire()
    try:
        assert svc.run_sync() == {"busy": True}
    finally:
        svc.lock.release()
    assert svc.run_sync()["ok"] is False   # 无 OpenD → 报错而不是崩


async def test_premarket_api(settings):
    now = datetime(2026, 12, 17, 9, 14, 35, tzinfo=ET)
    res, _ = _run(settings, now)
    app = create_app(settings, start_sources=False, analytics_loop=False, scanner_loop=False)
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)
    port = srv.servers[0].sockets[0].getsockname()[1]
    assert port not in (8765, 8766)
    try:
        async with await asyncio.to_thread(httpx.AsyncClient, base_url=f"http://127.0.0.1:{port}", timeout=30) as c:
            assert (await c.get("/api/premarket/latest")).json()["result"] is None
            assert (await c.get("/api/premarket/tv-config")).status_code == 404
            assert (await c.get("/api/premarket/report")).status_code == 404
            persist(res, app.state.premarket.root)
            app.state.premarket.latest = res
            rp = await c.get("/api/premarket/report", params={"download": "1"})
            assert rp.status_code == 200 and rp.text.startswith("# 盘前 GEX 结构") and "attachment" in rp.headers["content-disposition"]
            d = (await c.get("/api/premarket/latest")).json()
            assert len(d["result"]["items"]) == 35
            t = await c.get("/api/premarket/tv-config", params={"symbol": "SPY"})
            assert t.status_code == 200 and sum(ln.startswith("META|") for ln in t.text.splitlines()) == 1
            app.state.premarket.lock.acquire()
            try:
                assert (await c.post("/api/premarket/run")).status_code == 409
            finally:
                app.state.premarket.lock.release()
    finally:
        srv.should_exit = True
        await task
