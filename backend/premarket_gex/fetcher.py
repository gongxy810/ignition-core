"""OpenD 抓取（同步，在工作线程里调用）。只用快照类接口：get_option_expiration_date / get_option_chain /
get_market_snapshot，不订阅、不占订阅额度，0 夜航社 units。

get_option_chain 走 app.providers.opend_limit.option_chain：与 8765 的主图链刷新、扫描池共享同一个限频器
（每 30 s ≤ 9 次）和当日缓存，所以两边不会互相挤爆额度；此外每只标的之间至少间隔 pace_s（3.1 s）。
"""
from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta

from app.engine.clock import is_trading_day
from app.providers.opend_limit import call_with_timeout, option_chain
from app.timeutil import ET

log = logging.getLogger(__name__)
SNAP_BATCH = 400
CHAIN_BAND = 0.12
FRESH_S = 15 * 60


def trading_days_between(a: date, b: date) -> int:
    n, d = 0, a
    while d < b:
        d += timedelta(days=1)
        n += is_trading_day(d)
    return n


def pick_expiry(dates: list[date], kind: str, today: date) -> date | None:
    """指数 / ETF：当日或之后最近的到期日（0DTE 优先）。个股：本周（≤ 周五）最后一个到期日；本周没有则取最近一个。只取一个，不跨期。"""
    fut = sorted(d for d in dates if d >= today)
    if not fut:
        return None
    if kind in ("index", "etf"):
        return fut[0]
    friday = today + timedelta(days=(4 - today.weekday()) % 7)
    week = [d for d in fut if d <= friday]
    return week[-1] if week else fut[0]


def _rows(df) -> list[dict]:
    return [] if df is None else df.to_dict("records") if hasattr(df, "to_dict") else list(df)


def _f(v) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x else None


class Fetcher:
    def __init__(self, ctx, sdk, settings, *, now_fn=None, pace_s: float = 3.1, sleep=time.sleep):
        self.ctx, self.sdk, self.s = ctx, sdk, settings
        self.now_fn = now_fn or (lambda: datetime.now(ET))
        self.pace_s, self.sleep = pace_s, sleep
        self.calls = {"expiry": 0, "chain": 0, "snapshot": 0}
        self.errors: dict[str, str] = {}
        self._last_chain = 0.0

    def _ok(self, ret) -> bool:
        return ret == self.sdk.RET_OK

    # ---------- 正股快照 ----------
    def underlyings(self, codes: dict[str, str]) -> dict[str, dict]:
        """{symbol: code} → {symbol: {last, prev_close, pre_price, update_time}}。一次请求（≤ 400 只）。"""
        if not codes:
            return {}
        self.calls["snapshot"] += 1
        ret, df = call_with_timeout(lambda: self.ctx.get_market_snapshot(list(codes.values())))
        if not self._ok(ret):
            raise RuntimeError(f"正股快照失败：{df}")
        back = {c: s for s, c in codes.items()}
        out = {}
        for r in _rows(df):
            s = back.get(r.get("code"))
            if s:
                out[s] = {"last": _f(r.get("last_price")), "prev_close": _f(r.get("prev_close_price")),
                          "pre_price": _f(r.get("pre_price")), "update_time": str(r.get("update_time") or "")}
        return out

    # ---------- 到期日 ----------
    def expiry(self, sym: str, kind: str, cands: list[str], today: date) -> tuple[str, date] | None:
        for code in cands:
            self.calls["expiry"] += 1
            try:
                ret, df = call_with_timeout(lambda c=code: self.ctx.get_option_expiration_date(c))
            except Exception as e:  # noqa: BLE001
                self.errors[sym] = f"到期日：{e}"
                continue
            if not self._ok(ret) or df is None or not len(df):
                continue
            dates = []
            for x in _rows(df):
                try:
                    dates.append(date.fromisoformat(str(x.get("strike_time"))[:10]))
                except ValueError:
                    continue
            e = pick_expiry(dates, kind, today)
            if e is not None:
                return code, e
        self.errors.setdefault(sym, "没有可用到期日")
        return None

    # ---------- 期权链（±12%）----------
    def chain(self, sym: str, code: str, expiry: date, ref: float, only: str | None = None) -> list[str]:
        wait = self.pace_s - (time.monotonic() - self._last_chain)
        if wait > 0:
            self.sleep(wait)
        self._last_chain = time.monotonic()
        self.calls["chain"] += 1
        try:
            ret, df = option_chain(self.ctx, self.sdk.RET_OK, code, expiry.isoformat())
            if not self._ok(ret) and ("频率" in str(df) or "frequen" in str(df).lower()):
                self.sleep(30.5)   # 撞到账户级限频（独立进程与 8765 不共享进程内限频器）：等一个窗口重试一次
                ret, df = option_chain(self.ctx, self.sdk.RET_OK, code, expiry.isoformat())
        except Exception as e:  # noqa: BLE001
            self.errors[sym] = f"期权链：{e}"
            return []
        if not self._ok(ret):
            self.errors[sym] = f"期权链：{df}"
            return []
        out = []
        for r in _rows(df):
            k = _f(r.get("strike_price"))
            c = str(r.get("code") or "")
            if k is None or not c or abs(k / ref - 1) > CHAIN_BAND:
                continue
            if only and only not in c:
                continue
            out.append(c)
        return out

    # ---------- 期权快照（400 只 / 批）----------
    def option_snapshots(self, codes: list[str]) -> dict[str, dict]:
        out = {}
        for i in range(0, len(codes), SNAP_BATCH):
            part = codes[i:i + SNAP_BATCH]
            self.calls["snapshot"] += 1
            try:
                ret, df = call_with_timeout(lambda p=part: self.ctx.get_market_snapshot(p))
            except Exception as e:  # noqa: BLE001
                self.errors[f"snapshot#{i // SNAP_BATCH}"] = str(e)
                continue
            if not self._ok(ret):
                self.errors[f"snapshot#{i // SNAP_BATCH}"] = str(df)
                continue
            for r in _rows(df):
                out[str(r.get("code"))] = r
        return out


def quote_ref(q: dict | None, now: datetime) -> tuple[float | None, str]:
    """参考价与来源：盘前 PRE（当日盘前成交价）/ 盘中 LIVE / 收盘后 CLOSE / 没有盘前成交 FALLBACK（前收）。"""
    if not q:
        return None, "MISSING"
    m = now.hour * 60 + now.minute
    today = now.date().isoformat()
    if is_trading_day(now.date()) and 240 <= m < 570:
        if q.get("pre_price") and q.get("update_time", "")[:10] == today:
            return q["pre_price"], "PRE"
        return q.get("prev_close"), "FALLBACK"
    if is_trading_day(now.date()) and 570 <= m < 960 and q.get("last"):
        return q["last"], "LIVE"
    return (q.get("last"), "CLOSE") if q.get("last") else (q.get("prev_close"), "FALLBACK")


def fresh(q: dict | None, now: datetime, limit_s: float = FRESH_S) -> bool:
    try:
        t = datetime.fromisoformat(str(q["update_time"])[:19]).replace(tzinfo=ET)
    except (KeyError, TypeError, ValueError):
        return False
    return t.date() == now.date() and 0 <= (now - t).total_seconds() <= limit_s


def bar_close_at(bars_fn, sym: str, day: str, hhmm: str = "15:55") -> float | None:
    """本地 1m K 线（KlineStore.bars，美东挂钟秒、分钟末标注）里某日某分钟的收盘价；没有该分钟则取之前最近一根。"""
    h, m = map(int, hhmm.split(":"))
    target = h * 3600 + m * 60
    best = None
    for b in bars_fn(sym, day) or []:
        t = int(b["time"]) % 86400
        if t <= target and (best is None or t >= best[0]):
            best = (t, _f(b.get("close")))
    return best[1] if best and target - best[0] <= 15 * 60 else None


def prev_session(today: date) -> date:
    d = today - timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d
