"""事件循环延迟监控 + GC 策略。

心跳协程每 interval 睡一次，量实际超时；独立线程在心跳停住超过 warn_s 时抓下各线程正在执行的位置（主循环被同步代码卡住时，
只有别的线程能看见它停在哪）。单次卡顿 ≥ warn_s 打一条 WARNING，带上原因：GC 停顿 / 主循环里的同步调用 / 别的线程占着 GIL。
"""
from __future__ import annotations

import asyncio
import gc
import logging
import sys
import threading
import time
import traceback
from collections import deque

log = logging.getLogger("app.loop")
WARN_S = 1.5


def _frames(frame, limit: int = 4) -> str:
    """最内层若干帧；优先本项目代码（app/…），方便直接定位。"""
    st = traceback.extract_stack(frame)
    own = [f for f in st if "\\app\\" in f.filename or "/app/" in f.filename]
    pick = own[-limit:] if own else st[-2:]
    out = [f"{f.filename.replace(chr(92), '/').rsplit('/app/', 1)[-1].rsplit('/', 1)[-1]}:{f.lineno} {f.name}" for f in pick]
    if own and st[-1] is not own[-1]:
        out.append(st[-1].name)
    return " > ".join(out)


_IDLE = {"select", "_poll", "wait", "get", "_worker", "acquire", "_recv", "recv", "accept", "sleep", "join"}


class LoopMonitor:
    def __init__(self, interval: float = 0.1, warn_s: float = WARN_S):
        self.interval, self.warn_s = interval, warn_s
        self.last_ms = self.max_ms = 0.0
        self.stalls: deque[dict] = deque(maxlen=50)   # 最近的卡顿
        self.stall_count = 0
        self.gc_pauses: deque[tuple[float, float, int]] = deque(maxlen=50)  # (开始, 时长, 代)
        self.gc_max_ms = 0.0
        self._window_max = 0.0
        self._window_stalls: list[dict] = []
        self._beat = 0.0
        self._main_id = 0
        self._shot: tuple[float, str] | None = None
        self._stop = threading.Event()
        self._gc_t0 = 0.0

    # ---------------- 心跳（事件循环）----------------
    async def run(self) -> None:
        self._main_id = threading.get_ident()
        self._beat = time.perf_counter()
        self._stop.clear()
        gc.callbacks.append(self._on_gc)
        threading.Thread(target=self._watch, name="loop-watch", daemon=True).start()
        try:
            while True:
                t0 = self._beat = time.perf_counter()
                await asyncio.sleep(self.interval)
                now = time.perf_counter()
                self._record(t0 + self.interval, now)
        finally:
            self._stop.set()
            if self._on_gc in gc.callbacks:
                gc.callbacks.remove(self._on_gc)

    def _record(self, due: float, now: float) -> None:
        lag = (now - due) * 1000
        self.last_ms = lag
        self.max_ms = max(self.max_ms, lag)
        self._window_max = max(self._window_max, lag)
        if lag < self.warn_s * 1000:
            return
        ctx = self._context(due, now)
        ev = {"at": time.time(), "ms": round(lag), "context": ctx}
        self.stalls.append(ev)
        self._window_stalls.append(ev)
        self.stall_count += 1
        log.warning("事件循环卡顿 %.2f s：%s", lag / 1000, ctx)

    def _context(self, due: float, now: float) -> str:
        paused = sum(max(0.0, min(now, a + d) - max(due, a)) for a, d, _ in list(self.gc_pauses))
        parts = []
        if paused >= 0.3 * (now - due):
            parts.append(f"GC 停顿 {paused:.2f} s")
        shot = self._shot
        if shot is not None and shot[0] >= due:
            parts.append(shot[1])
        elif not parts:   # 监控线程也没能运行：某个 C 调用整段占着 GIL（或系统挂起），刚放开时通常还停在原处
            parts.append(f"GIL 被整段占用，放开时 {self._describe()}")
        self._shot = None
        return "；".join(parts)

    # ---------------- 抓现场（独立线程）----------------
    def _watch(self) -> None:
        taken = 0.0
        while not self._stop.wait(0.2):
            beat = self._beat
            if beat == taken or time.perf_counter() - beat < self.interval + self.warn_s * 0.6:
                continue
            taken = beat
            self._shot = (time.perf_counter(), self._describe())

    def _describe(self) -> str:
        names = {t.ident: t.name for t in threading.enumerate()}
        frames = sys._current_frames()
        main = frames.get(self._main_id)
        busy = []
        for tid, f in frames.items():
            if tid in (self._main_id, threading.get_ident()) or f.f_code.co_name in _IDLE:
                continue
            busy.append(f"{names.get(tid, tid)}[{_frames(f, 2)}]")
        out = []
        if main is not None:
            out.append("主循环空等 GIL" if main.f_code.co_name in ("select", "_poll") else f"主循环在 {_frames(main)}")
        if busy:
            out.append("忙碌线程 " + " | ".join(busy[:5]))
        return "；".join(out)

    def _on_gc(self, phase: str, info: dict) -> None:
        if phase == "start":
            self._gc_t0 = time.perf_counter()
            return
        d = time.perf_counter() - self._gc_t0
        if d >= 0.05:
            self.gc_pauses.append((self._gc_t0, d, info.get("generation", -1)))
            self.gc_max_ms = max(self.gc_max_ms, d * 1000)

    def drain(self) -> tuple[float, list[dict]]:
        """取出并清空上次以来的最大延迟（ms）与卡顿列表（每日自检按分钟归集）。"""
        m, st = self._window_max, self._window_stalls
        self._window_max, self._window_stalls = 0.0, []
        return m, st

    def snapshot(self) -> dict:
        return {"last": round(self.last_ms, 2), "max": round(self.max_ms, 2), "stalls": self.stall_count,
                "recent_stalls": list(self.stalls)[-5:], "gc_max": round(self.gc_max_ms, 1)}


# ---------------- GC ----------------
def tune_gc() -> None:
    """全量（第 2 代）回收要遍历全部存活对象：千万级对象时一次停顿约 2 s，且不论哪个线程触发都会停住整个进程。
    盘中只做年轻代（单次几十毫秒），全量回收改由 GcKeeper 在盘外做。仅 python -m app 调用，测试不改全局状态。"""
    gc.set_threshold(50_000, 10, 1_000_000)


class GcKeeper:
    """盘外每 EVERY_S 做一次全量回收；临近开盘与盘中不做。"""
    EVERY_S = 4 * 3600.0
    QUIET = (9 * 60 + 10, 16 * 60 + 10)  # ET 分钟

    def __init__(self):
        self.last = time.monotonic()

    def due(self, now_et) -> bool:
        m = now_et.hour * 60 + now_et.minute
        quiet = now_et.weekday() < 5 and self.QUIET[0] <= m < self.QUIET[1]
        return not quiet and time.monotonic() - self.last >= self.EVERY_S

    def collect(self) -> int:
        self.last = time.monotonic()
        t0 = time.perf_counter()
        n = gc.collect()
        log.info("盘外全量 GC：回收 %d 个对象，%.2f s", n, time.perf_counter() - t0)
        return n
