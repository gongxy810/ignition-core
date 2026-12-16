"""数据源路由：总纲「一、数据源路由与配额铁律」。

每项能力按优先级列出候选源。Moomoo OpenD 永远排第一；夜航社只出现在 Moomoo 无法提供的能力上。
期权链 / 合约报价 / Greeks 的候选里**不允许**出现夜航社（router 自检 + 测试保证）。
MOC 没有付费源：候选为空 → 状态 `no_source`，前端显示「无数据源」，不编造。
"""
from __future__ import annotations

from dataclasses import dataclass

MOOMOO = "moomoo"
NIGHTWATCH = "nightwatch"            # REST（按次计 units）
NW_FLOW = "nightwatch_flow"          # flow 推送（0 units）
NW_INDEX = "nightwatch_index"        # index-price 推送（0 units）
LOCAL = "local"  # 本地历史库（只读回放/补历史）

CAPABILITIES: dict[str, list[str]] = {
    "quote": [MOOMOO],
    "vwap": [MOOMOO],
    "kline_1m": [MOOMOO, LOCAL],
    "kline_history": [MOOMOO, LOCAL],
    "ticker_trades": [MOOMOO],
    "option_chain": [MOOMOO],
    "option_quote": [MOOMOO],
    "option_greeks": [MOOMOO],
    "earnings_calendar": [MOOMOO],
    # Moomoo 不提供的衍生 / 流向数据 → 夜航社补充
    "dealer_gex": [NIGHTWATCH],
    "option_flow": [NW_FLOW],
    "index_cash_spx": [NW_INDEX, LOCAL],  # OpenD 不请求 US..SPX
    "moc_imbalance": [],
}

MOOMOO_ONLY = {"option_chain", "option_quote", "option_greeks"}


def _self_check() -> None:
    for cap in MOOMOO_ONLY:
        assert not any(x.startswith(NIGHTWATCH) for x in CAPABILITIES[cap]), f"{cap} 禁止走夜航社"
    for cap, srcs in CAPABILITIES.items():
        if MOOMOO in srcs:
            assert srcs[0] == MOOMOO, f"{cap}: Moomoo 必须优先"


_self_check()


@dataclass
class SourceState:
    name: str
    enabled: bool
    status: str = "idle"  # idle / connecting / connected / unreachable / disabled / error
    detail: str = ""

    @property
    def up(self) -> bool:
        return self.enabled and self.status == "connected"


class SourceRouter:
    def __init__(self, states: dict[str, SourceState]):
        self.states = states
        self.states.setdefault(LOCAL, SourceState(LOCAL, True, "connected"))

    def resolve(self, capability: str, *, ticker_has_moomoo: bool = True) -> dict:
        """返回该能力当前应走的源；全部不可用时 status=no_source / unavailable。"""
        cands = CAPABILITIES.get(capability)
        if cands is None:
            return {"capability": capability, "source": None, "status": "undefined"}
        if not cands:
            return {"capability": capability, "source": None, "status": "no_source"}
        for name in cands:
            if name == MOOMOO and not ticker_has_moomoo:
                continue
            st = self.states.get(name)
            if st and st.up:
                return {"capability": capability, "source": name, "status": "ok"}
        return {"capability": capability, "source": None, "status": "unavailable"}

    def snapshot(self) -> dict:
        return {n: {"enabled": s.enabled, "status": s.status, "detail": s.detail} for n, s in self.states.items()}
