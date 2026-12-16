"""规格 2.1 §4：逐笔成交流（Time & Sales）查询与推送。只读本地逐笔簿（TapeService），0 units。

- 查询：view(t, contract, limit, min_usd)，接口层用 asyncio.to_thread 调用。
- 推送：独立线程每 TAPE_PUSH_MS（100 ms）把有人订阅的标的的新成交合成一条 `tape:{T}` 消息。
  没有订阅者时不读库；休市回放期间不推（历史走查询接口）。每条消息最多 TAPE_PUSH_MAX 笔，超出只推最新的并给出 skipped。
- 方向与 FEED / 逐笔簿同一份结果，按 aggregate_id 修订时同 uid 重推，前端按 uid 覆盖。
"""
from __future__ import annotations

import fnmatch
import logging
import threading
import time
from datetime import datetime

from app.engine.aggressor import FEED_CAPS, FEED_NOTES, stats_view, tape_row
from app.timeutil import ET

log = logging.getLogger(__name__)


def norm_contract(c: str) -> str:
    c = (c or "").strip().upper()
    return c[2:] if c.startswith("O:") else c


class TimeSalesService:
    def __init__(self, settings, hub, tape, tickers: list[str]):
        self.s, self.hub, self.tape, self.tickers = settings, hub, tape, list(tickers)
        self.push_s = max(0.02, settings.TAPE_PUSH_MS / 1000)
        self.push_max = settings.TAPE_PUSH_MAX
        self._stop = threading.Event()
        self._th: threading.Thread | None = None
        self._seen: dict[str, tuple[str, int]] = {}  # 标的 → (交易日, 已推到的 seq)
        self.stats = {"pushed_rows": 0, "pushed_batches": 0, "skipped_rows": 0, "errors": 0, "last_error": None,
                      "max_cycle_ms": 0.0}

    # ---------------- 查询 ----------------
    def view(self, t: str, contract: str = "", limit: int = 300, min_usd: float = 0.0) -> dict:
        c = norm_contract(contract)
        base = {"ticker": t, "contract": c or None, "caps": FEED_CAPS, "notes": FEED_NOTES}
        day, bk, is_rp, warming = self.tape.prints(t)
        if bk is None:
            return {**base, "status": "warming" if warming else "unavailable", "rows": [], "stats": None,
                    "detail": "正在从本地预热当日逐笔" if warming else "当日与最近交易日均无本地期权逐笔"}
        items, st = bk.time_sales(c or None, limit, min_usd)
        return {**base, "status": "ok", "day": day, "seq": bk.seq,
                "rows": [tape_row(p, sd, tg, seq) for p, sd, tg, seq in items], "stats": stats_view(st),
                "window": bk.WINDOW_TEXT if c else None, "replay": self.tape._meta(t, day, is_rp)}

    # ---------------- 推送 ----------------
    def start(self) -> None:
        self._th = threading.Thread(target=self._loop, name="time-sales", daemon=True)
        self._th.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        if self._th:
            self._th.join(timeout)

    def subscribed(self) -> list[str]:
        pats = {p for sub in list(self.hub._subs) for p in tuple(sub.patterns) if p.startswith(("tape:", "*"))}
        return [t for t in self.tickers if any(fnmatch.fnmatchcase(f"tape:{t}", p) for p in pats)] if pats else []

    def tick(self) -> int:
        """一个微批周期；返回推送笔数。"""
        want = self.subscribed()
        for t in [k for k in self._seen if k not in want]:
            del self._seen[t]
        if not want or self.tape.replay.active():
            return 0
        day = self.tape.now_fn().astimezone(ET).date().isoformat()
        n = 0
        for t in want:
            bk = self.tape.live_book(t, day)
            if bk is None:
                continue
            seen = self._seen.get(t)
            if seen is None or seen[0] != day:  # 新订阅：从当前位置开始推，之前的由查询接口给
                self._seen[t] = (day, bk.seq)
                continue
            if bk.seq == seen[1]:
                continue
            items, seq, skipped = bk.since(seen[1], self.push_max)
            self._seen[t] = (day, seq)
            self.stats["skipped_rows"] += skipped
            if not items:
                continue
            rows = [tape_row(p, sd, tg, sq) for p, sd, tg, sq in items]
            self.hub.publish_threadsafe(f"tape:{t}", {"type": "tape", "ticker": t, "day": day, "rows": rows,
                                                      "skipped": skipped}, lossless=True)
            self.stats["pushed_rows"] += len(rows)
            self.stats["pushed_batches"] += 1
            n += len(rows)
        return n

    def _loop(self) -> None:
        while not self._stop.wait(self.push_s):
            t0 = time.perf_counter()
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001
                self.stats["errors"] += 1
                self.stats["last_error"] = str(e)[:200]
                log.warning("逐笔推送失败: %s", e)
                self._stop.wait(1.0)
            self.stats["max_cycle_ms"] = max(self.stats["max_cycle_ms"], round((time.perf_counter() - t0) * 1000, 1))

    def health(self) -> dict:
        return {**self.stats, "subscribed": self.subscribed(), "caps": FEED_CAPS,
                "at": datetime.now(ET).isoformat(timespec="seconds")}
