"""分析编排：docs/specs/module3-5-surface-signals.md §6/§7（无新公式；公式在 engine/surface、realized、expected_move、baseline、signals）。

计算位置（总纲：主循环 / HTTP 不做重型计算）：
- 链刷新后（ChainService 监听器）：曲面校准 + EM + 钉住输入 → asyncio.to_thread。
- 每 60 s：日线/锥/噪音带/VWAP/分钟 GK/5 分钟桶 → to_thread；完成桶 upsert 到 tod_bucket（写线程队列）。
- 每 SIGNAL_EVAL_S：用缓存输入评估 5.1–5.4 → to_thread；新触发写 signal_events 并 publish `signals:{T}`。
HTTP 只读本服务的内存缓存。
"""
from __future__ import annotations

from bisect import bisect_right
from app.engine.clock import annual_minutes

import asyncio
import logging
import json
import threading
import time as _time
from collections import deque
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import numpy as np

from app.bus import Hub
from app.config import Settings
from app.engine import baseline as bl
from app.engine import expected_move as emm
from app.engine import realized as rv
from app.engine import signals as sg
from app.engine import signal_inputs as si
from app.engine.clock import _calendar, is_trading_day, tau_years
from app.engine.exposures import exposures, preprocess, q_hat, taus
from app.engine.vanna_local import local_vex_1vol_usd
from app.engine.sweep_proxy import sweep_proxy_fills
from app.services.orderflow_service import sweep_ready_from
from app.engine.surface import compute_surface, interp_params, sigma_at, sigma_atm
from app.timeutil import ET

log = logging.getLogger(__name__)

DDL = (
    "CREATE TABLE IF NOT EXISTS signal_iv(ticker TEXT, day TEXT, minute INTEGER, source TEXT, ts REAL, "
    "atm_0dte REAL, atm_ref REAL, atm_ref_label TEXT, PRIMARY KEY(ticker,day,minute,source))",
    "CREATE TABLE IF NOT EXISTS vex_history(ticker TEXT, day TEXT, ts INTEGER, vex_1vol_usd REAL, source TEXT, spot REAL,"
    " PRIMARY KEY(ticker, day, ts, source))",
    "CREATE TABLE IF NOT EXISTS tod_bucket(ticker TEXT, day TEXT, metric TEXT, bucket INTEGER, value REAL,"
    " PRIMARY KEY(ticker, day, metric, bucket))",
    "CREATE TABLE IF NOT EXISTS signal_events(ticker TEXT, day TEXT, ts INTEGER, signal TEXT, payload TEXT,"
    " PRIMARY KEY(ticker, day, ts, signal))",
    "CREATE TABLE IF NOT EXISTS signal_triggers(ticker TEXT, day TEXT, ts INTEGER, uid TEXT, module TEXT,"
    " detector TEXT, signal TEXT, direction TEXT, key_label TEXT, key_value REAL, price REAL, payload TEXT,"
    " PRIMARY KEY(ticker, day, ts, signal, uid))",
)
SIGNAL_HOLD_S = 120          # 触发后至少保持展示的秒数（60–180 s 区间）
TRIGGER_HISTORY_MAX = 300
TRIGGER_MERGE_S = 120        # 同一信号在此窗口内反复命中 → 合并为一条（刷新最后命中 / 峰值）
TRIGGER_ACTIVE_S = 5         # 最近 5 s 仍在命中 = 「活跃」
# 每类信号的「关键触发值」：(标签, payload 字段)
KEY_VALUE = {
    "5.1": ("Z(HIRO0DTE)", "z_hiro_0dte"), "5.2": ("VWAP Z", "vwap_z"),
    "5.3": ("被动买盘$", "dealer_passive_buy_15m_usd"), "5.4": ("IV压降pts", "iv_crush_pts"),
}
FLOW_METRICS = {"hiro_0dte_5m": "hiro_0dte_usd", "hiro_5m": "hiro_usd", "tide_5m": None}  # tide = ncp_otm − npp_otm
HIST_DAYS_MAX = 252 + 95


@lru_cache(maxsize=512)
def is_half_day(d: date) -> bool:
    try:
        close = _calendar().session_close(d.isoformat()).tz_convert(ET)
        return close.time() < time(16, 0)
    except Exception:  # noqa: BLE001
        return False


def _wall_day(t: int) -> str:
    return datetime.fromtimestamp(int(t), timezone.utc).date().isoformat()


def _sod(t: int) -> int:
    return int(t) % 86400


def _cum_at(series: list[dict], key, t: int) -> float | None:
    """series 按时间升序的累计值；取 ≤ t 的最后一点（无则 0，若 series 为空则 None）。"""
    if not series:
        return None
    i = bisect_right(series, t, key=lambda row: row["time"])
    return key(series[i - 1]) if i else 0.0


def _tide(s: dict, suffix="_otm") -> float | None:
    call, put = (si.number(s.get(k + suffix)) for k in ("ncp", "npp"))
    return call - put if call is not None and put is not None else None


@lru_cache(maxsize=32)
def _baseline_sessions(today: str) -> tuple[str, ...]:
    """Last twenty full exchange sessions, never backfill a missing bucket from day 21."""
    d = date.fromisoformat(today)
    dates = []
    while len(dates) < bl.W_DAYS:
        d -= timedelta(days=1)
        if is_trading_day(d) and not is_half_day(d):
            dates.append(d.isoformat())
    return tuple(reversed(dates))


class AnalyticsService:
    def __init__(self, settings: Settings, hub: Hub, klines, flow, chain, store, *, dealer=None, now_fn=None):
        self.s, self.hub, self.klines, self.flow, self.chain, self.store, self.dealer = (
            settings, hub, klines, flow, chain, store, dealer)
        self.now_fn = now_fn or (lambda: datetime.now(ET))
        self._lock = threading.Lock()
        self._signal_sent = {}
        self._em_locks = {}
        self._stop = asyncio.Event()
        self.surface: dict[str, dict] = {}
        self.em: dict[str, dict] = {}
        self.pin: dict[str, dict] = {}
        self.minute: dict[str, dict] = {}
        self.signals: dict[str, dict] = {}
        self.vendor_heatmap = self.structure = self.expo = self.heatmap = None
        self._iv_loaded = {}
        self.events: dict[str, list] = {}
        self._iv_hist: dict[str, deque] = {}
        self._hist_cache: dict[tuple, object] = {}
        self._cooldown: dict[tuple, float] = {}
        self.runs = {"chain": 0, "minute": 0, "signal": 0}
        self.errors: dict[str, str] = {}
        # 最近交易日终态（信号面板）：内存 + DATA_ROOT/cache/terminal/signals_{T}.json；新交易日首个 ok 结果才覆盖
        self.terminal: dict[str, dict] = {}
        self._term_saved: dict[str, tuple] = {}
        self._load_terminal()
        self._input_cache = {}
        self._whales = {}
        self._oi_checks = {}
        self._sweep_cache = {}
        self._last_tape = {}
        self.q_bounds = {}
        self._proxy_state: dict = {}              # 鲸鱼扫单代理：(ticker, day) → {rowid, fills, at, result}
        self.vex_local: dict[str, dict] = {}     # 5.4：本地 BS 公式算的 VEX$,1vol（链刷新时更新）
        self.triggers: dict[str, list] = {}      # 当日已触发信号历史（含秒级时间、关键值），重启从 SQLite 恢复
        self._trig_day: dict[str, str] = {}
        for ticker, term in self.terminal.items():
            self.events[ticker] = list(term["result"].get("events", []))
            for e in self.events[ticker]:
                if e["detector"] == "5.1_gamma_squeeze":
                    self._cooldown[ticker, e["payload"]["direction"]] = e["ts"]

    # ------------------------------------------------------------ schema
    def ensure_schema(self):
        return self.store.submit(lambda c: [c.execute(x) for x in DDL])

    positions_fn = None      # main.py 注入：t → DayPositions | None（只读取已有状态，不触发补算）

    def _positions_of(self, t):
        try:
            return self.positions_fn(t) if self.positions_fn else None
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------ 链刷新后
    async def on_chain(self, ticker, chain, spot, lv, now) -> None:
        res = await asyncio.to_thread(self._chain_work, ticker, chain, spot, lv, now)
        self.runs["chain"] += 1
        self.hub.publish(f"surface:{ticker}", {"type": "surface", "ticker": ticker, "surface": _surface_slim(res)})
        em = await self._update_em(ticker)
        self.hub.publish(f"em:{ticker}", {"type": "em", "ticker": ticker, "em": em})

    def _chain_work(self, t, chain, spot, lv, now) -> dict:
        surf = compute_surface(chain, spot, now, r=self.s.RATE_R, events=self.s.event_dates())
        today = now.astimezone(ET).date()
        self._record_iv(t, surf, now, "chain")
        pin = self._pin_inputs(chain, spot, now, t)
        # 5.4 Vanna：本地 BS 公式直接用链快照算 VEX$,1vol（chain 总计缺失时兜底），并落 vex_history 供盘后回测
        try:
            lv_vex = local_vex_1vol_usd(chain, spot, now, r=self.s.RATE_R, q=self.s.div_yield(t), mins_per_year=annual_minutes(t),
                                        positions=self._positions_of(t))
        except Exception as e:  # noqa: BLE001
            lv_vex = {"status": "unavailable", "value": None, "detail": f"{type(e).__name__}: {e}"}
        if lv_vex.get("value") is not None:
            self.vex_local[t] = {"day": today.isoformat(), "ts": now.timestamp(), "value": lv_vex["value"]}
            if self.store is not None:
                self.store.submit_sql("INSERT OR REPLACE INTO vex_history(ticker,day,ts,vex_1vol_usd,source,spot) VALUES(?,?,?,?,?,?)",
                                      (t, today.isoformat(), int(now.timestamp()), lv_vex["value"],
                                       "local_bs" if lv_vex.get("source") != "orderflow" else "local_bs_orderflow", spot))
        with self._lock:
            self.surface[t] = {**surf, "day": today.isoformat(), "ticker": t, "chain_spot": spot, "chain": chain}
            self.pin[t] = dict(pin, day=today.isoformat())
        # ToD 记录：链口径指标（CHEX$15m、OTM Liquidity）
        b = self._bucket_now(now)
        if b is not None:
            day = today.isoformat()
            rows = [(t, day, "chex_15m", b, si.number(((lv or {}).get("totals") or {}).get("chex_usd")))]
            liq = ((surf.get("nearest") or {}).get("liquidity") or {})
            if liq.get("status") == "ok":
                rows += [(t, day, "liq_otm_call", b, liq.get("otm_call")), (t, day, "liq_otm_put", b, liq.get("otm_put"))]
            self._upsert_buckets([r for r in rows if r[4] is not None])
        return self.surface[t]

    def _record_iv(self, t, surf, at, source):
        if not surf or surf.get("status") != "ok" or self._min_of_day(at) is None:
            return
        day = at.astimezone(ET).date().isoformat()
        ts = at.timestamp()
        with self._lock:
            history = self._iv_hist.setdefault(t, deque(maxlen=3602))
            if any(x["ts"] == ts and x.get("source") == source for x in list(history)[-3:]):
                return
        atm0 = near = label = None
        for sl in surf.get("slices") or []:
            expiry = sl.get("expiry")
            iv = si.number((sl.get("skew") or {}).get("atm_iv"))
            if not expiry or not iv or iv <= 0 or sl.get("status", "ok") != "ok":
                continue
            if expiry == day:
                atm0 = iv
            elif expiry > day and near is None:
                near, label = iv, "nearest:" + expiry
        term = surf.get("term") or {}
        atm30 = si.number(term.get("atm_30d")) or si.number(
            ((term.get("tenors") or {}).get("30d") or {}).get("atm_iv"))
        if atm30 and atm30 > 0:
            near, label = atm30, "30d"
        if atm0 is None and near is None:
            return
        point = dict(ts=ts, source=source, atm_0dte=atm0, atm_ref=near, atm_ref_label=label)
        with self._lock:
            history.append(point)
        if self.store is not None:
            self.store.submit_sql(
                "INSERT INTO signal_iv VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(ticker,day,minute,source) "
                "DO UPDATE SET ts=excluded.ts, atm_0dte=excluded.atm_0dte, atm_ref=excluded.atm_ref, "
                "atm_ref_label=excluded.atm_ref_label WHERE excluded.ts>signal_iv.ts",
                (t, day, int(ts // 60), source, ts, atm0, near, label))

    def _refresh_iv(self, t, now):
        day = now.astimezone(ET).date().isoformat()
        if self.store is not None and self._iv_loaded.get(t) != day:
            rows = self.store.query(
                "SELECT ts,source,atm_0dte,atm_ref,atm_ref_label FROM signal_iv "
                "WHERE ticker=? AND day=? AND ts BETWEEN ? AND ? ORDER BY ts",
                (t, day, now.timestamp() - 2400, now.timestamp()))
            with self._lock:
                hist = self._iv_hist.setdefault(t, deque(maxlen=3602))
                known = {(x["ts"], x.get("source")) for x in hist}
                hist.extend(dict(x) for x in rows if (x["ts"], x["source"]) not in known)
            self._iv_loaded[t] = day
            self.store.submit_sql("DELETE FROM signal_iv WHERE ticker=? AND day<?", (t, day))
        # Read the existing WS/OpenD surface publication without subscribing or polling.
        msg = self.hub.latest(f"volsurf:{t}") if self.hub else None
        view = (msg or {}).get("surface") or {}
        if view.get("day") != day or not view.get("at"):
            return
        try:
            at = datetime.fromisoformat(view["at"])
        except (ValueError, TypeError):
            return
        if at.tzinfo and 0 <= now.timestamp() - at.timestamp() <= 360:
            self._record_iv(t, view, at, "volsurf")

    def _pin_inputs(self, chain, spot, now, t) -> dict:
        """§5.3 [工程口径]：K_pin = 当日到期 ±EM_1SD 内 GEX$,1% 最大正值行权价；R_top3_OI = 当日到期前三大 OI 占比。"""
        today = now.astimezone(ET).date()
        if chain is None or not spot or spot <= 0 or getattr(chain, "oi", None) is None:
            return {"status": "unavailable"}
        m = np.array([e == today for e in chain.expiry], dtype=bool)
        if not m.any():
            return {"status": "unavailable", "detail": "无当日到期"}
        c0, _ = preprocess(chain.take(m), spot)
        if len(c0) == 0 or not np.isfinite(c0.oi).all() or np.any(c0.oi < 0):
            return {"status": "unavailable"}
        ex = exposures(c0, spot, q_hat(c0, "naive"), taus(c0, now, annual_minutes(t)), mins_per_year=annual_minutes(t), r=self.s.RATE_R, q=self.s.div_yield(t))
        ks, g = ex["strikes"], ex["by_strike"]["gex_usd_1pct"]
        oi_k = {}
        for k, oi in zip(c0.strike, c0.oi):
            oi_k[float(k)] = oi_k.get(float(k), 0.0) + float(oi)
        tot = sum(oi_k.values())
        top3 = sum(sorted(oi_k.values(), reverse=True)[:3])
        return {"status": "ok", "strikes": ks.tolist(), "gex": g.tolist(),
                "r_top3_oi": (top3 / tot) if tot > 0 else None}

    # ------------------------------------------------------------ EM
    async def _update_em(self, t: str) -> dict:
        # Serialize chain and minute refreshes for one symbol without blocking WS.
        async with self._em_locks.setdefault(t, asyncio.Lock()):
            return await asyncio.to_thread(self._compute_em, t)

    def _compute_em(self, t: str) -> dict:
        now = self.now_fn()
        with self._lock:
            surf = self.surface.get(t)
            mi = self.minute.get(t) or {}
        if not surf or surf.get("status") != "ok":
            res = {"ticker": t, "status": "no_source" if not self.s.has_option_chain(t) else "unavailable"}
            self.em[t] = res
            return res
        lv = self._levels(t)
        S = self._spot(t) or surf["spot"]
        today = now.astimezone(ET).date()
        friday = today + timedelta(days=(4 - today.weekday()) % 7)
        out = {"ticker": t, "status": "ok", "computed_at": now.isoformat(), "spot": S, "horizons": {}}
        for name, exp in (("today_close", today), ("week_friday", friday)):
            sl = next((x for x in surf["slices"] if x.get("status") == "ok" and x["expiry"] == exp.isoformat()), None)
            if sl is None:
                out["horizons"][name] = {"status": "unavailable", "expiry": exp.isoformat()}
                continue
            p, sk = sl["essvi"], sl["skew"]
            F = sl["forward"]["F"]
            blk = emm.em_block(S=S, F=F, tau=sl["tau"], r=self.s.RATE_R, sig_atm=sk["atm_iv"], sig_25c=sk["iv_25c"],
                               sig_25p=sk["iv_25p"])
            disc = self._discrete(surf["chain"], exp, F)
            K0 = disc.pop("K0", None)
            g = None
            if K0 is not None:
                kk = float(np.log(K0 / F))
                g = emm.gtbr(S=S, K0=K0, tau=sl["tau"], iv_c=sigma_at(p, kk), iv_p=sigma_at(p, kk), r=self.s.RATE_R,
                             q=self.s.div_yield(t), sig_gk_30m=mi.get("gk_30m"))
            out["horizons"][name] = {"status": "ok", "expiry": exp.isoformat(), **blk, "discrete": disc, "gamma_theta": g,
                                     "confluence": emm.confluence(blk["rails"], lv.get("call_wall"), lv.get("put_wall"))}
        self.em[t] = out
        return out

    @staticmethod
    def _discrete(chain, exp: date, F: float) -> dict:
        m = np.array([e == exp for e in chain.expiry], dtype=bool)
        if not m.any():
            return {}
        K, call, bid, ask = chain.strike[m], chain.is_call[m], chain.bid[m], chain.ask[m]
        ks = np.unique(K)
        i0 = int(np.argmin(np.abs(ks - F)))
        mid = lambda k, c: next((float((b + a) / 2) for kk, cc, b, a in zip(K, call, bid, ask)  # noqa: E731
                                 if kk == k and cc == c and b > 0), None)
        mc0, mp0 = mid(ks[i0], True), mid(ks[i0], False)
        mcu = mid(ks[i0 + 1], True) if i0 + 1 < len(ks) else None
        mpd = mid(ks[i0 - 1], False) if i0 >= 1 else None
        return {"K0": float(ks[i0]), **emm.discrete_estimates(mc0, mp0, mcu, mpd)}

    # ------------------------------------------------------------ 每分钟
    async def minute_job(self) -> None:
        for t in self.s.TICKERS:
            try:
                await asyncio.to_thread(self._minute_work, t)
                if self.surface.get(t):
                    await self._update_em(t)
                self.errors.pop(f"minute:{t}", None)
            except Exception as e:  # noqa: BLE001
                self.errors[f"minute:{t}"] = f"{type(e).__name__}: {e}"
                log.warning("分钟任务失败 %s: %s", t, e)
        self.runs["minute"] += 1

    def invalidate_history(self, t: str, _day: str = "") -> None:
        """历史 K 线被补齐后：丢掉该标的按日缓存的历史统计，下一分钟重算。"""
        self._hist_cache = {k: v for k, v in self._hist_cache.items() if not (k[0] == "hist" and k[1] == t)}

    def _history(self, t: str, today: str) -> dict:
        key = ("hist", t, today)
        if key in self._hist_cache:
            return self._hist_cache[key]
        prior = sorted(d for d in self.klines.days(t) if d < today)
        days = prior[-HIST_DAYS_MAX:]
        year, week, _ = date.fromisoformat(today).isocalendar()
        weeks = {}
        for d in prior:
            y, w, _ = date.fromisoformat(d).isocalendar()
            if year - 10 <= y < year and w == week:
                weeks.setdefault(y, []).append(d)
        weekly = []
        for dates in weeks.values():
            first, last = (rv.daily_ohlc(self.klines.bars(t, d)) for d in (dates[0], dates[-1]))
            if first and last and len(dates) >= 3 and first["open"] > 0:
                weekly.append(last["close"] / first["open"] - 1)
        daily, bars_by_day = [], {}
        for d in days:
            bars = self.klines.bars(t, d)
            o = rv.daily_ohlc(bars)
            if o is None:
                continue
            daily.append({"day": d, **o})
            bars_by_day[d] = bars
        sessions = _baseline_sessions(today)
        noise_days = [bars_by_day.get(d, []) for d in sessions[-bl.NOISE_DAYS:]]
        vol_hist: dict[int, list[float]] = {}
        dvol_ok = t not in ("SPX",)
        if dvol_ok:
            for d in sessions:
                bv = bl.bucket_values(bars_by_day.get(d, []), lambda b: b.get("volume"))
                for k in range(bl.N_BUCKETS):
                    vol_hist.setdefault(k, []).append(bv.get(k))
        res = {"daily": daily, "weekly": weekly, "noise_days": noise_days, "prev_close": daily[-1]["close"] if daily else None,
               "vol_hist": vol_hist, "cone": rv.cone(daily), "vol_q": rv.yz_percentile(daily)}
        self._hist_cache = {k: v for k, v in self._hist_cache.items() if k[2] == today}
        self._hist_cache[key] = res
        return res

    def _flow_hist(self, t: str, metric: str, today: str) -> dict[int, list[float]]:
        key = ("flow", t, today, metric)
        if key in self._hist_cache:
            return self._hist_cache[key]
        sessions = _baseline_sessions(today)
        rows = self.store.query("SELECT day, bucket, value FROM tod_bucket WHERE ticker=? AND metric=? "
                                "AND day>=? AND day<? ORDER BY day", (t, metric, sessions[0], today))
        out: dict[int, list[float]] = {}
        for r in rows:
            if r["day"] not in sessions:
                continue
            out.setdefault(int(r["bucket"]), []).append(r["value"])
        self._hist_cache[key] = out
        return out

    def _minute_work(self, t: str) -> None:
        now = self.now_fn()
        today = now.astimezone(ET).date().isoformat()
        h = self._history(t, today)
        bars = self.klines.bars(t, today)
        vw = rv.vwap(bars, time_weighted_fallback=True)   # SPX / 无量 → 典型价时间加权均价，不让 5.x 因缺 VWAP 卡死
        noise = bl.noise_area(bars, h["noise_days"], h["prev_close"], min_days=self._tod_min())
        vol_today = bl.bucket_values(bars, lambda b: b.get("volume")) if t != "SPX" else {}
        dollar = bl.bucket_values(bars, lambda b: None if b.get("volume") is None else b["close"] * b["volume"])
        cur_b = self._bucket_now(now)
        if cur_b is not None:
            chex = (self._levels(t).get("totals") or {}).get("chex_usd")
            if chex is not None:
                self._upsert_buckets([(t, today, "chex_15m", cur_b, chex)])
        done = [k for k in dollar if cur_b is None or k < cur_b]
        flow_b = self._flow_buckets(t, today)
        if flow_b:
            rows = [(t, today, m, b, v) for m, d in flow_b.items() for b, v in d.items() if cur_b is None or b < cur_b]
            self._upsert_buckets(rows)
        inputs = self._inputs(t, today)
        snap = (self.flow.snapshot(t) if self.flow else None) or {}
        option_z = dict(inputs.get("option_z") or snap.get("option_z") or {})
        factors = dict(inputs.get("option_factors") or snap.get("option_factors") or {})
        if factors and cur_b is not None and not is_half_day(date.fromisoformat(today)):
            factors.setdefault("dex", (self._levels(t).get("totals") or {}).get("dex_usd"))
            rows = []
            for name in ("dex", "flowratio", "rr25_change", "near_call_change"):
                value = factors.get(name)
                if value is None:
                    continue
                metric = "q_" + name
                hist = self._flow_hist(t, metric, today).get(cur_b)
                option_z[name] = bl.tod_z(value, hist, log_transform=False, min_samples=self._tod_min())["z"]
                rows.append((t, today, metric, cur_b, value))
            self._upsert_buckets(rows)
        scores = bl.q_scores(h["vol_q"], [d["close"] for d in h["daily"]], option_z,
                             h["weekly"], inputs.get("q_bounds", self.q_bounds.get(t)))
        res = {
            "scores": scores, "computed_at": now.isoformat(), "day": today, "bars": len(bars),
            "vwap": vw, "noise": noise, "gk_30m": rv.minute_gk(bars, 30), "gk_intraday": rv.minute_gk(bars),
            "cone": h["cone"], "vol_q": h["vol_q"], "prev_close": h["prev_close"],
            "vol_today": vol_today, "vol_hist": h["vol_hist"],
            "avg_5m_dollar_vol": float(np.mean([dollar[k] for k in done])) if done else None,
            "flow_buckets": flow_b,
            "flow_hist": {m: self._flow_hist(t, m, today) for m in ("hiro_0dte_5m", "hiro_5m", "tide_5m", "chex_15m",
                                                                     "liq_otm_call", "liq_otm_put",
                                                                     "sweep_prem_call", "sweep_prem_put")},
            "half_day": is_half_day(date.fromisoformat(today)),
            "today_bars": bars,
        }
        with self._lock:
            self.minute[t] = res

    def _flow_buckets(self, t: str, today: str) -> dict[str, dict[int, float]]:
        snap = self.flow.snapshot(t) if self.flow else None
        series = [s for s in (snap or {}).get("series", []) if _wall_day(s["time"]) == today]
        if not series:
            return {}
        out: dict[str, dict[int, float]] = {m: {} for m in FLOW_METRICS}
        prev = {m: 0.0 for m in FLOW_METRICS}
        last_b: dict[str, float] = {}
        for s in series:
            sod = _sod(s["time"])
            if sod < bl.RTH_OPEN_SOD + 60:  # 开盘前最后一个累计值作第 0 桶基数
                for m, k in FLOW_METRICS.items():
                    prev[m] = _tide(s) if k is None else si.number(s.get(k))
                continue
            if sod > 16 * 3600:
                continue
            b = bl.bucket_of(bl.minute_of_day(sod))
            for m, k in FLOW_METRICS.items():
                v = _tide(s) if k is None else si.number(s.get(k))
                last_b[(m, b)] = v
        # 每桶 = 桶末累计 − 上一桶末累计（桶内无成交则不出值）
        for m in FLOW_METRICS:
            for b in range(bl.N_BUCKETS):
                if (m, b) in last_b:
                    if last_b[(m, b)] is not None and prev[m] is not None:
                        out[m][b] = last_b[(m, b)] - prev[m]
                    prev[m] = last_b[(m, b)]
        return out

    # ------------------------------------------------------------ 信号
    async def signal_job(self, tickers=None) -> None:
        for t in (self.s.TICKERS if tickers is None else tickers):
            try:
                res = await asyncio.to_thread(self._signal_work, t)
            except Exception as e:  # noqa: BLE001
                self.errors[f"signal:{t}"] = f"{type(e).__name__}: {e}"
                continue
            self.errors.pop(f"signal:{t}", None)
            if res is None:
                continue
            prev = self.signals.get(t)
            self.signals[t] = res
            if self.vendor_heatmap is not None:
                self.vendor_heatmap.signal(t, res.get('detectors') or {})
            now = asyncio.get_running_loop().time()
            if (prev is None or _sig_key(prev) != _sig_key(res) or res.get("new_events")
                    or now - self._signal_sent.get(t, -1e9) >= 2):
                self._signal_sent[t] = now
                self.hub.publish(f"signals:{t}", {"type": "signals", "ticker": t, "signals": _signals_slim(res)})
        if tickers is None or not set(tickers).isdisjoint({"SPX", "SPY", "QQQ"}):
            self.runs["signal"] += 1
        else:
            self.runs["watch_signal"] = self.runs.get("watch_signal", 0) + 1

    SPARSE_METRICS = ("liq_otm_call", "liq_otm_put", "chex_15m")

    def _hist_for(self, mi: dict, metric: str, b: int):
        """同桶历史。链口径指标（流动性 / CHEX）按链快照落库、覆盖稀疏：临时基线期（TOD_MIN_SAMPLES < 20）且同桶样本
        不足时，并入相邻 ±1 个 5 分钟桶的历史（这些指标随时间缓变）；满 20 日或同桶够用时严格同桶，规格口径不变。"""
        hm = (mi["flow_hist"].get(metric) or {})
        same = hm.get(b)
        need = self._tod_min()
        if metric not in self.SPARSE_METRICS or need >= bl.W_DAYS or len(same or []) >= need:
            return same
        pooled = [x for bb in (b - 1, b, b + 1) for x in (hm.get(bb) or [])]
        return pooled or same

    def _tod_min(self) -> int:
        return int(getattr(self.s, "TOD_MIN_SAMPLES", bl.W_DAYS) or bl.W_DAYS)

    def _min_of_day(self, now: datetime) -> int | None:
        n = now.astimezone(ET)
        if not is_trading_day(n.date()):
            return None
        m = int((n - datetime.combine(n.date(), time(9, 30), ET)).total_seconds() // 60)
        return m if 0 <= m < (210 if is_half_day(n.date()) else 390) else None

    def _bucket_now(self, now: datetime) -> int | None:
        m = self._min_of_day(now)
        return None if m is None else bl.bucket_of(m)

    def _spot(self, t: str) -> float | None:
        q = self.hub.latest(f"quote:{t}") if self.hub else None
        try:
            v = float(q["quote"]["last_price"]) if q else None
            return v if v and np.isfinite(v) and v > 0 else None
        except (KeyError, TypeError, ValueError):
            return None

    def _levels(self, t: str) -> dict:
        day = self.now_fn().astimezone(ET).date()
        dealer = self.dealer.levels(t) if self.dealer and t in self.s.dealer_gex_tickers() else None
        chain = self.chain.levels(t) if self.chain else None
        structure = self.structure.view(t) if self.structure else None
        frame = self.expo.latest_frame(t) if self.expo else None
        vendor = self.vendor_heatmap.profiles.get(t) if self.vendor_heatmap else None
        local = self.heatmap.signal_profile(t, day.isoformat()) if self.heatmap else None
        lvx = self.vex_local.get(t)
        fresh = lvx is not None and lvx["day"] == day.isoformat() and self.now_fn().timestamp() - lvx["ts"] <= 900
        return si.merge_levels(day, dealer, chain, structure, frame, vendor, local,
                               {"vex_1vol_usd": lvx["value"]} if fresh else None)

    def _inputs(self, t, day):
        """Optional atomic DATA_ROOT/module5/YYYY-MM-DD/TICKER.json snapshot.
        sweep_fills: complete RTH tape (see cluster_sweeps), option_z: four standardized
        factors, occ: {trade_day, oi_by_contract} for the previous trading session.
        """
        path = self.s.data_root / "module5" / day / f"{t}.json"
        try:
            stamp = (day, path.stat().st_mtime_ns)
            if self._input_cache.get(t, (None,))[0] != stamp:
                self._input_cache[t] = stamp, json.loads(path.read_text(encoding="utf-8-sig"))
            data = self._input_cache[t][1]
            if not isinstance(data, dict):
                raise ValueError("module5 snapshot must be an object")
            self.errors.pop(f"module5:{t}", None)
            return data
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            self.errors[f"module5:{t}"] = str(exc)
            return {}

    def _ledger(self, t, day):
        path = self._term_path(t).parent / f"whales_{t}_{day}.json"
        if path not in self._whales:
            self._whales[path] = json.loads(path.read_text("utf8")) if path.exists() else {}
        return path, self._whales[path]

    def _save_ledger(self, path, rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, default=float), encoding="utf8")
        tmp.replace(path)
        self._whales[path] = rows

    def _check_occ(self, t, today, occ):
        if not is_trading_day(today):
            return []
        prev = today - timedelta(days=1)
        while not is_trading_day(prev):
            prev -= timedelta(days=1)
        day = prev.isoformat()
        path, rows = self._ledger(t, day)
        if not rows:
            return []
        if self._oi_checks.get(t, (None,))[0] != today:
            self._oi_checks[t] = (today, list(rows.values()))
        if not isinstance(occ, dict) or occ.get("trade_day") != day:
            return []
        oi = occ.get("oi_by_contract")
        if not isinstance(oi, dict):
            return []
        changes = sg.confirm_overnight_oi(rows.values(), oi)
        updated = {uid: {**a, **changes.get(a["contract"], {})} for uid, a in rows.items()}
        if updated == rows:
            return []
        if updated != rows:
            self._save_ledger(path, updated)
        self._oi_checks[t] = (today, list(updated.values()))
        changed = [a for uid, a in updated.items() if a != rows[uid]]
        if changed and self.store is not None:
            self.store.submit_many(
                "UPDATE signal_events SET payload=? WHERE ticker=? AND day=? AND signal=?",
                [(json.dumps(a, default=float), t, day, a["signal"] + ":" + a["cluster_id"]) for a in changed])

        term = self.terminal.get(t)
        if term and term["day"] == day:
            for det in term["result"].get("detectors", {}).values():
                for a in (det.get("signals") or []) + [det.get("signal")]:
                    if a and a.get("cluster_id") in updated:
                        a.update(updated[a["cluster_id"]])
        for event in self.events.get(t, []):
            uid = event["payload"].get("cluster_id")
            if event["day"] == day and uid in updated:
                event["payload"] = updated[uid]
        if changed and term and term["day"] == day:
            self._term_saved.pop(t, None)
            self._remember(t, day, datetime.fromisoformat(term["asof"]), term["result"])
        return changed

    PROXY_EVERY_S = 20.0

    def _scan_sweeps_proxy(self, t, now, mi, spot, allow) -> dict:
        """没有逐笔 sweep_fills 输入时：从 flow_live 的 has_sweep 行增量构建代理 fill，再走同一套 cluster / 检测。
        每 20 s 才重算一次（聚类对整日 tape 是 O(n)）；两次之间复用上次结果（signals 清空，避免重复入账）。"""
        day = mi["day"]
        st = self._proxy_state.setdefault((t, day), {"rowid": 0, "fills": [], "at": -1e9, "result": None})
        mono = _time.monotonic()
        if st["result"] is not None and mono - st["at"] < self.PROXY_EVERY_S:
            return dict(st["result"], signals=[], signal=None)
        # has_sweep 列迁移完成（且覆盖该日）→ 走部分索引 ix_flow_live_sweep；否则退回旧的 LIKE（结果相同，只是慢）
        ready = sweep_ready_from(self.store)
        cond = "has_sweep=1" if ready is not None and day >= ready else "payload LIKE '%\"has_sweep\": true%'"
        try:
            while True:
                rows = self.store.query(
                    f"SELECT rowid, payload FROM flow_live WHERE session_date=? AND ticker=? AND {cond} AND rowid>? "
                    "ORDER BY rowid LIMIT 5000", (day, t, st["rowid"]))
                if not rows:
                    break
                st["rowid"] = rows[-1][0]
                new, _ = sweep_proxy_fills([x for x in (json.loads(r[1]) for r in rows) if x.get("asset_class") in (None, "option")],
                                           lambda _ts: spot, r=self.s.RATE_R, mins_per_year=annual_minutes(t))
                st["fills"].extend(new)
                if len(rows) < 5000:
                    break
        except Exception as e:  # noqa: BLE001
            self.errors[f"sweep_proxy:{t}"] = f"{type(e).__name__}: {e}"
            return dict(sg.WHALE_SWEEP_UNAVAILABLE)
        if not st["fills"]:      # flow_live 里还没有任何 has_sweep 行：没有输入就是无数据，不假装「运行」
            return dict(sg.WHALE_SWEEP_UNAVAILABLE, missing=["sweep_fills(flow_live 暂无 has_sweep 行)"], proxy=True)
        res = self._scan_sweeps(t, now, mi, st["fills"], allow)
        res = dict(res, proxy=True, basis="flow_live has_sweep 代理（无逐笔交易所 / ISO）", proxy_mode=True, venue_verified=False)
        st["at"], st["result"] = mono, dict(res)
        return res

    def _scan_sweeps(self, t, now, mi, fills, allow):
        if not isinstance(fills, (list, tuple)):
            return dict(sg.WHALE_SWEEP_UNAVAILABLE)
        day = mi["day"]
        start = int(datetime.combine(date.fromisoformat(day), time(9, 30), ET).timestamp() * 1000)
        ms = int(now.timestamp() * 1000)
        done = min(bl.N_BUCKETS, max(0, (ms - start - 50) // 300000))
        # File snapshots are immutable until atomic replacement. Re-scan a pending
        # parent once the 50 ms watermark passes, or when a 5m bucket closes.
        cached = self._last_tape.get(t)
        key = day, done, allow, mi["half_day"], mi.get("computed_at")
        if cached and cached[0] is fills and cached[1] == key and ms >= cached[2]:
            return cached[3]
        try:
            if any(not isinstance(f, dict) or type(f.get("ts_ms")) is not int for f in fills):
                raise ValueError("ts_ms")
            tape = [f for f in fills if start <= f["ts_ms"] < start + 390 * 60000]
            parents = sg.cluster_sweeps(tape, ms)
        except (KeyError, TypeError, ValueError) as exc:
            return {"status": "unavailable", "signal": None, "missing": [str(exc)]}
        path, saved = self._ledger(t, day)
        # A supplied complete tape includes zero-activity buckets. No feed means no sample.
        buckets = {(m, b): 0.0 for m in ("sweep_prem_call", "sweep_prem_put") for b in range(done)}
        alerts, windows = {}, {"sweep_prem_call": deque(), "sweep_prem_put": deque()}
        rolling = dict.fromkeys(windows, 0.0)
        status, missing = "ok", []
        for c in parents:
            minute = (c["ts_ms"] - start) // 60000
            b = bl.bucket_of(minute)
            metric = "sweep_prem_call" if c["is_call"] else "sweep_prem_put"
            key = metric, b
            buckets[key] = buckets.get(key, 0) + c["premium"]
            window = windows[metric]
            while window and window[0]["ts_ms"] <= c["ts_ms"] - 300000:
                rolling[metric] -= window.popleft()["premium"]
            window.append(c)
            rolling[metric] += c["premium"]
            if (c["cluster_id"] in saved or mi["half_day"] or not allow
                    or bl.quarantine(minute, self.s.QUARANTINE_CONSERVATIVE)):
                continue
            z = bl.tod_z(rolling[metric], mi["flow_hist"][metric].get(b), log_transform=True, min_samples=self._tod_min())
            result = sg.detect_whale_opening_sweep(c, z, minute)
            if result["signal"]:
                alerts[c["cluster_id"]] = dict(result["signal"], trade_day=day, ts_ms=c["ts_ms"])
            elif result["status"] != "ok":
                status, missing = result["status"], result["missing"]
        old = self._sweep_cache.get((t, day), {})
        changed = [(t, day, m, b, v) for (m, b), v in buckets.items() if old.get((m, b)) != v]
        if changed:
            self._upsert_buckets(changed)
            self._sweep_cache[t, day] = buckets
        if alerts:
            self._save_ledger(path, {**saved, **alerts})
        signals = list(alerts.values())
        result = dict(status="ok" if signals else status, signals=signals, signal=signals[0] if signals else None,
                      missing=missing, clusters=len(parents))
        if t in self._input_cache and isinstance(self._input_cache[t][1], dict) and self._input_cache[t][1].get("sweep_fills") is fills:
            ready = max((f["ts_ms"] + 50 for f in tape), default=0)
            if ms >= ready:
                self._last_tape[t] = fills, key, ready, dict(result, signals=[], signal=None)
        return result

    def _signal_work(self, t: str) -> dict | None:
        now = self.now_fn()
        today = now.astimezone(ET).date()
        inputs = self._inputs(t, today.isoformat())
        # An OCC delivery is keyed by its publication date. Chain OI without a
        # trading date is never sufficient evidence of a T+1 update.
        occ = inputs.get("occ")
        if occ is None:
            chain = (self.surface.get(t) or {}).get("chain")
            occ = (getattr(chain, "meta", None) or {}).get("occ")
        changes = self._check_occ(t, today, occ)
        stamp, checks = self._oi_checks.get(t, (None, []))
        checks = checks if stamp == today else []
        mod = self._min_of_day(now)
        if mod is None:
            return {**self.terminal_view(t, "closed"), "oi_checks": checks, **({"new_events": changes} if changes else {})}
        self._refresh_iv(t, now)
        self._load_triggers(t, today.isoformat())
        with self._lock:
            mi = self.minute.get(t)
            surf = self.surface.get(t)
            pin = self.pin.get(t)
            ivh = list(self._iv_hist.get(t, []))
        if surf and surf.get("day", today.isoformat()) != today.isoformat():
            surf = None
        if mi is None or mi["day"] != today.isoformat():
            return {**self.terminal_view(t, "warming_up"), "oi_checks": checks, **({"new_events": changes} if changes else {})}
        lv = self._levels(t)
        ok_lv = lv.get("status") == "ok"
        bars = mi["today_bars"]
        spot = self._spot(t) or si.number(lv.get("spot")) or (si.number(bars[-1].get("close")) if bars else None)
        b = bl.bucket_of(mod)
        sod_now = (9 * 3600 + 30 * 60) + (mod + 1) * 60
        curve = mi["noise"].get("curve", [])
        noise_now = next((c for c in curve if c["sod"] == sod_now), None)
        if noise_now is None and curve:   # 当前分钟个别历史缺口：取 ±3 分钟内最近的曲线点，避免 5.1 因单点缺失整体无数据
            near = min(curve, key=lambda c: abs(c["sod"] - sod_now))
            noise_now = near if abs(near["sod"] - sod_now) <= 180 else None
        vw = mi["vwap"]
        snap = self.flow.snapshot(t) if self.flow else None
        series = [s for s in (snap or {}).get("series", []) if _wall_day(s["time"]) == mi["day"]]
        wall_ts = int(now.astimezone(ET).replace(tzinfo=timezone.utc).timestamp())
        series = [s for s in series if s["time"] <= (wall_ts // 60 + 1) * 60]
        last_t = max(wall_ts, series[-1]["time"]) if series else None

        def delta_5m(key):
            if not series:
                return None
            latest = _cum_at(series, key, last_t)
            prior = _cum_at(series, key, last_t - 300)
            return latest - prior if latest is not None and prior is not None else None

        hiro0_5m = delta_5m(lambda s: si.number(s.get("hiro_0dte_usd")))
        hiro_5m = delta_5m(lambda s: si.number(s.get("hiro_usd")))
        tide_5m = delta_5m(lambda s: _tide(s, ""))
        half = mi["half_day"]
        z = lambda v, metric, log: ({"status": "unavailable", "z": None} if half else  # noqa: E731
                                    bl.tod_z(v, self._hist_for(mi, metric, b), log_transform=log, min_samples=self._tod_min()))
        liq = ((surf or {}).get("nearest") or {}).get("liquidity") or {}
        z_hiro = z(hiro0_5m, "hiro_0dte_5m", False)
        z_liq_c = z(liq.get("otm_call") if liq.get("status") == "ok" else None, "liq_otm_call", True)
        z_liq_p = z(liq.get("otm_put") if liq.get("status") == "ok" else None, "liq_otm_put", True)

        bs = si.profile(lv.get("by_strike"))
        ks = np.asarray(bs.get("strike", []))
        gex = np.asarray(bs.get("gex_usd_1pct", []))
        spex = np.asarray(bs.get("spex_usd", []))
        local_gex = local_spex = spex_p85 = None
        if ok_lv and spot and len(ks) and len(gex) == len(ks):
            near = np.abs(ks / spot - 1.0) <= 0.01
            local_gex = float(gex[near].sum()) if near.any() else None
            if len(spex) == len(ks):
                local_spex = float(spex[int(np.argmin(np.abs(ks - spot)))])
                spex_p85 = float(np.percentile(np.abs(spex), 85))
        tot = (lv.get("totals") or {}) if ok_lv else {}
        vt = (lv.get("vol_trigger") or {}).get("value") if ok_lv else None
        state51 = {"spot": spot, "upper_noise": noise_now and noise_now["upper"], "lower_noise": noise_now and noise_now["lower"],
                   "vwap": vw.get("vwap"), "tide_5m_diff": tide_5m, "local_gex": local_gex,
                   "call_wall_0dte": ((lv.get("zero_dte_walls") or {}).get("call_wall")) if ok_lv else None,
                   "local_spex": local_spex, "spex_p85": spex_p85, "vol_trigger": vt,
                   "total_net_gex": tot.get("gex_usd_1pct")}
        det = {}
        r51 = sg.detect_0dte_gamma_squeeze(state51, z_hiro, z_liq_c, z_liq_p, mod, cancel_z_min=float(getattr(self.s, 'SIG51_CANCEL_Z_MIN', 2.0)))
        gate = mi["scores"]["gate"]
        locked = bl.quarantine(mod, self.s.QUARANTINE_CONSERVATIVE) or (half and mod >= 200)
        if (locked or not gate["allow"]) and r51.get("signal"):
            r51 = {**r51, "signal": None, "quarantined": locked, "gate": gate}
        if r51.get("signal"):
            key = (t, r51["signal"]["direction"])
            if now.timestamp() - self._cooldown.get(key, -1e18) < sg.COOLDOWN_MIN * 60:
                r51 = {**r51, "signal": None, "cooldown": True}
            else:
                self._cooldown[key] = now.timestamp()
                r51["signal"]["near_positive_gamma_wall"] = sg.near_positive_gamma_wall(
                    spot, r51["signal"]["direction"], ks, gex)
        prov51 = bool(z_hiro.get("provisional") or z_liq_c.get("provisional") or z_liq_p.get("provisional")
                      or mi["noise"].get("provisional"))
        r51["baseline"] = {"provisional": prov51, "samples": z_hiro.get("samples"), "need": bl.W_DAYS}
        if r51.get("signal") and prov51:
            r51["signal"]["provisional_baseline"] = z_hiro.get("samples") or mi["noise"].get("days")
        det["5.1_gamma_squeeze"] = r51

        # 5.2
        rth = [bar for bar in rv.rth_bars(bars) if bar["time"] <= wall_ts]
        hiro_at = lambda tt: _cum_at(series, lambda s: si.number(s.get("hiro_usd")), tt)  # noqa: E731
        tide_at = lambda tt: _cum_at(series, _tide, tt)  # noqa: E731
        hp, lp = sg.find_pivots(rth, hiro_at, tide_at) if series else ([], [])
        last60 = [s["hiro_usd"] for s in series if s["time"] > last_t - 3600 and si.number(s.get("hiro_usd")) is not None]
        # A pivot is actionable only on its second confirming close.
        hp, lp = [ps if ps and ps[-1].min_idx == len(rth) - 3 and wall_ts - rth[-1]["time"] < 60 else [] for ps in (hp, lp)]
        fb = (mi.get("flow_buckets") or {}).get("hiro_5m") or {}
        done_b = [abs(v) for k, v in fb.items() if k < b]
        vz = None
        if hp or lp:
            pv = rv.vwap(rth[:-2], time_weighted_fallback=True)
            if pv.get("std"):
                vz = ((hp or lp)[-1].price - pv["vwap"]) / pv["std"]
        vb = bl.bucket_of(bl.minute_of_day(_sod(rth[-1]["time"]))) if rth else b
        zvol = ({"status": "unavailable", "z": None} if half or t == "SPX" else
                bl.tod_z((mi["vol_today"] or {}).get(vb), (mi["vol_hist"] or {}).get(vb), log_transform=True, min_samples=self._tod_min()))
        state52 = {"total_net_gex": tot.get("gex_usd_1pct"), "spot": spot, "vol_trigger": vt,
                   "call_wall": lv.get("call_wall") if ok_lv else None, "put_wall": lv.get("put_wall") if ok_lv else None,
                   "vwap_z": vz, "hiro_std_60m": float(np.std(last60)) if len(last60) >= 2 else None,
                   "hiro_5m": hiro_5m, "mean_abs_hiro_5m": float(np.mean(done_b)) if done_b else None,
                   "suppress_top": zvol.get("status") == "ok" and zvol["z"] > 3.0}
        r52 = sg.detect_hiro_wall_divergence(hp, lp, state52)
        r52["stock_volume_z"] = zvol.get("z")
        det["5.2_hiro_divergence"] = r52

        # 5.3
        chex_hist = self._hist_for(mi, "chex_15m", b) or []
        chex_p80 = float(np.percentile(chex_hist[-bl.W_DAYS:], float(getattr(self.s, 'SIG53_CHEX_PCT', 80.0)))) if not half and len(chex_hist) >= max(bl.MIN_DAYS_FLOOR, min(self._tod_min(), bl.W_DAYS)) and all(v is not None and np.isfinite(v) for v in chex_hist) else None
        freshness = max(180, min(360, getattr(self.s, "CHAIN_INTERVAL_S", 300) + 60))
        iv_now, iv_30, _ = si.iv_pair(ivh, now, "atm_0dte", 1800, freshness)
        state53 = {"has_pm_catalyst": now.astimezone(ET).date() in self.s.event_dates(),
                   "chex_15m_usd": tot.get("chex_usd"), "chex_p80": chex_p80, "total_net_gex": tot.get("gex_usd_1pct"),
                   "iv_30m_diff": (iv_now - iv_30) if iv_now is not None and iv_30 is not None else None,
                   "spot": spot, "vwap": vw.get("vwap"), "charm_zero_strike": None,
                   "max_pain": (lv.get("max_pain") or {}).get("value") if ok_lv else None,
                   "k_pin": None, "k_pin_gex": None, "pin_score": None}
        if (not pin or pin.get("status") != "ok" or pin.get("day", mi["day"]) != mi["day"]
                or si.number(pin.get("r_top3_oi")) is None or si.vector(pin.get("gex")) is None):
            pin = si.pin_from_frame(self.expo.latest_frame(t) if self.expo else None, today,
                                    self.vendor_heatmap.profiles.get(t) if self.vendor_heatmap else None)
        pin_detail = None
        pk, pg = (si.vector((pin or {}).get(k)) for k in ("strikes", "gex"))
        if (pin and pin.get("status") == "ok" and spot and iv_now and si.number(pin.get("r_top3_oi")) is not None
                and pk is not None and pg is not None and len(pk) == len(pg)):
            tau_rem = tau_years(now.astimezone(ET).date(), now)
            em1 = spot * iv_now * np.sqrt(tau_rem)
            cand = (np.abs(pk - spot) <= em1) & (pg > 0)
            if cand.any():
                i = int(np.flatnonzero(cand)[np.argmax(pg[cand])])
                ps = sg.pin_score(pin["r_top3_oi"], spot, float(pk[i]), em1, mod)
                state53.update(k_pin=float(pk[i]), k_pin_gex=float(pg[i]), pin_score=ps["score"])
                pin_detail = {**ps, "k_pin": float(pk[i]), "em_1sd_rem": em1}
        r53 = sg.detect_charm_bid_and_eod_pin(state53, mod)
        r53["pin"] = pin_detail
        r53["chex_samples"] = len(chex_hist)
        r53["baseline"] = {"provisional": len(chex_hist) < bl.W_DAYS, "samples": len(chex_hist), "need": bl.W_DAYS}
        if len(chex_hist) < bl.W_DAYS:
            for sig in r53.get("signals") or []:
                sig["provisional_baseline"] = len(chex_hist)
        r53["iv_30m_diff"] = state53["iv_30m_diff"]
        det["5.3_charm_pin"] = r53

        # 5.4
        ref_now, ref_15, ref_label = si.iv_pair(ivh, now, "atm_ref", 900, freshness)
        avg_dv, dv_src = mi.get("avg_5m_dollar_vol"), t
        if avg_dv is None and t == "SPX":   # 指数无成交量：用同日 SPY 的 5m 成交额作为名义规模代理
            spy = self.minute.get("SPY")
            if spy and spy.get("day") == mi["day"]:
                avg_dv, dv_src = spy.get("avg_5m_dollar_vol"), "SPY"
        vex_now, vex_src = tot.get("vex_usd"), (lv.get("sources") or {}).get("vex_1vol_usd") or "chain"
        state54 = {"iv_15m_diff_pts": round((ref_now - ref_15) * 100, 10) if ref_now and ref_15 else None,
                   "vex_1vol_usd": vex_now, "avg_5m_stock_dollar_vol": avg_dv,
                   "spot": spot, "vwap": vw.get("vwap")}
        r54 = sg.detect_vanna_crush(state54)
        r54["iv_15m_diff_pts"] = state54["iv_15m_diff_pts"]
        r54["iv_ref"] = ref_label
        r54["vex_source"] = vex_src if vex_now is not None else None
        if dv_src != t:
            r54["volume_proxy"] = dv_src
        det["5.4_vanna_crush"] = r54
        if locked and r54["signal"]:
            r54.update(signal=None, quarantined=True)
        if not gate["allow"]:
            for r in det.values():
                r.update(signal=None, signals=[], gate=gate)
        fills = inputs.get("sweep_fills", (snap or {}).get("sweep_fills"))
        if fills is None and getattr(self.s, "SWEEP_PROXY", True) and self.store is not None:
            det["5.4_whale_sweep"] = self._scan_sweeps_proxy(t, now, mi, spot, gate["allow"] and not locked)
        else:
            det["5.4_whale_sweep"] = self._scan_sweeps(t, now, mi, fills, gate["allow"] and not locked)

        new = self._record(t, now, det)
        self._apply_hold(t, now, det)
        res = {"ticker": t, "status": "ok", "min_of_day": mod, "bucket": b,
               "quarantine": locked, "half_day": half,
               "detectors": det, "events": self.events.get(t, []), "new_events": new + changes,
               "triggered_history": self._history_view(t, now),
               "oi_checks": checks, "qscore": mi["scores"],
               "input_sources": lv.get("sources", {}),
               "inputs": {"total_net_gex": state51["total_net_gex"], "vol_trigger": vt,
                          "call_wall": state52["call_wall"], "put_wall": state52["put_wall"],
                          "k_pin": state53["k_pin"], "pin_score": state53["pin_score"],
                          "chex_15m_usd": state53["chex_15m_usd"], "vex_1vol_usd": state54["vex_1vol_usd"]},
               "tod": {"hiro_0dte_5m": z_hiro, "liq_otm_call": z_liq_c, "liq_otm_put": z_liq_p}}
        self._remember(t, now.astimezone(ET).date().isoformat(), now, res)
        return res

    # ------------------------------------------------------------ 最近交易日终态
    def _term_path(self, t: str) -> Path:
        return self.s.data_root / "cache" / "terminal" / f"signals_{t}.json"

    def _load_terminal(self) -> None:
        for t in self.s.TICKERS:
            try:
                d = json.loads(self._term_path(t).read_text(encoding="utf-8"))
                if d.get("ticker") == t and d.get("day") and isinstance(d.get("result"), dict):
                    self.terminal[t] = d
            except (OSError, ValueError):
                continue

    def terminal_view(self, t: str, status: str) -> dict:
        """休市 / 盘前 / 新交易日预热中：展示最近一个交易日最后一次完整评估（detectors + 当日全部事件），不清空。"""
        term = self.terminal.get(t)
        hist = self._history_view(t, self.now_fn())
        if not term:
            return {"ticker": t, "status": status, "detectors": {}, "events": self.events.get(t, []), "triggered_history": hist}
        return {**term["result"], "ticker": t, "status": status,
                **({"triggered_history": hist} if hist else {}),
                "terminal": {"day": term["day"], "asof": term["asof"], "live_status": status}}

    def _remember(self, t: str, day: str, now: datetime, res: dict) -> None:
        """盘中每次 ok 评估都刷新终态（新交易日的首个 ok 结果即覆盖上日）；状态 / 事件变化或满 60 s 才落盘。"""
        result = {k: v for k, v in res.items() if k != "new_events"}
        result["events"] = [e for e in result.get("events") or [] if e.get("day") == day]
        self.terminal[t] = term = {"ticker": t, "day": day, "asof": now.isoformat(), "result": result}
        key = (day, _sig_key(result), len(result["events"]))
        last = self._term_saved.get(t)
        if last and last[0] == key and _time.time() - last[1] < 60:
            return
        p = self._term_path(t)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(term, default=float), encoding="utf-8")
            tmp.replace(p)
            self._term_saved[t] = (key, _time.time())
        except (OSError, TypeError, ValueError) as e:
            self.errors[f"terminal:{t}"] = f"{type(e).__name__}: {e}"

    def _record(self, t: str, now: datetime, det: dict) -> list:
        day = now.astimezone(ET).date().isoformat()
        ev = self.events.setdefault(t, [])
        ev[:] = [e for e in ev if e["day"] == day]
        new = []
        minute_ts = int(now.timestamp()) // 60 * 60
        for name, r in det.items():
            sigs = r.get("signals") or ([r["signal"]] if r.get("signal") else [])
            for s in sigs:
                uid = s.get("cluster_id")
                if any(e["signal"] == s["signal"] and e["ts"] == minute_ts
                       and e["payload"].get("cluster_id") == uid for e in ev):
                    continue
                e = {"day": day, "ts": minute_ts, "detector": name, "signal": s["signal"], "payload": s}
                ev.append(e)
                new.append(e)
                self._add_trigger(t, day, int(now.timestamp()), name, s)
                if self.store is not None:
                    self.store.submit_sql(
                        "INSERT OR IGNORE INTO signal_events(ticker,day,ts,signal,payload) VALUES(?,?,?,?,?)",
                        (t, day, minute_ts, s["signal"] + (":" + uid if uid else ""), json.dumps(s, default=float)))
        return new

    # ------------------------------------------------------------ 当日触发历史 + 触发后保持展示
    def _load_triggers(self, t: str, day: str) -> None:
        """当日首次访问时从 SQLite 恢复已触发历史（重启 / 刷新不丢）；表尚未建好则下次再试。"""
        if self._trig_day.get(t) == day:
            return
        rows = []
        if self.store is not None:
            try:
                rows = self.store.query(
                    "SELECT ts,uid,module,detector,signal,direction,key_label,key_value,price,payload "
                    "FROM signal_triggers WHERE ticker=? AND day=? ORDER BY ts", (t, day))
            except Exception:  # noqa: BLE001  表可能还没建好
                return
        mem = [x for x in self.triggers.get(t, []) if x["day"] == day]
        have = {(x["ts"], x["signal"], x.get("uid") or "") for x in mem}
        for r in rows:
            if (r["ts"], r["signal"], r["uid"] or "") in have:
                continue
            try:
                payload = json.loads(r["payload"]) if r["payload"] else {}
            except ValueError:
                payload = {}
            row = self._trigger_row(t, day, r["ts"], r["detector"], r["signal"], payload, r["uid"], r["module"],
                                    r["direction"], r["key_label"], r["key_value"], r["price"])
            row["last_ts"], row["hits"] = int(payload.get("_last_ts") or r["ts"]), int(payload.get("_hits") or 1)
            mem.append(row)
        mem.sort(key=lambda x: x["ts"])
        self.triggers[t] = mem[-TRIGGER_HISTORY_MAX:]
        self._trig_day[t] = day

    @staticmethod
    def _trigger_row(t, day, ts, detector, signal, payload, uid, module, direction, key_label, key_value, price):
        et = datetime.fromtimestamp(ts, ET)
        return {"ticker": t, "day": day, "ts": int(ts), "time_et": et.strftime("%H:%M:%S"), "module": module,
                "detector": detector, "signal": signal, "direction": direction, "uid": uid or "",
                "key_label": key_label, "key_value": key_value, "price": price, "payload": payload,
                "last_ts": int(ts), "hits": 1}

    @staticmethod
    def _key_of(detector: str, s: dict) -> tuple[str, float | None]:
        module = detector.split("_", 1)[0] if detector[:1].isdigit() else ""
        if detector == "5.4_whale_sweep":
            label, value = "权利金$", s.get("premium_usd")
        else:
            label, field = KEY_VALUE.get(module, ("", None))
            value = s.get(field) if field else None
        if value is None and s.get("pin_score") is not None:
            label, value = "Pin分", s.get("pin_score")
        return label, (value if isinstance(value, (int, float)) and np.isfinite(value) else None)

    def reload_triggers(self) -> dict:
        """清空内存里的当日触发历史并从 SQLite 重新载入（预览信号写入 / 清理后用，不重启进程）。"""
        day = self.now_fn().astimezone(ET).date().isoformat()
        self._trig_day.clear()
        self.triggers.clear()
        for t in self.s.TICKERS:
            self._load_triggers(t, day)
        return {"day": day, "counts": {t: len(v) for t, v in self.triggers.items()}}

    def _history_view(self, t: str, now: datetime) -> list[dict]:
        """当日全部已触发信号（不随下一秒评估回落而消失），带 active（最近 ACTIVE_S 内仍在命中）与 age_s。"""
        ts = now.timestamp()
        return [{**x, "active": ts - x.get("last_ts", x["ts"]) <= TRIGGER_ACTIVE_S, "age_s": int(ts - x.get("last_ts", x["ts"]))}
                for x in self.triggers.get(t, [])]

    def _add_trigger(self, t: str, day: str, ts: int, detector: str, s: dict) -> None:
        self._load_triggers(t, day)
        hist = self.triggers.setdefault(t, [])
        hist[:] = [x for x in hist if x["day"] == day]
        uid = s.get("cluster_id") or ""
        minute = ts // 60
        # 短冷却窗口内合并同一事件：同信号 / 同簇在 TRIGGER_MERGE_S 内再次触发 → 只刷新「最后命中」与峰值，不新增行；
        # 条件下一秒回落（signal=None）也不会删除或覆盖已落库的行。
        for x in reversed(hist):
            if x["signal"] == s["signal"] and x["uid"] == uid and ts - x.get("last_ts", x["ts"]) <= TRIGGER_MERGE_S:
                x["hits"] = x.get("hits", 1) + 1
                prev_last, x["last_ts"] = x.get("last_ts", x["ts"]), ts
                new_val = self._key_of(detector, s)[1]
                if new_val is not None and (x["key_value"] is None or abs(new_val) > abs(x["key_value"])):
                    x["key_value"] = new_val
                if ts - prev_last >= 10 and self.store is not None:   # 持久化最后命中时间，限流避免每秒写库
                    pl = dict(x["payload"] or {}, _last_ts=ts, _hits=x["hits"])
                    self.store.submit_sql("UPDATE signal_triggers SET key_value=?, payload=? WHERE ticker=? AND day=? AND ts=? AND signal=? AND uid=?",
                                          (x["key_value"], json.dumps(pl, default=float), t, day, x["ts"], x["signal"], uid))
                return
        module = detector.split("_", 1)[0] if detector[:1].isdigit() else ""
        label, value = self._key_of(detector, s)
        price = next((s[k] for k in ("entry_ref", "wall", "pin_strike") if isinstance(s.get(k), (int, float))), None)
        row = self._trigger_row(t, day, ts, detector, s["signal"], s, uid, module, s.get("direction"), label, value, price)
        hist.append(row)
        del hist[:-TRIGGER_HISTORY_MAX]
        if self.store is not None:
            self.store.submit_sql(
                "INSERT OR IGNORE INTO signal_triggers(ticker,day,ts,uid,module,detector,signal,direction,"
                "key_label,key_value,price,payload) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (t, day, ts, uid, module, detector, s["signal"], s.get("direction"), label, value, price,
                 json.dumps(s, default=float)))

    def _apply_hold(self, t: str, now: datetime, det: dict) -> None:
        """每秒重算后某检测器 signal 回到 None，也要把最近 SIGNAL_HOLD_S 内的触发作为 held 保持展示。"""
        hist = self.triggers.get(t) or []
        ts = now.timestamp()
        for name, r in det.items():
            if r.get("signal") or r.get("signals"):
                continue
            last = next((x for x in reversed(hist) if x["detector"] == name and ts - x.get("last_ts", x["ts"]) <= SIGNAL_HOLD_S), None)
            if last is not None:
                r["held"] = {**last, "age_s": int(ts - last.get("last_ts", last["ts"])), "hold_s": SIGNAL_HOLD_S}

    def _upsert_buckets(self, rows: list[tuple]) -> None:
        if not rows or self.store is None:
            return
        self.store.submit_many(
            "INSERT INTO tod_bucket(ticker,day,metric,bucket,value) VALUES(?,?,?,?,?) "
            "ON CONFLICT(ticker,day,metric,bucket) DO UPDATE SET value=excluded.value", rows)

    # ------------------------------------------------------------ 读接口（只读缓存）
    def surface_view(self, t: str) -> dict:
        if not self.s.has_option_chain(t):
            return {"ticker": t, "status": "no_source", "detail": "未配置 OpenD 期权链代码（按总纲不经夜航社轮询期权链）"}
        s = self.surface.get(t)
        return _surface_slim(s) if s else {"ticker": t, "status": "pending"}

    def cone_view(self, t: str) -> dict:
        mi = self.minute.get(t)
        if not mi:
            return {"ticker": t, "status": "pending"}
        surf = self.surface.get(t) or {}
        atm30 = (surf.get("term") or {}).get("atm_30d")
        yz20 = ((mi["cone"].get("windows") or {}).get("20d") or {}).get("yz")
        atm0 = next((sl["skew"]["atm_iv"] for sl in surf.get("slices", [])
                     if sl.get("status") == "ok" and sl["expiry"] == mi["day"]), None)
        return {"ticker": t, "status": "ok", "day": mi["day"], "cone": mi["cone"],
                "gk_intraday": mi["gk_intraday"], "gk_30m": mi["gk_30m"],
                "vrp": {"overnight": (atm30 - yz20) if atm30 is not None and yz20 is not None else None,
                        "intraday": (atm0 - mi["gk_intraday"]) if atm0 is not None and mi["gk_intraday"] is not None else None,
                        "inputs": {"atm_30d": atm30, "yz_20d": yz20, "atm_0dte": atm0}},
                "notes": ["日线 OHLC 由 1m K 线 RTH 聚合", "分钟 GK 年化 102060/n（工程口径）"]}

    def noise_view(self, t: str) -> dict:
        mi = self.minute.get(t)
        if not mi:
            return {"ticker": t, "status": "pending"}
        now = self.now_fn()
        mod = self._min_of_day(now)
        return {"ticker": t, "day": mi["day"], **mi["noise"], "vwap": mi["vwap"],
                "quarantine": None if mod is None else bl.quarantine(mod, self.s.QUARANTINE_CONSERVATIVE),
                "min_of_day": mod}

    def qscore_view(self, t: str) -> dict:
        mi = self.minute.get(t)
        if mi:
            return {"ticker": t, **mi["scores"]}
        return {"ticker": t, **{k: {"status": "pending", "value": None}
                                for k in ("volatility", "option", "momentum", "seasonality")}}


def _sig_key(r: dict) -> tuple:
    return tuple(sorted((k, v.get("status"), (v.get("signal") or {}).get("signal"),
                         (v.get("held") or {}).get("signal"), tuple(v.get("degraded") or ()))
                        for k, v in (r.get("detectors") or {}).items()))


def _signals_slim(r: dict) -> dict:
    return {k: v for k, v in r.items() if k != "new_events"}


def _surface_slim(s: dict | None) -> dict | None:
    if s is None:
        return None
    return {k: v for k, v in s.items() if k != "chain"}
