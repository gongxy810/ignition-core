"""期权逐笔 → STRIKE LADDER 与 FEED（纯函数，后台线程调用）。

口径（docs/specs/module2-orderflow.md）：
- 方向：规格 2.1 §3 四级分类器 classify_option_tick 的 d_full（+1 主动买 / −1 主动卖 / 0 不明）；
  报价缺失（无 NBBO）时方向记 None，前端显示「—」。
- 权利金：price × size × 100（M = 100）。
- Delta：与 HIRO 同一口径（链 Δ 优先，其次 BSM，用成交行自带 IV / 标的价），算不出为 None。
- 大单：单笔权利金 ≥ big_usd（默认 $50K），只做计数展示，不是规格信号。
"""
from __future__ import annotations

from datetime import datetime

from app.engine.clock import tau_years
from app.engine.greeks import greeks
from app.engine.orderflow import Print, classify_option_tick
from app.timeutil import ET

M = 100.0
BIG_USD = 50_000.0


def _side(p: Print, last_diff: float | None) -> tuple[int | None, str]:
    if p.bid is None or p.ask is None:
        return None, "NO_QUOTE"
    _, d_full, tag = classify_option_tick(p.price, p.bid, p.ask, p.bid_sz or 0.0, p.ask_sz or 0.0, last_diff)
    return int(d_full), tag


def _delta(p: Print, spot: float | None, r: float, q: float, delta_lookup=None) -> float | None:
    if delta_lookup is not None:
        d = delta_lookup(p.ticker, p.expiry, p.is_call, p.strike)
        if d is not None:
            return float(d)
    s = p.spot or spot
    if p.iv and p.iv > 0 and s and s > 0:
        try:
            return float(greeks(s, p.strike, tau_years(p.expiry, p.ts), p.iv, p.is_call, r, q)["delta"])
        except Exception:  # noqa: BLE001
            return None
    return None


def new_bucket(k: float) -> dict:
    return {"strike": k, "call_prem": 0.0, "call_vol": 0.0, "put_prem": 0.0, "put_vol": 0.0, "call_big": 0, "put_big": 0}


def add_print(agg: dict[float, dict], p: Print, big_usd: float = BIG_USD, sign: int = 1) -> None:
    """sign=-1：撤销一笔（aggregate_id 修订时先减旧行）。"""
    b = agg.get(p.strike)
    if b is None:
        b = agg[p.strike] = new_bucket(p.strike)
    prem = p.price * p.size * M
    k = "call" if p.is_call else "put"
    b[f"{k}_prem"] += sign * prem
    b[f"{k}_vol"] += sign * p.size
    if prem >= big_usd:
        b[f"{k}_big"] += sign


def pick_rows(agg: dict[float, dict], spot: float | None, rows: int) -> dict:
    """现价上下各 `rows` 档；无现价时取成交额最大的 2×rows 档。"""
    strikes = sorted(agg)
    if not strikes:
        return {"rows": [], "atm": None, "totals": _totals([])}
    if spot:
        below = [k for k in strikes if k <= spot][-rows:]
        above = [k for k in strikes if k > spot][:rows]
        pick = below + above
        atm = min(strikes, key=lambda k: abs(k - spot))
    else:
        pick = sorted(sorted(strikes, key=lambda k: -(agg[k]["call_prem"] + agg[k]["put_prem"]))[:2 * rows])
        atm = None
    return {"rows": [dict(agg[k]) for k in sorted(pick, reverse=True)], "atm": atm, "totals": _totals(list(agg.values()))}


def ladder(prints: list[Print], spot: float | None, *, since: datetime | None = None, rows: int = 10,
           big_usd: float = BIG_USD) -> dict:
    """按行权价分桶：call/put 权利金、张数、大单笔数。since=None → 当日全部（DAY），否则 ts ≥ since（REALTIME）。"""
    agg: dict[float, dict] = {}
    for p in prints:
        if since is not None and p.ts < since:
            continue
        add_print(agg, p, big_usd)
    return pick_rows(agg, spot, rows)


def _totals(rows: list[dict]) -> dict:
    return {k: sum(r[k] for r in rows) for k in ("call_prem", "call_vol", "put_prem", "put_vol")}


def side_step(last: dict, p: Print) -> tuple[int | None, str]:
    """四级分类器按时间顺序维护每个合约的上一异价（last 为可变状态）。"""
    prev = last.get(p.contract)
    last_diff = None if prev is None else (prev[0] if prev[0] != p.price else prev[1])
    if prev is None or prev[0] != p.price:
        last[p.contract] = (p.price, prev[0] if prev else None)
    return _side(p, last_diff)


def feed_row(p: Print, side: int | None, tag: str, *, spot_at=None, r: float = 0.0, q: float = 0.0,
             delta_lookup=None) -> dict:
    prem = p.price * p.size * M
    spot = p.spot or (spot_at(p.ticker, p.ts) if spot_at else None)
    return {
        "ts": p.ts.timestamp(), "time": p.ts.astimezone(ET).strftime("%H:%M:%S"), "uid": p.uid,
        "expiry": p.expiry.isoformat(), "strike": p.strike, "right": "C" if p.is_call else "P",
        "price": p.price, "size": p.size, "prem": prem, "bid": p.bid, "ask": p.ask, "spot": spot,
        "side": side, "exec_tag": tag, "multi_leg": p.multi_leg, "big": prem >= BIG_USD,
        "delta": _delta(p, spot, r, q, delta_lookup), "iv": p.iv,
    }


def feed(prints: list[Print], *, spot_at=None, r: float = 0.0, q: float = 0.0, min_usd: float = 0.0,
         limit: int = 100, delta_lookup=None) -> list[dict]:
    """最近 `limit` 笔（新 → 旧），只含单笔权利金 ≥ min_usd 的成交。方向用四级分类器（按时间顺序维护上一异价）。"""
    last: dict = {}
    keep: list[tuple[Print, int | None, str]] = []
    for p in sorted(prints, key=lambda x: x.ts):
        side, tag = side_step(last, p)
        if p.price * p.size * M >= min_usd:
            keep.append((p, side, tag))
    keep = keep[-limit:][::-1]
    return [feed_row(p, sd, tg, spot_at=spot_at, r=r, q=q, delta_lookup=delta_lookup) for p, sd, tg in keep]
