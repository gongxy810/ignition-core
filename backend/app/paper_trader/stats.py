from decimal import Decimal


def money(price, qty):
    return float(Decimal(str(price)) * int(qty) * 100)


def outcome(entry, exit_price, qty, sl_pct, tp_pct):
    cost = money(entry, qty)
    pnl = float((Decimal(str(exit_price)) - Decimal(str(entry))) * int(qty) * 100)
    return {"cost": cost, "pnl_usd": pnl, "roi_pct": 100 * pnl / cost,
            "planned_rr": tp_pct / sl_pct, "realized_r": pnl / (cost * sl_pct / 100)}


SOURCES = ("module5", "flow_marker", "manual")


def summary(conn, source=None):
    row = conn.execute("""
        SELECT count(*) AS trades, sum(pnl_usd > 0) AS wins,
               sum(CASE WHEN pnl_usd > 0 THEN pnl_usd ELSE 0 END) AS gross_profit,
               sum(CASE WHEN pnl_usd < 0 THEN -pnl_usd ELSE 0 END) AS gross_loss,
               avg(planned_rr) AS avg_planned_rr, avg(realized_r) AS avg_realized_r,
               sum(pnl_usd) AS cumulative_pnl_usd, sum(cost) AS total_cost
        FROM trades WHERE closed_at IS NOT NULL AND (? IS NULL OR source = ?)
    """, (source, source)).fetchone()
    out = dict(row)
    for key in ("wins", "gross_profit", "gross_loss", "cumulative_pnl_usd", "total_cost"):
        out[key] = out[key] or 0
    out["win_rate_pct"] = 100 * out["wins"] / out["trades"] if out["trades"] else None
    out["profit_factor"] = out["gross_profit"] / out["gross_loss"] if out["gross_loss"] else None
    out["cumulative_roi_pct"] = 100 * out["cumulative_pnl_usd"] / out["total_cost"] if out["total_cost"] else None
    return out
