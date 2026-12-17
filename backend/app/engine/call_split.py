"""个股 Call 偏贵分裂器（3.txt §2.3）+ 冷启动基线模式（§2.5）。

严禁用 net_gamma_oi < 0 作为个股 Call 逼空门槛：很多外部 Greeks 源 call_gamma_oi 恒为正，该符号无信息量。
"""
from __future__ import annotations

ACTIVE_BUY_MIN = 0.62
WALL_NEAR = 0.992
COLD_START_DAYS = 5


def classify_call_rich(*, call_active_buy_share: float | None, volume_gt_oi_wall_flow: bool = False,
                       d_spot: float | None = None, d_atm_iv: float | None = None, spot: float | None = None,
                       call_wall: float | None = None, call_flex_elevated: bool = False, call_rich: bool = True,
                       net_gamma_oi: float | None = None) -> dict:
    """call_rich 状态下按订单流 + 价波共振分裂。net_gamma_oi 仅回显，不参与判定。"""
    if not call_rich:
        return {"state": None, "net_gamma_oi_ignored": net_gamma_oi is not None}
    if call_active_buy_share is None and not volume_gt_oi_wall_flow:
        return {"state": None, "status": "unavailable", "missing": ["call_active_buy_share"],
                "net_gamma_oi_ignored": net_gamma_oi is not None}
    flow_squeeze = bool((call_active_buy_share or 0.0) >= ACTIVE_BUY_MIN or volume_gt_oi_wall_flow)
    spot_iv_up = bool(d_spot is not None and d_atm_iv is not None and d_spot > 0 and d_atm_iv > 0)
    wall_break = bool(spot is not None and call_wall is not None and spot >= call_wall * WALL_NEAR and call_flex_elevated)
    state = "CALL_SQUEEZE_BULL" if flow_squeeze and (spot_iv_up or wall_break) else "CALL_WALL_SUPPRESS_BEAR"
    return {"state": state, "status": "ok", "flow_squeeze": flow_squeeze, "spot_iv_up": spot_iv_up, "wall_break": wall_break,
            "net_gamma_oi_ignored": net_gamma_oi is not None}


def baseline_mode(days_available: int) -> dict:
    """诚实两阶段基线：< 5 天 → cold_start_1d（只出日级 RR25_z / IV_Rank，强制关闭双翼 Quad C/D）。"""
    cold = int(days_available) < COLD_START_DAYS
    return {"baseline_mode": "cold_start_1d" if cold else "tod_ready", "days": int(days_available), "need": COLD_START_DAYS,
            "quad_cd_enabled": not cold, "provisional_badge": cold,
            "ui_note": "冷启动模式（基线 < 5 个交易日）" if cold else None}
