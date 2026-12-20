"""MicroService 集成：纯内存假依赖，不碰 data/。"""
import json
import sqlite3
import threading
from datetime import date, datetime, timedelta

import pytest

from app.services.micro_service import MicroService
from app.timeutil import ET
from tests.synth import make_chain

NOW = datetime(2026, 12, 15, 11, 0, tzinfo=ET)


class FakeStore:
    """内存 SQLite 的 flow_live：与正式库同表结构、同 INSERT OR REPLACE 语义。"""

    def __init__(self, rows, ticker="SPY"):
        self.con = sqlite3.connect(":memory:", check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self.con.execute("CREATE TABLE flow_live (aggregate_id TEXT PRIMARY KEY, session_date TEXT NOT NULL, ticker TEXT NOT NULL, "
                         "occurred_at TEXT NOT NULL, payload TEXT NOT NULL)")
        self.n = 0
        self.put(rows, ticker)

    def put(self, rows, ticker="SPY"):
        for r in rows:
            self.n += 1
            self.con.execute("INSERT OR REPLACE INTO flow_live VALUES (?,?,?,?,?)",
                             (r.get("aggregate_id", f"a{self.n}"), r["occurred_at"][:10], ticker, r["occurred_at"], json.dumps(r)))

    def query(self, sql, params=()):
        with self.lock:
            return self.con.execute(sql, tuple(params)).fetchall()


class FakeKlines:
    def bars(self, t, day):
        return []


class FlatKlines:
    """常规盘每分钟一根 K 线（time = 分钟末美东挂钟秒），现货恒定：替代旧的「无 K 线回填链现货」。"""
    def __init__(self, price=700.0):
        self.price = price

    def bars(self, t, day):
        from datetime import timezone
        d = date.fromisoformat(day)
        base = datetime(d.year, d.month, d.day, 9, 30, tzinfo=timezone.utc).timestamp()
        return [{"time": base + 60 * k, "close": self.price} for k in range(1, 391)]


class FakeExpo:
    def __init__(self, frame):
        self.frame = frame

    def latest_frame(self, t):
        return self.frame


def svc(rows=(), frame=None, now=NOW, klines=None):
    return MicroService(None, None, FakeStore(list(rows)), klines or FakeKlines(), FakeExpo(frame), now_fn=lambda: now)


def flow(start: datetime, minutes: float, every=5, **kw):
    base = {"right": "C", "side": "at_ask", "premium_usd": 50_000, "min_strike_usd": 700, "contracts": 50, "min_dte": 0,
            "has_sweep": True, "asset_class": "option"}
    return [{**base, "occurred_at": (start + timedelta(seconds=x)).isoformat(), **kw} for x in range(2, int(minutes * 60), every)]


def test_pulse_warming_without_flow_and_never_raises():
    out = svc().pulse_view("SPY")
    assert out["safety"] == "OBSERVATION_ONLY" and out["pulse"]["state"] in ("WARMING", "NEUTRAL")
    assert "call_split" in out and out["call_split"]["state"] is None          # 个股：无 Call 流 → 不判定


def test_pulse_reads_flow_rows_causally():
    rows = flow(NOW - timedelta(minutes=20), 20)
    s = svc(rows, klines=FlatKlines())
    s._chains["SPY"] = (None, 700.0, NOW)
    out = s.pulse_view("SPY")
    assert out["frames"] > 50 and out["pulse"]["state"] != "WARMING"
    assert out["pulse"]["gates"]["C"]["g1"] > 0
    assert out["call_split"]["inputs"]["call_active_buy_share"] == 1.0


def test_hgreeks_view_from_latest_frame():
    chain, truth = make_chain(NOW, [date(2026, 12, 15)], S=700.0)
    frame = {"spot": 700.0, "r": 0.04, "q": 0.012, "inputs": {"clean": chain}, "scopes": {}}
    out = svc(frame=frame).hgreeks_view("SPY")
    assert out["status"] == "ok" and out["safety"] == "OBSERVATION_ONLY"
    assert set(out["three_factor"]["conventions"]) == {"street_oi", "customer_long_0dte"}
    assert out["scenarios"]["safety"] == "OBSERVATION_ONLY" and "grid" not in out["rnd"]
    assert svc().hgreeks_view("SPY")["status"] == "no_data"


@pytest.mark.asyncio
async def test_on_chain_feeds_engine_and_micro_view_reports_source_guard():
    from tests.test_liq_flex import make_frame, ts_at
    chain, _ = make_chain(NOW, [date(2026, 12, 15)], S=700.0)
    s = svc()
    await s.on_chain("SPY", chain, 700.0, None, NOW)
    v = s.micro_view("SPY")
    assert v["source_guard"]["size_backed"] is False and "reason" in v["source_guard"]
    assert s.micro_view("QQQ")["status"] == "no_data"


def test_call_split_uses_local_atm_iv_history():
    ts = NOW.timestamp()
    s = svc()
    s.smile_fn = lambda t: {"status": "ok", "slices": [{"expiry": "2026-12-18", "dte": 3, "skew": {"rr25": 0.02}}]}   # call_rich
    gens = [{"ts": ts - 600, "spot": 100.0}, {"ts": ts, "spot": 101.0}]
    rows = [{"right": "C", "side": "at_ask", "premium_usd": 1e5}]
    # 无 ATM IV 历史 → 降级并标记
    r0 = s._call_split(rows, gens, "AAPL", ts)
    assert r0["iv_unavailable"] is True and r0["spot_iv_up"] is False
    # IV 上行 + 价涨 + 主动买占比 → CALL_SQUEEZE_BULL
    s.iv_hist_fn = lambda t: [{"ts": ts - 600, "atm_ref": 0.30, "source": "surface", "atm_ref_label": "nearest:2026-12-18"},
                              {"ts": ts - 60, "atm_ref": 0.33, "source": "surface", "atm_ref_label": "nearest:2026-12-18"}]
    r1 = s._call_split(rows, gens, "AAPL", ts)
    assert r1["iv_unavailable"] is False and r1["spot_iv_up"] is True and r1["state"] == "CALL_SQUEEZE_BULL"
    assert r1["inputs"]["d_atm_iv"] == pytest.approx(0.03)
    # IV 下行 → 不算 spot_iv_up → 压制
    s.iv_hist_fn = lambda t: [{"ts": ts - 600, "atm_ref": 0.33, "source": "surface", "atm_ref_label": "nearest:2026-12-18"},
                              {"ts": ts - 60, "atm_ref": 0.30, "source": "surface", "atm_ref_label": "nearest:2026-12-18"}]
    r2 = s._call_split(rows, gens, "AAPL", ts)
    assert r2["spot_iv_up"] is False and r2["state"] == "CALL_WALL_SUPPRESS_BEAR" and r2["iv_unavailable"] is False


def test_hgreeks_view_reports_baseline_and_low_freq():
    chain, _ = make_chain(NOW, [date(2026, 12, 15)], S=700.0)
    frame = {"spot": 700.0, "r": 0.04, "q": 0.012, "inputs": {"clean": chain}, "scopes": {}}
    s = svc(frame=frame)
    out = s.hgreeks_view("SPY")
    # 未接入双翼 TOD 计数 → 强制冷启动、关闭 Quad C/D（不再用只含 ATM 的 signal_iv 计天数）
    assert out["baseline"]["baseline_mode"] == "cold_start_1d" and out["baseline"]["status"] == "unavailable"
    assert out["baseline"]["quad_cd_enabled"] is False
    assert out["low_freq_sampling"] is False
    s.wing_days_fn = lambda t, d: 2
    b = s.hgreeks_view("SPY")["baseline"]
    assert b["baseline_mode"] == "cold_start_1d" and b["provisional_badge"] is True and b["quad_cd_enabled"] is False
    s.wing_days_fn = lambda t, d: 9
    assert s.hgreeks_view("SPY")["baseline"]["baseline_mode"] == "tod_ready"


def _fire(monkeypatch):
    """每一格都判点火：专测账本的补算 / 去重 / 分日机制。"""
    import app.services.pulse_book as pb
    calls = []

    def fake(gens, a):
        calls.append((gens[-1]["ts"] if gens else None, max((e["ts"] for g in gens for e in g["events"]), default=0), a))
        return {"state": "TREND_IGNITION", "direction": "up", "lead_side": "C", "lead_score": 70, "margin": 30, "spot": 700.0,
                "resonance_tier": "STANDARD", "resonance_icon": "", "gates": {}}
    monkeypatch.setattr(pb, "calculate_flow_pulse", fake)
    return calls


OPEN = datetime(2026, 12, 15, 9, 30, tzinfo=ET)


def test_pulse_covers_whole_session_regardless_of_when_first_requested(monkeypatch):
    calls = _fire(monkeypatch)
    s = svc(flow(OPEN, 90), klines=FlatKlines())
    s._chains["SPY"] = (None, 700.0, NOW)
    out = s.pulse_view("SPY", wait_s=30)
    assert out["status"] == "ok" and out["day"] == "2026-12-15" and out["replay"] is False
    buckets = [m["ts_ms"] // 300_000 for m in out["markers"]]
    assert len(buckets) == len(set(buckets)) == 18                              # 09:30–11:00 每个 5 分钟桶一个，没人看也补齐
    assert all(last_ev <= ts for ts, last_ev, _ in calls if ts)                 # 每格只用当时已有的成交
    assert all(a["full_tape_active"] is True for _, _, a in calls)
    # 首根 K 线 09:31 之前没有现货（不回填未来现货，审计 P0-02）：有现货的格点才按现货缩放
    assert all(a["pt_scale"] == pytest.approx(700 / 6000) for ts, _, a in calls if ts)
    assert all(a["pt_scale"] == 1.0 for ts, _, a in calls if ts is None)
    n = len(calls)
    s.pulse_view("SPY", wait_s=30)
    assert len(calls) == n                                                      # 没有新格点 → 不重算


def test_pulse_replay_day_matches_live_result_and_is_cached():
    class K:
        def bars(self, t, day):
            from app.timeutil import ET as E
            base = int(datetime(2026, 12, 15, 9, 31, tzinfo=E).replace(tzinfo=__import__("datetime").timezone.utc).timestamp())
            return [{"time": base + 60 * i, "close": 700.0 + 0.02 * i} for i in range(390)]
    rows = flow(OPEN, 40) + flow(OPEN + timedelta(minutes=40), 20, right="P", min_strike_usd=699)
    live = svc(rows, now=OPEN + timedelta(minutes=61), klines=K()).pulse_view("SPY", wait_s=30)
    later = datetime(2026, 12, 16, 12, 0, tzinfo=ET)
    s = svc(rows, now=later, klines=K())
    rep = s.pulse_view("SPY", "2026-12-15", wait_s=30)
    assert rep["status"] == "ok" and rep["replay"] is True and rep["day"] == "2026-12-15"
    cut = (OPEN + timedelta(minutes=60)).timestamp() * 1000
    assert [m for m in rep["markers"] if m["ts_ms"] <= cut] == live["markers"]   # 回放 = 当时实时
    assert s.books[("SPY", "2026-12-15")].final is True
    assert s.pulse_view("SPY", "2026-12-15", wait_s=0)["markers"] == rep["markers"]
    json.dumps(rep, allow_nan=False)
    assert s.pulse_view("SPY", "2026-12-13")["status"] == "no_session"           # 周日
    assert s.pulse_view("SPY", "2026-12-17")["status"] == "no_session"           # 未来
    assert s.pulse_view("SPY", "2026-12-14", wait_s=30)["status"] == "no_data"
    with pytest.raises(ValueError):
        s.pulse_view("SPY", "2026-13-40")


def test_pulse_tape_gap_requires_rewarm():
    s = svc(flow(OPEN, 20) + flow(OPEN + timedelta(minutes=40), 20), now=OPEN + timedelta(minutes=45), klines=FlatKlines())
    s._chains["SPY"] = (None, 700.0, NOW)
    out = s.pulse_view("SPY", wait_s=30)
    assert out["pulse"]["state"] == "WARMING" and out["pulse"]["reason"] == "tape_gap"
    s.now_fn = lambda: OPEN + timedelta(minutes=55)
    out = s.pulse_view("SPY", wait_s=30)
    assert out["pulse"].get("reason") != "tape_gap" and out["pulse"]["state"] != "WARMING"
    gap = [(OPEN + timedelta(minutes=m)).timestamp() * 1000 for m in (23.5, 47.5)]
    assert not [m for m in out["markers"] if gap[0] <= m["ts_ms"] <= gap[1]]


def test_pulse_replaced_rows_not_double_counted_and_above_ask_is_buy():
    from app.services.pulse_book import GexHistory, PulseBook
    st = FakeStore(flow(OPEN, 1, every=30, side="above_ask", aggregate_id="x"))
    b = PulseBook("SPY", "2026-12-15", max_dte=1, gex=GexHistory(None, "SPY", "2026-12-15", 0, 0))
    b.ingest(st)
    assert sum(v[0] for f in b.frames.values() for v in f.values()) == 50_000     # 同 id 在库里只剩最后一条
    assert {k[1] for f in b.frames.values() for k in f} == {"ask"}
    st.put(flow(OPEN, 0.1, every=30, side="below_bid", aggregate_id="x", premium_usd=80_000))
    b.ingest(st)
    net = {k[1]: v[0] for f in b.frames.values() for k, v in f.items() if v[0]}
    assert net == {"bid": 80_000}


def test_pulse_bulk_and_row_paths_agree(monkeypatch):
    import app.services.pulse_book as pb
    rows = flow(OPEN, 10) + flow(OPEN, 10, right="P", side="at_bid", min_dte=1) + flow(OPEN, 10, min_dte=7) + flow(OPEN, 10, leg_count=2)
    st = FakeStore(rows)

    def load():
        b = pb.PulseBook("SPY", "2026-12-15", max_dte=1, gex=pb.GexHistory(None, "SPY", "2026-12-15", 0, 0))
        b.ingest(st)
        return b
    a = load()
    monkeypatch.setattr(pb, "TAIL_ROWIDS", 100)
    monkeypatch.setattr(pb, "CHUNK_ROWIDS", 37)
    b = load()
    assert a.frames == b.frames and a.minutes == b.minutes and a.seen == b.seen
    assert {k[0] for f in a.frames.values() for k in f} == {"C", "P"}


def test_gex_history_is_causal(tmp_path):
    import numpy as np
    from app.services.pulse_book import GexHistory
    d = tmp_path / "cache" / "heatmap_v2" / "SPX" / "2026-12-15"
    d.mkdir(parents=True)
    for i, sign in ((5, 1.0), (10, -1.0)):
        np.savez(d / f"{i:03d}.npz", head=np.array([i, 7000.0, 1, 0]), strike=np.array([6990.0, 7000.0, 7010.0]), iv=np.full(3, .15),
                 rem=np.full(3, 300.0), Q=np.tile(np.array([[1.0], [5.0], [1.0]]) * sign, (1, 4)))
    (d / "011.npz").write_bytes(b"broken")
    g = GexHistory(tmp_path, "SPX", "2026-12-15", .04, .012)
    g.refresh()
    assert g.at(g.t0 + 60) is None
    assert g.at(g.t0 + 9 * 60)["net"] > 0 and g.at(g.t0 + 9 * 60)["nodes"][0] == 7000.0
    assert g.at(g.t0 + 12 * 60)["net"] < 0 and g.at(g.t0 + 60 * 60) is None        # 超过 30 分钟视为缺失
    assert g.at(g.t0 + 5 * 60 + 30) is None                     # 旧归档无来源时间：分钟桶 5 只在 09:36 之后可用
    assert g.at(g.t0 + 6 * 60)["verified"] is False


def test_pulse_worker_error_is_reported_then_recovers(monkeypatch):
    import app.services.micro_service as ms
    s = svc(flow(OPEN, 20))
    s._chains["SPY"] = (None, 700.0, NOW)
    good = s.store.query

    def bad(sql, params=()):
        raise sqlite3.OperationalError("disk I/O error")
    s.store.query = bad
    out = s.pulse_view("SPY", wait_s=30)
    assert out["status"] == "error" and out["error"] == "OperationalError: disk I/O error"
    s.store.query = good
    assert s.pulse_view("SPY", wait_s=30)["status"] == "error"                    # 冷却期内不反复重试，报错保持可见
    monkeypatch.setattr(ms, "PULSE_RETRY_S", 0.0)
    out = s.pulse_view("SPY", wait_s=30)                                          # 同一个工作线程仍活着
    assert out["status"] == "ok" and out["error"] is None


def test_pulse_progress_moves_while_reading_and_resumes_after_failure(monkeypatch):
    import app.services.pulse_book as pb
    monkeypatch.setattr(pb, "TAIL_ROWIDS", 10)
    monkeypatch.setattr(pb, "CHUNK_ROWIDS", 50)
    st = FakeStore(flow(OPEN, 20))

    def book():
        return pb.PulseBook("SPY", "2026-12-15", max_dte=1, gex=pb.GexHistory(None, "SPY", "2026-12-15", 0, 0))
    full = book()
    full.ingest(st)
    b, seen, good, boom = book(), [], st.query, {"at": 3}
    assert b.progress == 0.0 and b.stage == "queued"

    def spy(sql, params=()):
        if sql == pb.BULK_JSON:
            seen.append(b.progress)
            boom["at"] -= 1
            if boom["at"] == 0:
                raise sqlite3.OperationalError("locked")
        rows = good(sql, params)
        assert len(rows) <= 1                                                     # 每批只取一行：不逐行抢 GIL
        return rows
    st.query = spy
    with pytest.raises(sqlite3.OperationalError):
        b.ingest(st)
    b.ingest(st)
    assert b.frames == full.frames and b.minutes == full.minutes                  # 从断点续读，不漏不重
    assert seen == sorted(seen) and 0 < seen[-1] <= pb.READ_SHARE
    b.advance(NOW.timestamp(), lambda ts: 700.0)
    assert b.progress == 1.0 and b.stage == "done"
