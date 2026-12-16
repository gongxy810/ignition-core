"""进程内推送总线：docs/specs/p1-feed-health.md 对照表「3.1 通道语义：丢旧保新 / 无损追加」（单进程版）。

- 状态类主题（quote / bar 当前分钟 / 盘口）：每个订阅者按 (topic, key) 只保留最新一条，内存 O(键数)；
  慢客户端永远拿到最新值，不会排长队、不拖慢生产者。
- 事件类主题（lossless=True，如逐笔、信号）：按序追加，单订阅者上限 `max_events`，超限丢最旧并计数。
publish() 只能在事件循环线程调用；其他线程用 publish_threadsafe()。
"""
from __future__ import annotations

import asyncio
import fnmatch
import threading
from collections import deque
from typing import Any


def _bar_not_older(prev: Any, msg: Any) -> bool:
    try:
        return prev is None or int(msg["bar"]["time"]) >= int(prev["bar"]["time"])
    except (KeyError, TypeError, ValueError):
        return True


class Subscription:
    def __init__(self, hub: "Hub", patterns: set[str], max_events: int):
        self.hub = hub
        self.patterns = set(patterns)
        self._latest: dict[tuple[str, str], Any] = {}
        self._events: deque = deque()
        self.max_events = max_events
        self.dropped = 0
        self._evt = asyncio.Event()

    def matches(self, topic: str) -> bool:
        return any(fnmatch.fnmatchcase(topic, p) for p in self.patterns)

    def _offer(self, topic: str, key: str, msg: Any, lossless: bool) -> None:
        if lossless:
            if len(self._events) >= self.max_events:
                self._events.popleft()
                self.dropped += 1
            self._events.append(msg)
        else:
            if topic.startswith("bar:") and isinstance(msg, dict):
                # Keep both sides of a minute boundary even for a slow client.
                stamp = (msg.get("bar") or {}).get("time")
                if isinstance(stamp, int):
                    key = f"{key}:{stamp // 60 % 2}"
                    self._latest.pop((topic, key), None)
            self._latest[(topic, key)] = msg
        self._evt.set()

    async def next_batch(self, timeout: float | None = None) -> list[Any]:
        if not self._latest and not self._events:
            self._evt.clear()
            try:
                await asyncio.wait_for(self._evt.wait(), timeout)
            except asyncio.TimeoutError:
                return []
        out = list(self._events) + list(self._latest.values())
        self._events.clear()
        self._latest.clear()
        self._evt.clear()
        return out

    def close(self) -> None:
        self.hub._subs.discard(self)


class Hub:
    def __init__(self, max_events: int = 5000):
        self._subs: set[Subscription] = set()
        self.max_events = max_events
        self.loop: asyncio.AbstractEventLoop | None = None
        self.published = 0
        self._pending_bars = {}
        self._bar_lock = threading.Lock()
        self._last: dict[tuple[str, str], Any] = {}  # 最新状态缓存：新订阅者立即拿到快照

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop

    def subscribe(self, patterns: set[str]) -> Subscription:
        sub = Subscription(self, patterns, self.max_events)
        self._subs.add(sub)
        for (topic, key), msg in self._last.items():
            if sub.matches(topic):
                sub._offer(topic, key, msg, False)
        return sub

    def publish(self, topic: str, msg: Any, key: str = "", lossless: bool = False) -> None:
        self.published += 1
        if not lossless:
            prev = self._last.get((topic, key))
            if topic.startswith("bar:") and not _bar_not_older(prev, msg):
                pass  # 旧分钟 bar 不得覆盖快照里更新的 bar（新订阅者拿到的必须是最新）
            else:
                self._last[(topic, key)] = msg
        for sub in list(self._subs):
            if sub.matches(topic):
                sub._offer(topic, key, msg, lossless)

    def publish_threadsafe(self, topic: str, msg: Any, key: str = "", lossless: bool = False) -> None:
        if self.loop is None or self.loop.is_closed():
            return
        if topic.startswith("bar:") and not lossless:
            # Coalesce before the event loop queue, retaining the rollover.
            with self._bar_lock:
                schedule = not self._pending_bars
                slot = (topic, key, msg["bar"]["time"] // 60 % 2)
                self._pending_bars.pop(slot, None)
                self._pending_bars[slot] = msg
            if schedule:
                self.loop.call_soon_threadsafe(self._flush_bars)
            return
        self.loop.call_soon_threadsafe(self.publish, topic, msg, key, lossless)

    def _flush_bars(self):
        with self._bar_lock:
            pending, self._pending_bars = self._pending_bars, {}
        for (topic, key, _), msg in pending.items():
            self.publish(topic, msg, key)

    def latest(self, topic: str, key: str = "") -> Any:
        return self._last.get((topic, key))

    @property
    def subscriber_count(self) -> int:
        return len(self._subs)
