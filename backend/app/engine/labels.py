"""点位标签：docs/specs/module3-5-surface-signals.md §0（用户决定 U1–U4）+ module1 E 节。

MooMoo 链（SPY/QQQ）：
  MAG = Abs Gamma；SUP = GEX Levels 中现价下方最近一档（无 → PW）；RES = 现价上方最近一档（无 → CW）。
夜航社 dealer-gex（仅 SPX，U4）：
  CW/PW/FLIP = summary；MAG = king_strike（供应商最大 |净 GEX| 节点 ≡ Abs Gamma）；
  SUP/RES = 供应商节点中现价下/上最近（无 → PW/CW）；VT/EM/MaxPain 无。
"""
from __future__ import annotations


def _nearest(strikes: list[float], spot: float, below: bool) -> float | None:
    c = [k for k in strikes if (k < spot if below else k > spot)]
    if not c:
        return None
    return max(c) if below else min(c)


def _lab(value, definition: str, status: str | None = None, fallback: bool = False) -> dict:
    d = {"value": value, "def": definition}
    if status:
        d["status"] = status
    if fallback:
        d["fallback"] = True
    return d


def labels_from_chain(lv: dict) -> dict:
    ok = lv.get("status") == "ok"
    g = (lambda x: x if ok else None)  # noqa: E731
    spot = lv.get("spot")
    gl = [x["strike"] for x in ((lv.get("gex_levels") or {}).get("levels") or [])] if ok else []
    sup = _nearest(gl, spot, True) if ok and spot else None
    res = _nearest(gl, spot, False) if ok and spot else None
    return {
        "CW": _lab(g(lv.get("call_wall")), "K_CW = argmax GEX_Call(K)"),
        "PW": _lab(g(lv.get("put_wall")), "K_PW = argmin GEX_Put(K)"),
        "FLIP": _lab(g((lv.get("zero_gamma") or {}).get("value")), "Zero Gamma（G_agg 寻根）"),
        "VT": _lab(g((lv.get("vol_trigger") or {}).get("value")), "Volatility Trigger（κ=1.2）"),
        "ABS": _lab(g(lv.get("abs_gamma")), "Absolute Gamma Strike"),
        "MAG": _lab(g(lv.get("abs_gamma")), "U1：MAG = Abs Gamma"),
        "SUP": _lab(sup if sup is not None else g(lv.get("put_wall")), "U2：GEX Levels 现价下方最近（无 → PW）",
                    fallback=ok and sup is None),
        "RES": _lab(res if res is not None else g(lv.get("call_wall")), "U3：GEX Levels 现价上方最近（无 → CW）",
                    fallback=ok and res is None),
    }


def levels_from_dealer_gex(payload: dict) -> dict:
    """GET /derived/dealer-gex/SPX/live 的 data → 统一点位结构（status/source/labels/nodes）。"""
    d = payload.get("data") or {}
    sm = d.get("summary") or {}
    spot = d.get("spot_usd")
    nodes = [{"strike": float(n["strike_usd"]), "net_gex_usd": n.get("net_gex_usd"), "node_type": n.get("node_type"),
              "rank": n.get("rank"), "relative_strength": n.get("relative_strength")}
             for n in (d.get("strikes") or []) if n.get("strike_usd") is not None]
    ks = [n["strike"] for n in nodes]
    cw, pw = sm.get("call_wall_strike_usd"), sm.get("put_wall_strike_usd")
    sup = _nearest(ks, spot, True) if spot else None
    res = _nearest(ks, spot, False) if spot else None
    nd = "dealer-gex 无此字段"
    return {
        "ticker": d.get("ticker", "SPX"), "status": "ok" if spot else "unavailable", "source": "nightwatch_dealer_gex",
        "spot": spot, "snapshot_at": d.get("snapshot_at"), "vendor_state": d.get("state"),
        "call_wall": cw, "put_wall": pw, "abs_gamma": sm.get("king_strike_usd"),
        "zero_gamma": {"value": sm.get("gamma_flip_usd"), "status": "ok" if sm.get("gamma_flip_usd") else "unavailable"},
        "vol_trigger": {"value": None, "status": "unavailable"},
        "totals": {"gex_usd_1pct": sm.get("total_gex_usd")}, "nodes": nodes,
        "major_positive": sm.get("major_positive_strike_usd"), "major_negative": sm.get("major_negative_strike_usd"),
        "labels": {
            "CW": _lab(cw, "dealer-gex call_wall_strike_usd"),
            "PW": _lab(pw, "dealer-gex put_wall_strike_usd"),
            "FLIP": _lab(sm.get("gamma_flip_usd"), "dealer-gex gamma_flip_usd"),
            "VT": _lab(None, nd, "unavailable"),
            "ABS": _lab(sm.get("king_strike_usd"), "dealer-gex king_strike_usd"),
            "MAG": _lab(sm.get("king_strike_usd"), "U1/U4：king（最大 |净 GEX| 节点）"),
            "SUP": _lab(sup if sup is not None else pw, "U2/U4：供应商节点现价下方最近（无 → PW）", fallback=sup is None),
            "RES": _lab(res if res is not None else cw, "U3/U4：供应商节点现价上方最近（无 → CW）", fallback=res is None),
        },
        "meta": {k: (payload.get("_meta") or {}).get(k) for k in ("data_freshness_seconds", "quota_remaining_pct")},
    }
