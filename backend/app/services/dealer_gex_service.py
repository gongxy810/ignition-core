"""SPX 点位（夜航社 dealer-gex）：docs/specs/module3-5-surface-signals.md §0 U4 与 SPX 映射表。

- 只请求 `GET /derived/dealer-gex/{T}/live`（1 unit），T ∈ DEALER_GEX_TICKERS（默认仅 SPX）。
- 只在交易日 09:30–16:00 ET 调度，每 DEALER_GEX_INTERVAL_S 秒一次；独立配额桶 dealer_gex（当日上限）。
- 盘前预热（用户 12/11 批准）：交易日 08:30–09:30 ET 内每个标的当日仅拉 1 次（不循环），让开盘前点位就绪。
- 期权链 / 合约 / Greeks 路径仍由 NightwatchClient.check_path 拒绝。
- 结果经 labels.levels_from_dealer_gex 统一，publish `levels:{T}`。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time

from app.bus import Hub
from app.config import Settings
from app.engine.clock import is_trading_day
from app.engine.vol_surface import day_minutes
from app.engine.labels import levels_from_dealer_gex
from app.sources.nightwatch import BudgetExhausted, NightwatchClient
from app.timeutil import ET

log = logging.getLogger(__name__)
RTH_OPEN, RTH_CLOSE = time(9, 30), time(16, 0)
WARMUP_START = time(8, 30)


def in_warmup(now: datetime) -> bool:
    n = now.astimezone(ET)
    return is_trading_day(n.date()) and WARMUP_START <= n.time() < RTH_OPEN


def in_session(now: datetime) -> bool:
    n = now.astimezone(ET)
    return 570 <= n.hour * 60 + n.minute < 570 + day_minutes(n.date(), 390)


class DealerGexService:
    def __init__(self, settings: Settings, hub: Hub, client: NightwatchClient, *, now_fn=None):
        self.s, self.hub, self.client = settings, hub, client
        self.now_fn = now_fn or (lambda: datetime.now(ET))
        self._levels: dict[str, dict] = {}
        self._last: dict[str, float] = {}
        self._stop = asyncio.Event()
        self.requests = 0
        self.last_error: dict[str, str] = {}
        self._warmed: dict[str, str] = {}  # T -> 已预热的日期

    @staticmethod
    def path(ticker: str) -> str:
        return f"/derived/dealer-gex/{ticker.upper()}/live"

    def levels(self, ticker: str) -> dict | None:
        return self._levels.get(ticker.upper())

    async def refresh(self, ticker: str) -> dict:
        payload = await self.client.get(self.path(ticker), units=1, bucket="dealer_gex")
        self.requests += 1
        lv = levels_from_dealer_gex(payload)
        lv["fetched_at"] = self.now_fn().isoformat()
        self._levels[ticker] = lv
        self.hub.publish(f"levels:{ticker}", {"type": "levels", "ticker": ticker, "levels": lv})
        return lv

    async def tick(self, loop_time: float) -> None:
        """一次调度判定（测试可直接调用）。"""
        tickers = [t for t in self.s.dealer_gex_tickers() if t in self.s.TICKERS and (t in ("SPX", "NDX") or self.s.SCANNER_PAID_GEX)]
        now = self.now_fn()
        if not tickers or not self.client.state.enabled:
            return
        warm = in_warmup(now)
        if not warm and not in_session(now):
            return
        today = now.astimezone(ET).date().isoformat()
        for t in tickers:
            if warm:
                if self._warmed.get(t) == today:
                    continue
                self._warmed[t] = today  # 成败都只尝试 1 次
            else:
                if loop_time - self._last.get(t, -1e18) < self.s.DEALER_GEX_INTERVAL_S:
                    continue
                self._last[t] = loop_time
            try:
                await self.refresh(t)
                self.last_error.pop(t, None)
            except BudgetExhausted as e:
                self.last_error[t] = str(e)
            except Exception as e:  # noqa: BLE001
                self.last_error[t] = f"{type(e).__name__}: {e}"
                log.warning("dealer-gex %s 失败: %s", t, e)

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        while not self._stop.is_set():
            await self.tick(loop.time())
            try:
                await asyncio.wait_for(self._stop.wait(), 5.0)
            except asyncio.TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()
