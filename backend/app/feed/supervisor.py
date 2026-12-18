"""上游 WebSocket 监督器：docs/specs/p1-feed-health.md 3.3 与 4.2（单机版）。

关闭码分流（夜航社推送契约，12-11 修订）：
- 1006/1008/1011/1012/1013 及其他非业务码：去相关抖动退避（D_base 500 ms、D_cap 15 s）后重连，会话里重新 subscribe。
- 4001：token 过期 → 清 token、换新 token 立即重连（连续 3 次仍 4001 → 熔断探活）。
- 4003：无权限 → 清 token 重查；/stream/token 返回 401/402/403（PermissionError）→ 停止重连并告警。
- 4409：同账户多连接冲突 → 告警，不盲目重连：租约失效 STAND_DOWN，否则 CONFLICT_4409 熔断 5 分钟后单次探活。
- 4009（仅 /v1/stream，当日出口上限）：当日停止重连，美东次日零点后恢复。
- 应用层心跳：服务端 JSON ping → 回 pong（由各 session 处理）；idle_timeout 内无任何帧即断开重连。
- 只有拿到 LeaderLease 才连接；日历门控关闭时不连接。
connector/session 由具体流提供，便于用本机回环服务端测试。
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any, Awaitable, Callable

from app.feed.health import D_BASE, HawkesPhiWatchdog, LeaderLease, decorrelated_backoff
from app.sources.router import SourceState

log = logging.getLogger(__name__)

FATAL_AUTH_CODES = {3000}
TOKEN_CODES = {4001, 4003}
DAILY_CAP_CODE = 4009
CIRCUIT_PROBE_S = 300.0
FORCE_GAP_S = 3.0  # 主动断开后等服务端释放旧连接，再连：否则同账户两条连接会触发 4409


def _seconds_to_et_midnight() -> float:
    from datetime import datetime, timedelta
    from app.timeutil import ET
    now = datetime.now(ET)
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)
    return max(60.0, (nxt - now).total_seconds())


def close_code(exc: BaseException) -> int | None:
    for attr in ("rcvd", "sent"):
        frame = getattr(exc, attr, None)
        if frame is not None and getattr(frame, "code", None):
            return frame.code
    return getattr(exc, "code", None)


class ForcedReconnect(Exception):
    """看门狗判定「连着但没数据」，主动断开重连重订。"""


class UpstreamSupervisor:
    def __init__(self, name: str, state: SourceState, lease: LeaderLease,
                 connector: Callable[[], Any], session: Callable[[Any, "UpstreamSupervisor"], Awaitable[None]],
                 *, gate: Callable[[], bool] = lambda: True, on_auth_expired: Callable[[], None] | None = None,
                 on_resync: Callable[[], Awaitable[None]] | None = None, watchdog: HawkesPhiWatchdog | None = None,
                 cooldown_4409: Callable[[], float] = lambda: 10.0 + random.uniform(0, 2.0),
                 gate_poll_s: float = 15.0, daily_cap_code: int | None = None,
                 until_next_day: Callable[[], float] | None = None):
        self.name, self.state, self.lease = name, state, lease
        self.connector, self.session = connector, session
        self.gate, self.on_auth_expired, self.on_resync = gate, on_auth_expired, on_resync
        self.watchdog = watchdog
        self.cooldown_4409 = cooldown_4409
        self.gate_poll_s = gate_poll_s
        self.daily_cap_code = daily_cap_code
        self.until_next_day = until_next_day or _seconds_to_et_midnight
        self.alerts: list[dict] = []
        self.fsm = "IDLE"
        self.last_close: int | None = None
        self.consecutive_4409 = 0
        self.consecutive_auth = 0
        self.gaps: list[dict] = []
        self.connects = 0
        self._stop = asyncio.Event()
        self._force = asyncio.Event()
        self._force_reason = ""
        self.forced = 0
        self.force_gap_s = FORCE_GAP_S
        self._gap_start: float | None = None

    async def _sleep(self, s: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), s)
        except asyncio.TimeoutError:
            pass

    def stop(self) -> None:
        self._stop.set()

    def force_reconnect(self, reason: str) -> bool:
        """事件循环线程调用：断开当前会话并重新订阅。不在会话中（退避 / 熔断 / 门控 / 无租约）→ False，交给原有流程，绝不绕过 4409 熔断。"""
        if self.fsm not in ("STREAMING", "CONNECTING") or self._force.is_set():
            return False
        self._force_reason = reason
        self._force.set()
        return True

    async def _run_session(self, ws) -> None:
        """会话与「强制重连」信号竞速。"""
        sess = asyncio.ensure_future(self.session(ws, self))
        force = asyncio.ensure_future(self._force.wait())
        try:
            await asyncio.wait({sess, force}, return_when=asyncio.FIRST_COMPLETED)
            if not sess.done():
                raise ForcedReconnect(self._force_reason)
            sess.result()
        finally:
            for f in (sess, force):
                if not f.done():
                    f.cancel()
            await asyncio.gather(sess, force, return_exceptions=True)

    # session 回调
    def frame(self) -> None:
        pass

    def event(self) -> None:
        if self.watchdog is not None:
            self.watchdog.on_event(time.time())

    async def resynced(self) -> None:
        """订阅成功：若有缺口，记录缺口并触发补缺（p1 3.2 等价做法）。"""
        self.state.status, self.fsm = "connected", "STREAMING"
        if self._gap_start is not None:
            dur = time.time() - self._gap_start
            if dur >= 30:
                self._alert(self.last_close, f"[{self.name}] 断流 {dur:.0f}s 后重连成功；断档内的推送不会重放，需按缺口标注")
            self.gaps.append({"start": self._gap_start, "end": time.time()})
            self.gaps = self.gaps[-50:]
            self._gap_start = None
            if self.on_resync is not None:
                asyncio.create_task(self.on_resync())

    async def run(self) -> None:
        delay = D_BASE
        while not self._stop.is_set():
            if not self.gate():
                self.fsm, self.state.status, self.state.detail = "CALENDAR_CLOSED", "idle", "日历门控：不在推送时段"
                if self.watchdog:
                    self.watchdog.suspend()
                await self._sleep(self.gate_poll_s)
                continue
            if not self.lease.acquire():
                self.fsm, self.state.status, self.state.detail = "NO_LEASE", "idle", "未持有租约（另一实例在运行）"
                await self._sleep(self.gate_poll_s)
                continue
            self.fsm, self.state.status = "CONNECTING", "connecting"
            self._force.clear()
            code, forced = None, False
            try:
                async with self.connector() as ws:
                    self.connects += 1
                    await self._run_session(ws)
                delay = D_BASE
            except asyncio.CancelledError:
                raise
            except ForcedReconnect as e:
                forced = True
                self.forced += 1
                self.state.detail = f"看门狗强制重连：{e}"
                log.warning("[%s] 强制断开并重新订阅：%s", self.name, e)
            except Exception as e:  # noqa: BLE001
                code = close_code(e)
                self.state.detail = f"{type(e).__name__}: {e}"[:200]
            if self._stop.is_set():
                break
            if not self.gate():
                continue  # 跨收盘退出，不记故障、不启动重连退避
            self.last_close = code
            if self._gap_start is None:
                self._gap_start = time.time()
            if self.state.status == "connected":
                self.state.status = "connecting"
            if forced:
                self.fsm = "FORCED_RECONNECT"
                await self._sleep(self.force_gap_s)
                continue
            if code == 4409:
                self.consecutive_4409 += 1
                self._alert(4409, "同账户多连接冲突（4409），停止盲目重连")
                if not self.lease.held:
                    self.fsm, self.state.status = "STAND_DOWN", "error"
                    return
                await self._circuit_open("4409 多连接冲突", fsm="CONFLICT_4409")
                continue
            self.consecutive_4409 = 0
            if self.daily_cap_code is not None and code == self.daily_cap_code:
                self._alert(code, "当日出口上限（4009），停到美东次日零点")
                self.fsm, self.state.status, self.state.detail = "DAILY_CAP", "error", "4009 当日上限，次日恢复"
                await self._sleep(self.until_next_day())
                continue
            if code in TOKEN_CODES:
                self.consecutive_auth += 1
                if self.on_auth_expired:
                    self.on_auth_expired()  # 下次 connector 换新 token；401/402/403 会以 PermissionError 落到下一分支
                if self.consecutive_auth >= 3:
                    await self._circuit_open(f"token 连续被拒 {code}")
                    continue
                self.fsm = "REAUTH"
                await self._sleep(0.2)
                continue
            if code in FATAL_AUTH_CODES:
                self.consecutive_auth += 1
                if self.consecutive_auth >= 3:
                    await self._circuit_open(f"鉴权被拒 {code}")
                    continue
            elif isinstance(self.state.detail, str) and self.state.detail.startswith("PermissionError"):
                self._alert(code, f"无推送权限，停止重连：{self.state.detail}")
                self.fsm, self.state.status = "STOPPED_NO_PERMISSION", "error"
                return
            else:
                self.consecutive_auth = 0
            self.fsm = "BACKOFF"
            delay = decorrelated_backoff(delay)
            await self._sleep(delay)

    def _alert(self, code, msg: str) -> None:
        log.error("[%s] %s", self.name, msg)
        self.alerts = [*self.alerts[-19:], {"ts": time.time(), "code": code, "msg": msg}]

    async def _circuit_open(self, why: str, fsm: str = "CIRCUIT_OPEN_FATAL") -> None:
        self.fsm, self.state.status, self.state.detail = fsm, "error", why
        await self._sleep(CIRCUIT_PROBE_S)
        self.consecutive_4409 = self.consecutive_auth = 0

    def snapshot(self) -> dict:
        out = {"fsm": self.fsm, "last_close": self.last_close, "connects": self.connects, "forced": self.forced, "alerts": self.alerts[-5:],
               "lease": {"held": self.lease.held, "epoch": self.lease.epoch}, "gaps": self.gaps[-10:]}
        if self.watchdog is not None:
            from datetime import datetime
            from app.timeutil import ET
            out["watchdog"] = self.watchdog.state(time.time(), datetime.now(ET))
        return out
