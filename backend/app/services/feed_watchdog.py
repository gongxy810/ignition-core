"""数据活性看门狗：盘中连接「看着正常」但没有新数据时，强制重新订阅并补洞。

| 通道        | 判据（到达时间戳）                     | 动作                                       |
| kline_spx   | SPX 指数价 > 90 s 没有新推送           | 重连夜航社 index 流 → Yahoo / 本地存档补洞   |
| kline_opend | SPY / QQQ 任一 > 90 s 没有新 K_1M 推送 | 重建 OpenD 连接并重注册订阅 → 历史 K 线补洞   |
| flow        | 全部标的 > 60 s 没有新期权逐笔         | 重连夜航社 flow 流                          |

K 线补洞只走免费源。期权逐笔没有免费的历史接口（夜航社 REST flow 按页计费），断流期间漏掉的逐笔不会自动去拉，
只记录起止时间，由每日自检判定当日是否合格。同一通道的动作按 60 → 120 → 240 → 300 s 退避，避免反复打断连接。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

from app.engine.clock import is_trading_day
from app.engine.vol_surface import day_minutes
from app.timeutil import ET

log = logging.getLogger(__name__)
KLINE_LIMIT_S, FLOW_LIMIT_S = 90.0, 60.0
COOLDOWN_S, COOLDOWN_CAP_S = 60.0, 300.0
RETRY_REFUSED_S = 15.0      # 动作被拒（本来就在重连 / 熔断）→ 多久后再看
REFILL_AGAIN_S = 130.0      # 断档最后一分钟要过 120 s 宽限期才能补，因此恢复后再补一次
FILL_DONE_S = 160.0
MESSAGE = "正在自动重连补洞"


def rth_elapsed(now: datetime) -> float | None:
    """开盘后的秒数；不在常规时段 → None（半日市按实际收盘）。"""
    n = now.astimezone(ET)
    if not is_trading_day(n.date()):
        return None
    s = n.hour * 3600 + n.minute * 60 + n.second - 570 * 60
    return float(s) if 0 <= s < day_minutes(n.date(), 390) * 60 else None


@dataclass
class Channel:
    name: str
    label: str
    limit_s: float
    last: Callable[[], float | None]            # 最近数据到达时间（monotonic）；多标的取最旧的一个
    act: Callable[[str], bool]                  # 强制重订阅；False = 现在不能做
    fill: Callable[[str], None] | None = None   # 补洞（参数：日期）
    enabled: Callable[[], bool] = lambda: True
    status: str = "idle"                        # idle | ok | reconnecting | backfilling
    age_s: float | None = None
    attempts: int = 0
    fired: int = 0
    acted_at: float = 0.0
    next_at: float = 0.0
    stale_from: float = 0.0
    fill_at: float = 0.0
    refilled: bool = False
    event: dict | None = field(default=None, repr=False)


class FeedWatchdog:
    def __init__(self, channels: list[Channel], *, now_fn=None, mono=time.monotonic, interval_s: float = 5.0):
        self.channels = {c.name: c for c in channels}
        self.now_fn = now_fn or (lambda: datetime.now(ET))
        self.mono, self.interval_s = mono, interval_s
        self.started = mono()
        self.events: list[dict] = []

    @property
    def fired(self) -> int:
        return sum(c.fired for c in self.channels.values())

    def tick(self) -> None:
        now, m = self.now_fn(), self.mono()
        since_open = rth_elapsed(now)
        day = now.astimezone(ET).date().isoformat()
        for c in self.channels.values():
            if since_open is None or not c.enabled():
                c.status, c.age_s, c.attempts, c.event = "idle", None, 0, None
                continue
            self._check(c, m, max(self.started, m - since_open), day)

    def _check(self, c: Channel, m: float, floor: float, day: str) -> None:
        at = c.last()
        c.age_s = m - max(at if at is not None else floor, floor)
        if c.status == "reconnecting" and at is not None and at > c.acted_at and c.age_s <= c.limit_s:
            self._recovered(c, m, day)
        elif c.age_s > c.limit_s:
            if m >= c.next_at:
                self._fire(c, m)
        elif c.status == "backfilling":
            if not c.refilled and m - c.fill_at >= REFILL_AGAIN_S:
                c.refilled = True
                self._fill(c, day)
            if m - c.fill_at >= FILL_DONE_S:
                c.status = "ok"
        elif c.status != "reconnecting":
            c.status = "ok"
            if m - c.acted_at > COOLDOWN_CAP_S:
                c.attempts = 0

    def _fire(self, c: Channel, m: float) -> None:
        if c.status != "reconnecting":
            c.stale_from = m - (c.age_s or 0.0)
        c.status = "reconnecting"
        reason = f"{c.label} 已 {c.age_s:.0f} s 没有新数据"
        try:
            done = c.act(reason)
        except Exception as e:  # noqa: BLE001
            log.warning("看门狗动作失败 %s: %s", c.name, e)
            done = False
        if not done:
            if c.next_at == 0.0 or c.event is None:
                log.warning("看门狗：%s；连接本身正在重连 / 熔断，等待其恢复", reason)
                c.event = c.event or self._event(c)
            c.acted_at = c.acted_at if c.attempts else m - (c.age_s or 0.0)
            c.next_at = m + RETRY_REFUSED_S
            return
        c.attempts += 1
        c.fired += 1
        c.acted_at = m
        c.next_at = m + min(COOLDOWN_CAP_S, COOLDOWN_S * 2 ** (c.attempts - 1))
        c.event = c.event or self._event(c)
        c.event["attempts"] = c.attempts
        log.warning("看门狗：%s → 强制重新订阅（第 %d 次）", reason, c.attempts)

    def _event(self, c: Channel) -> dict:
        e = {"channel": c.name, "label": c.label, "from": time.time() - (c.age_s or 0.0), "to": None, "attempts": c.attempts}
        self.events = [*self.events[-49:], e]
        return e

    def _recovered(self, c: Channel, m: float, day: str) -> None:
        secs = m - c.stale_from
        if c.event is not None:
            c.event["to"] = time.time()
            c.event = None
        c.next_at = 0.0
        log.warning("看门狗：%s 恢复，中断约 %.0f s%s", c.label, secs, "，开始补洞" if c.fill else "（逐笔无免费历史源，断档已记录）")
        if c.fill is None:
            c.status = "ok"
            return
        self._begin_fill(c, m, day)

    def _begin_fill(self, c: Channel, m: float, day: str) -> None:
        c.status, c.fill_at, c.refilled = "backfilling", m, False
        self._fill(c, day)

    def _fill(self, c: Channel, day: str) -> None:
        try:
            c.fill(day)
        except Exception as e:  # noqa: BLE001
            log.warning("看门狗补洞失败 %s: %s", c.name, e)

    def reconnected(self, name: str) -> None:
        """连接自己重连成功（非看门狗触发）：盘中同样立即补洞并在界面标明。"""
        c, now = self.channels[name], self.now_fn()
        if c.fill is None or rth_elapsed(now) is None or not c.enabled() or c.status == "reconnecting":
            return
        self._begin_fill(c, self.mono(), now.astimezone(ET).date().isoformat())

    async def run(self) -> None:
        while True:
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001
                log.warning("看门狗巡检失败: %s", e, exc_info=True)
            await asyncio.sleep(self.interval_s)

    def snapshot(self) -> dict:
        cs = list(self.channels.values())
        busy = [c for c in cs if c.status in ("reconnecting", "backfilling")]
        return {"state": "recovering" if busy else "ok" if any(c.status == "ok" for c in cs) else "idle",
                "message": f"{MESSAGE}：{'、'.join(c.label for c in busy)}" if busy else None,
                "channels": {c.name: {"label": c.label, "status": c.status, "limit_s": c.limit_s, "fired": c.fired,
                                      "age_s": None if c.age_s is None else round(c.age_s, 1)} for c in cs},
                "fired": self.fired, "events": self.events[-10:]}
