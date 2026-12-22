import asyncio
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel
from typing import Literal

from .engine import Engine, Rejected, Snapshot, Strategy
from .store import Store

log = logging.getLogger(__name__)


class PaperService:
    def __init__(self, path, max_age_s):
        self.engine = Engine(Store(path), max_age_s)
        self.snapshots = {}
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="paper-trader")
        self._lane = asyncio.Lock()
        self._ready = False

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

    async def run(self, analytics, replay):
        # 信号源说明：Paper Bot 不走 WS / 事件总线，而是每秒在进程内读 analytics.events（模块 5 检测器的触发记录）。
        # 主图上的「流向事件」(FLOW_*) 由 /api/signals 请求时现算附加，Flow Pulse 是单独面板——二者都不进 analytics.events。
        log.info("Paper Bot 信号源：进程内 analytics.events（模块 5 检测器），每 1 s 轮询；"
                 "主图流向事件 FLOW_* 与 Flow Pulse 不在此源内")
        last_beat, last_runs = 0.0, None
        loop = asyncio.get_running_loop()
        while True:
            try:
                signals = {} if replay.active() else {t: events[-24:] for t, events in tuple(analytics.events.items())}
                await self.call(self.engine.tick, self.snapshots.copy(), signals)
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
        runs = dict(getattr(analytics, "runs", {}) or {})
        if not cfg["enabled"] or cfg["config"]["signal_names"]:
            return runs
        t = cfg["config"]["ticker"]
        events = signals.get(t, [])
        latest = events[-1] if events else None
        age = f"{time.time() - latest['ts']:.0f} s 前" if latest and isinstance(latest.get("ts"), (int, float)) else "—"
        alive = last_runs is None or runs.get("minute") != last_runs.get("minute")
        log.info("Paper Bot 心跳 %s：signal_names 留空 → 接受全部信号；当日信号帧 %d 条，最新 %s（%s）；"
                 "回放中=%s；analytics 分钟循环%s（runs=%s）",
                 t, len(events), latest.get("signal") if latest else "无", age, replay.active(),
                 "在推进" if alive else "停滞（信号源断开？）", runs)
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


@router.get("/state")
async def state(request: Request, limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
    p = service(request)
    return await p.call(p.engine.state, limit, offset)


@router.get("/positions")
async def positions(request: Request):
    return (await state(request, 1, 0))["positions"]


@router.get("/history")
async def history(request: Request, limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
    return (await state(request, limit, offset))["history"]


@router.get("/stats")
async def stats(request: Request):
    return (await state(request, 1, 0))["stats"]


@router.post("/test-order")
async def test_order(request: Request, order: Order):
    p = service(request)
    return await p.call(p.engine.test_order, p.snapshots.copy(), order.right)


@router.post("/close")
async def close(request: Request, order: Close):
    p = service(request)
    return await p.call(p.engine.manual_close, p.snapshots.copy(), order.trade_id)
