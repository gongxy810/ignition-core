"""夜航社推送（补充源，0 REST units）：无公式（数据搬运）。协议沿用旧项目实测：
POST {base}/stream/token → data.{token, flow_url, url, expires_in_seconds}；子协议 ["dataplus-v1", token]；
服务端 hello → 客户端 subscribe；服务端 JSON ping → 回 {"type":"pong"}。

两条连接（每个入口每账户只允许 1 条活跃连接，4409）：
- flow 连接（flow_url）：channel=flow，filter.tickers = SPX + SPXW + TICKERS + SCANNER_TICKERS → HIRO / LADDER / FEED / 扫描器方向。
  服务端拒绝（标的数超限等）→ 退回前 10 个（核心标的在前）。resync 帧：记日志、标状态，不清本地表。
- stream 连接（url）：同一条连接上 index-price ["SPX","VIX"] + stock-trades（扫描池除 SPX 外，≤ 20）。
  stock-trades 被拒只停该频道，不影响 SPX 指数价。期权盘口报价（option-quotes）不订阅，仍走 Moomoo。
防 4008 慢消费：接收协程只做 JSON 解析 + 入 asyncio 队列；回调（入库 / K 线 / 发布）在独立的分发协程里执行。
token 只放子协议头，URL 不带 query；token 永不写日志。客户端不主动发 ping，只回服务端 JSON ping。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Callable

import httpx

from app.config import Settings
from app.feed.health import HawkesPhiWatchdog, LeaderLease, session_of
from app.feed.supervisor import UpstreamSupervisor
from app.sources.router import SourceState
from app.timeutil import ET
from app.engine.vol_surface import day_minutes

log = logging.getLogger(__name__)
PROTOCOL = "dataplus-v1"
STOCK_SUB_ID = "ignition-core-stock"
FLOW_FALLBACK_N = 10
STOCK_MAX = 20
STOCK_SKIP_CONDITIONS = (2, 115)  # 乱序成交 / 零股成交
FLOW_SUB_ID = "ignition-core-flow"
INDEX_SUB_ID = "ignition-core-index"
IDLE_TIMEOUT_S = 40.0  # p1：40 s 无任何帧即断开


class StreamToken:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self.s = settings
        self._transport = transport
        self._data: dict | None = None
        self._exp = 0.0

    def clear(self) -> None:
        self._data, self._exp = None, 0.0

    async def get(self) -> dict:
        if self._data and time.time() < self._exp - 60:
            return self._data
        # 构造客户端会同步加载 SSL 证书（Windows 上约 0.3 s），放线程，不卡事件循环
        async with await asyncio.to_thread(
                lambda: httpx.AsyncClient(timeout=12.0, trust_env=False, transport=self._transport)) as c:
            r = await c.post(f"{self.s.DEALER_GEX_API_URL.rstrip('/')}/stream/token",
                             headers={"Authorization": f"Bearer {self.s.DEALER_GEX_API_KEY}"})
        if r.status_code in (401, 402, 403):
            raise PermissionError(f"HTTP {r.status_code} 无推送权限")
        r.raise_for_status()
        data = r.json().get("data") or {}
        if not data.get("token"):
            raise ValueError("stream/token 响应缺少 token")
        self._data, self._exp = data, time.time() + float(data.get("expires_in_seconds") or 600)
        return data


def flow_tickers(tickers: list[str], limit: int | None = None) -> list[str]:
    """SPX 展开为 SPX + SPXW（0DTE 周度）；去重保序；limit=None 不截断。"""
    out: list[str] = []
    for t in tickers:
        for x in (("SPX", "SPXW") if t.upper() == "SPX" else (t.upper(),)):
            if x not in out:
                out.append(x)
    return out if limit is None else out[:limit]


def stock_tickers(tickers: list[str]) -> list[str]:
    """stock-trades 订阅：除指数（SPX / VIX）外，去重保序，≤ 20。"""
    out: list[str] = []
    for t in tickers:
        t = t.upper()
        if t not in ("SPX", "SPXW", "VIX") and t not in out:
            out.append(t)
    return out[:STOCK_MAX]


def stock_rows(msg: dict) -> list[dict]:
    out = []
    for row in msg.get("rows") or []:
        if not isinstance(row, dict) or row.get("price_usd") is None or not row.get("ticker"):
            continue
        cond = row.get("condition")
        try:
            if cond is not None and int(cond) in STOCK_SKIP_CONDITIONS:
                continue
        except (TypeError, ValueError):
            pass
        out.append(row)
    return out


def _connect(url: str, token: str):
    from websockets.asyncio.client import connect
    return connect(url, subprotocols=[PROTOCOL, token], compression="deflate", ping_interval=None,
                   open_timeout=10, close_timeout=2, max_size=None)


def quote_budget(limit, rows_per_second):
    # Keep spare capacity for index-price and stock-trades on this socket.
    if rows_per_second > 4000:
        return max(6, limit // 12 * 6)
    if rows_per_second < 1500:
        return min(200, limit + 6)
    return limit


class NightwatchStreams:
    def __init__(self, settings: Settings, lease: LeaderLease, *, on_flow_rows: Callable[[list[dict]], None],
                 on_index_tick: Callable[[str, float, str], None], connect=_connect,
                 token: StreamToken | None = None, gate: Callable[[], bool] | None = None,
                 on_resync: Callable[[], Any] | None = None,
                 on_stock_trades: Callable[[list[dict]], None] | None = None,
                 quote_targets=None, on_option_quotes=None, now_fn=None):
        self.s = settings
        self.token = token or StreamToken(settings)
        self.quote_targets = quote_targets if settings.STREAM_OPTION_QUOTES_ENABLED else None
        self.on_option_quotes = on_option_quotes
        self.quote_state = 'pending' if self.quote_targets else 'off'
        self.quote_count = 0
        self.quote_limit = 18
        self.quote_active = 0
        self.now = now_fn or (lambda: datetime.now(ET))
        self.index_gate = gate or self._index_open
        self._connect = connect
        self.on_flow_rows, self.on_index_tick, self.on_stock_trades = on_flow_rows, on_index_tick, on_stock_trades
        self._q: asyncio.Queue | None = None
        self.flow_filter: list[str] = flow_tickers([*settings.TICKERS, *settings.scanner_tickers()])
        self.flow_fallback = False
        self.stock_list: list[str] = stock_tickers(settings.scanner_tickers()) if on_stock_trades else []
        self.stock_state = "off" if not self.stock_list else "pending"
        self.resyncs = 0
        self.last_resync: str | None = None
        self.trades_in = 0
        enabled = settings.NIGHTWATCH_ENABLED and bool(settings.DEALER_GEX_API_KEY)
        self.flow_state = SourceState("nightwatch_flow", enabled, "idle" if enabled else "disabled")
        self.index_state = SourceState("nightwatch_index", enabled, "idle" if enabled else "disabled")
        gate = gate or (lambda: session_of(datetime.now(ET)) not in ("closed", "maintenance"))
        self.flow = UpstreamSupervisor("flow", self.flow_state, lease, self._flow_conn, self._flow_session,
                                       gate=gate, on_auth_expired=self.token.clear, on_resync=on_resync,
                                       watchdog=HawkesPhiWatchdog(settings.FEED_MU_FLOW))
        self.index = UpstreamSupervisor("index", self.index_state, lease, self._index_conn, self._index_session,
                                        gate=self.index_gate, on_auth_expired=self.token.clear, daily_cap_code=4009,
                                        watchdog=HawkesPhiWatchdog(settings.FEED_MU_INDEX))
        self.rows_in = 0
        self.ticks_in = 0
        self.dropped_frames = {"flow": 0, "stock": 0}
        # 数据到达时间（monotonic），供看门狗判断「连着但没数据」：flow 按标的 + "*"（任意标的），index 按标的
        self.last_flow_at: dict[str, float] = {}
        self.last_index_at: dict[str, float] = {}
        self._tasks: list[asyncio.Task] = []

    def start(self) -> None:
        if not self.flow_state.enabled:
            return
        self._q = asyncio.Queue(maxsize=50_000)
        self._tasks = [asyncio.create_task(self._dispatch(), name="nw-dispatch"),
                       asyncio.create_task(self.flow.run(), name="nw-flow"),
                       asyncio.create_task(self.index.run(), name="nw-index")]

    def _put(self, kind: str, payload) -> None:
        if self._q is None or kind in ("index", "option"):  # 未 start（测试直接驱动会话）：同步回调
            self._handle(kind, payload)
            return
        try:
            self._q.put_nowait((kind, payload))
        except asyncio.QueueFull:
            self.dropped_frames[kind] = self.dropped_frames.get(kind, 0) + 1
            log.warning("夜航社分发队列已满，丢弃 1 帧 %s", kind)

    def _handle(self, kind: str, payload) -> None:
        if kind == "flow":
            self.on_flow_rows(payload)
        elif kind == "index":
            for t, px, at in payload:
                self.on_index_tick(t, px, at)
        elif kind == 'option' and self.on_option_quotes is not None:
            self.on_option_quotes(payload)
        elif kind == "stock" and self.on_stock_trades is not None:
            self.on_stock_trades(payload)

    async def _dispatch(self) -> None:
        assert self._q is not None
        batches = 0
        while True:
            batches += 1
            if batches % 16 == 0:
                await asyncio.sleep(0)
            kind, payload = await self._q.get()
            try:
                self._handle(kind, payload)
            except Exception as e:  # noqa: BLE001
                log.warning("夜航社 %s 分发失败: %s", kind, e)

    async def stop(self) -> None:
        self.flow.stop()
        self.index.stop()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    # ---------- flow ----------
    @asynccontextmanager
    async def _flow_conn(self):
        tok = await self.token.get()
        async with self._connect(str(tok["flow_url"]), str(tok["token"])) as ws:
            yield ws

    async def _flow_session(self, ws, sup: UpstreamSupervisor) -> None:
        hello = json.loads(await asyncio.wait_for(ws.recv(), 10.0))
        if hello.get("type") != "hello":
            raise ValueError("未收到 hello")
        tickers = self.flow_filter[:FLOW_FALLBACK_N] if self.flow_fallback else self.flow_filter
        await ws.send(json.dumps({"type": "subscribe", "id": FLOW_SUB_ID, "channel": "flow",
                                  "filter": {"tickers": tickers}}))
        subscribed = False
        while True:
            msg = json.loads(await asyncio.wait_for(ws.recv(), IDLE_TIMEOUT_S))
            kind = msg.get("type")
            if kind == "ping":
                await ws.send('{"type":"pong"}')
            elif kind == "subscribed" and msg.get("id") == FLOW_SUB_ID:
                subscribed = True
                await sup.resynced()
            elif kind == "subscribe_rejected":
                if not self.flow_fallback and len(self.flow_filter) > FLOW_FALLBACK_N:
                    self.flow_fallback = True  # 标的数超限等：退回前 10 个（核心在前）重订
                    log.warning("flow 订阅被拒（%s），退回前 %d 个标的", msg.get("reason"), FLOW_FALLBACK_N)
                    await ws.send(json.dumps({"type": "subscribe", "id": FLOW_SUB_ID, "channel": "flow",
                                              "filter": {"tickers": self.flow_filter[:FLOW_FALLBACK_N]}}))
                    continue
                raise PermissionError(f"flow 订阅被拒: {msg.get('reason')}")
            elif kind == "resync":  # 服务端要求重同步：记日志、标状态，不清本地表（aggregate_id 整行替换保证幂等）
                self.resyncs += 1
                self.last_resync = datetime.now(ET).isoformat()
                sup.state.detail = f"收到 resync（{msg.get('channel') or 'flow'}），继续按 aggregate_id 替换"
                log.info("flow resync：%s", {k: v for k, v in msg.items() if k != "token"})
            elif kind == "flow" and subscribed:
                rows = [r for r in msg.get("rows") or [] if isinstance(r, dict)]
                if rows:
                    self.rows_in += len(rows)
                    at = time.monotonic()
                    self.last_flow_at["*"] = at
                    for t in {str(x.get("ticker") or "").upper() for x in rows}:
                        self.last_flow_at["SPX" if t == "SPXW" else t] = at
                    sup.event()
                    self._put("flow", rows)

    # ---------- index-price ----------
    @asynccontextmanager
    async def _index_conn(self):
        tok = await self.token.get()
        async with self._connect(str(tok["url"]), str(tok["token"])) as ws:
            yield ws

    def _index_open(self):
        dt = self.now().astimezone(ET)
        return 570 <= dt.hour * 60 + dt.minute < 570 + day_minutes(dt.date(), 390)

    async def _index_session(self, ws, sup: UpstreamSupervisor) -> None:
        hello = json.loads(await asyncio.wait_for(ws.recv(), 10.0))
        if hello.get("type") != "hello":
            raise ValueError("未收到 hello")
        await ws.send(json.dumps({"type": "subscribe", "id": INDEX_SUB_ID, "channel": "index-price",
                                  "tickers": ["SPX", "VIX"] + (["NDX"] if self.s.NDX_ENABLED else [])}))
        if self.stock_list and self.stock_state != "rejected":
            await ws.send(json.dumps({"type": "subscribe", "id": STOCK_SUB_ID, "channel": "stock-trades",
                                      "tickers": self.stock_list}))
        active, rejected, due = set(), set(), 0.0
        sample_at, sample_rows = time.monotonic(), self.quote_count
        self.quote_active = 0
        while self.index_gate():
            if self.quote_targets and self.quote_state != 'rejected' and time.monotonic() >= due:
                now = time.monotonic()
                if active and now - sample_at >= 4:
                    rate = (self.quote_count - sample_rows) / (now - sample_at)
                    self.quote_limit = quote_budget(self.quote_limit, rate)
                sample_at, sample_rows = now, self.quote_count
                candidates = [s for s in self.quote_targets() if s not in rejected]
                want = set(candidates[:self.quote_limit])
                for op, contracts in [('unsubscribe', active - want), ('subscribe', want - active)]:
                    if contracts:
                        await ws.send(json.dumps({'type': op, 'id': 'ict-quotes', 'channel': 'option-quotes', 'contracts': sorted(contracts)}))
                active = want
                self.quote_active = len(active)
                due = time.monotonic() + (6 if want else 2)
            msg = json.loads(await asyncio.wait_for(ws.recv(), IDLE_TIMEOUT_S))
            kind = msg.get("type")
            if msg.get('channel') in ('option-quotes', 'option_quotes') or msg.get('id') == 'ict-quotes':
                if kind == 'data':
                    rows = [r for r in msg.get('rows') or [] if isinstance(r, dict)]
                    self.quote_count += len(rows)
                    self._put('option', rows)
                elif kind == 'subscribed':
                    self.quote_state = 'subscribed'
                elif kind in ('subscribe_rejected', 'error'):
                    codes = msg.get('contracts') or ([msg['contract']] if msg.get('contract') else [])
                    rejected.update(codes)
                    active.difference_update(codes)
                    if not codes:
                        self.quote_state = 'rejected'
                continue
            if kind == "ping":
                await ws.send('{"type":"pong"}')
            elif kind == "subscribed":
                if msg.get("id") == STOCK_SUB_ID or msg.get("channel") == "stock-trades":
                    self.stock_state = "subscribed"
                else:
                    await sup.resynced()
            elif kind in ("subscribe_rejected", "error") and (msg.get("id") == STOCK_SUB_ID
                                                              or msg.get("channel") == "stock-trades"):
                self.stock_state = "rejected"  # 只停 stock-trades，不影响 SPX 指数价
                log.warning("stock-trades 订阅被拒：%s", msg.get("reason") or kind)
            elif kind in ("subscribe_rejected", "error"):
                raise PermissionError(f"index-price 订阅被拒: {msg.get('reason') or kind}")
            elif kind == "data" and msg.get("channel") == "index-price":
                ticks = [(str(r["ticker"]), float(r["index_points"]), str(r["as_of"])) for r in msg.get("rows") or []
                         if isinstance(r, dict) and r.get("index_points") and r.get("as_of") and r.get("ticker")]
                if ticks:
                    self.ticks_in += len(ticks)
                    at = time.monotonic()
                    for t, _, _ in ticks:
                        self.last_index_at[t] = at
                    sup.event()
                    self._put("index", ticks)
            elif kind == "data" and msg.get("channel") == "stock-trades":
                rows = stock_rows(msg)
                if rows:
                    self.trades_in += len(rows)
                    self._put("stock", rows)

    def snapshot(self) -> dict:
        return {"flow": {**self.flow.snapshot(), "rows_in": self.rows_in, "tickers": len(self.flow_filter),
                         "fallback_10": self.flow_fallback, "resyncs": self.resyncs, "last_resync": self.last_resync,
                         "dropped_frames": dict(self.dropped_frames)},
                "index": {**self.index.snapshot(), "ticks_in": self.ticks_in,
                          "option_quotes": {"state": self.quote_state, "rows_in": self.quote_count,
                                            "contracts": self.quote_active, "limit": self.quote_limit},
                          "stock_trades": {"state": self.stock_state, "tickers": self.stock_list, "rows_in": self.trades_in}}}
