"""高阶敞口服务：规格 1.1（五种敞口 × naive / orderflow × 0DTE 基数）与 10m / 30m / 60m 历史敞口快照。

全部在一个低优先级后台线程里做，事件循环 / HTTP 线程只读内存结果：
- 头寸：按 rowid 游标增量读 ignition.db flow_live（本机已落盘的推送，0 units），喂 engine/positions.DayPositions；
  状态定期存 data/cache/positions，重启只补游标之后的行。上一交易日的状态 → 当日 Q̂(0) 的收盘估计。
- 链：ChainService 监听器给的最近一次链（IV / OI / 成交量 / bid）+ 最新现价，每 EXPOSURE_REFRESH_S 重算一帧。
- 快照环：盘中每 60 s 留一帧（内存，供 10/30/60 分钟对比），每 5 分钟落盘一次，重启 / 休市后仍可查看最后一帧。
- 休市且没有当日快照（当日没运行本服务 / 口径更新）：用最近交易日已落盘的逐笔成交重建收盘帧及其前 10/30/60 分钟帧
  （每合约取该时刻前最后一笔的 IV / 买卖价 / OI / 累计成交量），含已到期的 0DTE 合约。
不请求夜航社任何接口。
"""
from __future__ import annotations

from app.engine.clock import annual_minutes, pm_close_remaining

import hashlib
import json
import logging
import pickle
import threading
import time
from collections import deque
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np

from app.config import Settings
from app.db.sqlite_store import SqliteStore
from app.engine.clock import is_trading_day, last_session_day
from app.engine.exposures import METRICS, Chain, compute_chain_exposures, preprocess, taus
from app.engine.orderflow import print_from_nightwatch
from app.engine.positions import DEGRADATIONS, MODES, ZERO_DTE_BASES, DayPositions, dealer_positions
from app.services.dealer_gex_service import in_session
from app.services.spx_gap_fill import session_minutes
from app.timeutil import ET, wall

log = logging.getLogger(__name__)
CHUNK = 1000
FRAME_S = 60.0
FRAME_KEEP = 75            # 60 分钟对比 + 余量
HISTORY_MIN = (10, 30, 60)
HISTORY_TOL_S = 90.0       # 目标时刻往前找快照的容差；超出 = 当时没有快照，不拿更旧的冒充
SAVE_S = 300.0
VARIANTS = tuple(f"naive:{b}" for b in ZERO_DTE_BASES) + ("orderflow",)
SCOPES = ("all", "0dte")
ROLLED_MATCH = 0.5


def _sig() -> str:
    """状态 / 快照的口径签名：公式源码变了，旧缓存作废。"""
    import app.engine.exposures as a
    import app.engine.orderflow as c
    import app.engine.positions as b
    h = hashlib.sha1()
    for m in (a, b, c):
        h.update(Path(m.__file__).read_bytes())
    return h.hexdigest()[:12]


def prev_trading_day(d: date) -> date:
    d -= timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


class ExposureService:
    def __init__(self, settings: Settings, hub, store: SqliteStore | None, chain, klines=None, *, now_fn=None,
                 throttle_s: float = 0.02, busy=None):
        self.s, self.hub, self.store, self.chain, self.klines = settings, hub, store, chain, klines
        self.now_fn = now_fn or (lambda: datetime.now(ET))
        self.busy = busy  # callable：首屏回放还在算时返回 True，本服务先让路
        self.throttle_s = throttle_s  # 补读历史成交时每块之间的让步，避免和启动预热抢 GIL
        self.dir = settings.data_root / "cache" / "positions"
        self._chains: dict[str, tuple] = {}             # T -> (Chain, 链自带现价, 时刻)
        self._state: dict[str, DayPositions] = {}
        self._ready: dict[str, bool] = {}               # 当日成交已补读到最新
        self._frames: dict[str, deque] = {}
        self._latest: dict[str, dict] = {}
        self._lock = threading.Lock()                   # 只保护 _latest / _frames 的引用读写
        self._stop = threading.Event()
        self._th: threading.Thread | None = None
        self._spot_cache: dict[tuple, dict] = {}
        self._rebuilding: dict[str, str] = {}           # T -> 正在重建的交易日
        self._rebuilt: set[tuple[str, str]] = set()     # 已尝试过重建的 (T, 日)
        self._saved: dict[str, float] = {}              # 已落盘到哪里（没有新数据就不重写）
        self.errors: dict[str, str] = {}
        self._sig = _sig()

    # ---------------- 生命周期 ----------------
    async def on_chain(self, ticker, chain, spot, lv, now) -> None:
        self._chains[ticker] = (chain, spot, now)

    def start(self, after: threading.Event | None = None) -> None:
        self._th = threading.Thread(target=self._loop, args=(after,), name="exposures", daemon=True)
        self._th.start()

    def stop(self, timeout: float = 15.0) -> None:
        self._stop.set()
        if self._th:
            self._th.join(timeout)

    def ensure_alive(self) -> bool:
        """看门狗：工作线程意外退出则重启。返回是否重启过。"""
        if self._stop.is_set() or (self._th is not None and self._th.is_alive()):
            return False
        log.error("敞口线程已退出，重启")
        self._th = threading.Thread(target=self._loop, args=(None,), name="exposures", daemon=True)
        self._th.start()
        return True

    def _loop(self, after) -> None:
        saved = time.monotonic()
        for t in self.s.TICKERS:
            try:
                self._load_frames(t)
            except Exception as e:  # noqa: BLE001
                log.warning("载入敞口快照失败 %s: %s", t, e)
        while not self._stop.is_set():
            positions = (after is None or after.is_set()) and not (self.busy is not None and self.busy())  # 首屏预热没完成前只算静态口径，不碰成交库
            for t in self.s.TICKERS:
                try:
                    self.tick(t, positions=positions)
                    self.errors.pop(t, None)
                except Exception as e:  # noqa: BLE001
                    self.errors[t] = f"{type(e).__name__}: {e}"
                    log.warning("敞口计算失败 %s: %s", t, e, exc_info=True)
            if time.monotonic() - saved >= SAVE_S:
                saved = time.monotonic()
                try:
                    self.save()
                except Exception as e:  # noqa: BLE001
                    log.warning("敞口快照落盘失败: %s", e)
            self._stop.wait(self.s.EXPOSURE_REFRESH_S)
        self.save()

    # ---------------- 头寸状态 ----------------
    @staticmethod
    def position_day(now: datetime) -> date:
        """交易日全天（含盘前）= 当日；休市 = 最近交易日。"""
        d = now.astimezone(ET).date()
        return d if is_trading_day(d) else date.fromisoformat(last_session_day(now))

    def _state_path(self, t: str, day: date) -> Path:
        return self.dir / f"state_{t}_{day.isoformat()}.pkl"

    def _read_pickle(self, p: Path):
        try:
            with p.open("rb") as f:
                d = pickle.load(f)
            return d["data"] if d.get("sig") == self._sig else None
        except (OSError, pickle.UnpicklingError, EOFError, KeyError, TypeError, AttributeError, ImportError, ValueError):
            return None

    def _write_pickle(self, p: Path, data) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_bytes(pickle.dumps({"sig": self._sig, "data": data}, protocol=5))
            tmp.replace(p)
        except OSError as e:
            log.warning("敞口状态写入失败 %s: %s", p.name, e)

    def _spot_at(self, t: str, ts: datetime) -> float | None:
        """成交行缺现价时，只读取成交时已结束的分钟线。"""
        from bisect import bisect_right

        if self.klines is None:
            return None
        cutoff = wall(ts) // 60 * 60
        key = (t, ts.astimezone(ET).date().isoformat())
        c = self._spot_cache.get(key)
        if c is None or (cutoff not in c["px"] and time.monotonic() - c["at"] > 30.0):
            px = {b["time"]: b["close"] for b in self.klines.bars(*key) if b.get("close")}
            c = self._spot_cache[key] = {"at": time.monotonic(), "px": px, "times": sorted(px)}
        i = bisect_right(c["times"], cutoff) - 1
        return c["px"][c["times"][i]] if i >= 0 else None

    CATCHUP_BUDGET_S = 4.0   # 稳态下单次补读成交的时间预算：超出就先出帧，余下的下一轮接着读（游标已推进）

    def _catch_up(self, st: DayPositions, *, live: bool, budget_s: float | None = None) -> int:
        """把 flow_live 里游标之后的行并入状态。live=False（补算上一交易日）不用当前链的 Δ。"""
        if self.store is None:
            return 0
        lookup = self.chain.delta_lookup if live and self.chain is not None else None
        q, n = self.s.div_yield(st.ticker), 0
        deadline = None if budget_s is None else time.monotonic() + budget_s
        for r in self.store.iter_query(
                "SELECT rowid AS rid, payload FROM flow_live WHERE session_date=? AND ticker=? AND rowid>? ORDER BY rowid",
                (st.day.isoformat(), st.ticker, st.cursor), chunk=CHUNK):
            st.cursor = r["rid"]
            n += 1
            try:
                row = json.loads(r["payload"])
            except (TypeError, ValueError):
                continue
            p = print_from_nightwatch(row)
            if p is None:
                continue
            oi, sv = row.get("open_interest"), row.get("session_volume")
            st.ingest(p, None if oi is None else float(oi), None if sv is None else float(sv), delta_lookup=lookup,
                      spot=None if p.spot else self._spot_at(st.ticker, p.ts), r=self.s.RATE_R, q=q)
            if n % CHUNK == 0:
                if self._stop.is_set() or (deadline is not None and time.monotonic() > deadline):
                    break
                time.sleep(self.throttle_s)
        return n

    def _base_for(self, t: str, day: date) -> dict:
        """上一交易日收盘估计。只认紧邻的上一交易日：隔了一天没记录，旧估计不再沿用（退回 Naive 初值）。"""
        prev = prev_trading_day(day)
        st = self._read_pickle(self._state_path(t, prev))
        had = st is not None
        st = st or DayPositions(t, prev)
        n = self._catch_up(st, live=False)
        if self._stop.is_set() or not st.rows:
            return {}
        if n or not had:
            self._write_pickle(self._state_path(t, prev), st)
        return st.eod_estimate()

    def state(self, t: str, now: datetime) -> DayPositions:
        day = self.position_day(now)
        st = self._state.get(t)
        if st is None or st.day != day:
            if st is not None:
                self._catch_up(st, live=False)
                self._write_pickle(self._state_path(t, st.day), st)  # 换日：昨日收盘状态落盘
            self._ready[t] = False
            st = self._read_pickle(self._state_path(t, day))
            if st is None:
                st = DayPositions(t, day, base=self._base_for(t, day))
            self._state[t] = st
            self._prune(t, day)
        steady = bool(self._ready.get(t)) and in_session(now)
        n = self._catch_up(st, live=in_session(now), budget_s=self.CATCHUP_BUDGET_S if steady else None)
        self._ready[t] = not self._stop.is_set()
        if n >= 50 * CHUNK and self._ready[t]:  # 大批补算完立即落盘，下次启动直接续
            self._saved[f"s:{t}"] = st.cursor
            self._write_pickle(self._state_path(t, day), st)
        return st

    def _prune(self, t: str, day: date) -> None:
        keep = {self._state_path(t, day).name, self._state_path(t, prev_trading_day(day)).name}
        for p in self.dir.glob(f"state_{t}_*.pkl") if self.dir.is_dir() else []:
            if p.name not in keep:
                p.unlink(missing_ok=True)

    # ---------------- 计算一帧 ----------------
    def _spot(self, t: str, chain_spot: float, now: datetime) -> float:
        if in_session(now) and self.hub is not None:
            q = self.hub.latest(f"quote:{t}")
            try:
                v = float(q["quote"]["last_price"]) if q else 0.0
                if np.isfinite(v) and v > 0:
                    return v
            except (KeyError, TypeError, ValueError):
                pass
        return float(chain_spot)

    @staticmethod
    def _chain_rolled(chain, st: DayPositions) -> bool:
        """收盘后链上 OI 是否已换成下一个 T+1：是则当日增量已含在新 OI 里，不能再加一遍。"""
        agg = {k: v[0] for k, v in st.by_key().items()}
        hit = [float(o) == agg[k] for k, o in zip(
            ((e, bool(c), round(float(s), 3)) for e, c, s in zip(chain.expiry, chain.is_call, chain.strike)), chain.oi)
            if k in agg]
        return len(hit) >= 20 and float(np.mean(hit)) < ROLLED_MATCH

    def compute_frame(self, t: str, chain, spot: float, now: datetime, st: DayPositions | None, *,
                      rebuilt: bool = False) -> dict:
        today = now.astimezone(ET).date()
        if st is not None and not rebuilt and not in_session(now) and self._chain_rolled(chain, st):
            st = DayPositions(t, today, base=st.eod_estimate())
        r, q = self.s.RATE_R, self.s.div_yield(t)
        out = {"ts": now.timestamp(), "day": today.isoformat(), "spot": spot, "r": r, "q": q, "scopes": {},
               "chain_at": None, "calibration": None}
        pm_0dte = t.upper() in {"SPX", "SPXW"}
        if pm_0dte and pm_close_remaining(now) <= 0:
            chain = chain.take(np.array([e > today for e in chain.expiry], dtype=bool))
        for scope in SCOPES:
            c, stats = preprocess(chain, spot, zero_dte_only=scope == "0dte", today=today)
            if not len(c):
                out["scopes"][scope] = {"status": "no_0dte" if scope == "0dte" and not stats["kept"] and not any(
                    e == today for e in chain.expiry) else "insufficient_sample", "preprocess": stats}
                continue
            pos = dealer_positions(c, st, today=today)
            unit = compute_chain_exposures(spot, c.strike, taus(c, now, annual_minutes(t), pm_0dte=pm_0dte), r, q, c.iv, c.is_call, 1.0,
                                           bid=c.bid, mins_per_year=annual_minutes(t), charm_dt_mins=15.0)
            U = np.stack([unit[m] for m in METRICS])  # Q̂=1 的单位敞口；各口径只差乘 Q̂
            ks, inv = np.unique(c.strike, return_inverse=True)
            data = {}
            for v in VARIANTS:
                Q = pos[v]
                if Q is None:
                    continue
                per = U * Q
                data[v] = np.stack([np.bincount(inv, weights=row, minlength=len(ks)) for row in per])
            out["scopes"][scope] = {"status": "ok", "strikes": ks, "data": data, "preprocess": stats}
            if scope == "all":  # 规格 1.2 结构点位的输入；快照环里只有最后一帧保留
                out["inputs"] = {"clean": c, "raw": chain, "Q": {"naive": pos["naive:oi"], "orderflow": pos["orderflow"]}}
            if scope == "all" and st is not None:
                out["calibration"] = {
                    "init": "eod" if st.base else "naive", "contracts_calibrated": pos["calibrated"],
                    "contracts_naive_init": pos["naive_init"], "traded_contracts": len(st.rows),
                    "coverage": st.coverage(), "counts": dict(st.counts), "position_day": st.day.isoformat()}
        return out

    def tick(self, t: str, *, positions: bool = True) -> None:
        """工作线程：补成交 → 重算最新帧 → 盘中每分钟留一帧。"""
        now = self.now_fn()
        got = self._chains.get(t)
        if got is None and not in_session(now):
            return  # 休市：等链到了再读成交，重建与头寸状态一遍读完
        if positions and self.store is not None and got is not None and not in_session(now):
            with self._lock:
                first = t not in self._latest
            if first:  # 重建期间先给现链算出的静态口径，面板不空等
                f = self.compute_frame(t, got[0], self._spot(t, got[1], now), now, None)
                with self._lock:
                    self._latest[t] = f
            self._maybe_rebuild(t, now, got[0], chain_at=got[2])
        st = self.state(t, now) if positions and self.store is not None and not self._stop.is_set() else None
        if got is None or self._stop.is_set():
            return
        chain, cspot, cat = got
        live = in_session(now)
        with self._lock:
            ring = self._frames.setdefault(t, deque(maxlen=FRAME_KEEP))
            last = ring[-1] if ring else None
        # 休市 / 盘后：盘中留下的最后一帧就是终态，不用次日链覆盖它
        if not live and last is not None and last["day"] == last_session_day(now) and (
                now.astimezone(ET).date().isoformat() == last["day"] or not is_trading_day(now.astimezone(ET).date())):
            with self._lock:
                self._latest[t] = last
            return
        f = self.compute_frame(t, chain, self._spot(t, cspot, now), now, st)
        f["chain_at"], f["live"] = cat.timestamp(), live
        with self._lock:
            self._latest[t] = f
            if live and positions:
                if ring and (ring[0]["day"] != f["day"] or _init(ring[-1]) != _init(f)):
                    ring.clear()  # 换日，或 Q̂(0) 基线变了：前后不可比
                if not ring or f["ts"] - ring[-1]["ts"] >= FRAME_S - 3:
                    if ring:
                        ring[-1].pop("inputs", None)
                    ring.append(f)

    # ---------------- 休市：用最近交易日的逐笔重建收盘快照 ----------------
    def _rebuild(self, t: str, day: date, chain, base: dict, *, chain_at: datetime | None = None,
                 marks: list[datetime] | None = None,
                 on_frame=None, stop: threading.Event | None = None) -> tuple[list[dict], DayPositions | None]:
        """读一遍该日 flow_live，在收盘前 60 / 30 / 10 / 0 分钟各算一帧；读到底的头寸状态一并返回，
        省得再读第二遍。没有成交记录 → ([], 状态)；被中止 → ([], None)。
        marks + on_frame：改为在指定时刻逐帧回调（规格 1.3 热力图补历史列），不累积帧，最后一个时刻算完即停。"""
        mins = session_minutes(day.isoformat())
        if not mins or self.store is None:
            return [], None
        d0 = datetime.combine(day, datetime.min.time(), ET)
        close = d0 + timedelta(seconds=mins[-1] % 86400)
        if marks is None:
            marks = [close - timedelta(minutes=m) for m in (*sorted(HISTORY_MIN, reverse=True), 0)]
        px = {b["time"]: b["close"] for b in self.klines.bars(t, day.isoformat())} if self.klines is not None else {}
        st, quotes, frames = DayPositions(t, day, base=base), {}, []
        q, n, last_spot = self.s.div_yield(t), 0, None

        def snap(at: datetime) -> None:
            spot = px.get(wall(at)) or last_spot
            if not spot or not quotes:
                return
            eligible_chain = chain if chain_at is not None and chain_at <= at else None
            f = self.compute_frame(t, self._tape_chain(quotes, st, eligible_chain, day), float(spot), at, st, rebuilt=True)
            f.update(live=True, rebuilt=True, chain_at=chain_at.timestamp() if eligible_chain is not None else None)
            if on_frame is not None:
                on_frame(at, f)
            else:
                frames.append(f)

        todo = list(marks)
        for r in self.store.iter_query("SELECT rowid AS rid, payload FROM flow_live WHERE session_date=? AND ticker=? "
                                       "ORDER BY rowid", (day.isoformat(), t), chunk=CHUNK):
            n += 1
            if n % CHUNK == 0:
                if self._stop.is_set() or (stop is not None and stop.is_set()):
                    return [], None
                time.sleep(self.throttle_s)
            st.cursor = r["rid"]
            try:
                row = json.loads(r["payload"])
            except (TypeError, ValueError):
                continue
            p = print_from_nightwatch(row)
            if p is None:
                continue
            while todo and p.ts >= todo[0]:
                snap(todo.pop(0))
            if on_frame is not None and not todo:
                break
            oi, sv = row.get("open_interest"), row.get("session_volume")
            last_spot = p.spot or last_spot
            if st.ingest(p, None if oi is None else float(oi), None if sv is None else float(sv),
                         spot=None if p.spot else self._spot_at(t, p.ts), r=self.s.RATE_R, q=q) != "ok":
                continue
            o = quotes.get(p.contract)
            quotes[p.contract] = (p.expiry, p.is_call, p.strike, p.iv or (o[3] if o else 0.0),
                                  *((p.bid, p.ask) if p.bid is not None and p.ask is not None else o[4:6] if o else (0.0, 0.0)))
        for at in todo:
            snap(at)
        for f in frames[:-1]:
            f.pop("inputs", None)
        return frames, st

    def positions_ready(self, t: str) -> bool:
        return self._ready.get(t, False)

    def replay_marks(self, t: str, day: date, marks: list[datetime], on_frame, stop: threading.Event | None = None) -> bool:
        """heatmap_service 的工作线程调用：用该日已落盘的成交在 marks 各时刻重建一帧并回调。返回 False = 被中止。"""
        known = self._state.get(t) or self._read_pickle(self._state_path(t, day))
        base = known.base if known is not None and known.day == day else self._base_for(t, day)
        got = self._chains.get(t)
        _, st = self._rebuild(t, day, got[0] if got else None, base, chain_at=got[2] if got else None,
                              marks=sorted(marks), on_frame=on_frame, stop=stop)
        return st is not None

    @staticmethod
    def _tape_chain(quotes: dict, st: DayPositions, chain, day: date) -> Chain:
        """当日有成交的合约（含已到期的 0DTE）取成交时的报价；当日没成交、仍未到期的合约用当前链补上。"""
        exps = {day} | (set(chain.expiry) if chain is not None else set())
        rows = [(k, e, v) for c, v in quotes.items() for k, e in ((c, v[0]),) if e in exps or chain is None]
        exp = [e for _, e, _ in rows]
        cols = [np.array([v[i] for _, _, v in rows], dtype=float) for i in (2, 3, 4, 5)]
        out = Chain(cols[0], np.array([v[1] for _, _, v in rows], dtype=bool), exp, cols[1],
                    np.array([st.rows[c][1] for c, _, _ in rows]), np.array([st.rows[c][5] for c, _, _ in rows]),
                    cols[2], cols[3], meta={"source": "tape"})
        if chain is None:
            return out
        seen = {(e, bool(c), round(float(k), 3)) for e, c, k in zip(out.expiry, out.is_call, out.strike)}
        rest = chain.take(np.array([(e, bool(c), round(float(k), 3)) not in seen
                                    for e, c, k in zip(chain.expiry, chain.is_call, chain.strike)], dtype=bool))
        cat = lambda a, b: np.concatenate([a, b])  # noqa: E731
        return Chain(cat(out.strike, rest.strike), cat(out.is_call, rest.is_call), out.expiry + rest.expiry,
                     cat(out.iv, rest.iv), cat(out.oi, rest.oi), cat(out.volume, np.zeros(len(rest))),
                     cat(out.bid, rest.bid), cat(out.ask, rest.ask), meta={"source": "tape+chain"})

    def _maybe_rebuild(self, t: str, now: datetime, chain, *, chain_at: datetime | None = None) -> bool:
        """休市 / 盘后且没有最近交易日的快照 → 重建一次（每日每标的一次，成功后落盘）。返回是否得到快照。"""
        day, today = last_session_day(now), now.astimezone(ET).date()
        with self._lock:
            ring = self._frames.get(t)
            have = bool(ring) and ring[-1]["day"] == day
        if have or (t, day) in self._rebuilt or in_session(now) or (is_trading_day(today) and today.isoformat() != day):
            return False
        self._rebuilding[t] = day
        try:
            d = date.fromisoformat(day)
            t0 = time.monotonic()
            known = self._state.get(t) or self._read_pickle(self._state_path(t, d))
            base = known.base if known is not None and known.day == d else self._base_for(t, d)
            frames, st = self._rebuild(t, d, chain, base, chain_at=chain_at)
            if st is None or self._stop.is_set():
                return False
            self._rebuilt.add((t, day))
            if self.position_day(now) == d and known is None:
                self._state[t] = st
                self._saved[f"s:{t}"] = st.cursor
                self._write_pickle(self._state_path(t, d), st)
            if frames:
                with self._lock:
                    self._frames[t] = deque(frames, maxlen=FRAME_KEEP)
                    self._latest[t] = frames[-1]
                self._saved[f"f:{t}"] = frames[-1]["ts"]
                self._write_pickle(self.dir / f"frames_{t}.pkl", frames)
                log.info("敞口收盘快照重建 %s %s：%d 帧（%.1f s）", t, day, len(frames), time.monotonic() - t0)
            return bool(frames)
        finally:
            self._rebuilding.pop(t, None)

    # ---------------- 快照落盘 ----------------
    def save(self) -> None:
        now = self.now_fn()
        for t in self.s.TICKERS:
            st = self._state.get(t)
            if st is not None and st.rows and self._ready.get(t) and self._saved.get(f"s:{t}") != st.cursor:
                self._saved[f"s:{t}"] = st.cursor
                self._write_pickle(self._state_path(t, st.day), st)
            with self._lock:
                ring = list(self._frames.get(t) or [])
            if ring and ring[-1]["day"] == last_session_day(now) and self._saved.get(f"f:{t}") != ring[-1]["ts"]:
                self._saved[f"f:{t}"] = ring[-1]["ts"]
                self._write_pickle(self.dir / f"frames_{t}.pkl", ring)

    def _load_frames(self, t: str) -> None:
        ring = self._read_pickle(self.dir / f"frames_{t}.pkl")
        if ring and ring[-1]["day"] == last_session_day(self.now_fn()):
            with self._lock:
                self._frames[t] = deque(ring, maxlen=FRAME_KEEP)
                self._latest.setdefault(t, ring[-1])

    def latest_frame(self, t: str) -> dict | None:
        """最近一帧（只读）。structure_service 用其中的 inputs：清洗后的链、原始链、两种口径的 Q̂。"""
        with self._lock:
            return self._latest.get(t)

    # ---------------- 查询（HTTP 线程，只读内存）----------------
    def view(self, t: str, *, model: str = "naive", basis: str = "oi", scope: str = "all",
             metric: str = "gex_usd_1pct") -> dict:
        if model not in MODES or basis not in ZERO_DTE_BASES or scope not in SCOPES or metric not in METRICS:
            raise ValueError("model ∈ naive|orderflow；basis ∈ oi|volume|synthetic_oi；scope ∈ all|0dte；"
                             f"metric ∈ {'|'.join(METRICS)}")
        key = "orderflow" if model == "orderflow" else f"naive:{basis}"
        head = {"ticker": t, "model": model, "basis": None if model == "orderflow" else basis, "scope": scope,
                "metric": metric, "by_strike": None, "totals": None, "history": {f"{m}m": None for m in HISTORY_MIN}}
        with self._lock:
            f = self._latest.get(t)
            ring = list(self._frames.get(t) or [])
        head["frames"] = len(ring)
        head["rebuilding"] = self._rebuilding.get(t)
        if f is None:
            return {**head, "status": "pending"}
        head["rebuilt"] = bool(f.get("rebuilt"))
        sc = f["scopes"][scope]
        as_of = datetime.fromtimestamp(f["ts"], ET)
        head.update({"as_of": as_of.isoformat(), "spot": f["spot"], "preprocess": sc["preprocess"],
                     "params": {"r": f["r"], "q": f["q"], "M": 100, "mins_per_year": annual_minutes(t), "charm_dt_mins": 15.0}, "calibration": f["calibration"],
                     "live": bool(f.get("live")) and abs(self.now_fn().timestamp() - f["ts"]) < 120})
        if f.get("live") and not head["live"] and not in_session(self.now_fn()):  # 休市：盘中最后一帧作终态
            head["replay"] = {"day": f["day"], "asof": as_of.isoformat(), "status": "ready", "mode": "replay"}
        if sc["status"] != "ok":
            return {**head, "status": "rebuilding" if head["rebuilding"] else sc["status"]}
        if key not in sc["data"]:
            return {**head, "status": "warming", "detail": "正在补算当日成交，完成后自动显示"}
        i, ks, d = METRICS.index(metric), sc["strikes"], sc["data"][key]
        hist = {}
        for m in HISTORY_MIN:
            g = _frame_at(ring, f, m * 60)
            gs = g["scopes"][scope] if g else None
            if not gs or gs["status"] != "ok" or key not in gs["data"]:
                hist[f"{m}m"] = None
                continue
            at = dict(zip(gs["strikes"].tolist(), gs["data"][key][i].tolist()))
            hist[f"{m}m"] = {"as_of": datetime.fromtimestamp(g["ts"], ET).isoformat(), "spot": g["spot"],
                             "values": [at.get(k) for k in ks.tolist()], "total": float(gs["data"][key][i].sum())}
        return {**head, "status": "ok", "by_strike": {"strike": ks.tolist(), "values": d[i].tolist()},
                "totals": {m: float(v) for m, v in zip(METRICS, d.sum(axis=1))}, "history": hist,
                "degradations": list(DEGRADATIONS) if key in ("orderflow", "naive:synthetic_oi") else []}

    def health(self) -> dict:
        return {t: {"ready": self._ready.get(t, False), "frames": len(self._frames.get(t) or []),
                    "coverage": st.coverage() if (st := self._state.get(t)) else None,
                    "error": self.errors.get(t)} for t in self.s.TICKERS}


def _init(f: dict) -> str | None:
    return (f.get("calibration") or {}).get("init")


def _frame_at(ring: list[dict], cur: dict, back_s: float) -> dict | None:
    """cur 之前 back_s 秒的快照：取不晚于目标时刻（±5 s）的最近一帧，且落后不超过容差；否则 None。"""
    target = cur["ts"] - back_s
    for g in reversed(ring):
        if g["ts"] <= target + 5.0:
            return g if target - g["ts"] <= HISTORY_TOL_S and g["day"] == cur["day"] else None
    return None
