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
import math
import threading
from datetime import datetime, timezone
import asyncio
import logging
import random
from typing import Any, Callable

from app.bus import Hub
from app.config import Settings
from app.sources.router import SourceState
from app.storage.klines import KlineStore, in_kline_session, normalize_bar
from app.timeutil import ET, parse_time_key, wall

log = logging.getLogger(__name__)

D_BASE, D_CAP = 0.5, 15.0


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
        self.counters = {"quote": 0, "kline": 0, "ticker": 0, "reconnects": 0, "tick_outliers": 0}
        self._pending_out: dict[str, tuple[float, float]] = {}   # 待确认的离群价：ticker → (价, ts)
        self.muted = False  # 当前数据源不是 Moomoo 时为 True：现价 / K 线推送不再写 quote/bar 话题（避免混源）

    # ---------------- SDK ----------------
    @property
    def sdk(self):
        if self._sdk is None:
            import moomoo  # 延迟导入：测试与无 OpenD 环境不触发 SDK 初始化
            self._sdk = moomoo
        return self._sdk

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

        # SDK parse_rsp_pb already returns records. Avoid creating a pandas
        # DataFrame for every frame on the single OpenD dispatch thread.
        def unpack(handler, parent, packet):
            parse = getattr(handler, "parse_rsp_pb", None)
            return parse(packet) if callable(parse) else parent.on_recv_rsp(packet)

        class _K(sdk.CurKlineHandlerBase):
            def on_recv_rsp(self, rsp_pb):
                ret, data = unpack(self, super(), rsp_pb)
                if ret == sdk.RET_OK:
                    src.on_kline_rows(_rows(data))
                return ret, data

        class _Q(sdk.StockQuoteHandlerBase):
            def on_recv_rsp(self, rsp_pb):
                ret, data = unpack(self, super(), rsp_pb)
                if ret == sdk.RET_OK:
                    src.on_quote_rows(_rows(data))
                return ret, data

        class _T(sdk.TickerHandlerBase):
            def on_recv_rsp(self, rsp_pb):
                ret, data = unpack(self, super(), rsp_pb)
                if ret == sdk.RET_OK:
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
            delay = D_BASE
            while not self._stop.is_set():
                await self._sleep(self.health_interval_s)
                if self._stop.is_set():
                    break
                try:
                    ok = await asyncio.to_thread(self._health)
                except Exception:  # noqa: BLE001
                    ok = False
                if not ok:
                    self.state.status, self.state.detail = "error", "健康检查失败，重连"
                    self.counters["reconnects"] += 1
                    break
            await self._close_ctx()

    async def _sleep(self, s: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), s)
        except asyncio.TimeoutError:
            pass

    async def _close_ctx(self) -> None:
        ctx, self.ctx = self.ctx, None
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
            dt = parse_time_key(r["time_key"])
            bar = normalize_bar(t, {"time": wall(dt), "time_str": dt.strftime("%H:%M"), "open": r.get("open"),
                                    "high": r.get("high"), "low": r.get("low"), "close": r.get("close"),
                                    "volume": r.get("volume"), "price_source": "Moomoo OpenD"}, "moomoo")
            if not bar or not in_kline_session(t, bar["time"]):  # 夜盘不入库、不入图
                continue
            if r.get("turnover") is not None:
                bar["turnover"] = r["turnover"]
            self.counters["kline"] += 1
            if self.on_live is not None:
                self.on_live(dt)
            self._push_bar(t, bar)
            if self.klines is not None:
                try:  # 入库只入队；失败不得影响实时推送（推送已在上面完成）
                    self.klines.upsert(t, dt.strftime("%Y-%m-%d"), bar)
                except Exception as e:  # noqa: BLE001
                    log.warning("%s K 线入库入队失败: %s", t, e)

    def _push_bar(self, t, bar):
        with self._bar_lock:
            last = self.live_bars.get(t)
            if last and bar["time"] < last["time"]:
                return
            if last and bar["time"] == last["time"]:
                if bar.get("event_ms", 0) < last.get("event_ms", 0) and "event_ms" in bar:
                    return
                tick = "event_ms" in bar
                # K_1M owns volume and the official open. Tick and quote volumes
                # are not additive to K_1M. Preserve the newest timed close.
                merged = dict(last if tick else bar)
                if tick:
                    merged.update(high=max(last["high"], bar["high"]), low=min(last["low"], bar["low"]))
                else:
                    # K_1M 是该分钟高低点的权威来源：以它为准，只并入最近一笔已通过过滤的 tick 价，
                    # 让此前（过滤漏网的）脏 tick 抬高的 high / low 随官方 K 线一并修正
                    hi, lo = bar["high"], bar["low"]
                    if "event_ms" in last:
                        hi, lo = max(hi, last["close"]), min(lo, last["close"])
                    merged.update(high=hi, low=lo)
                if not tick and (last.get("volume") or 0) > (bar.get("volume") or 0):
                    merged["volume"] = last["volume"]  # 同一分钟成交量只增不减：迟到的旧 K_1M 快照不得回退
                recent = bar if tick else last
                if "event_ms" in recent:
                    merged.update(close=recent["close"], event_ms=recent["event_ms"],
                                  event_source=recent["event_source"])
                bar = merged
            self.live_bars[t] = bar
            self.hub.publish_threadsafe(f"bar:{t}", {"type": "bar", "ticker": t, "bar": bar}, key="1m")

    TICK_MAX_DEV = 0.004      # 相对当前分钟收盘价偏离 > 0.4% 视为离群（SPY 单分钟正常波动 < 0.2%）
    TICK_CONFIRM_S = 5.0

    def _plausible(self, t: str, px: float, ts: float) -> bool:
        """脏 Tick 过滤：偏离当前分钟收盘价过大的单笔先挂起，5 秒内被第二笔相近价确认才放行。
        （2026-12-15 15:52 SPY 一笔 697.58 脏价把 2m K 线拉出 690.68→697.58 长上影。）"""
        ref = (self.live_bars.get(t) or {}).get("close")
        if not ref or not math.isfinite(ref) or ref <= 0:
            return True
        if abs(px / ref - 1.0) <= self.TICK_MAX_DEV:
            self._pending_out.pop(t, None)
            return True
        pend = self._pending_out.get(t)
        if pend and abs(px / pend[0] - 1.0) <= self.TICK_MAX_DEV / 4 and 0 <= ts - pend[1] <= self.TICK_CONFIRM_S:
            self._pending_out.pop(t, None)
            return True
        self._pending_out[t] = (px, ts)
        self.counters["tick_outliers"] += 1
        return False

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
        if not self._plausible(t, px, ts):
            return None
        end = (wall(dt) // 60 + 1) * 60
        if in_kline_session(t, end):
            bar = normalize_bar(t, dict(time=end, time_str=datetime.fromtimestamp(end, timezone.utc).strftime("%H:%M"),
                                open=px, high=px, low=px, close=px, volume=None, price_source=source), source)
            if bar:
                self._push_bar(t, dict(bar, event_ms=round(ts * 1000), event_source=source))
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
            self.push_price(t, r.get("time"), r.get("price"), "OpenD trade")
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
