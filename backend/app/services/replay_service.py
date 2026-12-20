"""休市 / 盘前回放上一个完整交易日（只读本地数据，0 units）。

何时生效（active）：直到当日 09:30 ET 之后收到第一笔真实推送（夜航社 flow / Moomoo 1m K 线，mark_live）为止。
不再 09:00 硬清屏：09:00–09:30 盘前仍返回上日快照，replay.mode = premarket_standby；首笔实盘到达后无缝切换。
接口层规则：实时结果可用（status ok / 有事件）就用实时；否则用回放结果，并带 replay={day, asof, ...} 标记。

回放日：本地有数据的最近一个交易日 d（d < 今天；今天 16:00 之后也可以是今天）。

数据来源（全部本地）：
- 期权流：ignition.db flow_live（新后端实时落的夜航社推送原文）→ 没有则 data/lake/.../dataset=flow_events 的 raw 列；
  逐条喂规格 2.3 的 OrderflowEngine（与实时同一套 HIRO / Tide 公式）。
- SPY / QQQ 点位与 GEX 分布：data/lake/.../dataset=chain_snapshots（Moomoo 链快照，盘中每 5 分钟）→ 规格 1.2 compute_levels；
  取 15:50 ET 及之前最后一帧（避开到期前最后几分钟 τ→0）。注意：旧采集只存了 0DTE 链，点位口径为「仅 0DTE」，在 source 标明。
- SPX 点位：ignition.db dealer_frames（夜航社 dealer-gex 历史帧，已落盘，不再请求）最后一帧完整帧；
  GEX 分布用帧内 heatmap_all_gex（供应商口径，标明）。
- 信号：规格 5.2 HIRO 背离按分钟因果重放（每分钟用当时最近一帧链快照点位）；5.1 / 5.3 / 5.4 依赖 20 日分时基线，
  本地基线为空 → insufficient_sample（如实标注，不编造）。另附「流向事件」（engine/flow_events，非规格信号，口径随事件给出）。
结果缓存到 DATA_ROOT/cache/replay/{day}/{T}.json（派生数据，可随时删除重算）。
"""
from __future__ import annotations

from app.engine.clock import annual_minutes

import json
import logging
import threading
from datetime import date, datetime, time, timedelta
from pathlib import Path

import numpy as np

from app.config import Settings
from app.engine.clock import is_trading_day
from app.engine.flow_events import flow_events
from app.timeutil import ET, wall_to_utc

log = logging.getLogger(__name__)
CACHE_VERSION = 6  # 修订条件码过滤和按标的交易分钟
LEVELS_CUTOFF = time(15, 50)
WINDOW_START, WINDOW_END = time(9, 0), time(16, 0)


def replay_window_closed(now: datetime) -> bool:
    """True = 处于「交易日 09:00–16:00 ET」窗口（不回放）。"""
    n = now.astimezone(ET)
    return is_trading_day(n.date()) and WINDOW_START <= n.time() < WINDOW_END


RTH_OPEN = time(9, 30)
LIVE_END = time(16, 15)
LIVE_MAX_AGE_S = 180.0  # 推送时刻与现在相差超过它 = 订阅时补推的旧快照，不是实盘
FLOW_FINAL = time(16, 20)  # 期权流当日收尾；早于它算出的回放缓存不完整


def replay_mode(now: datetime) -> str:
    """premarket_standby = 交易日开盘前（< 09:30 ET，等待首笔实盘）；其余 replay。"""
    n = now.astimezone(ET)
    return "premarket_standby" if is_trading_day(n.date()) and n.time() < RTH_OPEN else "replay"


def is_live_push(ts: datetime) -> bool:
    """当日 09:30 ET 及之后的推送才算「首笔实盘」（盘前零星数据不触发切换）。"""
    n = ts.astimezone(ET)
    return is_trading_day(n.date()) and RTH_OPEN <= n.time() <= LIVE_END


def pick_replay_day(candidates: list[str], now: datetime) -> str | None:
    n = now.astimezone(ET)
    today = n.date().isoformat()
    ok = [d for d in candidates if d < today or (d == today and n.time() >= WINDOW_END)]
    ok = [d for d in ok if is_trading_day(date.fromisoformat(d))]
    return max(ok) if ok else None


# 等价于 SELECT DISTINCT session_date FROM flow_live，但沿索引逐日跳跃（毫秒级）；DISTINCT 要扫完整个索引（数千万行）
FLOW_DAYS_SQL = ("WITH RECURSIVE d(session_date) AS (SELECT MIN(session_date) FROM flow_live UNION ALL "
                 "SELECT (SELECT MIN(session_date) FROM flow_live WHERE session_date>d.session_date) FROM d "
                 "WHERE d.session_date IS NOT NULL) SELECT session_date FROM d WHERE session_date IS NOT NULL")


class ReplayService:
    def __init__(self, settings: Settings, main_db, klines, *, now_fn=None):
        self.s, self.db, self.klines = settings, main_db, klines
        self.now_fn = now_fn or (lambda: datetime.now(ET))
        self.day: str | None = None
        self.status = "idle"  # idle | loading | ready | none | error
        self.data: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._chain_cache: dict[tuple, object] = {}
        self.live_day: str | None = None
        self._dirty: set[tuple[str, str]] = set()
        self._wake = threading.Event()
        # 核心标的先建、其余后台低优先级（被请求的插队）：回放日一确定下游就放行，不等全部标的算完
        self.pending: list[str] = []
        self._want: set[str] = set()
        self.bg_gap_s = 0.5

    # ------------------------------------------------------------ 对外
    def active(self) -> bool:
        return self.live_day != self.now_fn().astimezone(ET).date().isoformat()

    def mark_live(self, ts: datetime) -> None:
        """任意线程调用（O(1)）：当日首笔 ≥ 09:30 的真实推送 → 停止回放，接口切为当日实盘。"""
        if self.live_day is None or self.live_day < ts.astimezone(ET).date().isoformat():
            # 收盘后重启：OpenD 订阅即补推最后一根 16:00 K 线。它不是新的实盘，不能据此关掉回放（否则各面板全空）
            if is_live_push(ts) and abs((self.now_fn() - ts).total_seconds()) <= LIVE_MAX_AGE_S:
                self.live_day = ts.astimezone(ET).date().isoformat()
                log.info("收到当日首笔实盘推送 %s，回放停止", ts.isoformat())

    def start(self) -> None:
        if self._thread is None:
            self.status = "loading"  # 线程起来之前就标记，后续预热 / 重建据此等待
            self._thread = threading.Thread(target=self._run, name="replay", daemon=True)
            self._thread.start()

    def get(self, ticker: str) -> dict | None:
        """回放生效时返回回放结果；当日已收到实盘时，只有「同一天」的回放仍可作缺项兜底（接口层实时优先）。"""
        with self._lock:
            d = self.data.get(ticker)
        if d is None and ticker in self.pending:   # 非核心还在后台队列：插队，下一个就建
            self._want.add(ticker)
            self._wake.set()
        if self.active() or (d and d.get("day") == self.live_day):
            return d
        return None

    def meta(self, ticker: str) -> dict:
        d = self.get(ticker)
        mode = replay_mode(self.now_fn())
        return {"day": (d or {}).get("day") or self.day, "status": self.status, "asof": (d or {}).get("asof"), "mode": mode,
                "note": "盘前待开盘（上日快照）· 09:30 首笔实盘到达自动切换" if mode == "premarket_standby"
                else "上交易日最后一帧 · 首笔实盘到达自动切换"}

    # ------------------------------------------------------------ 计算
    def _candidates(self) -> list[str]:
        days = {p.name.split("=", 1)[1] for p in self.s.lake_dir.glob("session_date_et=*") if p.is_dir()}
        try:
            days |= {r["session_date"] for r in self.db.query(FLOW_DAYS_SQL)}
        except Exception:  # noqa: BLE001
            pass
        return sorted(days)

    ROLL_CHECK_S = 60.0

    def _run(self) -> None:
        self._load_day()
        while True:  # 跨日自动换回放日（进程跨夜运行：盘后 16:00 起换成当日，次日盘前继续展示它）
            if not self.pending:
                self._wake.wait(self.ROLL_CHECK_S)
                self._wake.clear()
            try:
                self._bg_step()
                self._refresh_dirty()
                if self.active() and pick_replay_day(self._candidates(), self.now_fn()) != self.day:
                    self._load_day()
            except Exception as e:  # noqa: BLE001
                log.warning("回放换日检查失败: %s", e)

    def _bg_step(self) -> None:
        """后台低优先级建一个非核心标的（有缓存直接读）；被请求的先建。每个之间让出一段时间。"""
        if not self.pending or not self.day:
            return
        want = [t for t in self.pending if t in self._want]
        t = (want or self.pending)[0]
        self.pending.remove(t)
        self._want.discard(t)
        day = self.day
        try:
            d = self._load_cache(t) or self._compute(t)
            if day == self.day:
                with self._lock:
                    self.data = {**self.data, t: d}
        except Exception as e:  # noqa: BLE001
            log.warning("回放 %s %s 失败: %s", t, day, e)
        if not self.pending:
            log.info("回放后台补建完成：%s（%d 个标的）", day, len(self.data))
        elif not self._want:
            self._wake.wait(self.bg_gap_s)

    def on_bars_filled(self, t: str, day: str) -> None:
        """K 线补齐通知（O(1)）：回放日的 K 线变完整 → 后台重算该标的的信号（期权流复用缓存）。"""
        self._dirty.add((t, day))
        self._wake.set()

    def _refresh_dirty(self) -> None:
        while self._dirty:
            t, day = self._dirty.pop()
            if day == self.day and t in self.s.TICKERS and (d := self._load_cache(t)) is not None:
                with self._lock:
                    self.data[t] = d

    def _load_day(self) -> None:
        """计算新回放日；完成前旧回放日数据保持可见，算好后整体替换（不清空）。"""
        try:
            if not self.data:
                self.status = "loading"
            day = pick_replay_day(self._candidates(), self.now_fn())
            if not day:
                if not self.data:
                    self.status = "none"
                return
            if day == self.day and self.data:
                return
            prev_day, self.day = self.day, day
            fresh: dict[str, dict] = {}
            order = self.s.warm_order(self.s.TICKERS)
            core = [t for t in order if t in self.s.WARM_TICKERS] or order
            self.pending, self._want = [t for t in order if t not in core], set()
            for t in core:  # 只同步建核心标的；其余进后台队列（_bg_step），被请求时插队
                try:
                    fresh[t] = self._load_cache(t) or self._compute(t)
                    if not prev_day:  # 首次加载没有旧数据可保留：算好一个就显示一个
                        with self._lock:
                            self.data = dict(fresh)
                except Exception as e:  # noqa: BLE001
                    log.warning("回放 %s %s 失败: %s", t, day, e)
            if not fresh and prev_day:
                self.day = prev_day
                return
            with self._lock:
                self.data = fresh
            self.status = "ready"
            log.info("回放就绪：%s（核心 %s；后台待建 %d 个）", day, ",".join(sorted(fresh)), len(self.pending))
        except Exception as e:  # noqa: BLE001
            if not self.data:
                self.status = "error"
            log.exception("回放失败: %s", e)

    def _cache_path(self, t: str) -> Path:
        return self.s.data_root / "cache" / "replay" / str(self.day) / f"{t}.json"

    def _load_cache(self, t: str) -> dict | None:
        p = self._cache_path(t)
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if d.get("v") != CACHE_VERSION:
                return None
            done = datetime.fromtimestamp(p.stat().st_mtime, ET)
            if done < datetime.combine(date.fromisoformat(str(self.day)), FLOW_FINAL, ET):
                return None  # 当日期权流收尾之前算的：不完整，重算
        except (OSError, ValueError):
            return None
        if len(self._rth_bars(t)) != d.get("bars_n"):  # K 线之后被补齐：只重算信号，期权流复用
            return self._compute(t, flow=d.get("flow"))
        return d

    def _rth_bars(self, t: str) -> list[dict]:
        from app.engine import realized as rv
        return rv.rth_bars(self.klines.bars(t, self.day))

    def _save_cache(self, t: str, d: dict) -> None:
        p = self._cache_path(t)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(d, default=float), encoding="utf-8")
            tmp.replace(p)
        except OSError as e:
            log.warning("回放缓存写入失败 %s: %s", p, e)

    def _compute(self, t: str, flow: dict | None = None) -> dict:
        day = self.day
        bars = self.klines.bars(t, day)
        flow = flow or self._flow(t, day)
        frames = self._spx_frames(day) if self.s.moomoo_code(t) is None else self._chain_levels(t, day)
        levels = frames[-1][1] if frames else {"ticker": t, "status": "unavailable", "detail": f"{day} 无本地点位数据"}
        signals = self._signals(t, bars, flow, frames)
        asof_ts = max([b["time"] for b in self._rth_bars(t)] or [0])
        out = {"v": CACHE_VERSION, "ticker": t, "day": day, "bars_n": len(self._rth_bars(t)),
               "asof": datetime.fromtimestamp(wall_to_utc(asof_ts), ET).isoformat() if asof_ts else None,
               "flow": flow, "levels": levels, "signals": signals}
        self._save_cache(t, out)
        return out

    # ---- 期权流（规格 2.3，与实时同一引擎） ----
    def _flow_rows(self, t: str, day: str) -> list[dict]:
        try:
            # 走 (session_date, ticker) 索引流式读，Python 里按时间排序（SQLite ORDER BY occurred_at 要整表临时排序，慢一个数量级）
            out = []
            for r in self.db.iter_query("SELECT payload FROM flow_live WHERE session_date=? AND ticker=?", (day, t)):
                try:
                    out.append(json.loads(r["payload"]))
                except (TypeError, ValueError):
                    continue
            if out:
                out.sort(key=lambda x: x.get("occurred_at") or "")
                return out
        except Exception:  # noqa: BLE001
            pass
        import pyarrow.parquet as pq
        d = self.s.lake_dir / f"session_date_et={day}" / f"symbol={t}" / "dataset=flow_events"
        out = []
        for f in sorted(d.glob("*.parquet")) if d.is_dir() else []:
            for raw in pq.read_table(f, columns=["raw"]).column("raw").to_pylist():
                try:
                    out.append(json.loads(raw))
                except (TypeError, ValueError):
                    continue
        out.sort(key=lambda r: r.get("occurred_at") or "")
        return out

    def _flow(self, t: str, day: str) -> dict:
        from app.engine.orderflow import OrderflowEngine, print_from_nightwatch
        rows = self._flow_rows(t, day)
        if not rows:
            return {"ticker": t, "status": "unavailable", "detail": f"{day} 无本地期权流"}
        bars = self.klines.bars(t, day)
        closes = {b["time"]: b["close"] for b in bars}  # 分钟末挂钟秒 → 收盘

        def spot_at(_t, ts):  # 成交行没带标的价（SPX）：用该分钟 1m 收盘
            from app.timeutil import wall
            m = (wall(ts.astimezone(ET)) // 60 + 1) * 60
            return closes.get(m) or closes.get(m - 60)

        eng = OrderflowEngine(r=self.s.RATE_R, q=self.s.div_yield(t), spot_lookup=spot_at)
        for r in rows:
            p = print_from_nightwatch(r)
            if p is not None and p.ticker == t:
                eng.ingest(p)
        snap = eng.snapshot(t)
        snap["degradations"] = list(snap.get("degradations") or []) + ["回放：Δ 用 BSM（无当时链 Δ 快照）"]
        return snap

    # ---- SPY / QQQ：链快照 → 规格 1.2 点位 ----
    def _load_chain(self, f):
        """一个 chain_snapshots parquet → (Chain, spot, at)；空 / 越界返回 None。"""
        import pyarrow.parquet as pq
        from app.engine.exposures import Chain
        from app.engine.greeks import iv_to_fraction
        tb = pq.read_table(f).to_pandas()
        if tb.empty:
            return None
        ts = float(tb["snapshot_at"].max())
        at = datetime.fromtimestamp(ts, ET)
        if at.time() > LEVELS_CUTOFF or at.time() < time(9, 30):
            return None
        src = str(tb["source"].iloc[0])
        chain = Chain(
            strike=tb["strike"].to_numpy(float), is_call=(tb["right"] == "C").to_numpy(),
            expiry=[date.fromisoformat(str(x)[:10]) for x in tb["expiration"]],
            iv=iv_to_fraction(tb["iv"].fillna(0).to_numpy(float), "moomoo" if src == "moomoo" else "nightwatch"),
            oi=tb["oi"].fillna(0).to_numpy(float), volume=tb["volume"].fillna(0).to_numpy(float),
            bid=tb["bid"].fillna(0).to_numpy(float), ask=tb["ask"].fillna(0).to_numpy(float),
            delta_vendor=tb["delta"].to_numpy(float), meta={"source": src})
        spot = float(tb["underlying"].dropna().iloc[-1])
        return chain, spot, at

    def _snap_files(self, t: str, day: str) -> list:
        d = self.s.lake_dir / f"session_date_et={day}" / f"symbol={t}" / "dataset=chain_snapshots"
        return sorted(d.glob("snap-*.parquet")) if d.is_dir() else []

    def last_chain(self, t: str):
        """最近一帧本地链快照 (Chain, spot, at)：当日 lake 优先，否则最近 7 个交易日（收盘前最后一帧）。
        供 OI 阶梯 / IV SKEW 在 OpenD 链缺失时回退（盘中、盘后都可用）；只读本地，0 units。"""
        today = self.now_fn().astimezone(ET).date().isoformat()
        root = self.s.lake_dir
        days = sorted({p.name.split("=", 1)[1] for p in root.glob("session_date_et=*")} if root.is_dir() else set(),
                      reverse=True)
        days = [d for d in days if d <= today][:7]
        for day in days:
            files = self._snap_files(t, day)
            if not files:
                continue
            key = (t, day, len(files))
            if key not in self._chain_cache:
                res = None
                for f in reversed(files):
                    res = self._load_chain(f)
                    if res is not None:
                        break
                self._chain_cache[key] = res
            if self._chain_cache[key] is not None:
                return self._chain_cache[key]
        return None

    def _chain_levels(self, t: str, day: str) -> list[tuple[int, dict]]:
        from app.engine.exposures import compute_levels
        from app.engine.labels import labels_from_chain
        out = []
        for f in self._snap_files(t, day):
            got = self._load_chain(f)
            if got is None:
                continue
            chain, spot, at = got
            src = chain.meta["source"]
            lv = compute_levels(chain, spot, at, mins_per_year=annual_minutes(t), pm_0dte=t.upper() in {"SPX", "SPXW"}, mode="naive", r=self.s.RATE_R, q=self.s.div_yield(t))
            exps = sorted({e.isoformat() for e in chain.expiry})
            lv.update({"ticker": t, "computed_at": at.isoformat(), "contracts": len(chain),
                       "source": f"回放 · {src} 链快照（到期日 {', '.join(exps[:3])}{' …' if len(exps) > 3 else ''}）"})
            lv["labels"] = labels_from_chain(lv)
            out.append((int(at.timestamp()), lv))
        # 中间帧只留信号要用的字段，最后一帧保留 by_strike（GEX 分布）
        slim = [(ts, {k: v for k, v in lv.items() if k != "by_strike"}) for ts, lv in out[:-1]]
        return slim + out[-1:]

    # ---- SPX：dealer-gex 历史帧 ----
    def _spx_frames(self, day: str) -> list[tuple[int, dict]]:
        from app.engine.labels import _lab, _nearest
        rows = self.db.query("SELECT frame_ts, net_gex, cw, pw, flip, mag, strikes_json FROM dealer_frames "
                             "WHERE session_date=? AND is_complete=1 ORDER BY frame_ts", (day,))
        bars = self.klines.bars("SPX", day)
        out = []
        for i, r in enumerate(rows):
            ts = int(r["frame_ts"])
            spot = next((b["close"] for b in reversed(bars) if wall_to_utc(b["time"]) <= ts), None)
            strikes = json.loads(r["strikes_json"] or "[]")
            nodes = [{"strike": float(x["strike"]), "net_gex_usd": x.get("net_gex"), "node_type": x.get("role") or None,
                      "rank": x.get("gex_rank")} for x in strikes if x.get("net_gex") not in (None, 0)]
            ks = [n["strike"] for n in nodes]
            cw, pw, flip, mag = r["cw"], r["pw"], r["flip"], r["mag"]
            sup = _nearest(ks, spot, True) if spot else None
            res = _nearest(ks, spot, False) if spot else None
            lv = {"ticker": "SPX", "status": "ok" if spot else "unavailable", "source": "回放 · dealer-gex 历史帧",
                  "spot": spot, "computed_at": datetime.fromtimestamp(ts, ET).isoformat(),
                  "call_wall": cw, "put_wall": pw, "abs_gamma": mag,
                  "zero_gamma": {"value": flip, "status": "ok" if flip else "unavailable"},
                  "vol_trigger": {"value": None, "status": "unavailable"},
                  "totals": {"gex_usd_1pct": r["net_gex"]}, "nodes": nodes,
                  "labels": {
                      "CW": _lab(cw, "dealer-gex call wall"), "PW": _lab(pw, "dealer-gex put wall"),
                      "FLIP": _lab(flip, "dealer-gex gamma flip"), "VT": _lab(None, "dealer-gex 无此字段", "unavailable"),
                      "ABS": _lab(mag, "dealer-gex king"), "MAG": _lab(mag, "U1/U4：king（最大 |净 GEX| 节点）"),
                      "SUP": _lab(sup if sup is not None else pw, "U2/U4：节点现价下方最近（无 → PW）", fallback=sup is None),
                      "RES": _lab(res if res is not None else cw, "U3/U4：节点现价上方最近（无 → CW）", fallback=res is None),
                  }}
            if i == len(rows) - 1:
                hm = [(float(x["strike"]), x.get("heatmap_all_gex")) for x in strikes if x.get("heatmap_all_gex") is not None]
                lv["by_strike"] = {"strike": [k for k, _ in hm], "gex_usd_1pct": [g for _, g in hm],
                                   "basis": "dealer-gex heatmap_all_gex（供应商口径）"}
            out.append((ts, lv))
        return out

    # ---- 信号：规格 5.2 按分钟因果重放 + 流向事件 ----
    def _signals(self, t: str, bars: list[dict], flow: dict, frames: list[tuple[int, dict]]) -> dict:
        from app.engine import realized as rv
        from app.engine import signals as sg
        series = (flow.get("series") or []) if flow.get("status") == "ok" else []
        detectors = {
            "5.1_gamma_squeeze": {"status": "insufficient_sample", "detail": "回放：缺 20 日分时基线（tod_bucket 为空）"},
            "5.3_charm_pin": {"status": "insufficient_sample", "detail": "回放：缺 CHEX 20 日 P80 基线"},
            "5.4_vanna_crush": {"status": "insufficient_sample", "detail": "回放：缺盘中 IV 历史"},
        }
        events: list[dict] = []
        rth = rv.rth_bars(bars)
        if series and rth and frames:
            times = [s["time"] for s in series]
            hiro = np.array([s["hiro_usd"] for s in series])
            tide = np.array([s["ncp_otm"] - s["npp_otm"] for s in series])

            def at(arr, tt):
                i = int(np.searchsorted(times, tt, side="right")) - 1
                return float(arr[i]) if i >= 0 else 0.0

            seen = set()
            statuses = []
            for i in range(12, len(rth)):
                now_t = rth[i]["time"]
                now_utc = wall_to_utc(now_t)
                lv = next((f for ts, f in reversed(frames) if ts <= now_utc), None)
                if not lv or lv.get("status") != "ok":
                    continue
                upto = rth[: i + 1]
                hp, lp = sg.find_pivots(upto, lambda tt: at(hiro, tt), lambda tt: at(tide, tt))
                vw = rv.vwap(upto, time_weighted_fallback=True)   # SPX 无量：时间加权均价
                spot = upto[-1]["close"]
                k = int(np.searchsorted(times, now_t, side="right"))
                last60 = hiro[max(0, k - 60):k]
                b5 = [at(hiro, x) - at(hiro, x - 300) for x in range(rth[0]["time"] + 300, now_t - 299, 300)]
                state = {"total_net_gex": (lv.get("totals") or {}).get("gex_usd_1pct"), "spot": spot,
                         "vol_trigger": (lv.get("vol_trigger") or {}).get("value"),
                         "call_wall": lv.get("call_wall"), "put_wall": lv.get("put_wall"),
                         "vwap_z": (spot - vw["vwap"]) / vw["std"] if vw.get("vwap") is not None and vw.get("std") else None,
                         "hiro_std_60m": float(np.std(last60)) if len(last60) >= 2 else None,
                         "hiro_5m": at(hiro, now_t) - at(hiro, now_t - 300),
                         "mean_abs_hiro_5m": float(np.mean(np.abs(b5))) if b5 else None,
                         "suppress_top": False}  # 正股量 z 需 20 日基线：回放不可得，按「不压制」处理（标明）
                r = sg.detect_hiro_wall_divergence(hp, lp, state)
                statuses.append(r.get("status"))
                s = r.get("signal")
                if s:
                    key = (s["signal"], s.get("p2"))
                    if key in seen:
                        continue
                    seen.add(key)
                    events.append({"day": self.day, "ts": wall_to_utc(now_t), "detector": "5.2_hiro_divergence",
                                   "signal": s["signal"], "payload": s})
            detectors["5.2_hiro_divergence"] = {
                "status": "ok" if "ok" in statuses else (statuses[-1] if statuses else "unavailable"),
                "detail": "回放：按分钟因果重放；正股量 z 压制项无基线（不压制）", "fired": len(events)}
        else:
            detectors["5.2_hiro_divergence"] = {"status": "unavailable", "detail": "回放：缺期权流或点位"}
        for e in flow_events(series):
            events.append({"day": self.day, "ts": wall_to_utc(e["time"]), "detector": "flow_events",
                           "signal": e["signal"], "payload": e})
        events.sort(key=lambda e: e["ts"])
        return {"ticker": t, "status": "replay", "detectors": detectors, "events": events}
