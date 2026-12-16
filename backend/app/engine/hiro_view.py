"""/api/flow 的 HIRO 视图裁剪（SpotGamma 式控件）：纯函数。"""
from __future__ import annotations


def hiro_view(snap: dict, series: bool, mode: str, next_expiry: bool, all_trades: bool) -> dict:
    """按 SpotGamma 式控件裁出一个口径：hiro_ohlc = 分钟 {time,o,h,l,c[,call,put]}（累计美元）。"""
    out = {k: v for k, v in snap.items() if k != "hiro_ohlc" and (series or k != "series")}
    book = snap.get("hiro_ohlc")
    if not series or book is None:
        return out
    key = f"{'all' if all_trades else 'single'}:{'next' if next_expiry else 'any'}"
    rows = book.get(key) or []
    if mode == "total":
        rows = [{k: v for k, v in r.items() if k not in ("call", "put")} for r in rows]
    last = rows[-1] if rows else None

    def line(book_key: str, part: str | None) -> list[dict]:
        src = book.get(book_key) or []
        return [{"time": r["time"], "c": (r.get(part) or {}).get("c") if part else r.get("c")} for r in src
                if (r.get(part) if part else r) is not None]
    # SpotGamma 式多线同显：All（全到期日）与 NextExpiry（0DTE）各一组 Call / Put / Total，规格默认口径（剔除多腿）
    lines = {"calls_all": line("single:any", "call"), "puts_all": line("single:any", "put"),
             "calls_next_expiry": line("single:next", "call"), "puts_next_expiry": line("single:next", "put"),
             "total_all": line("single:any", None), "total_next_expiry": line("single:next", None)}
    out["hiro_lines"] = {k: {"series": v, "last_usd": v[-1]["c"] if v else None} for k, v in lines.items()}
    out["hiro_view"] = {"mode": mode, "next_expiry": next_expiry, "all_trades": all_trades, "unit": "usd",
                        "series": rows, "last_usd": last["c"] if last else None,
                        "call_usd": (last.get("call") or {}).get("c") if last else None,
                        "put_usd": (last.get("put") or {}).get("c") if last else None,
                        "next_expiry_basis": "成交日到期（0DTE）；SPX/SPY/QQQ 每日到期，最近到期日即 0DTE",
                        "all_trades_basis": "关：规格默认，剔除多腿 / 组合（kind≠order 或 leg_count>1）与捆绑正股；"
                                            "开：多腿按同一分类器计入（非规格扩展）"}
    return out
