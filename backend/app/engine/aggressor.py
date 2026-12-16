"""规格 2.1：逐笔买卖主动方向推断引擎（纯函数 + 有界内存状态；不做任何 I/O）。

原文：docs/specs/source/options-signal-spec.md 规格 2.1 §2（清洗）、§3（四级分类与双轨输出）。
四级分类公式只有一份：app.engine.orderflow.classify_option_tick（原文逐行移植，HIRO / Market Tide 也用它）；
本模块在它前面补齐 §2 的三项清洗，在它外面补齐边界防护（None / NaN / 负挂单量 / ISO 放行）：

  规则 1  NbboRing.asof：匹配 τ_q ≤ τ_k − δ_guard 的最新有效报价（整数微秒；转发流 δ_guard = 500 µs）。
  规则 2  锁盘 / 穿盘报价（A ≤ B）不进环形队列；P ∉ [B−(A−B), A+(A−B)] 的非 ISO 成交剔除，ISO（条件码 S）放行。
  规则 3  merge_shards：同一合约、报价时间戳、交易所、成交价、条件码的分片合并张数后再分类。

两种输入：
  AggressorEngine.process(quotes, trades)  独立 NBBO 流 + OPRA 逐笔（微批）。
  tape_row / stats_view                    夜航社聚合单：报价内嵌在成交行里，没有报价时间戳、挂单量、交易所、条件码，
                                           规则 1 / 3 与 Microprice 无从执行，按 FEED_CAPS 如实标注，不推测。
"""
from __future__ import annotations

import math
from bisect import bisect_right, insort
from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import Iterable

import numpy as np

from app.engine.orderflow import Print, classify_option_tick

M = 100.0
GUARD_US = 500            # 转发流保护偏置 δ_guard
RING_MAX = 4096           # 每合约报价环形队列长度
CONTRACTS_MAX = 20_000    # 引擎最多保留的合约状态数（超出淘汰最久未用）
PRICE_EPS = 1e-6
ISO_CONDS = frozenset({"S"})                      # 条件码表：S = ISOI（跨市场扫单）
COMPLEX_BOOK_CONDS = frozenset({"f", "g"})        # §5：复杂订单簿单腿打印

# 分类标签 → 保守符号 d_strict（标签与 d_strict 一一对应；d_full 在中点 / 零买盘分支另算）
STRICT_OF = {
    "AT_ASK_ZERO_BID": 1, "ABOVE_ASK": 1, "AT_NEAR_ASK": 1, "INSIDE_BUY": 1,
    "BELOW_BID": -1, "AT_NEAR_BID": -1, "INSIDE_SELL": -1,
    "SUB_ASK_ZERO_BID": 0, "MID_MICRO_SELL": 0, "MID_MICRO_BUY": 0, "MID_TICK_UP": 0, "MID_TICK_DOWN": 0,
    "MID_UNCLASSIFIED": 0,
}
REJECT_TAGS = frozenset({"NO_QUOTE", "INVALID_QUOTE", "OUTLIER", "BAD_TRADE"})  # 清洗剔除：无方向
MULTI_LEG = "MULTI_LEG"   # 组合单的子腿：2.2 多腿重构之前不给单腿方向


def _num(x) -> float | None:
    """有限实数 → float，否则 None。"""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


@dataclass(frozen=True, slots=True)
class Quote:
    ts_us: int
    bid: float
    ask: float
    bid_sz: float | None = None
    ask_sz: float | None = None


@dataclass(frozen=True, slots=True)
class Trade:
    contract: str
    ts_us: int
    price: float
    size: float
    exch: str | None = None
    cond: str | None = None


@dataclass(frozen=True, slots=True)
class Classified:
    trade: Trade              # 分片合并后的成交（size 为合计，ts 为最早一片）
    quote: Quote | None
    d_strict: int | None      # 剔除的成交为 None（不是 0：0 表示「中点，保守口径不计」）
    d_full: int | None
    exec_tag: str
    shards: int = 1
    complex_leg: bool = False  # 条件码 f / g：单腿方向不可单独采信（§5）


def valid_quote(bid, ask) -> bool:
    b, a = _num(bid), _num(ask)
    return b is not None and a is not None and b >= 0.0 and a > 0.0 and a > b


class NbboRing:
    """单合约 NBBO 环形队列：按报价时间有序，乱序到达会插回正确位置；锁盘 / 穿盘 / 坏报价直接剔除。"""

    __slots__ = ("_q", "maxlen", "rejected")

    def __init__(self, maxlen: int = RING_MAX):
        self._q: list[Quote] = []
        self.maxlen = max(1, int(maxlen))
        self.rejected = 0

    def __len__(self) -> int:
        return len(self._q)

    def push(self, q: Quote) -> bool:
        if not valid_quote(q.bid, q.ask):
            self.rejected += 1
            return False
        if self._q and q.ts_us < self._q[-1].ts_us:
            insort(self._q, q, key=lambda x: x.ts_us)
        else:
            self._q.append(q)
        if len(self._q) > self.maxlen + self.maxlen // 4 + 1:  # 摊销裁剪，等价于环形覆盖
            del self._q[:len(self._q) - self.maxlen]
        return True

    def asof(self, ts_us: int, guard_us: int = GUARD_US) -> Quote | None:
        """τ_q ≤ τ_k − δ_guard 的最新有效报价；没有则 None（绝不向前看）。"""
        i = bisect_right(self._q, int(ts_us) - int(guard_us), key=lambda x: x.ts_us)
        return self._q[i - 1] if i else None


def merge_shards(items: Iterable[tuple[Trade, Quote | None]]) -> list[tuple[Trade, Quote | None, int]]:
    """规则 3：键 = (合约, 报价时间戳, 交易所, 成交价, 条件码)。没有匹配报价的成交没有报价时间戳，不合并。"""
    out: list[tuple[Trade, Quote | None, int]] = []
    pos: dict[tuple, int] = {}
    for tr, q in items:
        if q is not None:
            key = (tr.contract, q.ts_us, tr.exch, round(tr.price, 6), tr.cond)
            i = pos.get(key)
            if i is not None:
                t0, q0, n = out[i]
                out[i] = (replace(t0, size=t0.size + tr.size, ts_us=min(t0.ts_us, tr.ts_us)), q0, n + 1)
                continue
            pos[key] = len(out)
        out.append((tr, q, 1))
    return out


def classify(price, bid, ask, bid_sz=None, ask_sz=None, last_diff_price=None, *, iso: bool = False,
             ) -> tuple[int | None, int | None, str]:
    """classify_option_tick + 边界防护 → (d_strict, d_full, exec_tag)；被清洗剔除的成交两轨均为 None。"""
    p, b, a = _num(price), _num(bid), _num(ask)
    if p is None or p <= 0.0:
        return None, None, "BAD_TRADE"
    if b is None or a is None:
        return None, None, "NO_QUOTE"
    if not valid_quote(b, a):
        return None, None, "INVALID_QUOTE"
    bs, as_ = _num(bid_sz), _num(ask_sz)
    if bs is None or as_ is None or bs < 0 or as_ < 0:  # 挂单量不全 → 失衡度无定义，走 Tick Test
        bs = as_ = 0.0
    strict, full, tag = classify_option_tick(p, b, a, bs, as_, _num(last_diff_price))
    if tag == "OUTLIER":
        if not iso:
            return None, None, tag
        return (1, 1, "ABOVE_ASK") if p > a else (-1, -1, "BELOW_BID")  # λ>1 / λ<0
    return strict, full, tag


class AggressorEngine:
    """独立 NBBO 流 + OPRA 逐笔的微批分类器。单线程使用；状态按合约有界。"""

    def __init__(self, *, guard_us: int = GUARD_US, ring_max: int = RING_MAX, contracts_max: int = CONTRACTS_MAX):
        self.guard_us, self.ring_max, self.contracts_max = guard_us, ring_max, contracts_max
        self._rings: OrderedDict[str, NbboRing] = OrderedDict()
        self._last: OrderedDict[str, tuple[float, float | None]] = OrderedDict()  # 合约 → (上一价, 上一异价)
        self.counts: dict[str, int] = {}

    def _trim(self, d: OrderedDict) -> None:
        while len(d) > self.contracts_max:
            d.popitem(last=False)

    def on_quote(self, contract: str, q: Quote) -> bool:
        ring = self._rings.get(contract)
        if ring is None:
            ring = self._rings[contract] = NbboRing(self.ring_max)
            self._trim(self._rings)
        else:
            self._rings.move_to_end(contract)
        return ring.push(q)

    def _last_diff(self, contract: str, price: float) -> float | None:
        prev = self._last.get(contract)
        if prev is None:
            return None
        return prev[0] if abs(prev[0] - price) > PRICE_EPS else prev[1]

    def _remember(self, contract: str, price: float) -> None:
        prev = self._last.get(contract)
        if prev is None or abs(prev[0] - price) > PRICE_EPS:
            self._last[contract] = (price, prev[0] if prev else None)
            self._trim(self._last)
        self._last.move_to_end(contract)

    def process(self, quotes: Iterable[tuple[str, Quote]], trades: Iterable[Trade]) -> list[Classified]:
        """一个微批：先入报价，再按成交时间顺序 as-of → 合并 → 清洗 → 分类。同一批内的分片才能合并。"""
        for c, q in quotes:
            self.on_quote(c, q)
        matched = []
        for tr in sorted(trades, key=lambda t: t.ts_us):
            ring = self._rings.get(tr.contract)
            matched.append((tr, ring.asof(tr.ts_us, self.guard_us) if ring else None))
        out = []
        for tr, q, n in merge_shards(matched):
            s, f, tag = classify(tr.price, q.bid if q else None, q.ask if q else None, q.bid_sz if q else None,
                                 q.ask_sz if q else None, self._last_diff(tr.contract, tr.price),
                                 iso=tr.cond in ISO_CONDS)
            if tag not in REJECT_TAGS:  # 被剔除的成交不参与后续 Tick Test
                self._remember(tr.contract, tr.price)
            self.counts[tag] = self.counts.get(tag, 0) + 1
            out.append(Classified(tr, q, s, f, tag, n, tr.cond in COMPLEX_BOOK_CONDS))
        return out

    def reset_day(self) -> None:
        self._rings.clear()
        self._last.clear()
        self.counts.clear()


# ---------------- 夜航社聚合单（报价内嵌）→ Time & Sales ----------------
FEED_CAPS = {"quote": "embedded", "quote_ts": False, "quote_size": False, "exchange": False, "condition": False}
FEED_NOTES = [
    "成交行内嵌 NBBO，无报价时间戳：500 µs 后向 As-Of 对齐未执行，沿用上游配对的报价",
    "无挂单量：中点成交跳过 Microprice 失衡，直接走 Tick Test",
    "无交易所与 OPRA 条件码：分片合并由上游按 ≤250 ms 聚合完成，ISO 与复杂订单簿（f/g）无法识别",
]


def stat_key(p: Print, side: int | None, tag: str) -> tuple[str, int | None]:
    """统计分桶键 (标签, d_full)；多腿子单单列，不混进单腿方向。"""
    return (MULTI_LEG, None) if p.multi_leg else (tag, None if tag in REJECT_TAGS else side)


def label_of(tag: str) -> str | None:
    """面板方向标签，按保守轨 d_strict：BUY / SELL / MID；被剔除或多腿 → None（显示「—」）。"""
    s = STRICT_OF.get(tag)
    return None if s is None else ("BUY" if s > 0 else "SELL" if s < 0 else "MID")


def tape_row(p: Print, side: int | None, tag: str, seq: int) -> dict:
    key, full = stat_key(p, side, tag)
    return {
        "uid": p.uid, "seq": seq, "ts": int(round(p.ts.timestamp() * 1000)), "contract": p.contract,
        "expiry": p.expiry.isoformat(), "strike": p.strike, "right": "C" if p.is_call else "P",
        "bid": p.bid, "ask": p.ask, "price": p.price, "size": p.size, "prem": p.price * p.size * M,
        "exch": None, "cond": None,
        "d_strict": STRICT_OF.get(key), "d_full": full, "exec_tag": tag, "label": label_of(key),
        "multi_leg": p.multi_leg, "stock_leg": p.stock_leg,
    }


def stats_view(st: dict[tuple[str, int | None], list[float]]) -> dict:
    """{(标签, d_full): [笔数, 张数, 权利金]} → 标签分布 + 两轨买卖分布。"""
    by_tag: dict[str, np.ndarray] = {}
    strict: dict[str, np.ndarray] = {k: np.zeros(3) for k in ("buy", "sell", "mid")}
    full: dict[str, np.ndarray] = {k: np.zeros(3) for k in ("buy", "sell", "none")}
    excluded = np.zeros(3)
    for (tag, f), v in st.items():
        a = np.asarray(v, dtype=float)
        if a[0] <= 0:
            continue
        by_tag[tag] = by_tag.get(tag, np.zeros(3)) + a
        s = STRICT_OF.get(tag)
        if s is None:
            excluded += a
            continue
        strict["buy" if s > 0 else "sell" if s < 0 else "mid"] += a
        full["buy" if (f or 0) > 0 else "sell" if (f or 0) < 0 else "none"] += a

    def d(a: np.ndarray) -> dict:
        return {"n": int(a[0]), "size": float(a[1]), "prem": float(a[2])}

    tot = sum(by_tag.values(), np.zeros(3))
    return {"total": d(tot), "strict": {k: d(v) for k, v in strict.items()}, "full": {k: d(v) for k, v in full.items()},
            "excluded": d(excluded), "by_tag": {k: d(v) for k, v in sorted(by_tag.items(), key=lambda x: -x[1][0])}}
