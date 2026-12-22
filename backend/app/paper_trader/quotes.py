"""Paper Bot 实时报价：成交 / 盯市只认「≤ QUOTE_MAX_AGE_S 秒」的真实买卖价，不用期权链快照（最长 6 分钟前）、不用 last_price。

来源：OpenD get_market_snapshot（按合约代码现拉，持仓每 5 s 刷新一次；开仓时现拉所选合约）。
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from decimal import Decimal

log = logging.getLogger(__name__)
QUOTE_MAX_AGE_S = 15.0
FETCH_TIMEOUT_S = 5.0


@dataclass(frozen=True)
class Quote:
    bid: float
    ask: float
    at: float          # 报价取得时刻（epoch 秒）
    source: str = "opend_snapshot"

    @property
    def mid(self) -> float:
        return float((Decimal(str(self.bid)) + Decimal(str(self.ask))) / 2)

    def fresh(self, now_ts: float, max_age: float = QUOTE_MAX_AGE_S) -> bool:
        return -2.0 <= now_ts - self.at <= max_age

    def two_sided(self) -> bool:
        """开仓用：0 < bid ≤ ask。"""
        return 0 < self.bid <= self.ask

    def spread_pct(self) -> float:
        return (self.ask - self.bid) / self.mid if self.two_sided() else math.inf

    def exit_price(self) -> float | None:
        """平仓 / 盯市用：有双边取 mid；买价为 0（无人接）只能按 0 卖出，不用 ask/2 这种优于行情的价；ask 无效 → None。"""
        if not (self.ask > 0 and 0 <= self.bid <= self.ask):
            return None
        return self.mid if self.bid > 0 else 0.0


def _num(v) -> float | None:
    try:
        v = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return v if math.isfinite(v) else None


def opend_fetcher(moomoo):
    """返回 fetch(codes) -> {code: Quote}；OpenD 未连接 / 超时 / 出错 → {}（调用方按「无实时报价」处理）。"""
    from app.providers.opend_limit import call_with_timeout

    def fetch(codes: list[str]) -> dict[str, Quote]:
        ctx, sdk = getattr(moomoo, "ctx", None), getattr(moomoo, "sdk", None)
        codes = [c for c in dict.fromkeys(codes) if c]
        if ctx is None or sdk is None or not codes:
            return {}
        try:
            ret, df = call_with_timeout(lambda: ctx.get_market_snapshot(codes), FETCH_TIMEOUT_S)
        except Exception as e:  # noqa: BLE001
            log.warning("Paper Bot 实时报价拉取失败 %s: %s", codes, e)
            return {}
        if ret != sdk.RET_OK:
            log.warning("Paper Bot 实时报价拉取失败 %s: %s", codes, df)
            return {}
        at, out = time.time(), {}
        for r in df.to_dict("records"):
            bid, ask = _num(r.get("bid_price")), _num(r.get("ask_price"))
            if r.get("code") and bid is not None and ask is not None:
                out[str(r["code"])] = Quote(bid, ask, at)
        return out
    return fetch


SETTLE_LAST_BAR_S = 300  # 最后一根常规时段 K 线距收盘不超过 5 分钟才算「拿到了收盘价」


def settlement_spot(klines):
    """返回 spot(ticker, expiry_iso) -> float | None：到期日常规时段收盘价（最后一根 RTH 1m K 线的 close）。
    K 线缺尾（最后一根离收盘 > 5 分钟）→ None，由调用方退回最后盯市价。"""
    from datetime import date

    from app.engine.clock import _session_close
    from app.timeutil import wall

    def spot(ticker: str, expiry: str) -> float | None:
        close_wall = wall(_session_close(date.fromisoformat(expiry)))
        bars = [b for b in klines.bars(ticker, expiry) if int(b["time"]) < close_wall]
        if not bars or close_wall - int(bars[-1]["time"]) > SETTLE_LAST_BAR_S:
            return None
        v = _num(bars[-1].get("close"))
        return v if v is not None and v > 0 else None
    return spot
