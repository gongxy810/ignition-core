"""规格 2.2：复杂订单重构与异动识别引擎（纯计算 + 有界内存状态；不做 I/O）。

原文：docs/specs/source/options-signal-spec.md 规格 2.2 §2（三阶段窗口表）、§3（分类树、开平仓概率；公式图已逐张核对）。

- 单腿：非 f..t 条件码，50 ms 窗口内按 (ContractID, d_full) 聚成父簇 → ISO_SWEEP / SPLIT / BLOCK。
- 多腿：f..t 条件码，SEC DERA 三阶段。Step 1（3 ms / 2 ms）→ 张数比 ≥ 3 的 ≥4 腿簇走 Step 2-1（1 ms / 1 ms）
  → 仍混杂的走 Step 2-2 优先级配对 → 剩下的孤腿进 Step 3（5 s / 3 s）回补。
- 缺字段不推测：交易所未知时 E_cnt = None，既不判跨所也不判单所（MULTI_FILL）；条件码未知时不从同毫秒成交里猜多腿
  （12-11 SPY 实测：同毫秒等量配对的数量不高于错位 20 ms–2 s 的随机配对，猜出来的基本是巧合）。
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from itertools import combinations
from typing import Callable, Iterable

import numpy as np

from app.timeutil import ET

M = 100.0
MS = 1_000_000
WIN_NS = 50 * MS
STEP1 = (3 * MS, 2 * MS)          # (总跨度, 相邻间隔)
STEP21 = (1 * MS, 1 * MS)
STEP3 = (5_000 * MS, 3_000 * MS)
RATIO_MAX = 3.0
MULTI_CONDS = frozenset("fghijklmnopqrst")
STOCK_CONDS = frozenset("knopqrs")
SWEEP_CONDS = frozenset("Sbd")
BLOCK_CONDS = frozenset("ce")
PREM_MIN = 25_000.0
BLOCK_Q, BLOCK_PREM = 150, 50_000.0
NEUTRAL_RATIO = 0.10              # 本项目约定：|净 Δ| 不足各腿 |Δ| 合计的 10% → NEUTRAL（原文未给阈值）
PECK_MAX_LEGS = 40


@dataclass(frozen=True, slots=True)
class FlowTrade:
    uid: str
    root: str
    contract: str
    expiry: date
    strike: float
    is_call: bool
    price: float
    size: float
    ts_ns: int
    d_full: int | None = None
    exch: str | None = None
    cond: str | None = None
    delta: float | None = None
    iv: float | None = None
    oi_t1: float | None = None
    prior_vol: float | None = None
    iv_pop_bps: float | None = None   # 500 ms 内报价 IV 变动；没有报价流为 None
    fills: int = 1                    # 该行包含的成交笔数（聚合源 print_count）
    sweep_flag: bool | None = None    # 上游扫单标记（聚合源）；逐笔源为 None
    stock_leg: bool = False
    spot: float | None = None

    @property
    def multi(self) -> bool:
        return self.stock_leg or self.cond in MULTI_CONDS

    @property
    def prem(self) -> float:
        return self.price * self.size * M


@dataclass(slots=True)
class Leg:
    """簇内同一 (合约, 方向) 的成交合并成一腿。"""
    contract: str
    expiry: date
    strike: float
    is_call: bool
    d: int | None
    size: float
    prem: float
    trades: list[FlowTrade] = field(default_factory=list)


# ---------------- 聚类 ----------------
def ms_clusters(trades: Iterable[FlowTrade], span_ns: int, gap_ns: int) -> list[list[FlowTrade]]:
    """按时间切簇：总跨度 ≤ Threshold1 且相邻间隔 ≤ Threshold2。"""
    out: list[list[FlowTrade]] = []
    for t in sorted(trades, key=lambda x: (x.ts_ns, x.uid)):
        c = out[-1] if out else None
        if c is not None and t.ts_ns - c[0].ts_ns <= span_ns and t.ts_ns - c[-1].ts_ns <= gap_ns:
            c.append(t)
        else:
            out.append([t])
    return out


def merge_legs(trades: Iterable[FlowTrade]) -> list[Leg]:
    legs: dict[tuple, Leg] = {}
    for t in trades:
        k = (t.contract, t.d_full)
        g = legs.get(k)
        if g is None:
            g = legs[k] = Leg(t.contract, t.expiry, t.strike, t.is_call, t.d_full, 0.0, 0.0)
        g.size += t.size
        g.prem += t.prem
        g.trades.append(t)
    return sorted(legs.values(), key=lambda x: (x.expiry, x.strike, not x.is_call))


def size_ratio(legs: list[Leg]) -> float:
    lo = min((x.size for x in legs), default=0.0)
    return max(x.size for x in legs) / lo if lo > 0 else float("inf")


def _eq(a: float, b: float) -> bool:
    return abs(a - b) < 1e-9


def _iron_condor(legs: list[Leg]) -> bool:
    """同到期 2P + 2C、等量、两翼同向、两个内侧同向且与翼相反（按行权价 P P C C；内侧同价为铁蝶，归入同类）。"""
    if len(legs) != 4 or len({x.expiry for x in legs}) != 1 or not all(_eq(x.size, legs[0].size) for x in legs):
        return False
    p = sorted((x for x in legs if not x.is_call), key=lambda x: x.strike)
    c = sorted((x for x in legs if x.is_call), key=lambda x: x.strike)
    if len(p) != 2 or len(c) != 2 or p[0].strike >= p[1].strike or c[0].strike >= c[1].strike or p[1].strike > c[0].strike:
        return False
    wing, body = p[0].d, p[1].d
    return bool(wing) and bool(body) and wing == -body and c[0].d == body and c[1].d == wing


def classify_strategy(legs: list[Leg]) -> str | None:
    """纯期权簇分类树；不符合任何一种 → None。方向不明的腿（d = 0 / None）不参与猜测。"""
    if not legs or any(not x.d for x in legs):
        return None
    n, one_exp = len(legs), len({x.expiry for x in legs}) == 1
    if n == 4:
        return "IRON_CONDOR" if _iron_condor(legs) else None
    if n == 3:
        a, b, c = sorted(legs, key=lambda x: x.strike)
        if (one_exp and len({x.is_call for x in legs}) == 1 and a.strike < b.strike < c.strike and _eq(a.size, c.size)
                and _eq(b.size, 2 * a.size) and a.d == c.d == -b.d):
            return "BUTTERFLY"
        return None
    if n != 2:
        return None
    a, b = legs
    same_k, opposite = _eq(a.strike, b.strike), a.d == -b.d
    if a.is_call == b.is_call:
        if not opposite:
            return None
        if one_exp:
            return None if same_k else "VERTICAL_SPREAD" if _eq(a.size, b.size) else "RATIO_SPREAD"
        return "CALENDAR_ROLL" if same_k else "DIAGONAL_ROLL"
    if not one_exp:
        return None
    if opposite:
        return "SYNTHETIC" if same_k else "RISK_REVERSAL"
    return "STRADDLE" if same_k else "STRANGLE"


def peck(legs: list[Leg]) -> tuple[list[tuple[str, list[Leg]]], list[Leg]]:
    """Step 2-2：Iron Condor → Vertical → Straddle / Strangle / Combo，只配等量腿。返回 (订单, 剩余腿)。"""
    left, out = list(legs), []
    if len(left) > PECK_MAX_LEGS:
        return out, left

    def take(n: int, ok: Callable[[str | None], bool]) -> None:
        groups: dict[tuple, list[Leg]] = defaultdict(list)
        for x in left:
            groups[(x.expiry, round(x.size, 6))].append(x)
        for g in groups.values():
            found = True
            while found and len(g) >= n:
                found = False
                if n == 4:  # 先配 2P、再配 2C，避免对整组做 C(n,4)
                    puts = [q for q in combinations([x for x in g if not x.is_call], 2)]
                    calls = [q for q in combinations([x for x in g if x.is_call], 2)]
                    cands = ((*p, *c) for p in puts for c in calls)
                else:
                    cands = sorted(combinations(g, n), key=lambda q: abs(q[0].strike - q[1].strike))
                for cb in cands:
                    s = classify_strategy(list(cb))
                    if ok(s):
                        out.append((s, list(cb)))
                        ids = {id(x) for x in cb}
                        g[:] = [x for x in g if id(x) not in ids]
                        left[:] = [x for x in left if id(x) not in ids]
                        found = True
                        break
    take(4, lambda s: s == "IRON_CONDOR")
    take(2, lambda s: s == "VERTICAL_SPREAD")
    take(2, lambda s: s in ("STRADDLE", "STRANGLE"))
    take(2, lambda s: s in ("RISK_REVERSAL", "SYNTHETIC"))
    return out, left


OTHER = "MULTI_LEG_OTHER"
UNPAIRED = "UNPAIRED_LEG"


def resolve(trades: list[FlowTrade]) -> tuple[list[tuple[str, list[Leg]]], list[FlowTrade]]:
    """一个 Step 1（或 Step 3）簇 → (订单, 未配对残腿)。"""
    def whole(ts: list[FlowTrade], legs: list[Leg]):
        if any(t.stock_leg or t.cond in STOCK_CONDS for t in ts):
            return [("STOCK_CONTINGENT", legs)], []
        if len(legs) == 1:
            return [], ts
        return [(classify_strategy(legs) or OTHER, legs)], []

    legs = merge_legs(trades)
    if len(legs) < 4 or size_ratio(legs) <= RATIO_MAX or any(t.stock_leg or t.cond in STOCK_CONDS for t in trades):
        return whole(trades, legs)
    orders, resid = [], []
    for sub in ms_clusters(trades, *STEP21):
        sl = merge_legs(sub)
        if len(sl) < 4 or size_ratio(sl) <= RATIO_MAX:
            o, r = whole(sub, sl)
        else:
            o, left = peck(sl)
            r = [t for x in left for t in x.trades]
        orders += o
        resid += r
    return orders, resid


def exec_type(trades: list[FlowTrade]) -> tuple[str | None, int, int | None, str | None]:
    """单腿父簇 → (类型, N_fills, E_cnt | None, 降级说明 | None)。"""
    n = sum(max(1, t.fills) for t in trades)
    q = sum(t.size for t in trades)
    prem = sum(t.prem for t in trades)
    conds = {t.cond for t in trades}
    ex = {t.exch for t in trades}
    ecnt = None if None in ex else len(ex)
    if conds & SWEEP_CONDS or (ecnt is not None and ecnt >= 2 and n >= 2 and prem >= PREM_MIN):
        return "ISO_SWEEP", n, ecnt, None
    if any(t.sweep_flag for t in trades):
        return "ISO_SWEEP", n, ecnt, "上游扫单标记；无条件码与交易所，跨所数未知"
    if conds & BLOCK_CONDS or (n == 1 and q >= BLOCK_Q and prem >= BLOCK_PREM):
        return "BLOCK", n, ecnt, None
    if n >= 2 and prem >= PREM_MIN:
        if ecnt == 1:
            return "SPLIT", n, ecnt, None
        return "MULTI_FILL", n, ecnt, "交易所未知，无法区分扫单与单所拆单"
    return None, n, ecnt, None


# ---------------- 开平仓概率 ----------------
def minute_of_day(ts_ns: int) -> float:
    t = datetime.fromtimestamp(ts_ns / 1e9, ET)
    return (t.hour - 9) * 60 + t.minute - 30 + t.second / 60


def infer_open_close_probability(q_trade, oi_t1, prior_vol, abs_delta, dte, min_of_day, side_dir, iv_pop_bps) -> dict | None:
    """规格 2.2 §3.3 原文 Python + 防护。OI 或此前成交量缺失 → None（不给概率）；Δ / IV 跳变缺失 → 该项记 0 并列入 missing。"""
    def num(x):
        try:
            v = float(x)
        except (TypeError, ValueError):
            return None
        return v if np.isfinite(v) else None

    q, oi, pv = num(q_trade), num(oi_t1), num(prior_vol)
    if q is None or q <= 0 or oi is None or oi < 0 or pv is None or pv < 0:
        return None
    ad, iv = num(abs_delta), num(iv_pop_bps)
    missing = [k for k, v in (("delta", ad), ("iv_pop", iv)) if v is None]
    max_oi = oi + pv
    excess = max(0.0, q - max_oi)
    if excess > 0:
        g = excess / q
        p_open = g * 1.0 + (1.0 - g) * 0.75
        prefix, missing = "GUARANTEED_", []
    else:
        prefix = "EST_"
        phi_voi = 0.20 * np.tanh(((pv + q) / (oi + 50.0)) - 1.0)
        phi_mny = 0.0 if ad is None else 0.12 if abs(ad) < 0.40 else (-0.20 if abs(ad) > 0.75 else 0.0)
        phi_dte = 0.08 if dte >= 7 else (-0.12 if 1 <= dte <= 2 else (0.15 if (dte == 0 and min_of_day < 120) else 0.0))
        phi_tod = -0.35 if (dte == 0 and min_of_day >= 330) else (-0.10 if (min_of_day <= 30 or min_of_day >= 360) else 0.05)
        phi_iv = 0.10 if (iv is not None and side_dir and side_dir * iv > 20.0) else 0.0
        p_open = float(np.clip(0.50 + phi_voi + phi_mny + phi_dte + phi_tod + phi_iv, 0.05, 0.98))
    if not side_dir:  # 方向不明：概率仍成立，但不能说是买还是卖
        label, likely = ("GUARANTEED_OPEN", None) if excess > 0 else ("MIXED_UNCERTAIN", None)
    elif p_open >= 0.65:
        likely = "BTO" if side_dir > 0 else "STO"
        label = prefix + likely
    elif p_open <= 0.35:
        likely = "BTC" if side_dir > 0 else "STC"
        label = prefix + likely
    else:
        label, likely = "MIXED_UNCERTAIN", None
    return {"p_open": float(p_open), "eta": float(2.0 * p_open - 1.0), "label": label,
            "likely": f"{likely}_LIKELY" if likely else "MIXED_UNCERTAIN", "guaranteed_open": float(excess), "missing": missing}


# ---------------- 卡片 ----------------
def _first(ts: list[FlowTrade], k: str):
    return next((getattr(t, k) for t in ts if getattr(t, k) is not None), None)


def leg_view(leg: Leg, delta_of=None) -> dict:
    ts = sorted(leg.trades, key=lambda t: t.ts_ns)
    t0 = ts[0]
    delta = _first(ts, "delta")
    if delta is None and delta_of is not None:
        delta = delta_of(t0)
    oi = _first(ts, "oi_t1")
    pvs = [t.prior_vol for t in ts if t.prior_vol is not None]
    prior = min(pvs) if pvs else None
    day = datetime.fromtimestamp(t0.ts_ns / 1e9, ET).date()
    oc = infer_open_close_probability(leg.size, oi, prior, None if delta is None else abs(delta), (leg.expiry - day).days,
                                      minute_of_day(t0.ts_ns), leg.d or 0, _first(ts, "iv_pop_bps"))
    return {"contract": leg.contract, "expiry": leg.expiry.isoformat(), "strike": leg.strike, "right": "C" if leg.is_call else "P",
            "d": leg.d, "size": leg.size, "price": leg.prem / (leg.size * M) if leg.size else None, "prem": leg.prem,
            "fills": sum(max(1, t.fills) for t in ts), "delta": delta, "iv": _first(ts, "iv"), "oi": oi, "prior_vol": prior,
            "vol_oi": (prior + leg.size) / oi if oi and prior is not None else None, "open_close": oc}


def build_card(kind: str, typ: str, legs: list[Leg], *, fills: int, ecnt: int | None, note: str | None = None, delta_of=None) -> dict:
    ts = sorted((t for x in legs for t in x.trades), key=lambda t: (t.ts_ns, t.uid))
    lv = [leg_view(x, delta_of) for x in legs]
    known = all(x["d"] for x in lv)
    net_prem = sum(x["d"] * x["prem"] for x in lv) if known else None
    net_delta = bias = None
    if typ != "STOCK_CONTINGENT" and known and all(x["delta"] is not None for x in lv):  # 捆绑正股：正股腿不可见，净 Δ 无从得知
        parts = [x["d"] * x["delta"] * x["size"] * M for x in lv]
        net_delta = float(sum(parts))
        gross = sum(abs(v) for v in parts)
        bias = "NEUTRAL" if gross <= 0 or abs(net_delta) < NEUTRAL_RATIO * gross else "BULLISH" if net_delta > 0 else "BEARISH"
    ocs = [(x["open_close"], x["size"]) for x in lv]
    oc = None
    if all(o for o, _ in ocs):
        if len(ocs) == 1:
            oc = ocs[0][0]
        else:  # 父行概率 = 各腿按张数加权；各腿开平不一致时不给统一标签
            w = sum(s for _, s in ocs)
            p = sum(o["p_open"] * s for o, s in ocs) / w
            lbs = {o["label"] for o, _ in ocs}
            side = {"BTO": "OPEN", "STO": "OPEN", "BTC": "CLOSE", "STC": "CLOSE"}
            act = {side.get(x.rsplit("_", 1)[-1]) for x in lbs}
            lab = lbs.pop() if len(lbs) == 1 else next(iter(act)) if len(act) == 1 and None not in act else "MIXED_UNCERTAIN"
            oc = {"p_open": p, "eta": 2 * p - 1, "label": lab, "likely": lab, "guaranteed_open": sum(o["guaranteed_open"] for o, _ in ocs),
                  "missing": sorted({m for o, _ in ocs for m in o["missing"]})}
    oi = [x["oi"] for x in lv]
    vol = [None if x["prior_vol"] is None else x["prior_vol"] + x["size"] for x in lv]
    return {"id": f"{ts[0].root}:{ts[0].uid}", "ts": ts[0].ts_ns // MS, "ticker": ts[0].root, "kind": kind, "type": typ,
            "fills": fills, "exch_cnt": ecnt, "size": sum(x["size"] for x in lv), "prem": sum(x["prem"] for x in lv),
            "net_prem": net_prem, "net_delta": net_delta, "bias": bias,
            "vol_oi": sum(vol) / sum(oi) if None not in vol and None not in oi and sum(oi) > 0 else None,
            "open_close": oc, "note": note, "legs": lv}


class UoaEngine:
    """单标的流式引擎（单线程使用）：add() 收成交，step(水位) 关闭窗口并产出卡片增量。"""

    def __init__(self, *, min_prem: float = PREM_MIN, delta_of=None):
        self.min_prem, self.delta_of = min_prem, delta_of
        self.cards: dict[str, dict] = {}
        self.counts: Counter = Counter()      # 全部父簇（含低于展示门槛的）
        self._single: dict[str, FlowTrade] = {}
        self._multi: dict[str, FlowTrade] = {}
        self._resid: dict[str, FlowTrade] = {}
        self._src: dict[str, list[FlowTrade]] = {}
        self._owner: dict[str, str] = {}
        self._removed: list[str] = []
        self._new: dict[str, dict] = {}

    def _drop(self, cid: str) -> list[FlowTrade]:
        c = self.cards.pop(cid, None)
        src = self._src.pop(cid, [])
        for t in src:
            self._owner.pop(t.uid, None)
        if c is not None:
            self.counts[c["type"]] -= 1
            if self._new.pop(cid, None) is None:
                self._removed.append(cid)
        return src

    def add(self, t: FlowTrade) -> None:
        cid = self._owner.get(t.uid)
        if cid is not None:  # 上游修订已展示的成交：撤回原卡片，其余成交退回重新聚类
            for o in self._drop(cid):
                if o.uid != t.uid:
                    (self._multi if o.multi else self._single)[o.uid] = o
                    self._resid.pop(o.uid, None)
        for d in (self._single, self._multi, self._resid):
            d.pop(t.uid, None)
        (self._multi if t.multi else self._single)[t.uid] = t

    def add_card(self, card: dict) -> None:
        """上游已重构好的组合单（没有子腿成交）直接入列。"""
        if card["id"] in self.cards:
            self._drop(card["id"])
        self._put(card, [])

    def _put(self, card: dict, src: list[FlowTrade]) -> None:
        self.counts[card["type"]] += 1
        if card["prem"] < self.min_prem:
            return
        cid = card["id"]
        self.cards[cid] = self._new[cid] = card
        self._src[cid] = src
        for t in src:
            self._owner[t.uid] = cid

    def _emit_multi(self, typ: str, legs: list[Leg], note: str | None = None) -> None:
        ts = [t for x in legs for t in x.trades]
        ex = {t.exch for t in ts}
        self._put(build_card("multi", typ, legs, fills=sum(max(1, t.fills) for t in ts), ecnt=None if None in ex else len(ex),
                             note=note, delta_of=self.delta_of), ts)

    def step(self, wm_ns: int) -> tuple[list[dict], list[str]]:
        """水位 wm 之前不会再有新成交：关闭已完整的窗口。返回 (新增 / 更新的卡片, 撤回的卡片 id)。"""
        self._close_multi(wm_ns)
        self._close_single(wm_ns)
        return self.take()

    def take(self) -> tuple[list[dict], list[str]]:
        out = (list(self._new.values()), self._removed)
        self._new, self._removed = {}, []
        return out

    @staticmethod
    def _by_key(trades: Iterable[FlowTrade]) -> dict[tuple, list[FlowTrade]]:
        g: dict[tuple, list[FlowTrade]] = defaultdict(list)
        for t in trades:
            g[(t.root, t.exch, t.cond)].append(t)  # 同标的、同交易所、同条件码
        return g

    def _close_multi(self, wm: int) -> None:
        if not self._multi:
            return
        for g in self._by_key(self._multi.values()).values():
            for cl in ms_clusters(g, *STEP1):
                if min(cl[-1].ts_ns + STEP1[1], cl[0].ts_ns + STEP1[0]) >= wm:
                    break
                for t in cl:
                    self._multi.pop(t.uid, None)
                orders, resid = resolve(cl)
                for typ, legs in orders:
                    self._emit_multi(typ, legs)
                for t in resid:
                    self._resid[t.uid] = t
                for leg in merge_legs(resid):
                    self._emit_multi(UNPAIRED, [leg], "多腿子单，5 秒内回补配对")

    def step3(self, wm_ns: int) -> tuple[list[dict], list[str]]:
        """Step 3：残腿宽窗（5 s / 3 s）回补；配上的撤回原孤腿卡片，换成组合卡片。"""
        for g in self._by_key(self._resid.values()).values():
            for cl in ms_clusters(g, *STEP3):
                if min(cl[-1].ts_ns + STEP3[1], cl[0].ts_ns + STEP3[0]) >= wm_ns:
                    break
                for t in cl:
                    self._resid.pop(t.uid, None)
                legs = merge_legs(cl)
                if len(legs) < 2:
                    for cid in {self._owner.get(t.uid) for t in cl} - {None}:
                        self.cards[cid] = self._new[cid] = {**self.cards[cid], "note": "多腿子单，未找到配对腿"}
                    continue
                if len(legs) < 4 or size_ratio(legs) <= RATIO_MAX:
                    orders = [(classify_strategy(legs) or OTHER, legs)]
                else:
                    orders, _ = peck(legs)
                for typ, ol in orders:
                    for cid in {self._owner.get(t.uid) for x in ol for t in x.trades} - {None}:
                        self._drop(cid)
                    self._emit_multi(typ, ol, "残腿 5 秒宽窗回补")
        return self.take()

    def _close_single(self, wm: int) -> None:
        groups: dict[tuple, list[FlowTrade]] = defaultdict(list)
        for t in self._single.values():
            groups[(t.contract, t.d_full)].append(t)
        for g in groups.values():
            for cl in ms_clusters(g, WIN_NS, WIN_NS):
                if cl[0].ts_ns + WIN_NS >= wm:
                    break
                for t in cl:
                    del self._single[t.uid]
                typ, n, ecnt, note = exec_type(cl)
                if typ is None:
                    continue
                if sum(t.prem for t in cl) < self.min_prem:  # 低于展示门槛只计数，不算 Δ
                    self.counts[typ] += 1
                    continue
                self._put(build_card("single", typ, merge_legs(cl), fills=n, ecnt=ecnt, note=note, delta_of=self.delta_of), cl)

    def flush(self) -> tuple[list[dict], list[str]]:
        """收盘 / 回放结束：关闭所有窗口。"""
        a, r1 = self.step(2 ** 62)
        b, r2 = self.step3(2 ** 62)
        new = {c["id"]: c for c in a}
        for cid in r2:
            new.pop(cid, None)
        new.update({c["id"]: c for c in b})
        return list(new.values()), r1 + r2


# ---------------- 夜航社聚合单适配 ----------------
CAPS = {"exchange": False, "condition": False, "legs": False, "iv_pop": False, "sweep_flag": True, "oi": True}
NOTES = [
    "无 OPRA 条件码与子腿成交：当前推送只含单腿聚合单，多腿重构（SEC DERA 三阶段）没有可用输入，多腿卡片暂时为空",
    "无交易所字段：扫单取上游扫单标记，跨所数未知；同一合约多笔成交无法区分扫单与单所拆单，标为「多笔成交」",
    "无独立报价流：开仓概率中的「500 ms 报价 IV 跳变」一项按 0 计",
    "开仓概率为规格给出的工程近似评分，不是交易所申报的开平仓标记",
]


def quote_iv_pop_bps(row: dict) -> float | None:
    """仅接受明确单位的 500 ms 报价变动；成交 IV 区间不代表报价跳变。"""
    for key, scale in (("iv_pop_bps", 1), ("iv_pop_points", 100), ("iv_pop_fraction", 10_000)):
        if row.get(key) is not None:
            try:
                value = float(row[key]) * scale
                return round(value, 10) if np.isfinite(value) else None
            except (TypeError, ValueError):
                return None
    return None


def trade_from_row(p, side: int | None, row: dict) -> FlowTrade:
    """(Print, 2.1 的 d_full, 夜航社原始行) → FlowTrade。session_volume 含本行张数，减去即为此前累计。"""
    def num(k):
        try:
            return float(row[k])
        except (KeyError, TypeError, ValueError):
            return None
    vol = num("session_volume")
    return FlowTrade(
        uid=p.uid, root=p.ticker, contract=p.contract, expiry=p.expiry, strike=p.strike, is_call=p.is_call, price=p.price, size=p.size,
        ts_ns=int(round(p.ts.timestamp() * 1e6)) * 1000, d_full=side, iv=p.iv, iv_pop_bps=quote_iv_pop_bps(row), oi_t1=num("open_interest"),
        prior_vol=None if vol is None else max(0.0, vol - p.size), fills=max(1, int(num("print_count") or 1)),
        sweep_flag=bool(row.get("has_sweep")), stock_leg=p.stock_leg, spot=p.spot)


_UP = {"IRON_CONDOR": "IRON_CONDOR", "BUTTERFLY": "BUTTERFLY", "VERTICAL": "VERTICAL_SPREAD", "RATIO": "RATIO_SPREAD",
       "CALENDAR": "CALENDAR_ROLL", "DIAGONAL": "DIAGONAL_ROLL", "STRADDLE": "STRADDLE", "STRANGLE": "STRANGLE",
       "RISK_REVERSAL": "RISK_REVERSAL", "SYNTHETIC": "SYNTHETIC"}


def upstream_strategy_card(row: dict) -> dict | None:
    """上游已重构的组合单（kind ≠ order 或 leg_count > 1）→ 父卡片；没有子腿明细就不列子腿，也不推方向。"""
    if row.get("kind") in (None, "order") and int(row.get("leg_count") or 0) <= 1:
        return None
    try:
        tk = str(row["ticker"]).upper()
        ts = datetime.fromisoformat(str(row["occurred_at"]).replace("Z", "+00:00"))
        s = str(row.get("strategy") or "").upper().replace(" ", "_").replace("-", "_")
        typ = "STOCK_CONTINGENT" if row.get("contains_stock_leg") else next((v for k, v in _UP.items() if k in s), OTHER)
        net = row.get("net_premium_usd")
        dc = str(row.get("debit_credit") or "").lower()
        if net is not None and dc in ("debit", "credit"):
            net = abs(float(net)) * (1 if dc == "debit" else -1)
        else:
            net = None
        return {"id": f"{tk}:{row['aggregate_id']}", "ts": int(ts.timestamp() * 1000), "ticker": "SPX" if tk == "SPXW" else tk,
                "kind": "multi", "type": typ, "fills": int(row.get("print_count") or 1), "exch_cnt": None,
                "size": float(row.get("contracts") or 0), "prem": abs(float(row.get("premium_usd") or 0)), "net_prem": net,
                "net_delta": None, "bias": None, "vol_oi": None, "open_close": None, "note": "上游重构的组合单，未提供子腿明细", "legs": []}
    except (KeyError, TypeError, ValueError):
        return None
