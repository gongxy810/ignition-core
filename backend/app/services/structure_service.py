"""规格 1.2 结构点位服务：公式全部在 engine/structure_levels.py，这里只做调度、缓存与落盘。

两个低优先级后台线程，事件循环 / HTTP 线程只读内存结果；不请求夜航社任何接口：
- structure：用敞口服务最新一帧的链与 Q̂ 重算动态点位（naive / orderflow 各一份），每 STRUCTURE_REFRESH_S 一次；
  换日、或该帧首次带上动态头寸时立即重算。
  交易日 09:30 前的最后一次结果锁定为当日静态锚点；0DTE 墙每分钟留一点（主图阶梯线）。休市用最近交易日收盘帧。
- structure-pool：每 STRUCTURE_POOL_INTERVAL_S 刷新关联资产池（当前券商的链 + 5m K 线），算 β / ρ / MomZ。
κ 的样本：每次链刷新记一条（现价, ATM IV），存 data/cache/structure，满 20 日自动改用回归值。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date, datetime, timedelta

from app.config import Settings
from app.engine import structure_levels as sl
from app.engine.clock import is_trading_day
from app.engine.exposures import preprocess, q_hat
from app.services.chain_service import chain_from_snapshot_rows
from app.services.dealer_gex_service import in_session
from app.timeutil import ET, parse_time_key, wall

log = logging.getLogger(__name__)
MODELS = ("naive", "orderflow")
RTH = (9 * 3600 + 1800, 16 * 3600)
SERIES_S = 60.0
POLL_S = 5.0
IV_KEEP_DAYS = 25
DEFINITIONS = {
    "em_1d": "下一到期日 ATM 跨式折成 1 个交易日",
    "mom_z": "最近 1 个交易日 5 分钟收益之和 ÷（窗口标准差·√78）；规格未给算法，本项目定义",
    "omega_level": "默认全部为 1，可配置；规格未给数值",
    "zero_gamma": "多根取离现价最近且斜率为正的根；只有负斜率根时不给值",
}


class StructureService:
    def __init__(self, settings: Settings, exposures, klines, chain=None, *, providers=None, moomoo=None, now_fn=None,
                 fetch_chain=None, fetch_bars5=None):
        self.s, self.expo, self.klines, self.chain = settings, exposures, klines, chain
        self.providers, self.moomoo = providers, moomoo
        self.now_fn = now_fn or (lambda: datetime.now(ET))
        self._fetch_chain = fetch_chain or self._broker_chain   # ticker -> (spot, 快照行)
        self._fetch_bars5 = fetch_bars5 or self._broker_bars5   # (ticker, 起, 止) -> {挂钟秒: 收盘}
        self.dir = settings.data_root / "cache" / "structure"
        self.pool = [x.strip().upper() for x in settings.STRUCTURE_POOL.split(",") if x.strip()]
        self.pool = [t for t in self.pool if t != 'NDX'] + (['NDX'] if settings.NDX_ENABLED else [])
        self.weights = self._parse_weights(settings.STRUCTURE_LEVEL_WEIGHTS)
        self._lock = threading.Lock()
        self._res: dict[str, dict] = {}         # T -> {"ts","day","live","models":{naive,orderflow}}
        self._blind: dict[str, dict] = {}
        self._anchor: dict[str, dict] = {}
        self._walls0: dict[str, dict] = {}      # T -> {"day", "pts": [[ts, CW, PW]]}
        self._iv: dict[str, list] = {}
        self._kappa: dict[str, dict] = {}
        self._assets: dict[str, dict] = {}      # 关联资产：spot / levels / returns
        self._closes: dict[str, dict[int, float]] = {}
        self.pool_state = {"updated_at": None, "available": [], "missing": {}, "runs": 0}
        self.errors: dict[str, str] = {}
        self.compute_ms: dict[str, float] = {}
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._load()

    @staticmethod
    def _parse_weights(spec: str) -> dict[str, float]:
        out = {}
        for item in spec.split(","):
            k, _, v = item.partition(":")
            try:
                if k.strip().upper() in sl.LEVEL_KEYS and float(v) >= 0:
                    out[k.strip().upper()] = float(v)
            except ValueError:
                log.warning("忽略无效的点位权重: %s", item)
        return out

    # ---------------- 生命周期 ----------------
    def start(self, after: threading.Event | None = None) -> None:
        for fn, name in ((self._loop, "structure"), (self._pool_loop, "structure-pool")):
            th = threading.Thread(target=fn, args=(after,), name=name, daemon=True)
            self._threads.append(th)
            th.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        for th in self._threads:
            th.join(timeout)
        if self._threads:
            self.save()

    def _loop(self, _after) -> None:
        saved = time.monotonic()
        while not self._stop.wait(POLL_S):
            for t in self.s.TICKERS:
                try:
                    self.tick(t)
                    self.errors.pop(t, None)
                except Exception as e:  # noqa: BLE001
                    self.errors[t] = f"{type(e).__name__}: {e}"
                    log.warning("结构点位计算失败 %s: %s", t, e, exc_info=True)
            if time.monotonic() - saved >= 300:
                saved = time.monotonic()
                self.save()

    def _pool_loop(self, after) -> None:
        while after is not None and not after.is_set() and not self._stop.is_set():
            self._stop.wait(1.0)   # 首屏预热没完成前不抢 OpenD 额度
        while not self._stop.is_set():
            try:
                self.refresh_pool()
            except Exception as e:  # noqa: BLE001
                self.errors["pool"] = f"{type(e).__name__}: {e}"
                log.warning("关联资产池刷新失败: %s", e, exc_info=True)
            # 有资产缺链（多为 OpenD 未连上 / 限频）→ 1 分钟后再试
            self._stop.wait(self.s.STRUCTURE_POOL_INTERVAL_S if self.pool_state["available"] else 60.0)

    # ---------------- κ 样本 ----------------
    async def on_chain(self, ticker, chain, spot, _lv, now) -> None:
        """链监听器（事件循环）：盘中每次链刷新留一条 ATM IV。只对一个到期日插值，量级 1 ms。"""
        if not in_session(now):
            return
        got = sl.atm_iv(chain, float(spot), now.date())
        if got is None:
            return
        with self._lock:
            h = self._iv.setdefault(ticker, [])
            h.append([now.date().isoformat(), now.timestamp(), got[0].isoformat(), float(spot), got[1]])
            keep = sorted({x[0] for x in h})[-IV_KEEP_DAYS:]
            if h[0][0] < keep[0]:
                self._iv[ticker] = [x for x in h if x[0] >= keep[0]]

    def kappa(self, t: str) -> dict:
        with self._lock:
            h = list(self._iv.get(t) or [])
        last = sorted({x[0] for x in h})[-self.s.STRUCTURE_RETURN_DAYS:]
        return sl.kappa_regression([x for x in h if x[0] in last], default=self.s.STRUCTURE_KAPPA_DEFAULT,
                                   min_days=self.s.STRUCTURE_RETURN_DAYS)

    # ---------------- 指定到期日 ----------------
    def expiry_levels(self, t: str, expiry) -> dict:
        """3.txt §2.1：指定 expiry 的 PW / ZG / CW——按该日期过滤最新清洗链，street_oi 带符号持仓（与 hgreeks 同口径），
        严禁混入全期限墙体。返回中带 expiry，供曲面微笑联结核对。"""
        from app.engine import hgreeks as H
        from app.engine.clock import annual_minutes, tau_years
        exp = date.fromisoformat(str(expiry)[:10]) if expiry else None
        f = self.expo.latest_frame(t) if self.expo else None
        chain = ((f or {}).get("inputs") or {}).get("clean")
        base = {"expiry": exp.isoformat() if exp else None, "put_wall": None, "call_wall": None, "zero_gamma": None}
        if exp is None or chain is None or not len(chain):
            return {**base, "status": "unavailable", "detail": "无最新清洗链"}
        if exp not in set(chain.expiry):
            return {**base, "status": "unavailable", "detail": "该到期日不在最新链中"}
        now = (self.now_fn or (lambda: datetime.now(ET)))()
        spot = float(f["spot"])
        tau = tau_years(exp, now, annual_minutes(t))
        lv = H.slice_levels(H.rows_from_chain(chain, exp), spot, tau, float(f.get("r") or 0.0), float(f.get("q") or 0.0))
        lv.pop("strike_profile", None)
        return {**base, **lv, "expiry": exp.isoformat(), "spot": spot, "scope": "single_expiry"}

    # ---------------- 单标的 ----------------
    def tick(self, t: str) -> bool:
        """有新敞口帧才重算。返回是否算了一次。"""
        f = self.expo.latest_frame(t)
        inp = (f or {}).get("inputs")
        if inp is None:
            return False
        tag = (f["ts"], f["calibration"] is not None)   # 同一时刻先后有 naive-only 与含头寸两帧
        with self._lock:
            old = self._res.get(t)
            if old is not None and (old["tag"] == tag or (old["tag"][1] == tag[1] and old["day"] == f["day"] and
                                                         0 <= f["ts"] - old["ts"] < self.s.STRUCTURE_REFRESH_S - 3)):
                return False
        t0 = time.perf_counter()
        at, kap = datetime.fromtimestamp(f["ts"], ET), self.kappa(t)
        res = {"tag": tag, "ts": f["ts"], "day": f["day"], "live": bool(f.get("live")), "rebuilt": bool(f.get("rebuilt")),
               "r": f["r"], "q": f["q"], "spot": f["spot"], "models": {}}
        for m in MODELS:
            Q = inp["Q"].get(m)
            res["models"][m] = {"status": "warming"} if Q is None else sl.compute_structure(
                inp["clean"], Q, f["spot"], at, raw=inp["raw"], r=f["r"], q=f["q"], kappa=kap)
        self.compute_ms[t] = round((time.perf_counter() - t0) * 1000, 1)
        with self._lock:
            self._res[t] = res
            self._kappa[t] = kap
            self._track(t, at, res)
        self._blind_for(t)
        return True

    def _track(self, t: str, at: datetime, res: dict) -> None:
        """锁内：盘前静态锚点（09:30 锁定）+ 0DTE 墙分钟序列。"""
        n = res["models"]["naive"]
        if n.get("status") != "ok":
            return
        day, sec = res["day"], at.hour * 3600 + at.minute * 60 + at.second
        a, today = self._anchor.get(t), not res["rebuilt"] and is_trading_day(at.date())
        if today and (a is None or a["day"] != day or sec < RTH[0]):
            self._anchor[t] = {"day": day, "as_of": at.isoformat(), "late": sec >= RTH[0], "spot": res["spot"],
                               **{k: n[k] for k in ("call_wall", "put_wall", "abs_gamma", "vflip")},
                               "zero_gamma": n["zero_gamma"]["value"], "volatility_trigger": n["volatility_trigger"]["value"],
                               "max_pain": (n["max_pain"]["nearest"] or {}).get("value")}
        if res["live"] and not res["rebuilt"] and RTH[0] <= sec <= RTH[1]:
            w = self._walls0.get(t)
            if w is None or w["day"] != day:
                w = self._walls0[t] = {"day": day, "pts": []}
            if not w["pts"] or res["ts"] - w["pts"][-1][0] >= SERIES_S - 3:
                w["pts"].append([res["ts"], n["call_wall_0dte"], n["put_wall_0dte"]])

    # ---------------- 关联资产池 ----------------
    def _broker_chain(self, t: str):
        src = self.providers.active_name if self.providers is not None else "moomoo"
        if src != "moomoo":
            return self.providers.active.option_chain(t)
        return self.chain._fetch_moomoo(t)

    def _broker_bars5(self, t: str, start: date, end: date) -> dict[int, float]:
        ctx, code = getattr(self.moomoo, "ctx", None), self.s.moomoo_code(t)
        if ctx is None or code is None:
            return {}
        sdk, out, page = self.moomoo.sdk, {}, None
        while True:
            ret, df, page = ctx.request_history_kline(code, start=start.isoformat(), end=end.isoformat(),
                                                      ktype=sdk.KLType.K_5M, max_count=1000, page_req_key=page)
            if ret != sdk.RET_OK:
                raise RuntimeError(str(df))
            for r in df.to_dict("records"):
                out[wall(parse_time_key(r["time_key"]))] = float(r["close"])
            if page is None:
                return out

    def _local5(self, t: str, days: list[str]) -> dict[int, float]:
        out = {}
        for d in days:
            out.update({b["time"]: float(b["close"]) for b in self.klines.bars(t, d) if b["time"] % 300 == 0})
        return out

    def closes5(self, t: str) -> dict[int, float]:
        """最近 N 个交易日常规时段 5m 收盘（键 = 分钟末挂钟秒）：本地 1m 优先；天数不够 → 当前券商 5m 历史（0 units）。"""
        n = self.s.STRUCTURE_RETURN_DAYS
        today = self.now_fn().astimezone(ET).date()
        days = [d for d in self.klines.days(t) if d <= today.isoformat()][-n:]
        have = self._closes.get(t) or {}
        done = {d for d in days[:-1] if any(_day(k) == d for k in have)}
        got = self._local5(t, [d for d in days if d not in done])
        if len(days) < n:
            try:
                got = {**self._fetch_bars5(t, today - timedelta(days=int(n * 1.6) + 5), today), **got}
            except Exception as e:  # noqa: BLE001
                self.errors[f"bars5:{t}"] = f"{type(e).__name__}: {e}"
            else:
                self.errors.pop(f"bars5:{t}", None)
        allc = {k: v for k, v in {**have, **got}.items() if RTH[0] < k % 86400 <= RTH[1] and v > 0}
        keep = sorted({_day(k) for k in allc})[-n:]
        self._closes[t] = {k: v for k, v in allc.items() if _day(k) in keep}
        return self._closes[t]

    def refresh_pool(self) -> None:
        """线程：逐个刷新关联资产；单个失败只缺席，不影响其他。已在主图标的里的资产直接用本服务结果。"""
        missing, ok = {}, []
        for b in dict.fromkeys([*self.s.TICKERS, *self.pool]):
            if b == 'NDX' and not self.s.NDX_ENABLED:
                continue
            if self._stop.is_set():
                return
            try:
                rec = {"returns": sl.log_returns(self.closes5(b))}
                if b not in self.s.TICKERS:
                    rec |= self._asset_structure(b)
                    self._stop.wait(0.2)
            except Exception as e:  # noqa: BLE001
                missing[b] = f"{type(e).__name__}: {e}"[:200]
                continue
            with self._lock:
                self._assets[b] = rec
            if b in self.pool:
                ok.append(b)
        self.pool_state = {"updated_at": self.now_fn().isoformat(), "available": ok, "missing": missing,
                           "runs": self.pool_state["runs"] + 1}
        for t in self.s.TICKERS:
            self._blind_for(t)

    def _asset_structure(self, b: str) -> dict:
        if not self.s.has_option_chain(b):
            raise RuntimeError("当前数据源没有该标的的期权链")
        spot, rows = self._fetch_chain(b)
        if not rows or not spot:
            raise RuntimeError("期权链或现价为空")
        now, chain = self.now_fn(), chain_from_snapshot_rows(rows)
        clean, _ = preprocess(chain, float(spot))
        st = sl.compute_structure(clean, q_hat(clean, "naive"), float(spot), now, raw=chain, r=self.s.RATE_R,
                                  q=self.s.div_yield(b), kappa={"value": self.s.STRUCTURE_KAPPA_DEFAULT, "source": "default"})
        if st["status"] != "ok":
            raise RuntimeError("有效合约不足")
        return {"spot": float(spot), "levels": sl.level_set(st), "at": now.isoformat()}

    def _blind_for(self, t: str) -> None:
        with self._lock:
            assets, res = dict(self._assets), dict(self._res)
        if t not in res or t not in assets:
            return
        rows, skipped = [], []
        ra = assets[t]["returns"]
        for b in self.pool:
            if b == t:
                continue
            rec = assets.get(b)
            if rec is None:
                skipped.append({"asset": b, "used": False, "reason": "no_data"})
                continue
            if b in self.s.TICKERS:
                r = res.get(b)
                spot, levels = (r["spot"], sl.level_set(r["models"]["naive"])) if r else (None, {})
            else:
                spot, levels = rec["spot"], rec["levels"]
            br = sl.beta_rho(ra, rec["returns"], min_days=self.s.STRUCTURE_MIN_RETURN_DAYS)
            if br["status"] != "ok":
                skipped.append({"asset": b, "used": False, "reason": br["status"], "days": br["days"]})
                continue
            rows.append({"asset": b, "spot": spot, "beta": br["beta"], "rho": br["rho"], "days": br["days"],
                         "mom_z": sl.mom_z(rec["returns"]), "levels": levels})
        bs = sl.blind_spots(res[t]["spot"], rows, weights=self.weights)
        for a, r in zip(bs["assets"], rows):
            a["days"] = r["days"]
        bs["assets"] += skipped
        bs["updated_at"] = self.pool_state["updated_at"] or self.now_fn().isoformat()
        with self._lock:
            self._blind[t] = bs

    # ---------------- 落盘 ----------------
    def save(self) -> None:
        with self._lock:
            data = {"iv": {k: list(v) for k, v in self._iv.items()}, "anchor": dict(self._anchor),
                    "walls0": {k: {"day": v["day"], "pts": list(v["pts"])} for k, v in self._walls0.items()}}
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = self.dir / "state.tmp"
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(self.dir / "state.json")
        except OSError as e:
            log.warning("结构点位状态写入失败: %s", e)

    def _load(self) -> None:
        try:
            d = json.loads((self.dir / "state.json").read_text(encoding="utf-8"))
            self._iv, self._anchor, self._walls0 = dict(d["iv"]), dict(d["anchor"]), dict(d["walls0"])
        except (OSError, ValueError, KeyError, TypeError):
            return

    # ---------------- 查询（只读内存）----------------
    def view(self, t: str, *, model: str = "naive") -> dict:
        if model not in MODELS:
            raise ValueError("model ∈ naive|orderflow")
        head = {"ticker": t, "model": model, "status": "pending", "zero_gamma": None, "vflip": None,
                "volatility_trigger": None, "vt_discrete": None, "call_wall": None, "put_wall": None, "abs_gamma": None,
                "call_wall_0dte": None, "put_wall_0dte": None, "zero_dte_status": None, "em_1d": None, "gex_levels": None,
                "max_pain": None}
        with self._lock:
            r, blind, anchor, w0 = self._res.get(t), self._blind.get(t), self._anchor.get(t), self._walls0.get(t)
            pts = list(w0["pts"]) if w0 and r and w0["day"] == r["day"] else []
        blind = blind or {"status": "pending", "levels": [], "assets": []}
        tail = {"blind_spots": blind, "definitions": DEFINITIONS,
                "futures_basis": {"status": "no_source", "value": None, "window_s": 60}}  # 没有 ES 行情源，不编造
        if r is None:
            if self.chain is not None and not self.chain._has_chain(t):
                head["status"] = "no_source"
            return {**head, **tail}
        now, at = self.now_fn(), datetime.fromtimestamp(r["ts"], ET)
        live = r["live"] and abs(now.timestamp() - r["ts"]) < 120
        if r["live"] and not live and not in_session(now):
            tail["replay"] = {"day": r["day"], "asof": at.isoformat(), "status": "ready", "mode": "replay"}
        return {**head, **r["models"][model], **tail, "spot": r["spot"], "as_of": at.isoformat(), "live": live,
                "params": {"r": r["r"], "q": r["q"], "M": 100}, "walls_0dte_series": pts,
                "static_anchor": anchor if anchor and anchor["day"] == r["day"] else None}

    def health(self) -> dict:
        with self._lock:
            res, blind = dict(self._res), dict(self._blind)
        per = {}
        for t in self.s.TICKERS:
            r, b = res.get(t), blind.get(t) or {}
            per[t] = {"status": {m: v["status"] for m, v in r["models"].items()} if r else "pending",
                      "updated_at": datetime.fromtimestamp(r["ts"], ET).isoformat() if r else None,
                      "compute_ms": self.compute_ms.get(t), "kappa": self._kappa.get(t),
                      "blind_spots": len(b.get("levels") or []),
                      "blind_assets": sum(1 for a in b.get("assets") or [] if a.get("used"))}
        return {"tickers": per, "pool": {**self.pool_state, "count": len(self.pool_state["available"])},
                "errors": dict(self.errors)}


def _day(w: int) -> str:
    return (datetime(1970, 1, 1) + timedelta(seconds=w)).date().isoformat()
