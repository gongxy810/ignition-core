"""K 线补齐（当前券商）/ 统一时段口径 / 收盘后重启不误关回放 / 点位终态。临时目录 + 假数据源，0 units。"""
from __future__ import annotations

import json
import types
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.bus import Hub
from app.db.sqlite_store import SqliteStore
from app.engine.clock import last_session_day
from app.providers.ibkr import IbkrProvider
from app.providers.opend_limit import option_chain
from app.providers.webull import WebullProvider
from app.services.kline_backfill import KlineBackfill, recent_sessions
from app.services.replay_service import ReplayService
from app.services.terminal_state import TerminalStore
from app.storage.klines import KlineStore, in_kline_session
from app.timeutil import ET, wall

DAY = "2026-12-11"


def at(hm: str, day: str = DAY) -> datetime:
    return datetime.fromisoformat(f"{day}T{hm}:00").replace(tzinfo=ET)


def session_rows(day: str, close: float = 100.0) -> list[dict]:
    """夜盘也混进来一段：应被口径过滤。"""
    t, end, out = at("03:30", day), at("21:00", day), []
    while t <= end:
        out.append({"dt": t, "open": close, "high": close + 1, "low": close - 1, "close": close, "volume": 10})
        t += timedelta(minutes=1)
    return out


class FakeProvider:
    def __init__(self, name, label, rows=session_rows):
        self.name, self.label, self.rows, self.calls = name, label, rows, []

    def history_bars(self, t, day):
        self.calls.append((t, day))
        return self.rows(day)


@pytest.fixture
def env(settings):
    s = settings.model_copy(update={"TICKERS": ["SPX", "SPY"], "KLINE_BACKFILL_DAYS": 2})
    db = SqliteStore(s.chart_prices_path).start()
    ks = KlineStore(db, s.lake_dir)
    ks.ensure_schema().result(10)
    provs = {n: FakeProvider(n, lb) for n, lb in (("moomoo", "Moomoo"), ("ibkr", "IBKR"), ("webull", "Webull"))}
    mgr = types.SimpleNamespace(active_name="moomoo", providers=provs, moomoo_source=None)
    now = {"t": at("23:50")}
    bf = KlineBackfill(s, Hub(), ks, mgr, now_fn=lambda: now["t"])
    bf.ensure_schema().result(10)
    yield types.SimpleNamespace(s=s, ks=ks, bf=bf, mgr=mgr, now=now, db=db)
    db.close()


def test_session_rule_same_for_every_day(env):
    def w(hm):
        return wall(at(hm))
    assert [in_kline_session("SPY", w(x)) for x in ("04:00", "04:01", "09:30", "20:00", "20:01")] == [False, True, True, True, False]
    assert [in_kline_session("SPX", w(x)) for x in ("09:30", "09:31", "16:00", "16:01")] == [False, True, True, False]
    bar = {"open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}
    for day, hm in (("2026-11-26", "10:00"), ("2026-11-29", "21:00")):  # 感恩节 / 周日夜盘
        env.ks.upsert("SPY", day, {**bar, "time": wall(at(hm, day))}).result(10)
    assert not {"2026-11-26", "2026-11-29"} & set(env.ks.days("SPY"))


def test_recent_sessions_and_last_session_day():
    assert recent_sessions(datetime(2026, 12, 12, 11, tzinfo=ET), 2) == ["2026-12-11", "2026-12-10"]
    assert recent_sessions(datetime(2026, 12, 14, 3, tzinfo=ET), 1) == ["2026-12-11"]
    assert last_session_day(datetime(2026, 12, 14, 9, 0, tzinfo=ET)) == "2026-12-11"
    assert last_session_day(datetime(2026, 12, 14, 9, 30, tzinfo=ET)) == "2026-12-14"


@pytest.mark.parametrize("name,label", [("moomoo", "Moomoo"), ("ibkr", "IBKR"), ("webull", "Webull")])
async def test_backfill_uses_active_provider_and_fills_whole_day(env, name, label):
    env.mgr.active_name = name
    got = []
    env.bf.listeners.append(lambda t, d: got.append((t, d)))
    sub = env.bf.hub.subscribe({"klines:*"})
    # 截图里的情形：当日只有订阅补推的一根 16:00
    stub = {"time": wall(at("16:00")), "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1, "price_source": "Moomoo OpenD"}
    env.ks.upsert("SPY", DAY, stub).result(10)
    assert await env.bf.check() > 0
    bars = env.ks.bars("SPY", DAY)
    assert len(bars) == 960 and bars[0]["time"] == wall(at("04:01")) and bars[-1]["time"] == wall(at("20:00"))
    assert all(b["time"] - a["time"] == 60 for a, b in zip(bars, bars[1:]))
    last = next(b for b in bars if b["time"] == stub["time"])
    assert env.ks.session_close("SPY", DAY) == last["close"]  # 收盘价 = 16:00 那根，不是 20:00
    assert last["close"] == (100.0 if name == "moomoo" else 1)  # 同源以定稿为准；其他来源的分钟不动
    assert next(b for b in bars if b["time"] == wall(at("10:00")))["price_source"] == label
    assert ("SPY", DAY) in got and {"type": "klines", "ticker": "SPY", "day": DAY} in await sub.next_batch(0.1)
    calls = env.mgr.providers[name].calls
    assert {t for t, _ in calls} == {"SPY"}  # SPX 现金指数不向券商请求
    assert all(not p.calls for n, p in env.mgr.providers.items() if n != name)
    n = len(calls)
    env.bf._next.clear()
    assert await env.bf.check() == 0 and len(calls) == n  # 已定稿：不再请求


async def test_backfill_intraday_only_finished_minutes_and_backoff(env):
    env.now["t"] = at("10:00")
    assert env.bf.needs("SPY", DAY)
    await env.bf.check()
    bars = env.ks.bars("SPY", DAY)
    assert bars[-1]["time"] == wall(at("10:00")) and not env.bf.needs("SPY", DAY)
    env.now["t"] = at("10:20")  # 断流 20 分钟 → 又缺了
    assert env.bf.needs("SPY", DAY)

    def boom(_d):
        raise RuntimeError("down")
    env.mgr.providers["moomoo"].rows = boom
    env.bf._next.clear()
    await env.bf.check()
    assert "down" in env.bf.state["errors"][f"SPY {DAY}"]
    n = len(env.mgr.providers["moomoo"].calls)
    await env.bf.check()
    assert len(env.mgr.providers["moomoo"].calls) == n  # 退避中不重试


def test_request_from_view(env):
    assert env.bf.request("SPY", DAY) and not env.bf.request("SPY", DAY)
    assert not env.bf.request("SPX", DAY)           # 指数
    assert not env.bf.request("SPY", "2026-12-12")  # 周六
    assert not env.bf.request("SPY", "2026-01-05")  # 太久


def test_ibkr_and_webull_history(settings):
    seen = []

    def ib(req: httpx.Request):
        seen.append(req.url)
        if req.url.path.endswith("/secdef/search"):
            return httpx.Response(200, json=[{"symbol": "SPY", "conid": "1"}])
        end = datetime.strptime(req.url.params["startTime"], "%Y%m%d-%H:%M:%S").replace(tzinfo=timezone.utc)
        t0 = end - timedelta(hours=8)
        return httpx.Response(200, json={"data": [
            {"t": int((t0 + timedelta(minutes=i)).timestamp() * 1000), "o": 1, "h": 2, "l": 1, "c": 2, "v": 3} for i in range(480)]})

    s = settings.model_copy(update={"WEBULL_API_URL": "http://wb"})
    rows = IbkrProvider(s, transport=httpx.MockTransport(ib)).history_bars("SPY", "2026-12-10")
    assert len(rows) == 960 and rows[0]["dt"] == at("04:01", "2026-12-10") and rows[-1]["dt"] == at("20:00", "2026-12-10")
    assert all(u.params["outsideRth"] == "true" for u in seen[1:])

    def wb(req: httpx.Request):
        a, b = int(req.url.params["start"]), int(req.url.params["end"])
        return httpx.Response(200, json=[{"time": t, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1} for t in range(a, b, 60)])
    rows = WebullProvider(s, transport=httpx.MockTransport(wb)).history_bars("SPY", "2026-12-10")
    assert len(rows) == 960 and rows[0]["dt"] == at("04:01", "2026-12-10")


def test_stale_kline_push_after_close_does_not_disable_replay(settings):
    """收盘后重启：OpenD 订阅补推 16:00 旧 K 线，以前会被当成实盘首笔，回放关闭 → 信号 / 点位 / 流向全空。"""
    now = {"t": at("23:44")}
    rp = ReplayService(settings, None, None, now_fn=lambda: now["t"])
    rp.day, rp.data = DAY, {"SPY": {"day": DAY}}
    rp.mark_live(at("16:00"))
    rp.mark_live(now["t"])  # 盘后指数推送
    assert rp.active() and rp.get("SPY")
    # 真实盘中推送照常切换；收盘后同一天的回放仍可兜底
    now["t"] = at("10:00")
    rp.mark_live(at("10:00"))
    assert not rp.active() and rp.get("SPY") == {"day": DAY}


def test_replay_recomputes_signals_when_bars_filled(settings):
    db = SqliteStore(settings.chart_prices_path).start()
    try:
        ks = KlineStore(db, settings.lake_dir)
        ks.ensure_schema().result(10)
        rp = ReplayService(settings, None, ks, now_fn=lambda: at("23:50"))
        flows = []
        rp._flow = lambda t, d: flows.append(t) or {"status": "ok", "series": []}
        rp.day = DAY
        assert rp._compute("SPY")["bars_n"] == 0
        rp.data = {"SPY": rp._load_cache("SPY")}
        bars = [{"time": wall(r["dt"]), **{k: r[k] for k in ("open", "high", "low", "close", "volume")}} for r in session_rows(DAY)]
        ks.fill_from_provider("SPY", DAY, bars, "Moomoo").result(10)
        rp.on_bars_filled("SPY", DAY)
        rp._refresh_dirty()
        assert rp.data["SPY"]["bars_n"] == 390 and rp.data["SPY"]["asof"] and flows == ["SPY"]  # 期权流没有重算
    finally:
        db.close()


def test_terminal_levels_persist_and_new_day_overwrites(settings):
    root = settings.data_root
    (root / "cache" / "scanner").mkdir(parents=True)
    (root / "cache" / "scanner" / "state.json").write_text(json.dumps({"gex": {"SPX": {"levels": {
        "status": "ok", "call_wall": 7045, "snapshot_at": "2026-12-11T15:15:22Z"}}}}), encoding="utf-8")
    a = TerminalStore(root)
    assert a.view("levels", "SPX")["replay"]["asof"].startswith("2026-12-11T10:15")  # 用数据自己的时刻，不冒充收盘
    a.save("levels", "SPX", {"status": "ok", "call_wall": 7050, "snapshot_at": "2026-12-11T20:59:30Z"})
    a.save("levels", "SPX", {"status": "unavailable"})
    b = TerminalStore(root)  # 重启
    assert b.view("levels", "SPX")["call_wall"] == 7050 and b.view("levels", "SPX")["replay"]["day"] == DAY
    b.save("levels", "SPX", {"status": "ok", "call_wall": 7100, "snapshot_at": "2026-12-14T14:31:00Z"})
    assert b.view("levels", "SPX")["replay"]["day"] == "2026-12-14"
    assert b.view("em", "SPX") is None


def test_option_chain_cached_and_limited(monkeypatch):
    import app.providers.opend_limit as m
    slept = []
    monkeypatch.setattr(m.time, "sleep", slept.append)

    class Ctx:
        calls = 0

        def get_option_chain(self, code, start, end):
            self.calls += 1
            return 0, [start]
    c = Ctx()
    for _ in range(3):
        assert option_chain(c, 0, "US.SPY", "e0") == (0, ["e0"])
    assert c.calls == 1
    for i in range(1, 12):
        option_chain(c, 0, "US.SPY", f"e{i}")
    assert c.calls == 12 and slept  # 第 10 次起等待额度


# ---------------- 12/12：启动自检，盘中几分钟的断档也要补 ----------------
def _hole(env, t, day, lo, hi):
    a, b = wall(at(lo, day)), wall(at(hi, day))
    env.db.submit(lambda c: c.execute("DELETE FROM prices WHERE symbol=? AND ts BETWEEN ? AND ?", (t, a, b))).result(10)


async def test_restart_hole_in_finalized_day_is_refilled(env):
    sub = env.bf.hub.subscribe({"klines:SPY"})
    env.bf.hub.bind_loop(__import__("asyncio").get_running_loop())
    await env.bf.check()                                              # 首轮：整日拉完并定稿
    assert env.bf.gaps("SPY", DAY) == []
    _hole(env, "SPY", DAY, "10:16", "10:22")
    env.bf._next.clear()                                              # = 重启后的新进程
    assert env.bf.needs("SPY", DAY) and env.bf.state["missing"][f"SPY {DAY}"] == ["10:16–10:22"]
    n0 = len(env.mgr.providers["moomoo"].calls)
    assert await env.bf.check() == 7
    assert env.mgr.providers["moomoo"].calls[n0:] == [("SPY", DAY)]   # 只请求有断档的那一天
    assert env.bf.state["missing"] == {} and env.bf.state["last_scan"] and env.bf.state["scanned"] >= 2
    assert sub is not None


async def test_today_premarket_hole_and_no_trade_minutes(env):
    env.now["t"] = at("09:00")
    skip = {at("06:30"), at("06:31")}
    env.mgr.providers["moomoo"].rows = lambda d: [r for r in session_rows(d) if r["dt"] not in skip]
    await env.bf.check()
    assert env.bf.gaps("SPY", DAY) == []                              # 券商也没有的分钟 = 无成交，不再反复请求
    _hole(env, "SPY", DAY, "08:10", "08:11")
    assert [g % 86400 for g in env.bf.gaps("SPY", DAY)] == [29400, 29460]


async def test_provider_missing_rth_backs_off(env):
    env.mgr.providers["moomoo"].rows = lambda d: [r for r in session_rows(d) if not at("11:00", d) <= r["dt"] <= at("11:03", d)]
    await env.bf.check()
    n = len(env.mgr.providers["moomoo"].calls)
    assert env.bf.needs("SPY", DAY) and env.bf.state["missing"][f"SPY {DAY}"] == ["11:00–11:03"]   # 如实列出
    await env.bf.check()
    assert len(env.mgr.providers["moomoo"].calls) == n                # 退避，不每轮空拉
