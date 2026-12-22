"""第一批修复的三个盲区：未收盘分钟过滤、宿主机 TZ=UTC 的日期口径（到期无报价结算见 test_paper_trader）。"""
from __future__ import annotations

import ast
import math
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.engine.flow_events import closed_minutes, flow_events, live_flow_events
from app.timeutil import ET, wall

BASE = wall(datetime(2026, 12, 21, 9, 31, tzinfo=ET))


def _series(n=120):
    return [{"time": BASE + 60 * i, "hiro_usd": 1e6 * math.sin(i / 9) * (1 + i / 40)} for i in range(n)]


def _with_forming_spike(series, usd=30e6):
    """最后一分钟还在形成（分钟末标注 > 现在），且部分成交就是一个尖峰：直接算会冒出 FLOW_EXTREME_UP。"""
    forming = {"time": series[-1]["time"] + 60, "hiro_usd": series[-1]["hiro_usd"] + usd}
    return [*series, forming], forming["time"]


# ---------------- 未收盘分钟过滤 ----------------

def test_closed_minutes_uses_minute_end_labels():
    s = _series(3)  # 09:31 / 09:32 / 09:33（分钟末）
    assert [x["time"] for x in closed_minutes(s, BASE + 60 + 20)] == [BASE, BASE + 60]  # 09:32:20：09:33 那分钟未完
    assert closed_minutes(s, BASE + 120) == s                                           # 恰到分钟末：已走完


def test_forming_minute_cannot_create_or_repaint_flow_events():
    full, t_forming = _with_forming_spike(_series())
    naive = flow_events(full)
    assert any(e["time"] == t_forming and e["signal"] == "FLOW_EXTREME_UP" for e in naive)  # 不过滤 → 假事件
    now = t_forming - 40  # 该分钟只走了 20 秒
    live = live_flow_events(full, now)
    assert all(e["time"] < t_forming for e in live)
    assert live == flow_events(full[:-1])
    assert live_flow_events(full, t_forming) == naive  # 分钟走完才算


def test_paper_flow_markers_drop_forming_minute(monkeypatch):
    from app.paper_trader import service as svc
    from app.paper_trader.service import PaperService
    from app.timeutil import wall_to_utc

    full, t_forming = _with_forming_spike(_series())
    clock = [wall_to_utc(t_forming - 40)]
    monkeypatch.setattr(svc, "datetime", SimpleNamespace(
        now=lambda tz=None: datetime.fromtimestamp(clock[0], tz),
        fromtimestamp=datetime.fromtimestamp))
    flow = SimpleNamespace(snapshot=lambda t: {"status": "ok", "series": full})
    p = PaperService.__new__(PaperService)
    p._markers = {}
    marks = p.flow_markers(flow, "SPY")
    assert not any(m["signal"] == "FLOW_EXTREME_UP" and m["confirmed_ts"] == wall_to_utc(t_forming) for m in marks)
    assert p._markers["SPY"][0] == t_forming - 60  # 缓存键是最后一根已走完的分钟
    clock[0] = wall_to_utc(t_forming) + 1          # 分钟走完：事件按确认时刻出现
    marks = p.flow_markers(flow, "SPY")
    assert any(m["signal"] == "FLOW_EXTREME_UP" and m["confirmed_ts"] == wall_to_utc(t_forming) for m in marks)


# ---------------- 宿主机 TZ=UTC ----------------
# 模拟 UTC 云主机：2026-12-21 21:30 ET = 2026-12-22 02:30 UTC。naive now()/today() 给出 UTC 的「明天」，
# 代码必须用 datetime.now(ET).date() 才能得到美东交易日 12-21。

INSTANT = datetime(2026, 12, 22, 2, 30, tzinfo=timezone.utc)


class UtcHostDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return INSTANT.astimezone(tz) if tz is not None else INSTANT.replace(tzinfo=None)

    @classmethod
    def today(cls):
        return INSTANT.replace(tzinfo=None)


def test_utc_host_opend_chain_cache_keyed_by_et_day(monkeypatch):
    from app.providers import opend_limit

    monkeypatch.setattr(opend_limit, "datetime", UtcHostDatetime)
    ctx = SimpleNamespace(get_option_chain=lambda code, start, end: (0, f"{code}:{start}"))
    assert opend_limit.option_chain(ctx, 0, "US.SPY", "2026-12-21") == (0, "US.SPY:2026-12-21")
    assert list(opend_limit._state(ctx).cache) == [(date(2026, 12, 21), "US.SPY", "2026-12-21")]


def test_utc_host_zero_dte_filter_uses_et_day(monkeypatch):
    from app.engine import exposures
    from tests.synth import make_chain

    monkeypatch.setattr(exposures, "datetime", UtcHostDatetime)
    chain, _ = make_chain(datetime(2026, 12, 21, 15, 0, tzinfo=ET), [date(2026, 12, 21), date(2026, 12, 22)])
    kept, stats = exposures.preprocess(chain, 700.0, zero_dte_only=True)
    assert stats["kept"] > 0 and set(kept.expiry) == {date(2026, 12, 21)}  # UTC 日期 12-22 会选错到期日


def test_utc_host_paper_day_boundary_and_archive_cutoff(tmp_path):
    from app.paper_trader.engine import day_start
    from app.services.flow_archive import FlowArchiver

    assert datetime.fromtimestamp(day_start(INSTANT), ET) == datetime(2026, 12, 21, 0, 0, tzinfo=ET)
    store = SimpleNamespace(path=tmp_path / "ignition.db")
    arch = FlowArchiver(SimpleNamespace(lake_dir=tmp_path / "lake"), store, keep_days=3, now_fn=lambda: INSTANT.astimezone(ET))
    assert arch.cutoff() == "2026-12-17"  # 12-21 / 12-18 / 12-17 三个交易日（按美东日，不是 UTC 的 12-22）


SRC = [Path(__file__).resolve().parents[1] / d for d in ("app", "premarket_gex")]


def _naive_clock_calls(tree):
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)):
            continue
        owner = n.func.value.id if isinstance(n.func.value, ast.Name) else n.func.value.attr \
            if isinstance(n.func.value, ast.Attribute) else None
        name, nargs, kws = n.func.attr, len(n.args), {k.arg for k in n.keywords}
        if owner in ("date", "datetime") and name in ("today", "utcnow", "utcfromtimestamp"):
            yield n.lineno, f"{owner}.{name}()"
        elif owner == "datetime" and name == "now" and nargs == 0 and "tz" not in kws:
            yield n.lineno, "datetime.now()"
        elif owner == "datetime" and name == "fromtimestamp" and nargs == 1 and "tz" not in kws:
            yield n.lineno, "datetime.fromtimestamp(ts)"
        elif name == "astimezone" and nargs == 0 and "tz" not in kws:
            yield n.lineno, ".astimezone()"


def test_no_host_local_clock_calls_in_app():
    probe = "date.today(); datetime.now(); datetime.now(ET); datetime.fromtimestamp(t); x.astimezone(); x.astimezone(ET)"
    assert [w for _, w in _naive_clock_calls(ast.parse(probe))] == [
        "date.today()", "datetime.now()", "datetime.fromtimestamp(ts)", ".astimezone()"]
    bad = [f"{p.relative_to(p.parents[2])}:{ln} {what}" for d in SRC if d.is_dir() for p in d.rglob("*.py")
           for ln, what in _naive_clock_calls(ast.parse(p.read_text(encoding="utf-8-sig")))]
    assert bad == []
