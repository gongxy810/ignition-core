import asyncio
import logging
import time
from datetime import datetime, time as dtime
from concurrent.futures import ThreadPoolExecutor
from functools import partial

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel
from typing import Literal

from app.engine.flow_events import closed_minutes, flow_events
from app.timeutil import ET, wall, wall_to_utc

from .engine import Engine, Rejected, Snapshot, Strategy, session_end
from .store import Store

log = logging.getLogger(__name__)


class PaperService:
    def __init__(self, path, max_age_s):
        self.engine = Engine(Store(path), max_age_s)
        self.snapshots = {}
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="paper-trader")
        self._lane = asyncio.Lock()
        self._ready = False
        self._ticker = None
        self._markers: dict[str, tuple[int, list]] = {}  # 标的 → (series 最后分钟, 流向事件)
        self.quotes: dict = {}  # 合约代码 → quotes.Quote（持仓每 QUOTE_REFRESH_S 现拉一次）

    def flow_markers(self, flow, ticker):
        """主图同口径的流向事件（engine/flow_events，与 /api/signals 附加的 FLOW_* 一致），打 flow_marker 来源标签。
        只在 HIRO 分钟序列前进时重算（每分钟一次）。"""
        snap = flow.snapshot(ticker) if flow is not None else None
        series = (snap or {}).get("series") or [] if (snap or {}).get("status") == "ok" else []
        series = closed_minutes(series, wall(datetime.now(ET)))  # 不用未走完的分钟（防重绘）
        if not series:
            return []
        last = int(series[-1]["time"])
        cached = self._markers.get(ticker)
        if cached and cached[0] == last:
            return cached[1]
        day = datetime.fromtimestamp(wall_to_utc(last), ET).date().isoformat()
        out = [{"day": day, "ts": wall_to_utc(e["time"]) - 60, "confirmed_ts": wall_to_utc(e["time"]),
                "detector": "flow_events", "signal": e["signal"], "source": "flow_marker", "payload": e}
               for e in flow_events(series)]
        self._markers[ticker] = (last, out)
        return out

    def on_snapshot(self, ticker, rows, at):
        self.snapshots[ticker] = Snapshot(rows, at)

    def _call(self, method, args):
        if not self._ready:
            self.engine.store.initialize(Strategy().model_dump_json())
            self._ready = True
        return method(*args)

    async def call(self, method, *args):
        async with self._lane:
            try:
                return await asyncio.get_running_loop().run_in_executor(self._pool, partial(self._call, method, args))
            except Rejected as exc:
                raise HTTPException(409, str(exc)) from exc

    HEARTBEAT_S = 60.0
    QUOTE_REFRESH_S = 5.0  # OpenD 快照与链 / 扫描 / 曲面共享额度（约 60 次 / 30 s）：持仓每 5 s 一次 = 6 次 / 30 s

    async def refresh_quotes(self):
        """持仓合约现拉实时买卖价（OpenD 快照）。拉不到就保留旧值——过 15 s 引擎自然视为无报价。"""
        fetch = self.engine.fetch_quotes
        if fetch is None:
            return
        symbols = await self.call(self.engine.open_symbols)
        if symbols:
            self.quotes.update(await asyncio.to_thread(fetch, symbols))
        live = set(symbols)
        for k in [k for k in self.quotes if k not in live]:
            del self.quotes[k]

    async def run(self, analytics, replay, flow=None):
        # 信号源说明：Paper Bot 不走 WS / 事件总线，而是每秒在进程内读 analytics.events（模块 5 检测器的触发记录）。
        # 主图上的「流向事件」(FLOW_*) 由 /api/signals 请求时现算附加，Flow Pulse 是单独面板——二者都不进 analytics.events。
        log.info("Paper Bot 信号源：module5 = 进程内 analytics.events（模块 5 检测器）；flow_marker = 主图流向事件 "
                 "FLOW_*（由实时 HIRO 序列按 engine/flow_events 计算，%s）。每 1 s 轮询；Flow Pulse 面板不是信号源",
                 "已接入" if flow is not None else "未接入：无 flow 服务")
        last_beat, last_runs, last_quote = 0.0, None, 0.0
        loop = asyncio.get_running_loop()
        while True:
            try:
                signals = {} if replay.active() else {t: events[-24:] for t, events in tuple(analytics.events.items())}
                if not replay.active() and flow is not None:
                    t = self._ticker
                    if t:
                        marks = await asyncio.to_thread(self.flow_markers, flow, t)
                        signals[t] = sorted([*signals.get(t, []), *marks[-24:]], key=lambda e: e["ts"])
                if loop.time() - last_quote >= self.QUOTE_REFRESH_S:
                    last_quote = loop.time()
                    await self.refresh_quotes()
                await self.call(self.engine.tick, self.snapshots.copy(), signals, self.quotes.copy())
                if loop.time() - last_beat >= self.HEARTBEAT_S:
                    last_beat = loop.time()
                    last_runs = await self._heartbeat(analytics, replay, signals, last_runs)
            except Exception:
                log.exception("Paper Trader tick failed")
                await asyncio.sleep(5)
            await asyncio.sleep(1)

    async def _heartbeat(self, analytics, replay, signals, last_runs):
        """自动开仓开着且 signal_names 留空（= 接受任何信号）时，每分钟记一条：确认信号帧确实在进来、来源是否还在更新。"""
        cfg = await self.call(self.engine.configure)
        self._ticker = cfg["config"]["ticker"]
        runs = dict(getattr(analytics, "runs", {}) or {})
        if not cfg["enabled"] or cfg["config"]["signal_names"]:
            return runs
        t = cfg["config"]["ticker"]
        events = signals.get(t, [])
        latest = events[-1] if events else None
        by_src = {s: sum((e.get("source") or "module5") == s for e in events) for s in ("module5", "flow_marker")}
        age = f"{time.time() - latest['ts']:.0f} s 前" if latest and isinstance(latest.get("ts"), (int, float)) else "—"
        now = datetime.now(ET)
        end = session_end(now)
        in_rth = bool(end) and now.time() >= dtime(9, 30) and now < end
        alive = last_runs is None or runs.get("minute") != last_runs.get("minute")
        loop_state = ("在推进" if alive else "停滞（信号源断开？）") if in_rth else "非交易时段不判定"
        log.info("Paper Bot 心跳 %s：signal_names 留空 → 接受全部信号（来源 %s）；当日信号帧 %d 条 %s，最新 %s（%s）；"
                 "回放中=%s；analytics 分钟循环%s（runs=%s）",
                 t, ",".join(cfg["config"]["sources"]), len(events), by_src,
                 latest.get("signal") if latest else "无", age, replay.active(),
                 loop_state, runs)
        return runs

    def stop(self):
        self._pool.shutdown(wait=False, cancel_futures=True)


router = APIRouter(prefix="/api/paper", tags=["paper"])


def service(request: Request) -> PaperService:
    return request.app.state.paper


class Switch(BaseModel):
    enabled: bool


class Order(BaseModel):
    right: Literal["CALL", "PUT"]


class Close(BaseModel):
    trade_id: int


@router.get("/config")
async def config(request: Request):
    p = service(request)
    return await p.call(p.engine.configure)


@router.put("/config")
async def update(request: Request, config: Strategy):
    p = service(request)
    if config.ticker not in request.app.state.settings.TICKERS:
        raise HTTPException(422, "标的未配置在行情服务中")
    return await p.call(p.engine.configure, config)


@router.put("/enabled")
async def enabled(request: Request, switch: Switch):
    p = service(request)
    return await p.call(p.engine.configure, None, switch.enabled)


Source = Literal["module5", "flow_marker", "manual"]


@router.get("/state")
async def state(request: Request, limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
                source: Source | None = None):
    p = service(request)
    return await p.call(p.engine.state, limit, offset, source)


@router.get("/positions")
async def positions(request: Request):
    return (await state(request, 1, 0))["positions"]


@router.get("/history")
async def history(request: Request, limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
                  source: Source | None = None):
    return (await state(request, limit, offset, source))["history"]


@router.get("/stats")
async def stats(request: Request, source: Source | None = None):
    s = await state(request, 1, 0, source)
    return {**s["stats"], "by_source": s["stats_by_source"]}


@router.post("/test-order")
async def test_order(request: Request, order: Order):
    p = service(request)
    return await p.call(p.engine.test_order, p.snapshots.copy(), order.right, p.quotes.copy())


@router.post("/close")
async def close(request: Request, order: Close):
    p = service(request)
    return await p.call(p.engine.manual_close, p.snapshots.copy(), order.trade_id, p.quotes.copy())
