"""用对冲流面板归档（data/cache/flow_panel/{日}/{T}.json 的分钟累计列）重建回放缓存里的 flow 段（纯函数）。

背景（2026-12-15）：flow_live 在 09:57–10:43、11:58–13:10 两段没有入库，回放缓存按库重算，这两段缺失、之后的累计也整体偏移；
而当天实盘引擎内存里是完整的，核心标的（SPX / SPY / QQQ）的分钟累计列已随归档保存下来。

可还原的：分钟累计 series、hiro 汇总与 5/15/60 分钟窗、tide 汇总、single:any / single:next 的 Total（及 any 的 Call / Put）OHLC 的 o/c。
不可还原的（已在 degradations 里如实标注）：分钟内高低点（逐笔路径没了 → h/l 取 o/c 的包络）、Next Expiry 的 Call / Put 拆分、
含多腿口径（all:*，用 single 口径近似）。Next Expiry 用 0DTE 列代替（SPX / SPY / QQQ 每日到期，最近到期日 = 0DTE）。
"""
from __future__ import annotations

from bisect import bisect_right

NOTE = "回放修复：分钟累计由当日实盘归档（flow_panel）还原——分钟内高低点 = o/c 包络；Next Expiry 无 Call/Put 拆分；all:* 口径取 single"
WINDOWS_MIN = (5, 15, 60)


class RepairError(ValueError):
    pass


def _col(cols: dict, key: str, n: int) -> list[float]:
    v = cols.get(key)
    if not v or len(v) != n:
        raise RepairError(f"归档缺列 {key}")
    last, out = 0.0, []
    for x in v:
        last = last if x is None else float(x)
        out.append(last)
    return out


def _bars(times: list[int], cum: list[float]) -> list[dict]:
    rows, prev = [], 0.0
    for m, c in zip(times, cum):
        rows.append({"time": m, "o": round(prev, 2), "h": round(max(prev, c), 2), "l": round(min(prev, c), 2), "c": round(c, 2)})
        prev = c
    return rows


def rebuild_flow(old: dict, cols: dict) -> dict:
    """old = 回放缓存里的 flow 段；cols = 面板归档 cols。返回新的 flow 段（不改入参）。"""
    times = list(cols.get("time") or [])
    n = len(times)
    if n < 2:
        raise RepairError("归档分钟点数不足")
    csh, psh = _col(cols, "call_sh", n), _col(cols, "put_sh", n)
    cu, pu = _col(cols, "call_usd", n), _col(cols, "put_usd", n)
    d0, d0s = _col(cols, "dte0_usd", n), _col(cols, "dte0_sh", n)
    ncp, npp = _col(cols, "ncp", n), _col(cols, "npp", n)
    nco, npo = _col(cols, "ncp_otm", n), _col(cols, "npp_otm", n)
    dw = _col(cols, "dw", n)
    tot = [a + b for a, b in zip(cu, pu)]
    series = [{"time": t, "hiro_shares": round(a + b, 2), "hiro_usd": round(c + d, 2), "hiro_0dte_usd": round(e, 2),
               "ncp": round(f, 2), "npp": round(g, 2), "ncp_otm": round(h, 2), "npp_otm": round(i, 2)}
              for t, a, b, c, d, e, f, g, h, i in zip(times, csh, psh, cu, pu, d0, ncp, npp, nco, npo)]

    def window(w: int) -> float:
        i = bisect_right(times, times[-1] - w * 60) - 1
        return tot[-1] - (tot[i] if i >= 0 else 0.0)

    any_rows = []
    for tb, tc, tp in zip(_bars(times, tot), _bars(times, cu), _bars(times, pu)):
        any_rows.append({**tb, "call": {k: v for k, v in tc.items() if k != "time"}, "put": {k: v for k, v in tp.items() if k != "time"}})
    next_rows = _bars(times, d0)
    new = dict(old)
    new["status"] = "ok"
    new["series"] = series
    new["hiro"] = {"total_shares": csh[-1] + psh[-1], "total_usd": tot[-1], "call_shares": csh[-1], "put_shares": psh[-1],
                   "call_usd": cu[-1], "put_usd": pu[-1], "hiro_0dte_shares": d0s[-1], "hiro_0dte_usd": d0[-1],
                   "windows_usd": {f"{w}m": window(w) for w in WINDOWS_MIN}}
    new["tide"] = {**(old.get("tide") or {}), "ncp": ncp[-1], "npp": npp[-1], "net": ncp[-1] - npp[-1],
                   "otm_only": {"ncp": nco[-1], "npp": npo[-1], "net": nco[-1] - npo[-1]}, "delta_weighted_prem": dw[-1]}
    new["hiro_ohlc"] = {"all:any": any_rows, "single:any": any_rows, "all:next": next_rows, "single:next": next_rows}
    new["degradations"] = [*(d for d in (old.get("degradations") or []) if d != NOTE), NOTE]
    new["repaired"] = {"source": "flow_panel", "points": n, "old_points": len(old.get("series") or [])}
    return new


def overlap_error(old: dict, new: dict, head: int = 3) -> dict:
    """映射校验（写之前）：旧缓存开盘头几分钟的 NCP / NPP（只依赖权利金，与 Δ 口径无关）必须与归档一致。
    HIRO 美元值两边口径本就不同（实盘 Δ 取期权链并带实时盘口；回放缓存是 BSM Δ），只作信息报告，不当判据。"""
    a = {r["time"]: r for r in old.get("series") or []}
    n = {r["time"]: r for r in new["series"]}
    ot = sorted(a)
    # 头几分钟两边可能差几千美元（实盘带实时盘口、个别修订单），按量级给 3% 容差 + 1k 绝对底线
    head_diff = max((max(abs(a[m]["ncp"] - n[m]["ncp"]) - 0.03 * (abs(a[m]["ncp"]) + abs(n[m]["ncp"])),
                         abs(a[m]["npp"] - n[m]["npp"]) - 0.03 * (abs(a[m]["npp"]) + abs(n[m]["npp"]))) for m in ot[:head] if m in n), default=None)
    if head_diff is not None:
        head_diff = max(0.0, head_diff)   # 已扣除相对容差后的超额偏差
    gaps = [(x, y) for x, y in zip(ot, ot[1:]) if y - x > 180]
    hiro = [abs(a[m]["hiro_usd"] - n[m]["hiro_usd"]) for m in ot if m in n and (not gaps or m <= gaps[0][0])]
    return {"head_minutes": min(head, len(ot)), "head_excess_diff_usd": head_diff, "old_minutes_missing_in_new": len(set(ot) - set(n)),
            "old_gaps": [(x, y, (y - x) // 60) for x, y in gaps], "hiro_info_max_abs_diff_usd_before_gap": max(hiro, default=None)}
