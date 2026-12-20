"""Flow Pulse / Liq-Flex 微结构 / 高阶 Greeks 的只读服务层（并入 8765 单体，不起独立进程）。

- Liq/Flex：挂在 chain.listeners，按链刷新节奏喂帧（引擎自适应 5s…低频采样）。
- Flow Pulse：services/pulse_book.py 的「标的 × 交易日」账本，从 09:30 起按 30 秒网格因果补算；当日增量、历史日整日回放。
- 高阶 Greeks：HTTP 请求时读 exposures 最近一帧的清洗后链，纯函数计算。
全部只读，safety=OBSERVATION_ONLY；不触碰任何交易接口。
"""
from __future__ import annotations

import asyncio
import bisect
import itertools
import logging
import queue
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from datetime import date, datetime

import numpy as np

from app.engine import hgreeks as H
from app.engine.call_split import COLD_START_DAYS, baseline_mode, classify_call_rich
from app.engine.clock import annual_minutes, is_trading_day, last_session_day, pm_close_remaining, tau_years
from app.engine.exposures import METRICS
from app.engine.liq_flex import (LiqFlexEngine, chain_size_backed, evaluate_microstructure_resonance, frame_from_chain,
                                 secs_to_close)
from app.services.pulse_book import GexHistory, PulseBook
from app.timeutil import ET

log = logging.getLogger(__name__)
PULSE_LOOKBACK_S = 12 * 60
PULSE_RETRY_S = 15.0            # 失败后隔多久才重试；期间接口返回 error 与报错原文
PULSE_WAIT_S = 2.0              # 请求最多等多久；没算完先返回进度，后台继续
PULSE_BOOKS = 24                # 内存里最多保留的（标的 × 日）账本数
INDEX_TICKERS = {"SPX", "SPXW", "NDX", "RUT", "VIX", "XSP"}
_GEX_IDX = METRICS.index("gex_usd_1pct")
LOOKBACK_5M_S = 300.0           # 三因子实际变动的回看窗口
LOOKBACK_TOL_S = (240.0, 420.0)  # 可接受的历史样本年龄区间（秒）
OBS_KEEP_S = 30 * 60
WALL_CONVENTION = "street_oi"   # 墙体 profile 与情景推演同一持仓约定
CALL_RICH_RR25_MIN = 0.0        # [工程口径] 同期限微笑 RR25 = IV25C − IV25P > 0 → Call 偏贵（call_rich）


def _atm_iv_of(rows, spot):
    best = [(abs(r["strike"] - spot), r["iv"]) for r in rows if r.get("iv") and r["iv"] > 0]
    return min(best)[1] if best else None


class MicroService:
    MIN_FEED_GAP_S = 4.0

    def __init__(self, settings, hub, store, klines, expo, chain_svc=None, now_fn=None):
        self.s, self.hub, self.store, self.klines, self.expo, self.chain = settings, hub, store, klines, expo, chain_svc
        self.now_fn = now_fn or (lambda: datetime.now(ET))
        self.engines: dict[str, LiqFlexEngine] = {}
        self.books: OrderedDict[tuple[str, str], PulseBook] = OrderedDict()
        self._out: dict[tuple[str, str], dict] = {}     # 最近一次完整结果
        self._jobs: queue.PriorityQueue = queue.PriorityQueue()   # 当日优先于历史日
        self._seq = itertools.count()
        self._failed: dict[tuple[str, str], float] = {}
        self._busy: dict[tuple[str, str], threading.Event] = {}
        self._book_lock = threading.Lock()
        self._workers = 0
        self._chains: dict[str, tuple] = {}
        self._last_feed: dict[str, float] = {}
        self._lock = threading.Lock()
        self.errors: dict[str, str] = {}
        self._obs: dict[tuple[str, date], deque] = {}   # (ticker, expiry) -> deque[(ts, spot, atm_iv)]
        self.iv_hist_fn = None
        self.smile_fn = None       # t -> vol.surface_view(t)（同期限微笑，用于 call_rich 判定），由 main 注入
        self.wing_days_fn = None   # (t, today) -> 有效双翼 TOD 历史天数，由 main 注入 vol.wing_tod_days   # t -> [{ts, atm_0dte, atm_ref}]，由 main 注入 analytics._iv_hist（只读）

    # ---------------- Liq / Flex ----------------
    async def on_chain(self, ticker, chain, spot, lv, now) -> None:
        self._chains[ticker] = (chain, spot, now)
        try:
            self._record_obs(ticker, chain, spot, now)
        except Exception as e:  # noqa: BLE001 — 观察性记录，失败不影响主链
            self.errors[f"obs:{ticker}"] = f"{type(e).__name__}: {e}"
        if now.timestamp() - self._last_feed.get(ticker, 0.0) < self.MIN_FEED_GAP_S:
            return
        self._last_feed[ticker] = now.timestamp()
        try:
            await asyncio.to_thread(self._feed, ticker, chain, spot, now)
        except Exception as e:  # noqa: BLE001 — 观察性模块，失败只记录不影响主链
            self.errors[f"liqflex:{ticker}"] = f"{type(e).__name__}: {e}"

    def _feed(self, t, chain, spot, now) -> None:
        eng = self.engines.setdefault(t, LiqFlexEngine(t))
        frame = frame_from_chain(chain, spot, now, ts=now.timestamp())
        if frame["contracts"]:
            with self._lock:
                eng.feed(frame)

    def micro_view(self, t: str) -> dict:
        eng = self.engines.get(t)
        got = self._chains.get(t)
        guard = chain_size_backed(got[0], now=got[2], expiry=got[2].astimezone(ET).date()) if got else {
            "size_backed": False, "reason": "尚无链快照"}
        if eng is None:
            return {"ticker": t, "status": "no_data", "safety": "仅观察 · 非建议", "source_guard": guard, "signals": []}
        with self._lock:
            snap = eng.snapshot()
        snap.update(status="ok", source_guard=guard, silent_last_45s=secs_to_close(self.now_fn().timestamp()) < 45)
        return snap

    # ---------------- Flow Pulse ----------------
    CHAIN_SPOT_MAX_AGE_S = 60.0

    def _spot_at_fn(self, t: str, day: str, fallback: tuple[float, float] | None):
        """fallback = (链现货, 链来源时刻)。无 K 线时只在 0 <= ts − 来源时刻 <= 60s 用它，绝不回填更早的格点（审计 P0-02）。"""
        bars = sorted(self.klines.bars(t, day) or [], key=lambda b: b["time"]) if self.klines else []
        times = [b["time"] for b in bars]

        def at(ts: float) -> float | None:
            # K 线 time = 分钟末标注的美东挂钟秒（非真实 epoch）：先把 ts 换成 ET 挂钟秒；只取标注 <= ts 的收盘（因果）
            if not bars:
                if fallback is None:
                    return None
                spot, src = fallback
                return spot if 0.0 <= ts - src <= self.CHAIN_SPOT_MAX_AGE_S else None
            wall = ts + datetime.fromtimestamp(ts, ET).utcoffset().total_seconds()
            i = bisect.bisect_right(times, wall) - 1
            return float(bars[i]["close"]) if i >= 0 else None      # 首根 K 线之前没有现货：不拿前收 / 现价顶替
        return at

    def pulse_view(self, t: str, day: str | None = None, *, wait_s: float = PULSE_WAIT_S) -> dict:
        """day 缺省 = 最近交易日（盘中为今天，持续增量）；指定历史日 = 整日因果回放，结果只留内存。"""
        now = self.now_fn()
        cur = last_session_day(now)
        day = day or cur
        d = date.fromisoformat(day)                                # 非法日期 → ValueError，由接口层转 400
        if not is_trading_day(d) or day > cur:
            return {"ticker": t, "day": day, "status": "no_session", "replay": day != cur, "safety": "OBSERVATION_ONLY",
                    "markers": [], "wing_events": [], "turns": [], "log": []}
        if self.store is None:
            return {"ticker": t, "day": day, "state": "unavailable", "status": "unavailable", "safety": "OBSERVATION_ONLY"}
        key = (t, day)
        with self._book_lock:
            book = self.books.get(key)
            if book is None:
                r, q = (self.s.RATE_R, self.s.div_yield(t)) if self.s else (0.0, 0.0)
                book = self.books[key] = PulseBook(t, day, max_dte=0 if t in INDEX_TICKERS else 1,
                                                   gex=GexHistory(self.s.data_root if self.s else None, t, day, r, q))
            self.books.move_to_end(key)
            while len(self.books) > PULSE_BOOKS:
                old, _ = self.books.popitem(last=False)
                self._out.pop(old, None)
            done = self._busy.get(key)
            cooling = time.monotonic() - self._failed.get(key, float("-inf")) < PULSE_RETRY_S
            if done is None and not cooling and not (book.final and key in self._out):
                done = self._busy[key] = threading.Event()
                self._jobs.put((day != cur, next(self._seq), key, book, done))
                if self._workers < 2:                              # 两个守护线程：一个补算历史日时，实时标的不必排队
                    self._workers += 1
                    threading.Thread(target=self._pulse_loop, name=f"pulse-{self._workers}", daemon=True).start()
        if done is not None:
            done.wait(wait_s)
        out, err = self._out.get(key), self.errors.get(f"pulse:{t}:{day}")
        building = done is not None and not done.is_set()
        if out is None:
            return {"ticker": t, "day": day, "replay": day != cur, "status": "building" if building else "error",
                    "progress": round(book.progress, 3), "stage": book.stage, "error": None if building else err or "计算未完成",
                    "pulse": {"state": "WARMING", "reason": "building" if building else "error"}, "markers": [], "wing_events": [], "turns": [], "log": [],
                    "safety": "OBSERVATION_ONLY"}
        return {**out, "replay": day != cur, "stale": building or err is not None, "error": err}

    def _pulse_loop(self) -> None:
        while True:
            _, _, key, book, done = self._jobs.get()
            err = f"pulse:{key[0]}:{key[1]}"
            try:
                self._out[key] = self._pulse_step(book)
                self.errors.pop(err, None)
                self._failed.pop(key, None)
            except BaseException as e:  # noqa: BLE001 — 线程不能死：失败原文交给接口与日志
                self.errors[err] = f"{type(e).__name__}: {e}"
                self._failed[key] = time.monotonic()
                if not isinstance(e, sqlite3.Error):                # 读库失败可从断点续读；其它错误账本可能只写了一半，重建
                    with self._book_lock:
                        self.books.pop(key, None)
                log.exception("Flow Pulse 计算失败 %s %s", *key)
            finally:
                with self._book_lock:
                    self._busy.pop(key, None)
                done.set()

    def _pulse_step(self, book: PulseBook) -> dict:
        t, day = book.t, book.day
        now = self.now_fn().timestamp()
        today = day == last_session_day(self.now_fn())
        got = self._chains.get(t)
        fb = (float(got[1]), got[2].timestamp()) if (got and today and got[1] and got[2] is not None
                                                     and got[2].astimezone(ET).date().isoformat() == day) else None
        spot_at = self._spot_at_fn(t, day, fb)
        first = book.done == 0
        pause = 0.004 if first else 0.0                            # 首次补算时让出 GIL，不和行情推送抢
        book.ingest(self.store, pause=pause)
        book.load_gex()
        eng = self.engines.get(t) if today else None

        def micro(ts, direction):
            # 拥挤度按 ts 因果取帧（engine.state_at），同一锁下读取信号与状态，杜绝补算读到格点之后的帧
            with self._lock:
                return evaluate_microstructure_resonance(eng, ts, direction)
        book.advance(now, spot_at, live_gex=(lambda: self._live_gex(t)) if today else None,
                     micro_fn=micro if eng is not None else None, pause=pause)
        gens = book.gens(book.done, spot_at)
        out = {"ticker": t, "day": day, "status": "ok" if book.seen else "no_data", "pulse": book.last or {"state": "WARMING"},
               "log": book.tracker.log, "markers": book.tracker.markers, "otm_wing": book.last_wing,
               "bid_telemetry": (book.last or {}).get("bid_telemetry"),
               "wing_events": sorted(book.wing.values(), key=lambda e: e["ts_ms"]), "turns": book.turns(),
               "frames": len(gens), "step_s": 30, "state_counts": dict(book.states), "gex_missing_steps": book.no_gex,
               "spot_series": "kline_1m" if self.klines else "chain_spot_causal",
               # 库里只有终版、按 occurred_at 分帧，无到达时间 / 版本：历史回放不冒充到达时间可见性（审计 P0-06）
               "replay_mode": "live_incremental" if today else "event_time_final", "safety": "OBSERVATION_ONLY"}
        if t not in INDEX_TICKERS:
            rows = [{"right": e["right"], "side": f"at_{e['side']}", "premium_usd": e["premium"]}
                    for g in gens for e in g["events"] if e["side"]]
            ts1 = book.t0 + book.done * 10.0
            out["call_split"] = self._call_split(rows, gens, t, ts1, live=today, flex_fn=(lambda: micro(ts1, "up")) if eng is not None else None)
        return out

    def _live_gex(self, t: str) -> dict | None:
        """最新曝光帧的 0DTE 净 GEX、Top-3 节点、Call/Put 墙与来源时刻（订单流口径优先）。
        只用 0DTE：不退到全到期（二者符号可能相反，审计 P0-05）；无来源时刻 → None。"""
        from app.services.pulse_book import levels_from_profile
        f = self.expo.latest_frame(t) if self.expo else None
        sc = ((f or {}).get("scopes") or {}).get("0dte")
        if not f or f.get("ts") is None or not sc or sc.get("status") != "ok":
            return None
        data = sc["data"].get("orderflow") if sc["data"].get("orderflow") is not None else sc["data"].get("naive:oi")
        if data is None:
            return None
        g = data[_GEX_IDX]
        ks = [float(k) for k in sc["strikes"]]
        cw, pw = levels_from_profile(ks, [float(x) for x in g], float(f["spot"])) if f.get("spot") else (None, None)
        return {"ts": float(f["ts"]), "net": float(g.sum()), "nodes": [ks[i] for i in np.argsort(-np.abs(g))[:3]],
                "call_wall": cw, "put_wall": pw}

    def _atm_iv_change(self, t: str, t0: float, t1: float, expiry: str | None) -> float | None:
        if expiry is None:
            return None
        try:
            hist = list(self.iv_hist_fn(t)) if self.iv_hist_fn else []
        except Exception:  # noqa: BLE001
            return None
        is_today = expiry == datetime.fromtimestamp(t1, ET).date().isoformat()
        key = "atm_0dte" if is_today else "atm_ref"
        points = sorted(
            (p for p in hist if t0 <= p["ts"] <= t1 and p.get("source")
             and (is_today or p.get("atm_ref_label") == f"nearest:{expiry}")
             and np.isfinite(p.get(key) or 0) and (p.get(key) or 0) > 0),
            key=lambda p: p["ts"],
        )
        if not points:
            return None
        last = points[-1]
        first = next(p for p in points if p["source"] == last["source"])
        if last["ts"] - first["ts"] < 60:
            return None
        return float(last[key] - first[key])

    def _call_rich_state(self, t: str, live: bool) -> dict:
        """同标的、同期限（最近到期）微笑的 Call 偏贵判定；缺微笑证据 → call_rich=None（分裂器不可用）。"""
        if not live:
            return {"call_rich": None, "reason": "replay_no_smile"}
        try:
            view = self.smile_fn(t) if self.smile_fn else None
        except Exception:  # noqa: BLE001
            view = None
        if not view or view.get("status") != "ok":
            return {"call_rich": None, "reason": "no_smile"}
        sls = [x for x in view.get("slices") or [] if x.get("status", "ok") == "ok"
               and isinstance((x.get("skew") or {}).get("rr25"), (int, float)) and np.isfinite((x.get("skew") or {})["rr25"])]
        if not sls:
            return {"call_rich": None, "reason": "no_rr25"}
        sl = min(sls, key=lambda x: (x.get("dte", 1e9), x.get("expiry", "")))
        rr = float(sl["skew"]["rr25"])
        return {"call_rich": rr > CALL_RICH_RR25_MIN, "expiry": sl["expiry"], "rr25": rr, "source": "vol_surface_smile"}

    def _wall_break_inputs(self, t: str, expiry) -> dict:
        """同期限 Call Wall、现价与 Call Wall 处 Volume > OI（破墙流）。缺链 → 各项 None/False。"""
        f = self.expo.latest_frame(t) if self.expo else None
        chain = ((f or {}).get("inputs") or {}).get("clean")
        if not f or chain is None or not len(chain) or expiry is None:
            return {"spot": None, "call_wall": None, "volume_gt_oi_wall_flow": False}
        now = self.now_fn()
        exp = self._pick_expiry(chain, now, expiry, pm_0dte=t.upper() in {"SPX", "SPXW"})
        if exp is None:
            return {"spot": None, "call_wall": None, "volume_gt_oi_wall_flow": False, "detail": "微笑期限不在最新链中"}
        spot = float(f["spot"])
        tau = tau_years(exp, now, annual_minutes(t), pm_0dte=t.upper() in {"SPX", "SPXW"})
        r, q = float(f.get("r") or 0.0), float(f.get("q") or 0.0)
        rows = self._slice_rows(chain, exp)
        lv = H.slice_levels(rows, spot, tau, r, q, WALL_CONVENTION)
        cw = lv.get("call_wall")
        vflow = False
        if cw is not None:
            c = next((x for x in rows if x["right"] == "C" and x["strike"] == cw), None)
            vflow = bool(c and np.isfinite(c["volume"]) and np.isfinite(c["oi"]) and c["oi"] > 0 and c["volume"] > c["oi"])
        return {"spot": spot, "call_wall": cw, "volume_gt_oi_wall_flow": vflow, "expiry": exp.isoformat()}

    def _call_split(self, rows, gens, t, ts1, *, live: bool = True, flex_fn=None) -> dict:
        """3.txt §2.3：仅在同期限微笑判定 call_rich 后分裂；价/波变化取同一窗口 [ts1−12m, ts1]、同一 tenor。"""
        buy = tot = 0.0
        for r in rows:
            if r.get("right") == "C" and r.get("side") in ("at_ask", "at_bid"):
                p = float(r.get("premium_usd") or 0)
                tot += p
                buy += p if r["side"] == "at_ask" else 0.0
        share = buy / tot if tot > 0 else None
        t0 = ts1 - PULSE_LOOKBACK_S
        win = [g for g in gens if t0 <= g.get("ts", ts1) <= ts1]
        d_spot = (win[-1]["spot"] - win[0]["spot"]) if len(win) >= 2 else None
        rich = self._call_rich_state(t, live)
        d_iv = self._atm_iv_change(t, t0, ts1, rich.get("expiry"))
        wb = self._wall_break_inputs(t, rich.get("expiry")) if rich["call_rich"] else {"spot": None, "call_wall": None,
                                                                                       "volume_gt_oi_wall_flow": False}
        try:
            flex = bool(flex_fn()["flex_crowded"]) if flex_fn else False
        except Exception:  # noqa: BLE001
            flex = False
        inputs = {"call_active_buy_share": share, "d_spot": d_spot, "d_atm_iv": d_iv, "spot": wb["spot"], "call_wall": wb["call_wall"],
                  "volume_gt_oi_wall_flow": wb["volume_gt_oi_wall_flow"], "call_flex_elevated": flex}
        if rich["call_rich"] is None:
            out = {"state": None, "status": "unavailable", "missing": ["call_rich"]}
        else:
            out = classify_call_rich(call_active_buy_share=share, volume_gt_oi_wall_flow=wb["volume_gt_oi_wall_flow"],
                                     d_spot=d_spot, d_atm_iv=d_iv, spot=wb["spot"], call_wall=wb["call_wall"],
                                     call_flex_elevated=flex, call_rich=rich["call_rich"])
            if not rich["call_rich"]:
                out.update(status="not_call_rich")
        out["call_rich"] = rich
        out["iv_unavailable"] = d_iv is None   # 仅在标的确无 ATM IV 历史时降级，spot_iv_up 不伪造
        out["inputs"] = inputs
        return out

    def baseline_info(self, t: str, today: str) -> dict:
        """有效双翼 TOD 历史天数（曲面微观序列中两翼因子齐全的交易日，不含今天）→ 基线模式。
        signal_iv 只存 ATM，不能证明两翼可用，不再用它计数。读不到 / 未接入 → 强制 cold_start_1d、关闭 Quad C/D。"""
        try:
            n = int(self.wing_days_fn(t, today)) if self.wing_days_fn else None
        except Exception:  # noqa: BLE001
            n = None
        if n is None:
            return {**baseline_mode(0), "days": None, "status": "unavailable", "detail": "无法确认有效双翼 TOD 历史，保持冷启动"}
        out = {**baseline_mode(n), "status": "ok", "days_basis": "wing_tod"}
        if n < COLD_START_DAYS:
            out.update(baseline_mode="cold_start_1d", quad_cd_enabled=False)
        return out

    def wall_inputs(self, t: str) -> dict:
        """/api/vol/rnd 复用：最新曝光帧的单执行价 GEX 轮廓（与 hgreeks 同源）。"""
        f = self.expo.latest_frame(t) if self.expo else None
        sc = ((f or {}).get("scopes") or {}).get("all") or {}
        if not f or sc.get("status") != "ok":
            return {"strike_profile": []}
        data = sc["data"].get("orderflow") if sc["data"].get("orderflow") is not None else sc["data"].get("naive:oi")
        if data is None:
            return {"strike_profile": []}
        return {"strike_profile": [{"strike": float(k), "gex": float(g)} for k, g in zip(sc["strikes"], data[_GEX_IDX])]}

    # ---------------- 同期限切片 / 墙体 profile / 5 分钟观测 ----------------
    @staticmethod
    def _pick_expiry(chain, now, expiry=None, *, pm_0dte=False):
        today = now.astimezone(ET).date()
        closed = pm_0dte and pm_close_remaining(now) <= 0
        exps = sorted({e for e in chain.expiry if e >= today and not (closed and e == today)})
        if expiry is not None:
            if isinstance(expiry, str):
                expiry = date.fromisoformat(expiry[:10])
            return expiry if expiry in exps else None
        return exps[0] if exps else None

    @staticmethod
    def _slice_rows(chain, exp) -> list[dict]:
        """单到期日 rows，按 (right, strike) 去重归并（严格递增，杜绝重复行权价除零）。"""
        return H.rows_from_chain(chain, exp)

    @staticmethod
    def _slice_profile(rows, spot, tau, r, q, convention=WALL_CONVENTION) -> list[dict]:
        """同一到期日切片、同一持仓约定的单执行价 GEX（USD/1%），供 RND 分墙。"""
        return H.strike_gex_profile(rows, spot, tau, r, q, convention)

    def _record_obs(self, t, chain, spot, now) -> None:
        if chain is None or not spot or not len(chain):
            return
        spot = float(spot)
        if not (np.isfinite(spot) and spot > 0):
            return
        exp = self._pick_expiry(chain, now, pm_0dte=t.upper() in {"SPX", "SPXW"})
        if exp is None:
            return
        atm = _atm_iv_of([{"strike": float(chain.strike[i]), "iv": float(chain.iv[i])} for i in range(len(chain))
                          if chain.expiry[i] == exp and np.isfinite(chain.iv[i])], spot)
        self._push_obs(t, exp, now.timestamp(), spot, atm)

    def _push_obs(self, t, exp, ts, spot, atm_iv) -> None:
        dq = self._obs.setdefault((t, exp), deque())
        if dq and ts <= dq[-1][0]:
            return
        dq.append((float(ts), float(spot), None if atm_iv is None else float(atm_iv)))
        while dq and ts - dq[0][0] > OBS_KEEP_S:
            dq.popleft()

    def _observed_5m(self, t, exp, ts, spot, atm_iv) -> dict:
        """同期限过去 5 分钟快照 → 实际 Δspot%、ΔIV pts；样本不足 → 对应项 None。"""
        lo, hi = LOOKBACK_TOL_S
        cands = [o for o in self._obs.get((t, exp), ()) if lo <= ts - o[0] <= hi]
        if not cands:
            return {"delta_spot_pct_5m": None, "delta_iv_pts_5m": None, "ref_ts": None}
        ref = min(cands, key=lambda o: abs(ts - o[0] - LOOKBACK_5M_S))
        d_spot = (spot / ref[1] - 1.0) * 100.0 if ref[1] > 0 else None
        d_iv = (atm_iv - ref[2]) * 100.0 if atm_iv is not None and ref[2] is not None else None
        return {"delta_spot_pct_5m": d_spot, "delta_iv_pts_5m": d_iv, "ref_ts": ref[0]}

    def wall_inputs(self, t: str, expiry=None) -> dict:
        """/api/vol/rnd 复用：与 hgreeks 同口径——锁定同一 expiry 切片、同一持仓约定（street_oi）的单执行价 GEX。"""
        f = self.expo.latest_frame(t) if self.expo else None
        chain = ((f or {}).get("inputs") or {}).get("clean")
        if not f or chain is None or not len(chain):
            return {"strike_profile": []}
        now = self.now_fn()
        exp = self._pick_expiry(chain, now, expiry, pm_0dte=t.upper() in {"SPX", "SPXW"})
        if exp is None:
            return {"strike_profile": [], "expiry": str(expiry), "detail": "该到期日不在最新链中"}
        spot = float(f["spot"])
        tau = tau_years(exp, now, annual_minutes(t), pm_0dte=t.upper() in {"SPX", "SPXW"})
        r, q = float(f.get("r") or 0.0), float(f.get("q") or 0.0)
        return {"strike_profile": self._slice_profile(self._slice_rows(chain, exp), spot, tau, r, q),
                "expiry": exp.isoformat(), "convention": WALL_CONVENTION}

    # ---------------- 高阶 Greeks ----------------
    def hgreeks_view(self, t: str, *, delta_spot_pct_5m: float | None = None, delta_iv_pts_5m: float | None = None) -> dict:
        """delta_* 均未传 → 默认从同期限 5 分钟前快照计算实际变动（input_mode=observed_5m）；
        任一显式传入 → 手动情景（input_mode=manual）；历史不足 → 缺失项标出，对应需求置 None，不再静默按 0 计。"""
        now = self.now_fn()
        f = self.expo.latest_frame(t) if self.expo else None
        inputs = (f or {}).get("inputs") or {}
        chain = inputs.get("clean")
        if chain is None or not len(chain):
            return {"ticker": t, "status": "no_data", "safety": H.SAFETY}
        spot = float(f["spot"])
        today = now.astimezone(ET).date()
        exp = self._pick_expiry(chain, now, pm_0dte=t.upper() in {"SPX", "SPXW"})
        clock_mpy = annual_minutes(t)
        if exp is None:
            return {"ticker": t, "status": "no_active_expiry", "safety": H.SAFETY}
        tau = tau_years(exp, now, clock_mpy, pm_0dte=t.upper() in {"SPX", "SPXW"})
        r, q = float(f.get("r") or 0.0), float(f.get("q") or 0.0)
        rows = self._slice_rows(chain, exp)
        profile = self._slice_profile(rows, spot, tau, r, q)
        atm_iv = _atm_iv_of(rows, spot)
        ts = now.timestamp()
        if delta_spot_pct_5m is not None or delta_iv_pts_5m is not None:
            mode, obs = "manual", {"delta_spot_pct_5m": delta_spot_pct_5m, "delta_iv_pts_5m": delta_iv_pts_5m, "ref_ts": None}
        else:
            mode, obs = "observed_5m", self._observed_5m(t, exp, ts, spot, atm_iv)
        self._push_obs(t, exp, ts, spot, atm_iv)
        missing = [k for k in ("delta_spot_pct_5m", "delta_iv_pts_5m") if obs[k] is None and mode == "observed_5m"]
        if mode == "manual":
            obs = {**obs, "delta_spot_pct_5m": obs["delta_spot_pct_5m"] or 0.0, "delta_iv_pts_5m": obs["delta_iv_pts_5m"] or 0.0}
        tf = H.three_factor_demand(rows, spot, tau, delta_spot_pct_5m=obs["delta_spot_pct_5m"] or 0.0,
                                   delta_iv_pts_5m=obs["delta_iv_pts_5m"] or 0.0, r=r, q=q, clock_minutes_per_year=clock_mpy)
        if tf.get("status") == "ok" and missing:
            for c in tf["conventions"].values():
                if "delta_spot_pct_5m" in missing:
                    c["gamma_demand_usd"] = None
                if "delta_iv_pts_5m" in missing:
                    c["vanna_demand_usd"] = None
                c["total_3factor_demand_usd"] = None
        if tf.get("status") == "ok":
            tf.update(input_mode=mode, inputs={"delta_spot_pct_5m": obs["delta_spot_pct_5m"], "delta_iv_pts_5m": obs["delta_iv_pts_5m"],
                                               "ref_ts": obs["ref_ts"]}, missing=missing, complete=not missing)
        rnd = H.local_rnd(rows, spot, tau, strike_profile=profile, r=r, em_rails=H.em_rails_1sd(spot, atm_iv, tau))
        rnd_slim = {k: v for k, v in rnd.items() if k != "grid"}
        eng = self.engines.get(t)
        return {"ticker": t, "status": "ok", "safety": H.SAFETY, "expiry": exp.isoformat(), "spot": spot, "tau_years": tau,
                "baseline": self.baseline_info(t, today.isoformat()),
                "low_freq_sampling": bool(eng.low_freq()) if eng is not None else False,
                "wall_profile": {"expiry": exp.isoformat(), "convention": WALL_CONVENTION, "n_strikes": len(profile)},
                "three_factor": tf,
                "smile": H.smile_diagnostics(rows, spot, tau, r=r, q=q),
                "mid_butterfly": H.detect_mid_butterfly_violations(rows), "rnd": rnd_slim,
                "speed_cliff": H.speed_cliff_strike(rows, spot, tau, r=r, q=q),
                "zomma_flip": H.zomma_flip_shift(rows, spot, tau, r=r, q=q),
                "scenarios": H.build_future_scenarios(rows, spot, tau, r=r, q=q, rnd=rnd, walls=rnd.get("walls"))}
