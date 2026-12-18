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
        self._match: dict[str, bool] = {}  # topic → 是否匹配（主题数有限；改订阅时清空）
        self.patterns = patterns
        self._latest: dict[tuple[str, str], Any] = {}
        self._events: deque = deque()
        self.max_events = max_events
        self.dropped = 0
        self._evt = asyncio.Event()

    @property
    def patterns(self) -> set[str]:
        return self._patterns

    @patterns.setter
    def patterns(self, v) -> None:
        self._patterns = set(v)
        self._match.clear()

    def matches(self, topic: str) -> bool:
        hit = self._match.get(topic)
        if hit is None:
            hit = self._match[topic] = any(fnmatch.fnmatchcase(topic, p) for p in self._patterns)
        return hit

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
        # 跨线程发布的缓冲：一次事件循环回调清空一整批。逐条 call_soon_threadsafe 在高峰每秒数千条时，
        # 每条都要写一次 self-pipe 并重抢 GIL，SDK 回调线程因此跟不上推送（12-17 积压 200 万条）
        self._pend_state: dict[tuple, tuple] = {}
        self._pend_events: deque = deque()
        self._pend_lock = threading.Lock()
        self._pend_scheduled = False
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
        with self._pend_lock:
            if lossless:
                self._pend_events.append((topic, msg, key))
            else:
                # 状态类主题只留最新一条；bar 在分钟交界处两根都保留
                slot = (topic, key, msg["bar"]["time"] // 60 % 2 if topic.startswith("bar:") else None)
                self._pend_state.pop(slot, None)
                self._pend_state[slot] = (topic, msg, key)
            if self._pend_scheduled:
                return
            self._pend_scheduled = True
        try:
            self.loop.call_soon_threadsafe(self._flush_pending)
        except RuntimeError:  # 关闭竞态：循环刚关
            self._pend_scheduled = False

    FLUSH_MAX = 1000  # 单次回调最多派发的事件数，余下的排到下一轮，让出事件循环

    def _flush_pending(self) -> None:
        with self._pend_lock:
            state, self._pend_state = self._pend_state, {}
            n = min(len(self._pend_events), self.FLUSH_MAX)
            events = [self._pend_events.popleft() for _ in range(n)]
            more = bool(self._pend_events)
            self._pend_scheduled = more
        for topic, msg, key in events:
            self.publish(topic, msg, key, True)
        for topic, msg, key in state.values():
            self.publish(topic, msg, key)
        if more:
            self.loop.call_soon(self._flush_pending)

    def latest(self, topic: str, key: str = "") -> Any:
        return self._last.get((topic, key))

    @property
    def subscriber_count(self) -> int:
        return len(self._subs)
