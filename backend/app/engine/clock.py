"""交易分钟时钟：默认按 SPX（405 分钟），模块 1 个股和 ETF 传入 390 分钟。
中间交易日和结算时刻均取同一会话长度；此处不改变其它模块原有的半日市约定。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from functools import lru_cache

from app.timeutil import ET

MIN_PER_DAY = 405
YEAR_MIN = 102060
OPEN_T = time(9, 30)
SETTLE_T = time(16, 15)


@lru_cache(maxsize=1)
def _calendar():
    import exchange_calendars as xc
    return xc.get_calendar("XNYS")


@lru_cache(maxsize=4096)
def is_trading_day(d: date) -> bool:
    if d.weekday() >= 5:
        return False
    try:
        return bool(_calendar().is_session(d.isoformat()))
    except Exception:  # noqa: BLE001 — 超出日历范围：按工作日处理
        return True


def last_session_day(now: datetime) -> str:
    """最近一个已开始的交易日（当日 09:30 ET 之后算当日，否则往前找）。"""
    n = now.astimezone(ET)
    d = n.date() if n.time() >= OPEN_T else n.date() - timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d.isoformat()


def annual_minutes(ticker: str) -> int:
    return 252 * (405 if ticker.upper() in {'SPX', 'SPXW', 'XSP', 'NDX', 'RUT', 'VIX'} else 390)


@lru_cache(maxsize=4096)
def _session_close(day: date) -> datetime:
    return _calendar().session_close(day.isoformat()).to_pydatetime().astimezone(ET)


def pm_close_remaining(now: datetime) -> float:
    """Minutes until the actual regular-session close for a PM settlement."""
    n = now.astimezone(ET)
    day = n.date()
    if not is_trading_day(day):
        return 0.0
    start = max(n, datetime.combine(day, OPEN_T, ET))
    return max(0.0, (_session_close(day) - start).total_seconds() / 60.0)


def _today_remaining(now: datetime, session: int = MIN_PER_DAY) -> float:
    n = now.astimezone(ET)
    open_dt = datetime.combine(n.date(), OPEN_T, ET)
    settle_dt = open_dt + timedelta(minutes=session)
    if n <= open_dt:
        return float(session)
    if n >= settle_dt:
        return 0.0
    return (settle_dt - n).total_seconds() / 60.0


@lru_cache(maxsize=4096)
def _future_sessions(today: date, expiry: date) -> int:
    # Multiple fills share an expiry. Keep today's fractional minutes live.
    return sum(is_trading_day(today + timedelta(days=i))
               for i in range(1, (expiry - today).days + 1))


def remaining_minutes(expiry: date, now: datetime, session: int = MIN_PER_DAY) -> float:
    """到 expiry 结算时刻的剩余交易分钟（未加下界）。已过期返回 0。"""
    today = now.astimezone(ET).date()
    if expiry < today:
        return 0.0
    if expiry == today:
        return _today_remaining(now, session) if is_trading_day(today) else 0.0
    total = _today_remaining(now, session) if is_trading_day(today) else 0.0
    return total + session * _future_sessions(today, expiry)


def tau_years(expiry: date, now: datetime, mins_per_year: float = YEAR_MIN, *, pm_0dte: bool = False) -> float:
    """τ_eff = max(剩余分钟, 1) / mins_per_year（最后 5 分钟及之后锁定为至少 1 个交易分钟）。"""
    if pm_0dte and expiry == now.astimezone(ET).date():
        remaining = pm_close_remaining(now)
        return max(remaining, 1.0) / mins_per_year if remaining > 0 else 0.0
    return max(remaining_minutes(expiry, now, mins_per_year / 252), 1.0) / mins_per_year
