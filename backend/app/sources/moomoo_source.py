"""Moomoo OpenD 首选数据源：无公式（数据搬运）。重连退避沿用 docs/specs/p1-feed-health.md §3.3
去相关抖动 d_i = min(D_cap, U(D_base, 3·d_{i−1}))，D_base=500 ms，D_cap=15 s。

推送优先：subscribe(subscribe_push=True) + Handler 回调（QUOTE / K_1M / TICKER），不轮询。
不阻塞：
- 先用 asyncio TCP 探测 OpenD 端口，不可达就不构造 OpenQuoteContext（它的构造函数在不可达时会无限重试、卡住调用方）。
- 构造 / 订阅 / 历史 K 线请求都在 asyncio.to_thread 里做。
- SDK 回调跑在 SDK 自己的线程：只做字段搬运，入库交给 SqliteStore 队列（非阻塞），推送用 hub.publish_threadsafe。
绝不请求 US..SPX（config.moomoo_code 返回 None 的标的不订阅）。
"""
from __future__ import annotations

import time
from time import monotonic
import math
import threading
from datetime import datetime, timezone
import asyncio
import logging
import random
from typing import Any, Callable

from app.bus import Hub
from app.sources.bar_guard import audit_bar, valid_bar
from app.config import Settings
from app.sources.router import SourceState
from app.storage.klines import KlineStore, in_kline_session, normalize_bar
from app.timeutil import ET, parse_time_key, wall

log = logging.getLogger(__name__)

D_BASE, D_CAP = 0.5, 15.0
STALE_BAR_S = 90.0          # K 线推送的分钟末早于此 → 过期推送（回调积压所致），整条丢弃，交给历史接口补
STALE_TICK_S = 90.0         # 逐笔 / 报价晚到超过此值 → 不再发布
HEALTH_FAILS = 3            # 连续失败次数 + PUSH_QUIET_S 内没有任何推送，才认定连接已死
HEALTH_FAILS_MAX = 8        # 一直有推送（可能只是在消化积压）但连续失败这么多次 → 仍重连
PUSH_QUIET_S = 30.0
BACKLOG_WARN = 20_000       # SDK 回调队列积压告警线
BACKLOG_REBUILD = 100_000   # 积压到这个量级，排队的都是几分钟前的旧推送：重建连接清空，再补洞
BACKLOG_REBUILD_GAP_S = 300.0


def decorrelated_backoff(prev: float, rng: random.Random | None = None) -> float:
    """p1-feed-health 图 58：d_i = min(D_cap, U(D_base, d_{i−1}×3))。"""
    r = rng or random
    return min(D_CAP, r.uniform(D_BASE, max(D_BASE, prev * 3)))


def _rows(df) -> list[dict]:
    if df is None:
        return []
    if hasattr(df, "to_dict"):
        return df.to_dict("records")
    return list(df)


class MoomooSource:
    def __init__(self, settings: Settings, hub: Hub, klines: KlineStore | None,
                 *, sdk: Any = None, ctx_factory: Callable[..., Any] | None = None,
                 health_interval_s: float = 15.0):
        self.s = settings
        self.hub = hub
        self.klines = klines
        self._sdk = sdk
        self._ctx_factory = ctx_factory
        self.health_interval_s = health_interval_s
        self.state = SourceState("moomoo", settings.MOOMOO_ENABLED, "idle" if settings.MOOMOO_ENABLED else "disabled")
        self.ctx = None
        self.on_live = None  # callable(dt)：当日 1m K 线推送到达（回放 → 实盘切换）
        self._stop = asyncio.Event()
        self.code_to_ticker = {c: t for t in settings.quote_tickers() if (c := settings.moomoo_code(t))}
        self.live_bars = {}
        self._bar_lock = threading.Lock()
        self._quote_ts = {}
        self._trade_ts = {}
        self.counters = {"quote": 0, "kline": 0, "ticker": 0, "reconnects": 0, "tick_outliers": 0, "stale_bars": 0,
                         "stale_ticks": 0, "old_ctx_drops": 0, "health_fails": 0, "backlog": 0, "backlog_peak": 0}
        self.reconnect_log: list[dict] = []        # 最近的重连：{at, reason}
        self.on_connected: list = []               # callable(reconnect: bool)：订阅成功后在事件循环线程调用（补洞）
        self.last_bar_at: dict[str, float] = {}    # 标的 → 最近一次「未过期」K 线推送到达（monotonic），供看门狗
        self.last_push_at = 0.0
        self._gen = 0                              # 连接代次：旧连接回调线程里残留的推送一律丢弃
        self._connected_once = False
        self._wake = asyncio.Event()
        self._rebuild_reason = ""
        self._rebuilt_at = -1e9
        self.muted = False  # 当前数据源不是 Moomoo 时为 True：现价 / K 线推送不再写 quote/bar 话题（避免混源）

    # ---------------- SDK ----------------
    @property
    def sdk(self):
        if self._sdk is None:
            import moomoo  # 延迟导入：测试与无 OpenD 环境不触发 SDK 初始化
            self._quiet_sdk_log()
            self._sdk = moomoo
        return self._sdk

    @staticmethod
    def _quiet_sdk_log() -> None:
        """SDK 默认对每条推送写 2 行 DEBUG 日志（一天 700 万行 / 1 GB），直接拖垮回调线程；只留 WARNING。"""
        try:
            from moomoo.common.ft_logger import logger as sdk_log
            sdk_log.file_level = logging.WARNING
        except Exception as e:  # noqa: BLE001  SDK 内部结构变了也不影响行情
            log.info("调低 SDK 日志级别失败：%s", e)

    def backlog(self) -> int:
        """SDK 回调队列里还没处理的推送数（取不到 → 0）。"""
        try:
            return int(self.ctx._callback_executor.queue.qsize())
        except Exception:  # noqa: BLE001
            return 0

    async def probe(self) -> bool:
        try:
            _, w = await asyncio.wait_for(asyncio.open_connection(self.s.OPEND_HOST, self.s.OPEND_PORT),
                                          self.s.OPEND_PROBE_TIMEOUT_S)
            w.close()
            return True
        except (OSError, asyncio.TimeoutError):
            return False

    def _build_ctx(self):
        factory = self._ctx_factory or (lambda host, port: self.sdk.OpenQuoteContext(host=host, port=port))
        ctx = factory(self.s.OPEND_HOST, self.s.OPEND_PORT)
        sdk = self.sdk
        src = self
        self._gen += 1
        gen = self._gen

        def current() -> bool:
            if gen != src._gen:
                src.counters["old_ctx_drops"] += 1
                return False
            src.last_push_at = monotonic()
            return True

        # SDK parse_rsp_pb already returns records. Avoid creating a pandas
        # DataFrame for every frame on the single OpenD dispatch thread.
        def unpack(handler, parent, packet):
            parse = getattr(handler, "parse_rsp_pb", None)
            return parse(packet) if callable(parse) else parent.on_recv_rsp(packet)

        class _K(sdk.CurKlineHandlerBase):
            def on_recv_rsp(self, rsp_pb):
                ret, data = unpack(self, super(), rsp_pb)
                if ret == sdk.RET_OK and current():
                    src.on_kline_rows(_rows(data))
                return ret, data

        class _Q(sdk.StockQuoteHandlerBase):
            def on_recv_rsp(self, rsp_pb):
                ret, data = unpack(self, super(), rsp_pb)
                if ret == sdk.RET_OK and current():
                    src.on_quote_rows(_rows(data))
                return ret, data

        class _T(sdk.TickerHandlerBase):
            def on_recv_rsp(self, rsp_pb):
                ret, data = unpack(self, super(), rsp_pb)
                if ret == sdk.RET_OK and current():
                    src.on_ticker_rows(_rows(data))
                return ret, data

        for h in (_K(), _Q(), _T()):
            ctx.set_handler(h)
        codes = list(self.code_to_ticker)
        if codes:
            # extended_time：1m K 线含盘前 / 盘后（04:00–20:00），与补齐口径一致；默认 False 时 OpenD 只推常规时段
            ret, msg = ctx.subscribe(codes, [sdk.SubType.QUOTE, sdk.SubType.K_1M, sdk.SubType.TICKER],
                                     subscribe_push=True, extended_time=True)
            if ret != sdk.RET_OK:
                ctx.close()
                raise RuntimeError(f"OpenD 订阅失败: {msg}")
        return ctx

    def _health(self) -> bool:
        if self.ctx is None:  # reconnect() 已关闭
            return False
        ret, _ = self.ctx.get_global_state()
        return ret == self.sdk.RET_OK

    # ---------------- 主循环 ----------------
    async def run(self) -> None:
        if not self.state.enabled:
            return
        delay = D_BASE
        while not self._stop.is_set():
            self.state.status = "connecting"
            self._wake.clear()
            if not await self.probe():
                self.state.status, self.state.detail = "unreachable", f"{self.s.OPEND_HOST}:{self.s.OPEND_PORT} 不可达"
                delay = decorrelated_backoff(delay)
                await self._sleep(delay)
                continue
            try:
                self.ctx = await asyncio.to_thread(self._build_ctx)
            except Exception as e:  # noqa: BLE001
                self.state.status, self.state.detail = "error", str(e)
                delay = decorrelated_backoff(delay)
                await self._sleep(delay)
                continue
            self.state.status, self.state.detail = "connected", f"订阅 {len(self.code_to_ticker)} 个标的（推送）"
            log.info("OpenD 已连接，重新注册订阅 %d 个标的 × 3 类推送", len(self.code_to_ticker))
            delay = D_BASE
            self._fire_connected()
            reason = await self._watch()
            if reason:
                self.state.status, self.state.detail = "error", f"{reason}，重连"
                self._note_reconnect(reason)
            await self._close_ctx()

    def _fire_connected(self) -> None:
        again, self._connected_once = self._connected_once, True
        for cb in self.on_connected:
            try:
                cb(again)
            except Exception as e:  # noqa: BLE001
                log.warning("OpenD 连接监听器失败: %s", e)

    def _note_reconnect(self, reason: str) -> None:
        self.counters["reconnects"] += 1
        self.reconnect_log = [*self.reconnect_log[-49:], {"at": time.time(), "reason": reason}]
        log.warning("OpenD 重连 #%d：%s（回调积压 %d）", self.counters["reconnects"], reason, self.backlog())

    def _conn_id(self):
        try:
            return self.ctx.get_sync_conn_id()
        except Exception:  # noqa: BLE001
            return None

    async def _watch(self) -> str:
        """连接期间的健康检查；返回需要重连的原因（停止时返回空串）。
        12-17 的 29 次断线全部是单次健康请求 12 s 超时后由本机主动关闭：请求与推送共用一个忙碌的进程，超时不等于连接已死。"""
        fails, conn = 0, self._conn_id()
        while not self._stop.is_set():
            await self._sleep(self.health_interval_s)
            if self._stop.is_set():
                return ""
            if self._wake.is_set():
                self._wake.clear()
                return self._rebuild_reason or "强制重新订阅"
            if self.ctx is None:
                return "OpenD 地址变更"
            try:
                ok = await asyncio.to_thread(self._health)
            except Exception:  # noqa: BLE001
                ok = False
            n = self.counters["backlog"] = self.backlog()
            self.counters["backlog_peak"] = max(self.counters["backlog_peak"], n)
            if n > BACKLOG_WARN:
                log.warning("OpenD 推送回调积压 %d 条", n)
            if n > BACKLOG_REBUILD and monotonic() - self._rebuilt_at > BACKLOG_REBUILD_GAP_S:
                self._rebuilt_at = monotonic()
                return f"回调积压 {n} 条，清空旧推送"
            if ok:
                fails = 0
                cur = self._conn_id()
                if cur is not None and cur != conn:  # SDK 自己断线重连（已自动重订）：计数并补洞，不必再重建
                    conn = cur
                    self._note_reconnect("SDK 自动重连")
                    self._fire_connected()
                continue
            fails += 1
            self.counters["health_fails"] += 1
            quiet = monotonic() - self.last_push_at
            log.warning("OpenD 健康检查失败（连续 %d 次，%s，回调积压 %d）", fails,
                        f"{quiet:.0f} s 没有推送" if self.last_push_at else "尚无推送", n)
            if (fails >= HEALTH_FAILS and quiet >= PUSH_QUIET_S) or fails >= HEALTH_FAILS_MAX:
                return f"健康检查连续失败 {fails} 次"
        return ""

    def force_resubscribe(self, reason: str) -> bool:
        """事件循环线程调用（看门狗）：重建连接 = 清空旧推送 + 重新注册全部订阅，连上后触发补洞。未连接时 False（主循环本来就在重连）。"""
        if self.ctx is None or self.state.status != "connected" or self._wake.is_set():
            return False
        self._rebuild_reason = reason
        self._wake.set()
        return True

    async def _sleep(self, s: float) -> None:
        """等 s 秒；stop() 或 force_resubscribe() 提前唤醒。"""
        waits = {asyncio.ensure_future(self._stop.wait()), asyncio.ensure_future(self._wake.wait())}
        try:
            await asyncio.wait(waits, timeout=s, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for f in waits:
                f.cancel()

    async def _close_ctx(self) -> None:
        ctx, self.ctx = self.ctx, None
        self._gen += 1
        if ctx is not None:
            try:
                await asyncio.to_thread(ctx.close)
            except Exception:  # noqa: BLE001
                pass

    async def reconnect(self) -> None:
        """OpenD 地址变更：关闭当前连接；下一次健康检查失败后主循环按新 OPEND_HOST/PORT 重连。"""
        await self._close_ctx()

    async def stop(self) -> None:
        self._stop.set()
        await self._close_ctx()
        if self.state.enabled:
            self.state.status = "idle"

    # ---------------- 回调（SDK 线程）：只搬运，不计算 ----------------
    def on_kline_rows(self, rows: list[dict]) -> None:
        if self.muted:
            return
        for r in rows:
            t = self.code_to_ticker.get(r.get("code"))
            if not t or r.get("k_type") not in (None, "K_1M"):
                continue
            try:
                dt = parse_time_key(r["time_key"])
            except (KeyError, ValueError, TypeError):
                self.counters["stale_bars"] += 1
                continue
            bar = normalize_bar(t, {"time": wall(dt), "time_str": dt.strftime("%H:%M"), "open": r.get("open"),
                                    "high": r.get("high"), "low": r.get("low"), "close": r.get("close"),
                                    "volume": r.get("volume"), "price_source": "Moomoo OpenD"}, "moomoo")
            if not bar or not in_kline_session(t, bar["time"]):  # 夜盘不入库、不入图
                continue
            if self._stale_bar(dt):  # 积压的旧推送：是那一分钟的半成品，晚到会盖掉补齐来的定稿
                self.counters["stale_bars"] += 1
                continue
            if r.get("turnover") is not None:
                bar["turnover"] = r["turnover"]
            self.counters["kline"] += 1
            recv_ms = round(time.time() * 1000)
            source_stamp = r.get("update_time")
            try:
                source_ms = round(parse_time_key(str(source_stamp)).timestamp()*1000) if source_stamp else None
            except (ValueError, TypeError):
                source_ms = None
            bar.update(msg_type="CurKline", authoritative=True, recv_ts_ms=recv_ms,
                       event_ts_ms=source_ms, event_ms=recv_ms)
            accepted = self._push_bar(t, bar)
            if not accepted:
                live = self.live_bars.get(t)
                # A just-closed earlier minute may settle history, never the forming topic.
                if self.muted or not valid_bar(bar) or not live or bar["time"] >= live["time"]:
                    continue
            else:
                self.last_bar_at[t] = monotonic()
                if self.on_live is not None:
                    self.on_live(dt)
            if self.klines is not None:
                try:  # 入库只入队；失败不得影响实时推送（推送已在上面完成）
                    self.klines.upsert(t, dt.strftime("%Y-%m-%d"), bar)
                except Exception as e:  # noqa: BLE001
                    log.warning("%s K 线入库入队失败: %s", t, e)

    @staticmethod
    def _stale_bar(end: datetime) -> bool:
        """当日、且分钟末已过去 STALE_BAR_S 以上。非当日（休市时订阅补推的最后一根）不算。"""
        now = datetime.now(ET)
        return end.date() == now.date() and (now - end).total_seconds() > STALE_BAR_S

    @staticmethod
    def _stale_tick(stamp) -> bool:
        try:
            dt = datetime.fromisoformat(str(stamp))
        except ValueError:
            return False
        dt = dt.astimezone(ET) if dt.tzinfo else dt.replace(tzinfo=ET)
        now = datetime.now(ET)
        return dt.date() == now.date() and (now - dt).total_seconds() > STALE_TICK_S

    def _push_bar(self, t, bar):
        if self.muted or not valid_bar(bar):
            return False
        with self._bar_lock:
            last = self.live_bars.get(t)
            if last and bar["time"] < last["time"]:
                return False
            if last and bar["time"] == last["time"]:
                if (bar.get("event_ts_ms") is not None and last.get("event_ts_ms") is not None
                        and bar["event_ts_ms"]<last["event_ts_ms"]):
                    audit_bar(t,last,bar,"moomoo","source_timestamp_regression")
                    return False
                if bar.get("event_ms", 0) < last.get("event_ms", 0):
                    audit_bar(t, last, bar, "moomoo", "out_of_order")
                    return False
                if (bar.get("volume") is not None and last.get("volume") is not None
                        and bar["volume"] < last["volume"]):
                    audit_bar(t, last, bar, "moomoo", "volume_regression")
                    return False
            audit_bar(t, last, bar, "moomoo")
            self.live_bars[t] = bar
            self.hub.publish_threadsafe(f"bar:{t}", {"type":"bar","ticker":t,"bar":bar}, key="1m")
            return True

    def push_price(self, t, stamp, price, source):
        if self.muted or t not in self.code_to_ticker.values() or not stamp:
            return None
        try:
            dt = datetime.fromisoformat(str(stamp))
            dt = dt.astimezone(ET) if dt.tzinfo else dt.replace(tzinfo=ET)
            px = float(price)
            ts = dt.timestamp()
        except (ValueError, TypeError, OverflowError):
            return None
        if not math.isfinite(px) or px <= 0 or not -2 <= time.time() - ts <= 30:
            return None
        # Quote/Ticker prices remain available on their own channels.
        # Only CurKline may write the canonical OHLC, without price-based delay.
        return ts

    def on_quote_rows(self, rows: list[dict]) -> None:
        if self.muted:
            return
        for r in rows:
            t = self.code_to_ticker.get(r.get("code"))
            if not t:
                continue
            self.counters["quote"] += 1
            q = {k: r.get(k) for k in ("last_price", "open_price", "high_price", "low_price", "prev_close_price",
                                       "volume", "turnover", "data_date", "data_time")}
            stamp = f"{r['data_date']} {r['data_time']}" if r.get("data_date") and r.get("data_time") else None
            ts = self.push_price(t, stamp, q["last_price"], "OpenD quote")
            if stamp and (ts is None or ts < self._quote_ts.get(t, 0)):
                continue
            if ts:
                self._quote_ts[t] = ts
            q["ts"], q["source"] = ts or time.time(), "moomoo"
            self.hub.publish_threadsafe(f"quote:{t}", {"type": "quote", "ticker": t, "quote": q})

    def on_ticker_rows(self, rows: list[dict]) -> None:
        for r in rows:
            t = self.code_to_ticker.get(r.get("code"))
            if not t:
                continue
            self.counters["ticker"] += 1
            if self._stale_tick(r.get("time")):
                self.counters["stale_ticks"] += 1
                continue
            kind = str(r.get("type") or "UNKNOWN").upper()
            ts = self.push_price(t, r.get("time"), r.get("price"), "OpenD trade")
            if ts is None or ts < self._trade_ts.get(t, float("-inf")):
                self.counters["stale_ticks"] += 1
                continue
            self._trade_ts[t] = ts
            excluded = kind not in ("UNKNOWN", "AUTO_MATCH", "AUTOMATCH", "NORMAL")
            last = self.live_bars.get(t)
            if last and excluded and (float(r["price"]) < last["low"] or float(r["price"]) > last["high"]):
                self.counters["tick_outliers"] += 1
                candidate = dict(last, low=min(last["low"],float(r["price"])),
                                 high=max(last["high"],float(r["price"])), close=float(r["price"]),
                                 msg_type="Ticker", trade_cond=kind, odd_lot="ODD" in kind,
                                 volume=r.get("volume"), recv_ts_ms=round(time.time()*1000), event_ts_ms=round(ts*1000))
                audit_bar(t,last,candidate,"tick_diagnostic","excluded_from_ohlc")
            tk = {k: r.get(k) for k in ("time", "price", "volume", "turnover", "ticker_direction", "sequence", "type")}
            self.hub.publish_threadsafe(f"trade:{t}", {"type": "trade", "ticker": t, "trade": tk}, lossless=True)

    # ---------------- 请求-响应（线程池）----------------
    async def history_kline(self, ticker: str, start: str, end: str, ktype: str = "K_1M") -> list[dict]:
        code = self.s.moomoo_code(ticker)
        if code is None or self.ctx is None:
            return []

        def _req():
            sdk = self.sdk
            out, page_key = [], None
            while True:
                ret, df, page_key = self.ctx.request_history_kline(code, start=start, end=end,
                                                                   ktype=getattr(sdk.KLType, ktype), max_count=1000,
                                                                   page_req_key=page_key)
                if ret != sdk.RET_OK:
                    raise RuntimeError(str(df))
                out.extend(_rows(df))
                if page_key is None:
                    return out
        return await asyncio.to_thread(_req)
