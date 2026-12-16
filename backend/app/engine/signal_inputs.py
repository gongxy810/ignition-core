"""Read-only adapters for module 5. Keep strike grids and exposure units intact."""
from datetime import datetime

import numpy as np

from app.engine.exposures import METRICS
from app.timeutil import ET


def number(x):
    if isinstance(x, dict):
        x = x.get("value")
    if isinstance(x, (int, float, np.number)) and not isinstance(x, bool) and np.isfinite(x):
        return float(x)
    return None


def vector(x):
    try:
        a = np.asarray(x, dtype=float)
    except (TypeError, ValueError):
        return None
    return a if a.ndim == 1 and a.size and np.isfinite(a).all() else None


def profile(data):
    if not isinstance(data, dict) or data.get("partial"):
        return {}
    k = vector(data.get("strike"))
    g = vector(data.get("gex_usd_1pct"))
    if k is None or g is None or len(k) != len(g) or min(k) <= 0:
        return {}
    out = {"strike": k.tolist(), "gex_usd_1pct": g.tolist()}
    for name in ("spex_usd", "gex_0dte_usd"):
        a = vector(data.get(name))
        if a is not None and len(a) == len(k):
            out[name] = a.tolist()
    return out


def exposure(frame, scope="all"):
    block = (frame.get("scopes") or {}).get(scope) or {}
    if block.get("status") != "ok":
        return {}
    data = block.get("data") or {}
    matrix = data.get("naive:oi")
    if matrix is None:
        matrix = data.get("orderflow")
    k = vector(block.get("strikes"))
    if matrix is None or k is None:
        return {}
    cols, totals = {"strike": k}, {}
    if not isinstance(matrix, (list, tuple, np.ndarray)) or np.ndim(matrix) != 2:
        return {}
    for key, row in zip(METRICS, matrix):
        values = vector(row)
        if values is not None and len(values) == len(k):
            cols[key] = values
            totals[key] = float(values.sum())
    return {"totals": totals, "by_strike": profile(cols)}


def current(data, day):
    if not isinstance(data, dict) or data.get("status", "ok") != "ok":
        return {}
    for key in ("day", "session_date", "computed_at", "as_of", "fetched_at"):
        stamp = data.get(key)
        if not stamp:
            continue
        try:
            at = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            return {}
        if (at.astimezone(ET) if at.tzinfo else at).date() != day:
            return {}
        break
    return data


def merge_levels(day, dealer, chain, structure, frame, vendor, local, local_totals=None):
    dealer, chain, structure, frame, vendor = (
        current(x, day) for x in (dealer, chain, structure, frame, vendor))
    ex = exposure(frame)
    sources = {}

    def pick(name, *pairs):
        for src, value in pairs:
            v = number(value)
            if v is not None:
                sources[name] = src
                return v
        return None

    out = {"sources": sources}
    for key in ("call_wall", "put_wall", "spot"):
        out[key] = pick(key, ("dealer", dealer.get(key)), ("structure", structure.get(key)),
                        ("chain", chain.get(key)), ("exposure", frame.get(key)), ("heatmap", vendor.get(key)))
    out["vol_trigger"] = {"value": pick("vol_trigger",
        ("structure", structure.get("volatility_trigger")), ("chain", chain.get("vol_trigger")),
        ("dealer", dealer.get("vol_trigger")), ("structure_discrete", structure.get("vt_discrete")),
        ("chain_discrete", chain.get("vt_discrete")))}
    out["zero_dte_walls"] = {"call_wall": pick("call_wall_0dte",
        ("structure", structure.get("call_wall_0dte")), ("chain", (chain.get("zero_dte_walls") or {}).get("call_wall")))}
    pain = structure.get("max_pain") or {}
    out["max_pain"] = {"value": pick("max_pain", ("structure", pain.get("nearest")),
                                      ("chain", chain.get("max_pain")))}
    bs = {}
    for src, raw in (("chain", chain.get("by_strike")), ("exposure", ex.get("by_strike")),
                     ("vendor_heatmap", vendor), ("local_grid", local)):
        bs = profile(raw)
        if bs:
            sources["by_strike"] = src
            break
    out["by_strike"] = bs
    out["totals"] = totals = {}
    for name, alias in (("gex_usd_1pct", "total_net_gex"), ("chex_usd", "chex_15m_usd"),
                        ("vex_usd", "vex_1vol_usd"), ("dex_usd", "dex_usd")):
        pairs = []
        for src, data in (("dealer", dealer), ("chain", chain), ("exposure", ex)):
            values = data.get("totals") or {}
            pairs.extend([(src, values.get(alias)), (src, values.get(name)), (src, data.get(alias))])
        # 本地 BS 公式（链快照）最低优先级兜底：上游总计缺失时 5.4 仍有 VEX$,1vol
        pairs.append(("local_bs", (local_totals or {}).get(alias)))
        # The pressure grid is clipped and its Charm horizon differs. Never sum it as a chain.
        if name == "gex_usd_1pct" and bs and sources["by_strike"] != "local_grid":
            pairs.append((sources["by_strike"], sum(bs["gex_usd_1pct"])))
        totals[name] = pick(alias, *pairs)
    out["status"] = "ok" if sources else "unavailable"
    return out


def pin_from_frame(frame, day, vendor):
    """Require actual same-day OI even when the gamma profile comes from heatmap."""
    frame = current(frame, day)
    inputs = frame.get("inputs") or {}
    chain = inputs.get("clean")
    if chain is None:
        chain = inputs.get("raw")
    if any(getattr(chain, k, None) is None for k in ("strike", "expiry", "oi")):
        return None
    oi = {}
    for k, e, v in zip(chain.strike, chain.expiry, chain.oi):
        if e == day and number(v) is not None and v > 0:
            oi[float(k)] = oi.get(float(k), 0) + float(v)
    if not oi:
        return None
    bs = exposure(frame, "0dte").get("by_strike") or {}
    if bs:
        g = bs["gex_usd_1pct"]
    else:
        bs = profile(current(vendor, day))
        g = bs.get("gex_0dte_usd")
    if not g:
        return None
    return {"status": "ok", "strikes": bs["strike"], "gex": g,
            "r_top3_oi": sum(sorted(oi.values(), reverse=True)[:3]) / sum(oi.values())}



def iv_pair(history, now, key, seconds, freshness):
    """Anchor to the observation, never to scan time. Do not splice models or tenors."""
    ts = now.timestamp()
    midnight = now.astimezone(ET).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    lower = max(midnight, ts - seconds - freshness - 180)
    points = sorted((x for x in history if lower <= x["ts"] <= ts
                     and (number(x.get(key)) or 0) > 0 and (key != "atm_ref" or x.get("atm_ref_label"))),
                    key=lambda x: x["ts"], reverse=True)
    seen = set()
    for current in points:
        if ts - current["ts"] > freshness:
            break
        label = current.get("atm_ref_label") if key == "atm_ref" else None
        identity = current.get("source"), label
        if identity in seen:
            continue
        seen.add(identity)
        target = current["ts"] - seconds
        match = min((x for x in points if x.get("source") == identity[0]
                     and (key != "atm_ref" or x.get("atm_ref_label") == label)
                     and abs(x["ts"] - target) <= 180), key=lambda x: abs(x["ts"] - target), default=None)
        if match:
            return current[key], match[key], label
    if seen:
        return points[0][key], None, points[0].get("atm_ref_label")
    return None, None, None
