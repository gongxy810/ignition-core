"""订单流引擎：docs/specs/source/options-signal-spec.md 规格 2.1 §3（classify_option_tick）、规格 2.3 §2–§3
（HIRO 图 208/195/183、Market Tide 图 192/196/168/170、Δ 加权图 280、RealTimeOrderflowAggregator）。

本项目数据（夜航社 flow 推送，聚合订单）与原文 OPRA 逐笔的差异，逐项降级并在输出 `degradations` 中注明：
- 无 OPRA 条件码：k、n–s（捆绑正股）→ 用 `contains_stock_leg` 剔除；c、d、h（交叉盘）无法识别；
  u、v / A–H（非交易时段）→ 用成交时间是否在 RTH（09:30–16:15 ET）近似。
- 无买卖挂单量：中间价成交跳过 Microprice 失衡层，直接走 Lee-Ready Tick Test（原文第 4 条的回退分支）。
- 多腿组合（leg_count>1 或 kind≠order）：规格 2.1 §5 指出不可对多腿子单做单腿报价分类 → d=0，不进 HIRO/Tide。
Δ：优先取链快照同合约 delta（MooMoo），缺失时用连续 BSM 补算（行内 IV、成交时现价、交易分钟 τ）。
"""
from __future__ import annotations

import dataclasses

from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import date, datetime, time

from app.engine.clock import tau_years
from app.engine.greeks import greeks
from app.engine.flow_panel import HIRO_EXEMPT, REPORT_CONDS, TIDE_EXEMPT
from app.timeutil import ET, wall

M = 100.0
TIDE_CAP_USD = 2_000_000.0   # 图 196
OTM_DELTA = 0.50             # 图 170：|Δ| < 0.50
HIRO_WINDOWS_MIN = (5, 15, 60)  # 图 208：W ∈ {5m, 15m, 60m}
RTH_START, RTH_END = time(9, 30), time(16, 15)


def classify_option_tick(price, bid, ask, bid_sz, ask_sz, last_diff_price):
    """规格 2.1 §3 原文 Python 逐行移植：四级混合期权逐笔主动方向推断器 -> (d_strict, d_full, exec_tag)。"""
    if ask <= 0.0 or (bid > 0.0 and ask <= bid):
        return 0, 0, "INVALID_QUOTE"
    if bid == 0.0:
        if price >= ask:
            return 1, 1, "AT_ASK_ZERO_BID"
        t_dir = 1 if (last_diff_price is not None and price > last_diff_price) else (
            -1 if (last_diff_price is not None and price < last_diff_price) else 0)
        return 0, t_dir, "SUB_ASK_ZERO_BID"

    spread = ask - bid
    if price > ask + spread or price < bid - spread:
        return 0, 0, "OUTLIER"

    lam = (price - bid) / spread
    if lam > 1.0 + 1e-6:
        return 1, 1, "ABOVE_ASK"
    if lam >= 0.70 - 1e-6:
        return 1, 1, "AT_NEAR_ASK"
    if lam < -1e-6:
        return -1, -1, "BELOW_BID"
    if lam <= 0.30 + 1e-6:
        return -1, -1, "AT_NEAR_BID"
    if abs(lam - 0.50) > 1e-6:
        s = 1 if lam > 0.50 else -1
        return s, s, "INSIDE_BUY" if s == 1 else "INSIDE_SELL"

    tot_sz = (bid_sz or 0) + (ask_sz or 0)
    if tot_sz > 0:
        imb = bid_sz / tot_sz
        if imb >= 0.80:
            return 0, -1, "MID_MICRO_SELL"
        if imb <= 0.20:
            return 0, 1, "MID_MICRO_BUY"
    if last_diff_price is not None and abs(price - last_diff_price) > 1e-6:
        ts = 1 if price > last_diff_price else -1
        return 0, ts, "MID_TICK_UP" if ts == 1 else "MID_TICK_DOWN"
    return 0, 0, "MID_UNCLASSIFIED"


@dataclass
class Print:
    """一条成交（已从数据源字段规范化）。"""
    uid: str
    ticker: str            # 标的（SPX/SPY/QQQ…；SPXW 归入 SPX）
    contract: str
    expiry: date
    is_call: bool
    strike: float
    price: float           # 成交均价
    size: float            # 张数
    bid: float | None
    ask: float | None
    spot: float | None     # 成交时标的价
    iv: float | None       # 小数
    ts: datetime           # aware
    stock_leg: bool = False
    multi_leg: bool = False
    bid_sz: float | None = None
    ask_sz: float | None = None
    cond: str | None = None


def print_from_nightwatch(row: dict) -> Print | None:
    """夜航社 flow 行（推送或 lake raw 字段）→ Print。缺关键字段返回 None。"""
    import json
    r = row
    if "raw" in row and isinstance(row["raw"], str):
        try:
            r = {**json.loads(row["raw"]), **{k: v for k, v in row.items() if k != "raw"}}
        except ValueError:
            pass
    try:
        price = r.get("avg_fill_usd") or r.get("last_fill_usd")
        size = r.get("contracts")
        if price is None or not size or not r.get("expiration") or r.get("right") not in ("C", "P"):
            return None
        tk = str(r.get("ticker") or "").upper()
        tk = "SPX" if tk == "SPXW" else tk
        ts = datetime.fromisoformat(str(r["occurred_at"]).replace("Z", "+00:00"))
        # 聚合单（≤250 ms 内多笔）的 IV 给的是最低 / 最高：取中点。以前两者不等就当没有 IV，
        # 会把多笔成交合成的单整单丢出 HIRO（12-11 SPY 约 197 万张）
        ivs = [float(v) for v in (r.get("min_iv_pct"), r.get("max_iv_pct")) if v is not None and float(v) > 0]
        iv = sum(ivs) / len(ivs) if ivs else None
        strike = r.get("strike") if r.get("strike") is not None else r.get("min_strike_usd")
        return Print(
            uid=str(r["aggregate_id"]), ticker=tk, contract=str(r.get("contract_symbol") or ""),
            expiry=date.fromisoformat(str(r["expiration"])[:10]), is_call=r["right"] == "C", strike=float(strike),
            price=float(price), size=float(size),
            bid=None if r.get("nbbo_bid_usd") is None else float(r["nbbo_bid_usd"]),
            ask=None if r.get("nbbo_ask_usd") is None else float(r["nbbo_ask_usd"]),
            spot=None if r.get("underlying_price_usd") is None else float(r["underlying_price_usd"]),
            iv=None if iv is None else float(iv), ts=ts,
            cond=str(r.get("cond") or r.get("condition_code") or r.get("trade_condition") or r.get("condition") or "").strip() or None,
            stock_leg=bool(r.get("contains_stock_leg")),
            multi_leg=(r.get("kind") not in (None, "order")) or int(r.get("leg_count") or 0) > 1,
        )
    except (KeyError, TypeError, ValueError):
        return None


@dataclass
class Contribution:
    ts_min: int  # 美东挂钟分钟末（秒）
    is_call: bool
    zero_dte: bool
    sh: float
    usd: float
    ncp: float
    npp: float
    ncp_otm: float
    npp_otm: float
    dw: float
    multi: bool = False


@dataclass
class TickerFlow:
    """单标的累计器。按 aggregate_id 记账：同一聚合单被上游修订时先减旧贡献再加新贡献。"""
    ticker: str
    contrib: dict[str, Contribution] = field(default_factory=dict)
    last_diff_price: dict[str, tuple[float, float]] = field(default_factory=dict)  # contract -> (上一价, 再上一异价)
    tot: dict[str, float] = field(default_factory=lambda: {k: 0.0 for k in (
        "hiro_call_shares", "hiro_put_shares", "hiro_call_usd", "hiro_put_usd", "hiro_0dte_shares", "hiro_0dte_usd",
        "ncp", "npp", "ncp_otm", "npp_otm", "delta_weighted_prem")})
    by_min: dict[int, dict[str, float]] = field(default_factory=dict)  # 每分钟增量
    counts: dict[str, int] = field(default_factory=dict)
    last_ts: datetime | None = None
    # HIRO 分钟 OHLC：(variant, series) -> {ts_min: [inc, running, hi, lo]}；hi/lo 为分钟内相对开盘的偏移
    ohlc: dict[tuple[str, str], dict[int, list[float]]] = field(default_factory=dict)

    def _apply_ohlc(self, c: Contribution, sign: float) -> None:
        v = sign * c.usd
        if v == 0.0:
            return
        side = "call" if c.is_call else "put"
        for all_trades in (True, False):
            if c.multi and not all_trades:
                continue
            for nxt in (False, True):
                if nxt and not c.zero_dte:
                    continue
                var = variant_key(all_trades, nxt)
                for ser in ("total", side):
                    b = self.ohlc.setdefault((var, ser), {}).setdefault(c.ts_min, [0.0, 0.0, 0.0, 0.0])
                    b[0] += v
                    b[1] += v
                    b[2] = max(b[2], b[1])
                    b[3] = min(b[3], b[1])

    def _apply(self, c: Contribution, sign: float) -> None:
        self._apply_ohlc(c, sign)
        if c.multi:  # 多腿只进「All Trades」扩展口径，不进规格默认累计 / Tide
            return
        t = self.tot
        k = "call" if c.is_call else "put"
        t[f"hiro_{k}_shares"] += sign * c.sh
        t[f"hiro_{k}_usd"] += sign * c.usd
        if c.zero_dte:
            t["hiro_0dte_shares"] += sign * c.sh
            t["hiro_0dte_usd"] += sign * c.usd
        t["ncp"] += sign * c.ncp
        t["npp"] += sign * c.npp
        t["ncp_otm"] += sign * c.ncp_otm
        t["npp_otm"] += sign * c.npp_otm
        t["delta_weighted_prem"] += sign * c.dw
        b = self.by_min.setdefault(c.ts_min, {"hiro_shares": 0.0, "hiro_usd": 0.0, "hiro_0dte_usd": 0.0, "ncp": 0.0,
                                              "npp": 0.0, "ncp_otm": 0.0, "npp_otm": 0.0})
        b["hiro_shares"] += sign * c.sh
        b["hiro_usd"] += sign * c.usd
        if c.zero_dte:
            b["hiro_0dte_usd"] += sign * c.usd
        b["ncp"] += sign * c.ncp
        b["npp"] += sign * c.npp
        b["ncp_otm"] += sign * c.ncp_otm
        b["npp_otm"] += sign * c.npp_otm


def variant_key(all_trades: bool, next_expiry: bool) -> str:
    return f"{'all' if all_trades else 'single'}:{'next' if next_expiry else 'any'}"


def _bump(d: dict, k: str) -> None:
    d[k] = d.get(k, 0) + 1


class OrderflowEngine:
    """规格 2.3 RealTimeOrderflowAggregator 的多标的、可修订版本。只在单一工作线程里调用（无锁）。"""

    def __init__(self, *, r: float = 0.0, q: float = 0.0, delta_lookup=None, spot_lookup=None):
        self.r, self.q = r, q
        self.delta_lookup = delta_lookup  # (ticker, expiry, is_call, strike) -> delta | None
        # (ticker, ts) -> 标的价 | None：成交行没带标的价时用（夜航社 SPX 成交 underlying_price_usd 为空）
        self.spot_lookup = spot_lookup
        self.flows: dict[str, TickerFlow] = {}

    # ---------- Δ ----------
    def _delta(self, p: Print) -> tuple[float | None, str]:
        if self.delta_lookup is not None:
            d = self.delta_lookup(p.ticker, p.expiry, p.is_call, p.strike)
            if d is not None:
                return float(d), "chain"
        if p.iv and p.iv > 0 and p.spot and p.spot > 0:
            tau = tau_years(p.expiry, p.ts)
            return float(greeks(p.spot, p.strike, tau, p.iv, p.is_call, self.r, self.q)["delta"]), "bsm"
        return None, "none"

    # ---------- 主入口 ----------
    def ingest(self, p: Print) -> str:
        """处理一条成交，返回分类标签（用于计数 / 调试）。"""
        tf = self.flows.setdefault(p.ticker, TickerFlow(p.ticker))
        if not p.spot and self.spot_lookup is not None:
            sp = self.spot_lookup(p.ticker, p.ts)
            if sp and sp > 0:
                p = dataclasses.replace(p, spot=float(sp))
                _bump(tf.counts, "spot_from_lookup")
        if p.uid in tf.contrib:  # 上游修订：先撤销旧贡献
            tf._apply(tf.contrib.pop(p.uid), -1.0)
        tf.last_ts = p.ts if tf.last_ts is None or p.ts > tf.last_ts else tf.last_ts
        et = p.ts.astimezone(ET)
        if p.cond in REPORT_CONDS:
            _bump(tf.counts, "exempt_report")
            return "EXEMPT_REPORT"
        if p.stock_leg:
            _bump(tf.counts, "exempt_stock_leg")
            return "EXEMPT_STOCK_LEG"
        if p.multi_leg:
            _bump(tf.counts, "exempt_multi_leg")  # 规格默认口径剔除；仍按同一分类器记入 All Trades 扩展口径
        in_rth = RTH_START <= et.time() <= RTH_END and et.weekday() < 5
        prev = tf.last_diff_price.get(p.contract)
        last_diff = None
        if prev is not None:
            last_diff = prev[0] if abs(prev[0] - p.price) > 1e-9 else prev[1]
        if p.bid is None or p.ask is None:
            d_strict, d_full, tag = 0, 0, "NO_QUOTE"
        else:
            d_strict, d_full, tag = classify_option_tick(p.price, p.bid, p.ask, p.bid_sz, p.ask_sz, last_diff)
        if prev is None:
            tf.last_diff_price[p.contract] = (p.price, None)
        elif abs(prev[0] - p.price) > 1e-9:
            tf.last_diff_price[p.contract] = (p.price, prev[0])
        _bump(tf.counts, tag)
        if not in_rth:  # u, v / A–H 近似：非 RTH 成交既不进 HIRO 也不进 Tide
            _bump(tf.counts, "exempt_non_rth")
            return tag
        delta, dsrc = self._delta(p)
        _bump(tf.counts, f"delta_{dsrc}")
        if delta is None:
            return tag
        spot = p.spot or 0.0
        sh = usd = 0.0
        if d_full != 0 and p.cond not in HIRO_EXEMPT:  # 图 208：h_sh = +d_full·Q·M·Δ；h_$ = h_sh·S
            sh = d_full * p.size * M * delta
            usd = sh * spot
        ncp = npp = ncp_otm = npp_otm = dw = 0.0
        if d_strict != 0 and not p.multi_leg and p.cond not in TIDE_EXEMPT:  # 图 192/196/168/280
            prem_raw = p.price * p.size * M
            prem_cap = min(prem_raw, TIDE_CAP_USD)
            otm = abs(delta) < OTM_DELTA
            if p.is_call:
                ncp = d_strict * prem_cap
                ncp_otm = ncp if otm else 0.0
            else:
                npp = d_strict * prem_cap
                npp_otm = npp if otm else 0.0
            dw = d_strict * prem_raw * delta
        ts_min = (wall(et) // 60 + 1) * 60  # 美东挂钟秒，分钟末标注（与 K 线同口径）
        c = Contribution(ts_min, p.is_call, p.expiry == et.date(), sh, usd, ncp, npp, ncp_otm, npp_otm, dw,
                         multi=p.multi_leg)
        tf.contrib[p.uid] = c
        tf._apply(c, 1.0)
        return tag

    # ---------- 输出 ----------
    def snapshot(self, ticker: str) -> dict:
        tf = self.flows.get(ticker)
        if tf is None:
            return {"ticker": ticker, "status": "unavailable"}
        t = tf.tot
        mins = sorted(tf.by_min)
        cum, series = {k: 0.0 for k in ("hiro_shares", "hiro_usd", "hiro_0dte_usd", "ncp", "npp", "ncp_otm", "npp_otm")}, []
        for m in mins:
            for k, v in tf.by_min[m].items():
                cum[k] += v
            series.append({"time": m, **{k: round(v, 2) for k, v in cum.items()}})
        times = [s["time"] for s in series]

        def window(minutes: int) -> float | None:  # 图 195：HIRO_W(t) = Total(t) − Total(t−W)
            if not series:
                return None
            now = times[-1]
            i = bisect_right(times, now - minutes * 60) - 1
            base = series[i]["hiro_usd"] if i >= 0 else 0.0
            return series[-1]["hiro_usd"] - base

        total_sh = t["hiro_call_shares"] + t["hiro_put_shares"]
        total_usd = t["hiro_call_usd"] + t["hiro_put_usd"]
        return {
            "ticker": ticker, "status": "ok", "last_ts": tf.last_ts.isoformat() if tf.last_ts else None,
            "hiro": {"total_shares": total_sh, "total_usd": total_usd,
                     "call_shares": t["hiro_call_shares"], "put_shares": t["hiro_put_shares"],
                     "call_usd": t["hiro_call_usd"], "put_usd": t["hiro_put_usd"],
                     "hiro_0dte_shares": t["hiro_0dte_shares"], "hiro_0dte_usd": t["hiro_0dte_usd"],
                     "windows_usd": {f"{w}m": window(w) for w in HIRO_WINDOWS_MIN}},
            "tide": {"ncp": t["ncp"], "npp": t["npp"], "net": t["ncp"] - t["npp"],
                     "otm_only": {"ncp": t["ncp_otm"], "npp": t["npp_otm"], "net": t["ncp_otm"] - t["npp_otm"]},
                     "delta_weighted_prem": t["delta_weighted_prem"], "cap_usd": TIDE_CAP_USD},
            "series": series,
            # 4 口径（All Trades × Next Expiry）的分钟 OHLC（含 Call / Put 拆分）；接口按参数只回其中一个
            "hiro_ohlc": {variant_key(a, n): self.hiro_ohlc(ticker, mode="put_call", next_expiry=n, all_trades=a)["series"]
                          for a in (True, False) for n in (False, True)},
            "counts": dict(tf.counts),
            "degradations": [
                "无 OPRA 条件码：捆绑正股用 contains_stock_leg 剔除；交叉盘 c/d/h 无法识别",
                "非交易时段码 u/v/A–H 用 RTH 09:30–16:15 近似",
                "无挂单量：中间价成交跳过 Microprice 层，走 Lee-Ready Tick Test",
                "多腿组合不做单腿分类（规格 2.1 §5）",
            ],
        }

    def hiro_ohlc(self, ticker: str, *, mode: str = "total", next_expiry: bool = False,
                  all_trades: bool = False) -> dict:
        """分钟级累计 HIRO（美元）OHLC：open=上一分钟末累计，close=本分钟末累计，high/low=分钟内按到达顺序的累计极值。
        mode=total → series 每点 {time,o,h,l,c}；put_call → 另含 call / put 的同结构。"""
        tf = self.flows.get(ticker)
        var = variant_key(all_trades, next_expiry)
        out = {"ticker": ticker, "mode": mode, "next_expiry": next_expiry, "all_trades": all_trades,
               "unit": "usd", "formula": "Σ d_full·Q·100·Δ·S（规格 2.3 图 208）"}
        if tf is None:
            return {**out, "status": "unavailable", "series": []}
        sers = ("total", "call", "put") if mode == "put_call" else ("total",)
        books = {k: tf.ohlc.get((var, k), {}) for k in sers}
        mins = sorted(set().union(*[set(b) for b in books.values()]))
        cum = {k: 0.0 for k in sers}
        rows = []
        for m in mins:
            row: dict = {"time": m}
            for k in sers:
                inc, _, hi, lo = books[k].get(m, (0.0, 0.0, 0.0, 0.0))
                o = cum[k]
                cum[k] = o + inc
                bar = {"o": round(o, 2), "h": round(o + hi, 2), "l": round(o + lo, 2), "c": round(cum[k], 2)}
                if k == "total":
                    row.update(bar)
                else:
                    row[k] = bar
            rows.append(row)
        last = rows[-1] if rows else None
        return {**out, "status": "ok", "series": rows,
                "last_usd": last["c"] if last else None,
                "call_usd": last["call"]["c"] if last and "call" in last else None,
                "put_usd": last["put"]["c"] if last and "put" in last else None}

    def reset_day(self) -> None:
        self.flows.clear()
