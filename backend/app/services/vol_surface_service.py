"""规格 3.1 / 3.2 实时曲面服务：无新公式（公式在 engine/vol_surface.py、engine/realized.py）。0 夜航社 units。

线程（HTTP / WS 处理线程只读内存）：
- vol-quotes：盘中只为有人看的标的向 OpenD 拉合约快照。每 VOL_QUOTE_S 秒拉近端 400 个合约，每 VOL_FULL_EVERY 轮拉全部；
  自限 30 次 / 30 s（OpenD 上限 60 次，给链刷新和扫描池留余量）。合约与报价一律来自 Moomoo。
- vol-calc：有新报价就校准并推 `volsurf:{T}`（2–5 s）；每秒算一次微观因子，经 30 s 平滑推 `volmicro:{T}`。
- vol-hist：日线 OHLC（OpenD 日 K，失败用本地 1m 聚合）、本地历史链快照补算微观序列（季节性样本）。
没人看时退化为 ChainService 每 300 s 的整链快照。休市展示最近一帧（cache/vol_surface/last_{T}.json 或本地 lake 链快照）。
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections import deque
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

import numpy as np

from app.engine import realized as rv
from app.engine import surface as sf
from app.engine import vol_surface as vs
from app.engine.clock import is_trading_day
from app.engine.orderflow import print_from_nightwatch
from app.providers.opend_limit import option_chain
from app.services.chain_service import SNAPSHOT_BATCH, chain_date, chain_from_snapshot_rows, select_expiries
from app.timeutil import ET, wall
from app.services.rnd_service import RndService
from app.services.option_quote_fallback import OptionQuoteFallback
from app.services.vol_replay import MICRO_VER, VolReplay, load_snapshot

log = logging.getLogger(__name__)
OWN_TARGETS = [30, 60, 90, 135]      # 135 日历日 ≈ 90 个交易日，供波动率锥最右端
MAX_STRIKES = 60                     # 每个到期日最多取多少个行权价
SNAP_LIMIT, SNAP_WINDOW = 30, 30.0
QUOTE_TTL = 120.0
WATCH_S = 60.0
FRESH_S = 900.0                      # 曲面超过这么久没更新就不再产出微观因子
WING_MIN_BUCKETS = 6                 # [工程口径] 一个交易日至少 6 个半小时段两翼因子齐全，才算有效双翼 TOD 样本日
DAILY_TIMEOUT = 3.0
BASE_NOTES = [
    "Tilt / Flex / Shear / Richness 为工程近似：原文未公开 SkewBot 的确切公式",
    "Richness 的成交曲线：近 30 秒虚值成交 IV 对报价曲面残差的分翼加权回归",
]


def _js(x):
    """numpy / NaN → JSON 安全。"""
    if isinstance(x, dict):
        return {k: _js(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_js(v) for v in x]
    if isinstance(x, (np.floating, float)):
        return float(x) if math.isfinite(x) else None
    if isinstance(x, np.integer):
        return int(x)
    if isinstance(x, np.bool_):
        return bool(x)
    return x


def pick_strikes(ks: list[float], S: float, width: float, n: int = MAX_STRIKES) -> list[float]:
    """平值附近取全，外侧等距抽稀，总数 ≤ n。"""
    ks = sorted(k for k in set(ks) if abs(math.log(k / S)) <= width)
    if len(ks) <= n:
        return ks
    near = sorted(ks, key=lambda k: abs(k - S))[:n // 2]
    rest = [k for k in ks if k not in set(near)]
    idx = np.unique(np.linspace(0, len(rest) - 1, n - len(near)).round().astype(int))
    return sorted(near + [rest[i] for i in idx])


class VolSurfaceService:
    def __init__(self, settings, hub, klines, replay, moomoo, chain, *, now_fn=None):
        self.s, self.hub, self.klines, self.replay, self.moomoo, self.chain = settings, hub, klines, replay, moomoo, chain
        self.tickers = [t for t in settings.TICKERS if settings.has_option_chain(t)]
        self.now_fn = now_fn or (lambda: datetime.now(ET))
        self.curve = vs.parse_curve(settings.RATE_CURVE, settings.RATE_R)
        self.divs = vs.parse_dividends(settings.DIVIDENDS)
        self.events = vs.parse_events(settings.VOL_EVENTS)
        for d in settings.event_dates():  # 旧配置 EVENT_DATES：已按生效日填写
            self.events.setdefault("*", []).append(vs.Event(d, "BMO"))
        self.european = {x.strip().upper() for x in settings.VOL_EUROPEAN.split(",") if x.strip()}
        self._sess = {k.strip().upper(): int(v) for k, v in (x.split(":") for x in settings.VOL_SESSION_MAP.split(",") if ":" in x)}
        self.dir: Path = settings.data_root / "cache" / "vol_surface"
        self._lock = threading.Lock()        # 只保护下面几个字典的整体替换
        self._frames: dict[str, tuple] = {}  # 待校准 (chain, spot, at, source)
        self._cur: dict[str, dict] = {}      # 当前曲面：{view, res, at, mono, live}
        self._raw_svi: dict[tuple, tuple] = {}
        self._guard: dict[str, vs.TailGuard] = {}
        self._smooth: dict[str, dict[str, vs.Smoother]] = {}
        self._micro: dict[str, dict] = {}    # {day, points}
        self._hist: dict[tuple, dict] = {}   # (日, 标的) → {tenor: {半小时段: 均值}}
        self._daily: dict[str, dict] = {}
        self._rows_in: deque = deque(maxlen=20_000)
        self._trades: dict[str, deque] = {t: deque(maxlen=20_000) for t in self.tickers}
        self._seen: dict[str, float] = {}
        self._book: dict[str, dict] = {}     # 标的 → {codes, rows: {code: (mono, row)}}
        self._calls: deque = deque()
        self._q_ema: dict[str, dict] = self._load(self.dir / "q_ema.json") or {}
        self._q_at: dict[str, float] = {}
        self._saved: dict[str, float] = {}
        self._stop = threading.Event()
        self.history = VolReplay(self)
        self.rnd = RndService(self)
        self.fallback = OptionQuoteFallback(self)
        self._remote_daily = {}
        self.levels_fn = None   # (ticker, expiry) -> 同期限 PW/ZG/CW，由 main 注入 structure.expiry_levels
        self._ths: list[threading.Thread] = []
        self.stats = {"calibrations": 0, "last_ms": None, "quote_rounds": 0, "errors": 0, "last_error": None, "backfilled_days": 0}

    # ---------------- 小工具 ----------------
    def session(self, t: str) -> int:
        return self._sess.get(t, 390)

    def _remaining(self, t: str, at: datetime) -> float:
        return vs.today_left(at, self.session(t), pm_0dte=t.upper() in {"SPX", "SPXW"})

    def _ctx(self, t: str) -> vs.Ctx:
        return vs.Ctx(session=self.session(t), american=t not in self.european, curve=self.curve, dividends=self.divs.get(t, []),
                      cash_usd=self.s.OCC_CASH_DIV_USD, special_usd=self.s.OCC_SPECIAL_DIV_USD, q_ema=self._q_ema.get(t, {}),
                      pm_0dte=t.upper() in {"SPX", "SPXW"})

    def _events(self, t: str) -> list[vs.Event]:
        return sorted([*self.events.get("*", []), *self.events.get(t, [])], key=lambda e: e.effective)

    def in_session(self, t: str, now: datetime) -> bool:
        n = now.astimezone(ET)
        return is_trading_day(n.date()) and n.time() >= dtime(9, 30) and self._remaining(t, n) > 0

    @staticmethod
    def _load(p: Path):
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    @staticmethod
    def _save(p: Path, d) -> None:
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(d), encoding="utf-8")
            tmp.replace(p)
        except (OSError, TypeError, ValueError) as e:
            log.warning("曲面缓存写入失败 %s: %s", p, e)

    def _fail(self, what: str, e: Exception) -> None:
        self.stats["errors"] += 1
        self.stats["last_error"] = f"{what}: {type(e).__name__}: {e}"[:200]
        log.warning("曲面服务 %s 失败: %s", what, e)

    def watched(self) -> list[str]:
        now = time.monotonic()
        pats = {p for sub in list(self.hub._subs) for p in tuple(sub.patterns)}
        return [t for t in self.tickers if pats & {f"volsurf:{t}", f"volmicro:{t}", f"rnd:{t}"} or any(p.startswith(f"rnd:{t}:") for p in pats) or now - self._seen.get(t, -1e9) < WATCH_S]

    # ---------------- 输入回调（O(1)） ----------------
    async def on_chain(self, ticker, chain, spot, lv, now) -> None:
        """ChainService 整链快照（300 s）。有实时报价簿时不用它，避免新旧报价来回跳。"""
        if ticker in self.tickers and time.monotonic() - self._book.get(ticker, {}).get("at", -1e9) > 30:
            self.submit(ticker, chain, spot, now, str(chain.meta.get("source") or "moomoo"))

    def submit(self, t: str, chain, spot: float, at: datetime, source: str) -> None:
        with self._lock:
            self._frames[t] = (chain, spot, at, source)

    def on_rows(self, rows: list[dict]) -> None:
        self._rows_in.extend(rows)

    # ---------------- 线程 ----------------
    def start(self, after: threading.Event | None = None, quotes: bool = True) -> None:
        jobs = [("vol-calc", self._calc_loop), ("vol-hist", self._hist_loop)] + ([("vol-quotes", self._quote_loop)] if quotes else [])
        self._ths = [threading.Thread(target=f, args=(after,), name=n, daemon=True) for n, f in jobs]
        for t in self._ths:
            t.start()

    def stop(self, timeout: float = 15.0) -> None:
        self._stop.set()
        self.history.close()
        for t in self._ths:
            t.join(timeout)
        self.rnd.close()

    def _calc_loop(self, _after) -> None:
        nxt = time.monotonic()
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001
                self._fail("计算", e)
            nxt = max(nxt + 1.0, time.monotonic() + 0.05)
            self._stop.wait(nxt - time.monotonic())

    # ---------------- OpenD 报价 ----------------
    def _quote_loop(self, after) -> None:
        end = time.monotonic() + 900
        while after is not None and not after.is_set() and time.monotonic() < end and not self._stop.wait(0.5):
            pass
        rnd = 0
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                if self._quotes_ready():
                    for t in self.watched():
                        if self.in_session(t, self.now_fn()):
                            self.fetch_quotes(t, full=rnd % max(1, self.s.VOL_FULL_EVERY) == 0)
                    rnd += 1
            except Exception as e:  # noqa: BLE001
                self._fail("报价", e)
                self._stop.wait(5.0)
            self._stop.wait(max(0.2, self.s.VOL_QUOTE_S - (time.monotonic() - t0)))

    def _quotes_ready(self) -> bool:
        return self.chain._source() == "moomoo" and self.moomoo.ctx is not None and self.moomoo.state.status == "connected"

    def _throttle(self) -> bool:
        while True:
            now = time.monotonic()
            while self._calls and now - self._calls[0] > SNAP_WINDOW:
                self._calls.popleft()
            if len(self._calls) < SNAP_LIMIT:
                self._calls.append(now)
                return True
            if self._stop.wait(min(1.0, SNAP_WINDOW - (now - self._calls[0]) + 0.05)):
                return False

    def _universe(self, t: str, S: float) -> list[str]:
        """当日合约清单（按到期日由近及远）。现价偏离建表时 > 1% 或换日则重建；合约表走共享限频 + 当日缓存。"""
        now = self.now_fn().astimezone(ET)
        bk = self._book.get(t)
        key = chain_date(now).isoformat()
        if bk and bk["day"] == key and abs(S / bk["spot"] - 1) < 0.01:
            return bk["codes"]
        ctx, sdk = self.moomoo.ctx, self.moomoo.sdk
        code, exp = self.chain.resolve_option_code(t)
        codes: list[str] = []
        for e in select_expiries(list(exp["strike_time"].astype(str)), chain_date(now), self.s.CHAIN_MAX_EXPIRIES, OWN_TARGETS):
            ret, df = option_chain(ctx, sdk.RET_OK, code, e)
            if ret != sdk.RET_OK:
                raise RuntimeError(f"合约表 {t} {e}: {df}")
            tau = vs.tau_eff(date.fromisoformat(e[:10]), now, self.session(t), pm_0dte=t.upper() in {"SPX", "SPXW"})
            keep = set(pick_strikes([float(x) for x in df["strike_price"]], S, min(max(1.5 * math.sqrt(tau), 0.03), 0.35)))
            codes += [c for c, k in zip(df["code"], df["strike_price"]) if float(k) in keep]
        self._book[t] = {"day": key, "spot": S, "codes": codes, "rows": {c: v for c, v in (bk or {}).get("rows", {}).items() if c in set(codes)}, "at": -1e9}
        return codes

    def fetch_quotes(self, t: str, full: bool) -> None:
        S = self.chain.index_spot(t)
        if not S:
            return
        codes = self._universe(t, S)
        bk = self._book[t]
        full = full or not bk["rows"]
        ctx, sdk = self.moomoo.ctx, self.moomoo.sdk
        for i in range(0, len(codes) if full else min(len(codes), SNAPSHOT_BATCH), SNAPSHOT_BATCH):
            if not self._throttle():
                return
            ret, df = ctx.get_market_snapshot(codes[i:i + SNAPSHOT_BATCH])
            if ret != sdk.RET_OK:
                raise RuntimeError(f"快照 {t}: {df}")
            mono = time.monotonic()
            for r in df.to_dict("records"):
                bk["rows"][r["code"]] = (mono, r)
        mono = time.monotonic()
        rows = [r for at, r in bk["rows"].values() if mono - at <= QUOTE_TTL]
        bk["at"] = mono
        self.stats["quote_rounds"] += 1
        if rows:
            self.submit(t, chain_from_snapshot_rows(rows), self.chain.index_spot(t) or S, self.now_fn(), "moomoo")

    # ---------------- 校准 ----------------
    def _calibrate(self, t: str, chain, spot: float, at: datetime, source: str, live: bool, replay_guard=None) -> dict:
        t0 = time.perf_counter()
        ctx = self._ctx(t)
        if live:
            res = vs.calibrate(chain, spot, at, ctx, raw_svi=False)
        else:
            ctx.q_ema = {}  # 当下的借券率不能回填历史
            res = vs.calibrate_replay(chain, spot, at, ctx)
        ses = self.session(t)
        m_rem = self._remaining(t, at)
        today = at.astimezone(ET).date()
        head = {"ticker": t, "status": res["status"], "at": at.isoformat(), "day": today.isoformat(), "spot": spot, "source": source,
                "american": t not in self.european, "skipped": res["skipped"],
                "clock": {"session": ses, "m_year": 252 * ses, "m_rem": m_rem, "late": 0 < m_rem < vs.TAIL_MIN}, "notes": self._notes(t)}
        view = {**head, "degraded_mode": res.get("degraded_mode", False), "degraded_reason": res.get("degraded_reason"),
                "slices": [], "term": None, "const_7d": None, "const_30d": None, "arb": res.get("arb"), "cone_iv": {},
                "event_kinks": []}
        if res["status"] == "ok":
            for s, g in zip(res["slices"], res["raw"]):
                s["svi_raw"] = self._raw(t, s["expiry"], g) if live else None
                s["is_0dte"] = s["expiry"] == today.isoformat()
            sl = res["slices"]
            atm0 = next((s["skew"]["atm_iv"] for s in sl if s["is_0dte"]), None)
            atmn = next((s["skew"]["atm_iv"] for s in sl if not s["is_0dte"]), None)
            guard = (self._guard.setdefault(t, vs.TailGuard()) if live else replay_guard or vs.TailGuard()).update(today, m_rem, atm0, atmn)
            term = vs.term_structure(res["params"], sl, at, ses)
            view.update(slices=sl, term=term, const_7d=term["tenors"]["7d"], const_30d=term["tenors"]["30d"],
                        arb=res["arb"], cone_iv=vs.cone_iv(res["params"]), atm_0dte=guard,
                        event_kinks=vs.detect_event_variance_kink(sl, at, self._events(t)))
            if live:
                self._update_q(t, sl)
        self.stats["calibrations"] += 1
        self.stats["last_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return {"view": _js(view), "res": res, "at": at, "mono": time.monotonic(), "live": live}

    def _raw(self, t: str, exp: str, g: dict) -> dict:
        """Raw SVI 只作单期限诊断，15 s 重算一次。"""
        c = self._raw_svi.get((t, exp))
        if c is None or time.monotonic() - c[0] > 15:
            c = self._raw_svi[(t, exp)] = (time.monotonic(), sf.fit_raw_svi(g["k"], g["w_mkt"], g["vega"]))
        return c[1]

    def _update_q(self, t: str, slices: list[dict]) -> None:
        """q_HTB 历史 EMA：每 5 分钟记一次，只记跨日到期（0DTE 年化后噪声过大）。"""
        if time.monotonic() - self._q_at.get(t, -1e9) < 300:
            return
        self._q_at[t] = time.monotonic()
        today = self.now_fn().astimezone(ET).date().isoformat()
        e = {k: v for k, v in self._q_ema.get(t, {}).items() if k >= today}
        for s in slices:
            f = s["forward"]
            if s["dte"] >= 1 and not f["shrunk"]:
                e[s["expiry"]] = f["q_htb"] if s["expiry"] not in e else (1 - vs.Q_EMA_ALPHA) * e[s["expiry"]] + vs.Q_EMA_ALPHA * f["q_htb"]
        self._q_ema = {**self._q_ema, t: e}
        self._save(self.dir / "q_ema.json", self._q_ema)

    def _notes(self, t: str) -> list[str]:
        n = list(BASE_NOTES)
        if not self.divs.get(t):
            n.append("未配置离散分红（DIVIDENDS）：S_esc = S，分红率并入 q_HTB")
        if len(self.curve) == 1:
            n.append(f"未配置利率曲线（RATE_CURVE）：r 取平坦 {self.curve[0][1]:.2%}")
        if self.s.VOL_QUOTE_S > 0:
            n.append(f"OpenD 为快照轮询：近端合约约每 {self.s.VOL_QUOTE_S:g} 秒一轮，不是逐笔报价流")
        return n

    # ---------------- 每秒 ----------------
    def tick(self) -> None:
        self._drain_trades()
        with self._lock:
            frames, self._frames = self._frames, {}
        if self.s.STREAM_OPTION_QUOTES_ENABLED:
            self.fallback.merge(frames)
        for t, (ch, spot, at, src) in frames.items():
            # 休市时 OpenD 可能仍返回陈旧或清空的快照；不覆盖回放，也不向实时主题广播。
            if not self.in_session(t, at):
                continue
            # 3.txt §2.2：距收盘 < 5 分钟 → 冻结在最后有效 snapshot_at（价格、Spot、tau、输出时刻同一帧），不再重算
            old = self._cur.get(t)
            if (self._remaining(t, at) < vs.FREEZE_MIN and old is not None
                    and old["view"].get("status") == "ok" and old["at"].astimezone(ET).date() == at.astimezone(ET).date()):
                continue
            try:
                cur = self._calibrate(t, ch, spot, at, src, True)
            except Exception as e:  # noqa: BLE001
                self._fail(f"校准 {t}", e)
                continue
            old = self._cur.get(t)
            if cur["view"]["status"] != "ok" and old is not None and old["view"]["status"] == "ok" and old["at"].date() == at.date():
                continue  # 一帧坏数据不清掉当日好曲面
            self._cur[t] = cur
            self.rnd.update(t, cur["view"])
            self.hub.publish_threadsafe(f"volsurf:{t}", {"type": "volsurf", "ticker": t, "surface": cur["view"]})
            if cur["view"]["status"] == "ok" and time.monotonic() - self._saved.get(t, -1e9) > 60:
                self._saved[t] = time.monotonic()
                self._save(self.dir / f"last_{t}.json", cur["view"])
        for t in self.tickers:
            self._micro_tick(t)

    def _drain_trades(self) -> None:
        cut = self.now_fn().timestamp() - vs.TXN_WINDOW_S
        while self._rows_in:
            p = print_from_nightwatch(self._rows_in.popleft())
            if p is None or p.ticker not in self._trades or p.stock_leg or p.multi_leg:
                continue
            self._trades[p.ticker].append((p.ts.timestamp(), p.expiry.isoformat(),
                                           {"strike": p.strike, "is_call": p.is_call, "price": p.price, "size": p.size, "spot": p.spot}))
        for t, q in self._trades.items():
            if q and min(q[0][0], q[-1][0]) <= cut:
                self._trades[t] = deque((x for x in q if x[0] > cut), maxlen=q.maxlen)

    def factors(self, t: str, res: dict, view: dict, trades=None) -> dict[str, dict]:
        """两个期限口径：front = 最近到期日；30d = 恒定 30 日（成交与流动性取最接近 30 日的到期日）。Shear 按定义只取最近到期日。"""
        sl, raw, par = view["slices"], res["raw"], res["params"]
        by: dict[str, list] = {}
        for _, e, x in (self._trades.get(t, ()) if trades is None else trades):
            by.setdefault(e, []).append(x)
        def fit(i):
            # 不能拿同一批成交既当报价基准又当成交曲线。
            if sl[i].get('degraded_mode') and sl[i].get('method') != ['mid']:
                return None
            return vs.txn_fit(by.get(sl[i]["expiry"], []), raw[i], par[i])
        out = {"front": vs.micro_factors(sl[0]["skew"], sl[0]["shear"], sl[0]["liquidity"], fit(0))}
        m30 = view["term"]["tenors"]["30d"]
        if m30 is not None:
            i = min(range(len(sl)), key=lambda j: abs(sl[j]["dte"] - 30))
            out["30d"] = vs.micro_factors(m30, sl[0]["shear"], sl[i]["liquidity"], fit(i))
        return out

    def _micro_tick(self, t: str) -> None:
        cur, now = self._cur.get(t), self.now_fn()
        if cur is None or not cur["live"] or cur["view"]["status"] != "ok" or time.monotonic() - cur["mono"] > FRESH_S or not self.in_session(t, now):
            return
        sm = self._smooth.setdefault(t, {})
        asof = now.timestamp()
        trades = [row for row in self._trades.get(t, ()) if asof - vs.TXN_WINDOW_S < row[0] <= asof]
        pt = {k: sm.setdefault(k, vs.Smoother()).push(asof, v)
              for k, v in self.factors(t, cur["res"], cur["view"], trades=trades).items()}
        day = now.astimezone(ET).date().isoformat()
        label = (wall(now.astimezone(ET)) // 60 + 1) * 60
        with self._lock:
            mc = self._micro.get(t)
            if mc is None or mc["day"] != day:
                old = self._load(self._micro_path(day, t)) or {}
                mc = self._micro[t] = {"ver": MICRO_VER, "day": day, "step": "live", "points": old.get("points", []) if old.get("ver") == MICRO_VER else []}
            p = _js({"time": label, **pt})
            while mc["points"] and mc["points"][-1]["time"] >= label:
                mc["points"].pop()
            mc["points"].append(p)
            snap = {**mc, "points": list(mc["points"])}
        self.hub.publish_threadsafe(f"volmicro:{t}", {"type": "volmicro", "ticker": t, "day": day, "point": p})
        if time.monotonic() - self._saved.get("m" + t, -1e9) > 60:
            self._saved["m" + t] = time.monotonic()
            self._save(self._micro_path(day, t), snap)

    # ---------------- 历史 ----------------
    def _micro_path(self, day: str, t: str) -> Path:
        return self.dir / "micro" / day / f"{t}.json"

    def _hist_loop(self, after) -> None:
        # 日线和最后一帧无需等逐笔簿预热；按时间回放另有独立按需任务。
        while not self._stop.is_set():
            for what, f in (("最近一帧", self.load_base), ("日线", self.load_daily), ("微观历史", self.backfill)):
                if what == '微观历史' and after is not None and not after.is_set():
                    # 仅批量季节性预热排在逐笔簿之后，点开的回放日不等此门闩。
                    while not after.wait(.5) and not self._stop.is_set():
                        pass
                for t in self.tickers:
                    if self._stop.is_set():
                        return
                    try:
                        f(t)
                    except Exception as e:  # noqa: BLE001
                        self._fail(f"{what} {t}", e)
            self._stop.wait(600)

    def load_base(self, t: str) -> None:
        """还没有曲面时：取 last_{T}.json 与本地 lake 最后一帧链快照中较新的一个。"""
        if t in self._cur:
            return
        last = self._load(self.dir / f"last_{t}.json")
        got = self.replay.last_chain(t)
        if last and (got is None or last["at"] >= got[2].isoformat()):
            cur = {"view": last, "res": None, "at": datetime.fromisoformat(last["at"]), "mono": -1e9, "live": False}
        elif got is not None:
            ch, spot, at = got
            cur = self._calibrate(t, ch, spot, at, f"本地链快照 · {ch.meta.get('source')}", False)
        else:
            return
        if t not in self._cur:
            self._cur[t] = cur

    def backfill(self, t: str) -> None:
        """本地历史链快照（约 5 分钟一帧）→ 当日微观序列；只补缺的日子，最多 45 个。"""
        today = self.now_fn().astimezone(ET).date().isoformat()
        for day in reversed(self.replay._candidates()):
            if day >= today:
                continue
            p = self._micro_path(day, t)
            d = self._load(p)
            if d is None or d.get("ver") != MICRO_VER:
                pts = []
                for f in self.replay._snap_files(t, day):
                    if self._stop.is_set():
                        return
                    got = load_snapshot(f) if isinstance(f, Path) else self.replay._load_chain(f)
                    if got is None:
                        continue
                    ch, spot, at = got
                    if not spot:
                        continue
                    ctx = self._ctx(t)
                    ctx.q_ema = {}
                    res = vs.calibrate_replay(ch, spot, at, ctx)
                    if res["status"] == "ok":
                        view = {"slices": res["slices"], "term": vs.term_structure(res["params"], res["slices"], at, self.session(t))}
                        pts.append(_js({"time": (wall(at) // 60 + 1) * 60, **self.factors(t, res, view, [])}))
                    self._stop.wait(0.05)  # 给实时线程让路
                if not pts:
                    continue
                d = {"ver": MICRO_VER, "day": day, "step": "snapshot", "points": pts}
                self._save(p, d)
                self.stats["backfilled_days"] += 1
            self._hist[(day, t)] = self._bucketize(d["points"])
            if len([1 for k in self._hist if k[1] == t]) >= 45:
                break

    @staticmethod
    def _bucketize(points: list[dict]) -> dict[str, dict[int, dict]]:
        acc: dict = {}
        for p in points:
            b = vs.half_hour(p["time"] % 86400 // 60)
            if b is None:
                continue
            for ten in ("front", "30d"):
                for k, v in (p.get(ten) or {}).items():
                    if v is not None:
                        acc.setdefault(ten, {}).setdefault(b, {}).setdefault(k, []).append(v)
        return {ten: {b: {k: sum(x) / len(x) for k, x in f.items()} for b, f in bs.items()} for ten, bs in acc.items()}

    def load_daily(self, t: str) -> None:
        now = self.now_fn().astimezone(ET)
        asof = now.date() if now.time() >= dtime(16, 20) else now.date() - timedelta(days=1)
        while not is_trading_day(asof):
            asof -= timedelta(days=1)
        have = self._daily.get(t)
        if have and have["asof"] == asof.isoformat() and have["source"] != "local":
            return
        self._daily[t] = self.daily_data(t, asof)

    def _bounded_daily(self, t, asof):
        # SDK 无请求级 timeout；每标的最多留一个未返回的调用，超时立即使用本地数据。
        prev = self._remote_daily.get(t)
        if prev and prev.is_alive():
            return []
        result = []
        def fetch():
            try:
                result.extend(self._daily_opend(t, asof))
            except Exception as exc:  # noqa: BLE001
                self._fail(f'OpenD 日线 {t}', exc)
        worker = threading.Thread(target=fetch, name=f'vol-day-{t}', daemon=True)
        self._remote_daily[t] = worker
        worker.start()
        worker.join(DAILY_TIMEOUT)
        if worker.is_alive():
            self._fail(f'OpenD 日线 {t}', TimeoutError('已回退本地'))
            return []
        return result

    def daily_data(self, t, asof, local_only=False):
        p = self.dir / f"daily_{t}.json"
        rows, src = [], "local"
        c = self._load(p)
        end = asof.isoformat()
        cached = [r for r in (c or {}).get('rows', []) if r['day'] <= end]
        if cached and cached[-1]['day'] >= end:
            rows, src = cached, 'opend'
        elif not local_only and self.moomoo.ctx is not None and self.moomoo.state.status == 'connected' and self.s.moomoo_code(t):
            rows = self._bounded_daily(t, asof)
            if rows:
                src = 'opend'
                self._save(p, {'asof': end, 'rows': rows})
        if not rows:
            p1 = self.dir / f'ohlc_1m_{t}.json'
            done = self._load(p1) or {}
            days = [d for d in self.klines.days(t) if d <= end][-347:]
            # 用 (symbol, ts) 主键范围取 RTH，避免逐日全表扫描；缺失日仍交给原有 lake 回退。
            for day in reversed(days):
                if self._stop.is_set():
                    break
                if day in done:
                    continue
                bars = []
                if hasattr(self.klines, 'store'):
                    start = wall(datetime.fromisoformat(day + 'T09:30').replace(tzinfo=ET))
                    rs = self.klines.store.query('SELECT ts,payload FROM prices WHERE symbol=? AND ts>? AND ts<=? ORDER BY ts',
                                                  (t, start, start + 390 * 60))
                    for row in rs:
                        try:
                            bar = json.loads(row['payload'])
                        except (TypeError, ValueError):
                            continue
                        if all(isinstance(bar.get(k), (int, float)) and bar[k] > 0 for k in ('open', 'high', 'low', 'close')):
                            bars.append({**bar, 'time': row['ts']})
                o = rv.daily_ohlc(bars or self.klines.bars(t, day))
                if o and o['bars'] >= 120:
                    done[day] = {'day': day, **{k: o[k] for k in ('open', 'high', 'low', 'close')}}
            if not local_only:
                old = (asof - timedelta(days=5)).isoformat()
                self._save(p1, {d: v for d, v in done.items() if d <= old})
            available = {d: v for d, v in done.items() if d <= end}
            available.update({r['day']: r for r in cached})
            rows = [available[k] for k in sorted(available)[-347:]]
            if cached:
                src = 'cache_local'
        return {'asof': end, 'source': src, 'rows': rows, 'cone': rv.cone(rows)}

    def _daily_opend(self, t: str, asof: date) -> list[dict]:
        """OpenD 日 K（开盘价为正式撮合价）。每标的占 1 个历史 K 线额度，与 1m 补齐共用，不额外消耗。"""
        ctx, sdk = self.moomoo.ctx, self.moomoo.sdk
        ret, df, _ = ctx.request_history_kline(self.s.moomoo_code(t), start=(asof - timedelta(days=520)).isoformat(), end=asof.isoformat(),
                                               ktype=sdk.KLType.K_DAY, max_count=1000)
        if ret != sdk.RET_OK:
            raise RuntimeError(str(df))
        return [{"day": str(r["time_key"])[:10], **{k: float(r[k]) for k in ("open", "high", "low", "close")}}
                for r in df.to_dict("records") if min(float(r[k]) for k in ("open", "high", "low", "close")) > 0]

    # ---------------- 查询（HTTP 线程池；只做轻量组装） ----------------
    def _at(self, t, at):
        data, err = self.history.get(t, at, 'timeline')
        info = {'ticker': t, 'day': at.date().isoformat(), 'live': False, 'replay': {'day': at.date().isoformat(), 'asof': at.isoformat()}}
        if data is None:
            return {**info, 'status': 'error' if err else 'rebuilding', 'detail': err or '正在从本地快照和成交重建回放'}, None
        frame = next((v for dt, v in reversed(data['frames']) if dt <= at), None)
        if frame is None:
            sparse = next((v for dt, v in reversed(data['sparse']) if dt <= at), {})
            return {**sparse, **info, 'status': 'unavailable', 'detail': '截至所选时刻，没有足够的同日盘口或成交 IV 样本'}, data
        return {**frame, **info, 'pending_surface': bool(data.get('pending_surface'))}, data

    def surface_view(self, t: str, at=None, expiry: str | None = None) -> dict:
        if at is not None:
            v = self._with_event_kinks(t, self._with_constant_tenors(t, self._at(t, at)[0]))
            return self._lock_expiry(t, v, expiry, live=False) if expiry else v
        if t not in self.tickers:
            return {"ticker": t, "status": "no_source", "detail": "该标的没有可用的期权链", "event_kinks": []}
        self._seen[t] = time.monotonic()
        cur = self._cur.get(t)
        if cur is None:
            return {"ticker": t, "status": "warming", "detail": "等待期权链快照", "event_kinks": []}
        now = self.now_fn()
        frozen = not self.in_session(t, now) or self._remaining(t, now) < vs.FREEZE_MIN
        v = {**cur["view"], "live": cur["live"] and self.in_session(t, now) and time.monotonic() - cur["mono"] <= FRESH_S,
             "frozen": frozen, "frozen_at": cur["view"].get("at") if frozen else None}
        v = self._with_event_kinks(t, self._with_constant_tenors(t, v))
        return self._lock_expiry(t, v, expiry, live=True) if expiry else v

    def _with_event_kinks(self, t: str, view: dict) -> dict:
        if "event_kinks" in view:
            return view
        kinks = []
        if view.get("status") == "ok" and view.get("at") and view.get("term") and len(view.get("slices") or ()) >= 2:
            at = datetime.fromisoformat(view["at"])
            kinks = vs.detect_event_variance_kink(view["slices"], at, self._events(t))
        return {**view, "event_kinks": kinks}

    def _with_constant_tenors(self, t: str, view: dict) -> dict:
        """Derive constant tenors for saved frames written before these fields existed."""
        if "const_7d" in view or not view.get("term") or not view.get("slices"):
            return view
        slices = []
        for sl in view["slices"]:
            skew = sl["skew"]
            slices.append({**sl, "skew": {**skew, **sf.normalized_skew(skew)}})
        params = [{**sl["essvi"], "tau": sl["tau"]} for sl in slices]
        at = datetime.fromisoformat(view["at"])
        term = vs.term_structure(params, slices, at, self.session(t))
        return {**view, "slices": slices, "term": term,
                "const_7d": term["tenors"]["7d"], "const_30d": term["tenors"]["30d"]}

    def _lock_expiry(self, t: str, view: dict, expiry: str, *, live: bool) -> dict:
        """指定到期日：只返回该 expiry 的微笑切片，并附同一 expiry 的 PW/ZG/CW（绝不混入全期限墙体）。"""
        exp = str(expiry)[:10]
        sl = [x for x in view.get("slices") or [] if x.get("expiry") == exp]
        sk = [x for x in view.get("skipped") or [] if x.get("expiry") == exp]
        levels = {"expiry": exp, "status": "unavailable", "put_wall": None, "call_wall": None, "zero_gamma": None}
        if not live:
            levels["detail"] = "回放时刻没有同期限持仓快照"
        elif self.levels_fn is not None:
            try:
                got = self.levels_fn(t, exp) or {}
            except Exception as e:  # noqa: BLE001
                got = {"status": "error", "detail": f"{type(e).__name__}: {e}"}
            if got.get("expiry") == exp:
                levels = {**levels, **got}
            else:
                levels["detail"] = "结构点位到期日与微笑不一致，已丢弃"
        return {**view, "slices": sl, "skipped": sk, "expiry": exp, "levels": levels,
                "status": view.get("status") if sl or sk or view.get("status") != "ok" else "unavailable"}

    def wing_tod_days(self, t: str, before: str) -> int:
        """有效双翼 TOD 历史天数：front 期限 tilt_call 与 tilt_put 同时有值的半小时段 ≥ WING_MIN_BUCKETS 的交易日（早于 before）。"""
        n = 0
        for (day, tk), hist in list(self._hist.items()):
            if tk != t or day >= before:
                continue
            front = (hist or {}).get("front") or {}
            ok = sum(1 for f in front.values() if f.get("tilt_call") is not None and f.get("tilt_put") is not None)
            n += ok >= WING_MIN_BUCKETS
        return n

    def cone_view(self, t: str, event: vs.Event | None = None, hist_move: float | None = None, at=None) -> dict:
        if at is not None:
            d, err = self.history.get(t, at, 'daily')
            view, data = self._at(t, at)
            if d is None:
                return {'ticker': t, 'day': at.date().isoformat(), 'status': 'error' if err else 'warming',
                        'detail': err or '正在聚合本地历史日线'}
            v = view if view['status'] == 'ok' else None
            now = at
        else:
            d = self._daily.get(t)
            if d is None:
                d, err = self.history.get(t, self.now_fn().astimezone(ET), 'daily')
                if err:
                    return {'ticker': t, 'status': 'error', 'detail': err}
                if d is None:
                    return {'ticker': t, 'status': 'warming', 'detail': '正在读取日线'}
            cur = self._cur.get(t)
            v = cur['view'] if cur and cur['view']['status'] == 'ok' else None
            now = cur['at'] if v else self.now_fn()
        evs = self._events(t)
        ev = event or next((e for e in evs if e.effective >= now.astimezone(ET).date()), None)
        day = at.date().isoformat() if at else v["day"] if v else d["asof"]
        ses = self.session(t)
        source = (data or {}).get('bars', []) if at else rv.rth_bars(self.klines.bars(t, day))
        bars = [b for b in source if (not at or b['time'] <= wall(at)) and min(b['high'], b['low'], b['open'], b['close']) > 0]
        gk = rv.garman_klass(*([b[k] for b in bars] for k in ("open", "high", "low", "close")), periods_per_year=252 * ses) if bars else None
        atm30 = ((v["term"]["tenors"]["30d"] or {}).get("atm_iv")) if v else None
        atm0 = v["atm_0dte"] if v else {"mode": None, "value": None}
        w = d["cone"].get("windows") or {}
        yz20 = (w.get("20d") or {}).get("yz")
        rth_day = date.fromisoformat(day)
        session_bars = int(vs.day_minutes(rth_day, 390) // 5)
        rth_open = wall(datetime.combine(rth_day, dtime(9, 30), ET))
        asof = wall(at if at is not None else self.now_fn())
        closes = rv.completed_5m_closes(source, rth_open, asof, session_bars)
        rv5 = rv.realized_5m(closes, session_bars) or dict.fromkeys(("rv_5m", "bpv_5m", "jump_5m", "jump_share"))
        near_iv = v["slices"][0]["skew"]["atm_iv"] if v and v["slices"] else None
        iv_rv_ratio = atm30 / yz20 if atm30 is not None and yz20 is not None and yz20 > 0 else None
        past = [e for e in evs if e.effective.isoformat() <= d["asof"]]
        ex = {f"{n}d": vs.yz_ex(d["rows"], past, n) for n in rv.WINDOWS} if past else None
        diff = lambda a, b: None if a is None or b is None else a - b  # noqa: E731
        return _js({"ticker": t, "status": "ok", "day": day, "surface_at": v["at"] if v else None, "asof": d["asof"], "days": len(d["rows"]),
                    "daily_source": d["source"], "windows": w, "sample_status": "ok" if w and all(x['status'] == 'ok' for x in w.values()) else "insufficient_sample",
                    "pending_surface": bool(at and (view.get('pending_surface') or view['status'] == 'rebuilding')),
                    "degraded_mode": bool(v and v.get('degraded_mode')), "replay": view['replay'] if at else None, "atm": v["cone_iv"] if v else {}, "ex_event_rv": ex,
                    "event": vs.event_block(v["slices"], ev, now, hist_move) if v else {"status": "unavailable", "detail": "没有可用曲面"},
                    "vrp": {"overnight": diff(atm30, yz20), "overnight_ex": diff(atm30, (ex or {}).get("20d")), "intraday": diff(atm0["value"], gk),
                            "atm_30d": atm30, "yz_20d": yz20, "atm_0dte": atm0, "gk_intraday": gk,
                            **rv5, "vrp_intraday_5m": diff(near_iv, rv5["rv_5m"]), "iv_rv_ratio": iv_rv_ratio}})

    def micro_view(self, t: str, season: int = 15, at=None) -> dict:
        if at is not None:
            view, data = self._at(t, at)
            pts = [p for p in (data or {}).get('points', []) if p['time'] <= wall(at)]
            meta = {'replay': view['replay'], 'pending_surface': view.get('pending_surface', False), 'day': view['day'], 'step': 'snapshot', 'points': pts,
                    'degraded_mode': any(p.get('degraded_mode') for p in pts)}
            if not pts:
                return {**meta, 'ticker': t, 'status': view['status'] if data is None else 'unavailable', 'season': None,
                        'detail': view.get('detail', '该时刻之前没有完整的微观因子样本')}
            return self._micro_response(t, meta, season)
        if t not in self.tickers:
            return {"ticker": t, "status": "no_source", "detail": "该标的没有可用的期权链"}
        self._seen[t] = time.monotonic()
        with self._lock:
            mc = self._micro.get(t)
            d = {**mc, "points": list(mc["points"])} if mc else None
        if d is None:
            today = self.now_fn().astimezone(ET).date().isoformat()
            days = sorted(p.parent.name for p in (self.dir / "micro").glob(f"*/{t}.json") if p.parent.name <= today)
            d = self._load(self._micro_path(days[-1], t)) if days else None
        if not d or not d["points"]:
            return {"ticker": t, "status": "waiting", "detail": "还没有微观因子样本", "day": None, "points": [], "season": None}
        return self._micro_response(t, d, season)

    def _micro_response(self, t, d, season):
        hist = sorted(k[0] for k in list(self._hist) if k[1] == t and k[0] < d["day"])
        sea = {ten: {k: vs.seasonality([self._hist[(x, t)].get(ten, {}) for x in hist], k, season) for k in vs.FACTORS} for ten in ("front", "30d")}
        from app.engine.call_split import baseline_mode
        try:
            wd = self.wing_tod_days(t, d["day"])
        except Exception:  # noqa: BLE001 — 读不到同样保持关闭
            wd = 0
        base = baseline_mode(wd)               # < 5 天：cold_start_1d，quad_cd_enabled=False（双翼 Quad C/D 不输出）
        return _js({**d, "ticker": t, "status": "ok", "season": sea, "season_days": len(hist[-season:]),
                    "season_window": season, "notes": BASE_NOTES, "baseline": base, "quad_cd_enabled": base["quad_cd_enabled"]})

    def health(self) -> dict:
        now = time.monotonic()
        return {**self.stats, "ws_fallback_quotes": self.fallback.used, "ready": {t: t in self._cur and self._cur[t]["view"]["status"] == "ok" for t in self.tickers},
                "age_s": {t: round(now - c["mono"], 1) for t, c in self._cur.items() if c["live"]}, "watched": self.watched(),
                "quote_contracts": {t: len(b["codes"]) for t, b in self._book.items()}, "daily": {t: {"days": len(d["rows"]), "source": d["source"]} for t, d in self._daily.items()},
                "season_days": {t: sum(k[1] == t for k in list(self._hist)) for t in self.tickers}}
