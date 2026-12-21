"""SPX 1m K 线合成：无公式（聚合）。夜航社 index-price tick → 美东挂钟分钟末标注的 1m OHLC（无成交量，volume=None）。
module1-formulas §7 第 5 项：SPX 只用夜航社指数推送，不可用时标「缺失」，不用 SPY 合成。
在事件循环线程调用：O(1) 更新 + 非阻塞入库队列 + publish。
"""
from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timezone

from app.bus import Hub
from app.storage.klines import KlineStore, in_kline_session, normalize_bar
from app.timeutil import ET, wall

log = logging.getLogger(__name__)
PRICE_SOURCE = "夜航社 index-price"


class IndexBarBuilder:
    def __init__(self, hub: Hub, klines: KlineStore | None, ticker: str = "SPX"):
        self.hub, self.klines, self.ticker = hub, klines, ticker
        self.cur: dict | None = None
        self.last_price: float | None = None
        self.last_as_of: str | None = None
        self._first_flush = True  # 进程启动后的第一根：与库里同分钟旧 K 线合并（重启不丢前半分钟）
        self._last_end: int | None = None
        self.on_gap = None  # callable()：分钟跳号（WS 断连 / 重启后）→ 触发缺口补齐
        self.gaps_seen = 0
        self._last_tick = None

    def on_tick(self, ticker: str, price: float, as_of: str) -> None:
        if ticker != self.ticker:
            return
        ts = datetime.fromisoformat(as_of.replace("Z", "+00:00")).astimezone(ET)
        if not math.isfinite(price) or price<=0:
            return
        t_end = (wall(ts) // 60 + 1) * 60
        if self._last_tick is not None and ts < self._last_tick:
            return
        self._last_tick = ts
        self.last_price, self.last_as_of = price, as_of
        if t_end < (self.cur["time"] if self.cur else 0):
            return  # 迟到的旧 tick：不倒退当前分钟
        if self.cur is not None and self.cur["time"] != t_end:
            self._flush()
            self.cur = None
        if self._last_end is not None and t_end - self._last_end > 60:
            self.gaps_seen += 1
            if self.on_gap is not None:
                self.on_gap()
        self._last_end = t_end
        if self.cur is None:
            self.cur = {"time": t_end, "time_str": datetime.fromtimestamp(t_end, timezone.utc).strftime("%H:%M"),
                        "open": price, "high": price, "low": price, "close": price, "day": ts.date().isoformat()}
        else:
            c = self.cur
            c["high"], c["low"], c["close"] = max(c["high"], price), min(c["low"], price), price
        self.hub.publish(f"quote:{self.ticker}", {"type": "quote", "ticker": self.ticker,
                                                  "quote": {"last_price": price, "as_of": as_of, "source": PRICE_SOURCE}})
        bar = normalize_bar(self.ticker, {**self.cur, "price_source": PRICE_SOURCE}, "nightwatch")
        if bar and in_kline_session(self.ticker, bar["time"]):  # 统一口径：现金指数只有常规时段
            bar.update(msg_type="IndexTick",authoritative=True,event_ms=round(ts.timestamp()*1000),
                       event_ts_ms=round(ts.timestamp()*1000),recv_ts_ms=round(time.time()*1000))
            self.hub.publish(f"bar:{self.ticker}", {"type": "bar", "ticker": self.ticker, "bar": bar}, key="1m")

    def _flush(self) -> None:
        c = self.cur
        if c is None or self.klines is None:
            return
        bar = normalize_bar(self.ticker, {**c, "price_source": PRICE_SOURCE}, "nightwatch")
        try:  # 入库只是入队；队列关闭 / 异常绝不能阻断 tick → 推送链路
            if bar:
                if self._first_flush:
                    self.klines.merge_upsert(self.ticker, c["day"], bar)
                else:
                    self.klines.upsert(self.ticker, c["day"], bar)
        except Exception as e:  # noqa: BLE001
            log.warning("%s 1m K 线入库入队失败（不影响实时推送）: %s", self.ticker, e)
        self._first_flush = False

    def close(self) -> None:
        self._flush()
