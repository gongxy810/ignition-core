"""最近交易日终态：休市 / 重启后信号面板不清空，新交易日首个 ok 结果才覆盖（临时目录，0 units）。"""
from __future__ import annotations

from datetime import datetime

from app.services.analytics_service import AnalyticsService
from app.services.replay_service import ReplayService
from app.timeutil import ET


def _an(settings, now):
    return AnalyticsService(settings, None, None, None, None, None, now_fn=lambda: now["t"])


def _ok(day: str, sig: str | None):
    det = {"5.2_hiro_divergence": {"status": "ok", "signal": {"signal": sig} if sig else None}}
    ev = [{"day": day, "ts": 1, "detector": "5.2_hiro_divergence", "signal": sig, "payload": {}}] if sig else []
    return {"ticker": "SPY", "status": "ok", "detectors": det, "events": ev, "new_events": ev}


def test_terminal_survives_close_and_restart(settings):
    now = {"t": datetime(2026, 12, 10, 15, 59, tzinfo=ET)}
    a = _an(settings, now)
    a._remember("SPY", "2026-12-10", now["t"], _ok("2026-12-10", "bearish_divergence"))
    now["t"] = datetime(2026, 12, 10, 17, 0, tzinfo=ET)
    v = a._signal_work("SPY")  # 盘后：不再返回空 detectors
    assert v["status"] == "closed" and v["detectors"]["5.2_hiro_divergence"]["status"] == "ok"
    assert [e["signal"] for e in v["events"]] == ["bearish_divergence"]
    assert v["terminal"]["day"] == "2026-12-10" and "new_events" not in v

    now["t"] = datetime(2026, 12, 12, 11, 0, tzinfo=ET)  # 周六重启：从落盘恢复
    b = _an(settings, now)
    v = b._signal_work("SPY")
    assert v["status"] == "closed" and v["terminal"]["day"] == "2026-12-10" and len(v["events"]) == 1


def test_new_session_overwrites_terminal(settings):
    now = {"t": datetime(2026, 12, 10, 15, 0, tzinfo=ET)}
    a = _an(settings, now)
    a._remember("SPY", "2026-12-10", now["t"], _ok("2026-12-10", "bearish_divergence"))
    now["t"] = datetime(2026, 12, 11, 9, 31, tzinfo=ET)
    assert a._signal_work("SPY")["terminal"]["day"] == "2026-12-10"  # 新交易日预热中：仍是上日终态
    a._remember("SPY", "2026-12-11", now["t"], _ok("2026-12-11", None))
    v = a.terminal_view("SPY", "closed")
    assert v["terminal"]["day"] == "2026-12-11" and v["events"] == []
    assert _an(settings, now).terminal["SPY"]["day"] == "2026-12-11"


def test_no_terminal_is_empty_not_invented(settings):
    a = _an(settings, {"t": datetime(2026, 12, 12, 11, 0, tzinfo=ET)})
    v = a.terminal_view("SPY", "closed")
    assert v["detectors"] == {} and v["events"] == [] and "terminal" not in v


def test_replay_day_roll_keeps_old_until_swap(settings):
    now = {"t": datetime(2026, 12, 10, 12, 0, tzinfo=ET)}
    rp = ReplayService(settings, None, None, now_fn=lambda: now["t"])
    days = ["2026-12-09"]
    rp._candidates = lambda: days
    rp._load_cache = lambda t: None
    rp._compute = lambda t: {"ticker": t, "day": rp.day, "signals": {"events": []}}
    rp._load_day()
    assert rp.day == "2026-12-09" and rp.data["SPY"]["day"] == "2026-12-09"

    now["t"] = datetime(2026, 12, 10, 16, 5, tzinfo=ET)  # 收盘后：当日成为最近交易日
    days.append("2026-12-10")
    seen = []

    def slow(t):
        seen.append(rp.data["SPY"]["day"])  # 计算期间旧数据仍可见
        return {"ticker": t, "day": "2026-12-10", "signals": {"events": []}}
    rp._compute = slow
    rp._load_day()
    assert set(seen) == {"2026-12-09"} and rp.data["SPY"]["day"] == "2026-12-10" and rp.status == "ready"
    assert rp.meta("SPY")["day"] == "2026-12-10"
