"""HTTP / WebSocket 入口：无公式（编排）。

请求处理只做：读内存状态，或把 SQLite 读放到 to_thread；写全部交给 SqliteStore 写线程队列。
事件循环延迟由 LoopMonitor 实测（单次 > 1.5 s 打 WARNING 并带现场），`/api/health` 暴露。
大响应（矩阵 / 曲面 / 逐笔 / 期权流）的计算与 JSON 编码都在线程里完成（_offload），事件循环只发送字节。
"""
from __future__ import annotations

import asyncio
import sys
import contextlib
import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response

from app.bus import Hub
from app.config import PROJECT_ROOT, Settings, check_data_root, get_settings
from app.db.sqlite_store import SqliteStore
from app.sources.moomoo_source import MoomooSource
from app.sources.nightwatch import NightwatchClient
from app.sources.router import CAPABILITIES, SourceRouter
from app.storage.klines import KlineStore, overlay_live_bar
from app.feed.health import LeaderLease
from app.ops.loop_monitor import GcKeeper, LoopMonitor
from app.services.chain_service import ChainService
from app.paper_trader.service import PaperService, router as paper_routes
from app.paper_trader.quotes import opend_fetcher, settlement_spot
from app.services.orderflow_service import OrderflowService, run_sweep_migration
from app.services.spx_bars import IndexBarBuilder
from app.services.spx_gap_fill import SpxGapFiller
from app.sources.nightwatch_stream import NightwatchStreams
from app.services.analytics_service import AnalyticsService
from app.services.dealer_gex_service import DealerGexService, in_session
from app.services.exposure_service import ExposureService
from app.services.micro_service import MicroService
from app.services.feed_watchdog import FLOW_LIMIT_S, KLINE_LIMIT_S, Channel, FeedWatchdog
from app.services.flow_archive import FlowArchiver
from app.services.kline_backfill import KlineBackfill
from app.services.session_health import CORE as HEALTH_CORE, SessionHealth
from app.services.heatmap_service import HeatmapService
from app.services.structure_service import StructureService
from app.services.replay_service import ReplayService
from app.services.terminal_state import TerminalStore, data_time
from app.services.tape_service import TapeService
from app.services.time_sales_service import TimeSalesService
from app.services.uoa_service import UoaService
from app.services.flow_panel_service import FlowPanelService
from app.services.vol_surface_service import VolSurfaceService
from app.services.vendor_heatmap import VendorHeatmap
from app.engine.vol_surface import parse_events
from app.scanner.service import ScannerService
from premarket_gex.service import PremarketService
from app.timeutil import ET, wall
from app.engine.clock import last_session_day
from app.engine.flow_events import live_flow_events
from app.engine.heatmap_profile import heatmap_profile
from app.engine.hiro_view import hiro_view
from app.providers.base import ProviderError
from app.providers.manager import ProviderManager

log = logging.getLogger(__name__)


async def _json_body(request: Request) -> dict:
    try:
        b = await request.json()
    except ValueError:
        return {}
    return b if isinstance(b, dict) else {}


def _encode(obj) -> bytes:
    """与 JSONResponse 同口径；先走 C 编码器，遇到非基础类型才逐个转换（避免对整棵树跑 Python 层的 jsonable_encoder）。"""
    kw = dict(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    try:
        return json.dumps(obj, default=jsonable_encoder, **kw).encode("utf-8")
    except TypeError:  # 非基础类型的键
        return json.dumps(jsonable_encoder(obj), **kw).encode("utf-8")


async def _offload(fn, *a, **kw) -> Response:
    """计算 + 编码都在线程里。"""
    body = await asyncio.to_thread(lambda: _encode(fn(*a, **kw)))
    return Response(body, media_type="application/json")


WS_INLINE_ITEMS = 20  # 批次更大时编码放线程


async def _ws_send(sock: WebSocket, msg: dict, n: int) -> None:
    dump = lambda: json.dumps(msg, separators=(",", ":"), ensure_ascii=False)  # noqa: E731
    await sock.send_text(dump() if n <= WS_INLINE_ITEMS else await asyncio.to_thread(dump))


class _BootClock:
    """启动分段计时：每段 >= 0.3 s 记一条，结束时汇总（排查「重启 22 秒」卡在 lifespan 哪一步）。"""

    def __init__(self):
        self.t0 = self.t = time.monotonic()
        self.parts: list[tuple[str, float]] = []

    def mark(self, name: str) -> None:
        now = time.monotonic()
        self.parts.append((name, now - self.t))
        self.t = now

    def done(self) -> None:
        slow = ", ".join(f"{n} {d:.1f}s" for n, d in self.parts if d >= 0.3) or "无"
        logging.getLogger("app.boot").info("lifespan 启动用时 %.1f s（>=0.3 s 的段：%s）", time.monotonic() - self.t0, slow)


def _build_watchdog(s: Settings, *, moomoo, streams, backfill, gapfill, providers) -> FeedWatchdog:
    core = [t for t in HEALTH_CORE if t in s.TICKERS]
    opend = [t for t in core if s.moomoo_code(t) is not None]

    def oldest_bar() -> float | None:
        return None if any(t not in moomoo.last_bar_at for t in opend) else min(moomoo.last_bar_at[t] for t in opend)

    return FeedWatchdog([
        Channel("kline_spx", "SPX K 线", KLINE_LIMIT_S, lambda: streams.last_index_at.get("SPX"),
                streams.index.force_reconnect, gapfill.force,
                lambda: "SPX" in core and "SPX" not in opend and streams.index_state.enabled),
        Channel("kline_opend", "/".join(opend) + " K 线", KLINE_LIMIT_S, oldest_bar, moomoo.force_resubscribe,
                lambda day: backfill.force(opend, day),
                lambda: bool(opend) and moomoo.state.enabled and not moomoo.muted),
        Channel("flow", "期权逐笔", FLOW_LIMIT_S, lambda: streams.last_flow_at.get("*"), streams.flow.force_reconnect,
                enabled=lambda: streams.flow_state.enabled)])


def _save_terminal(s: Settings, terminal: TerminalStore, dealer, chain, analytics) -> None:
    """盘中每分钟（线程）：关键价位 / 预期波动的最新一份落盘 = 收盘后 / 重启后的终态。"""
    if not in_session(datetime.now(ET)):
        return
    for t in s.TICKERS:
        lv = dealer.levels(t)
        if not (lv and lv.get("status") == "ok") and s.moomoo_code(t) is not None:
            lv = chain.levels(t)
        terminal.save("levels", t, lv)
        terminal.save("em", t, analytics.em.get(t))


async def _analytics_loop(analytics: AnalyticsService, s: Settings, each_minute=None) -> None:
    """每 60 s 分钟任务、每 SIGNAL_EVAL_S 信号评估；计算都在 to_thread。"""
    loop = asyncio.get_running_loop()
    async def minutes():
        while True:
            started = loop.time()
            await analytics.minute_job()
            if each_minute is not None:
                await asyncio.to_thread(each_minute)
            await asyncio.sleep(max(1, 60 - (loop.time() - started)))

    async def scan(tickers):
        while True:
            started = loop.time()
            await analytics.signal_job(tickers)
            await asyncio.sleep(max(0.05, s.SIGNAL_EVAL_S - (loop.time() - started)))

    core = [t for t in ("SPX", "SPY", "QQQ") if t in s.TICKERS]
    others = [t for t in s.TICKERS if t not in core]
    async with asyncio.TaskGroup() as group:
        group.create_task(minutes())
        if core and others:
            group.create_task(scan(core))
            group.create_task(scan(others))
        else:
            group.create_task(scan(None))


def create_app(settings: Settings | None = None, *, start_sources: bool = True,
               moomoo_kwargs: dict | None = None, nightwatch_kwargs: dict | None = None,
               chain_kwargs: dict | None = None, stream_kwargs: dict | None = None,
               replay_flow: bool = True, dealer_kwargs: dict | None = None,
               analytics_kwargs: dict | None = None, analytics_loop: bool = True,
               replay_closed: bool = True, replay_kwargs: dict | None = None,
               scanner_kwargs: dict | None = None, scanner_loop: bool = True,
               provider_kwargs: dict | None = None, backfill_kwargs: dict | None = None) -> FastAPI:
    s = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        check_data_root(s)
        loop = asyncio.get_running_loop()
        boot = _BootClock()
        # XNYS 日历首次构造约 1.5 s（pandas），放线程预热；之后 is_trading_day 走 lru_cache，不卡事件循环
        from app.engine.clock import _calendar
        await asyncio.to_thread(_calendar)
        boot.mark("calendar")
        kw = dict(checkpoint_interval_s=s.SQLITE_CHECKPOINT_INTERVAL_S, batch_max=s.SQLITE_WRITE_BATCH_MAX,
                  batch_window_ms=s.SQLITE_WRITE_BATCH_WINDOW_MS)
        main_db = await asyncio.to_thread(SqliteStore(s.sqlite_path, **kw).start)
        boot.mark("main_db")
        kdb = await asyncio.to_thread(SqliteStore(s.chart_prices_path, **kw).start)
        boot.mark("kline_db")
        klines = KlineStore(kdb, s.lake_dir)
        await asyncio.wrap_future(klines.ensure_schema())
        hub = Hub()
        hub.bind_loop(loop)
        moomoo = MoomooSource(s, hub, klines, **(moomoo_kwargs or {}))
        # httpx 客户端构造会同步加载 SSL 证书（Windows 上约 0.3 s），放线程池，不卡事件循环
        nw = await asyncio.to_thread(lambda: NightwatchClient(s, **(nightwatch_kwargs or {})))
        lease = LeaderLease(s.data_root)
        chain = ChainService(s, hub, moomoo, **(chain_kwargs or {}))
        # 行情 / 期权链数据源（moomoo | ibkr | webull，可运行时切换）；夜航社不在其中
        providers = ProviderManager(s, hub, moomoo, klines=klines, **(provider_kwargs or {}))
        providers.providers["moomoo"].chain_fetch = chain._fetch_moomoo
        chain.providers = providers
        providers.listeners.append(chain.kick)
        flow_universe = list(dict.fromkeys([*s.TICKERS, *s.scanner_tickers()]))  # 扫描池也接实时期权流（0 units）
        flow = OrderflowService(hub, main_db, tickers=flow_universe, r=s.RATE_R, q_of=s.div_yield,
                                delta_lookup=chain.delta_lookup, publish_s=s.ORDERFLOW_PUBLISH_S,
                                snapshot_dir=s.data_root / "cache" / "orderflow",
                                spill_dir=s.data_root / "cache" / "flow_spill")  # 引擎快照：重启只补增量
        await asyncio.wrap_future(flow.ensure_schema())
        boot.mark("flow_schema")
        backfill = KlineBackfill(s, hub, klines, providers, **(backfill_kwargs or {}))  # 当前券商补齐 K 线（0 units）
        await asyncio.wrap_future(backfill.ensure_schema())
        providers.listeners.append(backfill.kick)
        boot.mark("backfill_schema")
        terminal = await asyncio.to_thread(TerminalStore, s.data_root)
        boot.mark("terminal")
        spx = IndexBarBuilder(hub, klines)
        ndx = IndexBarBuilder(hub, klines, "NDX") if s.NDX_ENABLED else None
        gapfill = SpxGapFiller(s, hub, klines, providers=providers)  # 本地 → 免费补齐
        spx.on_gap = gapfill.kick
        replay = ReplayService(s, main_db, klines, **(replay_kwargs or {}))
        flow.on_live = replay.mark_live
        moomoo.on_live = replay.mark_live

        def on_index_tick(t, px, as_of):
            if t == "VIX":  # 顶栏 VIX 读数（夜航社 index-price，0 units）
                hub.publish("quote:VIX", {"type": "quote", "ticker": "VIX",
                                          "quote": {"last_price": px, "as_of": as_of, "source": "nightwatch_index"}})
                return
            if ndx is not None and t == 'NDX':
                ndx.on_tick(t, px, as_of)
                return
            spx.on_tick(t, px, as_of)
            replay.mark_live(datetime.now(ET))

        def on_stock_trades(rows: list[dict]) -> None:
            """stock-trades 最新成交价：OpenD 断线（或其报价 > 15 s 未更新）时接管 quote:{T}，主图 / 扫描器保持实时现价。"""
            last: dict[str, dict] = {}
            for r in rows:
                last[str(r["ticker"]).upper()] = r
            opend_ok = moomoo.state.status == "connected"
            for t, r in last.items():
                prev = hub.latest(f"quote:{t}")
                pq = (prev or {}).get("quote") or {}
                if opend_ok and pq.get("source") != "nightwatch_stock_trades":
                    try:
                        if time.time() - float(pq.get("ts") or 0) < 15:
                            continue
                    except (TypeError, ValueError):
                        continue
                reported = r.get("reported_at")
                if reported:
                    ts = moomoo.push_price(t, reported, r["price_usd"], "nightwatch_stock_trades")
                    if ts is None or ts < float(pq.get("ts") or 0):
                        continue
                else:
                    ts = time.time()
                hub.publish(f"quote:{t}", {"type": "quote", "ticker": t, "quote": {
                    "last_price": float(r["price_usd"]), "prev_close_price": pq.get("prev_close_price"),
                    "as_of": reported, "ts": ts, "source": "nightwatch_stock_trades"}})

        vol = VolSurfaceService(s, hub, klines, replay, moomoo, chain)  # 规格 3.1 / 3.2 实时曲面（0 units）
        chain.listeners.append(vol.on_chain)

        def on_flow_rows(rows: list[dict]) -> None:
            flow.submit_rows(rows)
            vol.on_rows(rows)  # 近 30 秒成交回归（O(1) 入队）

        streams = NightwatchStreams(s, lease, on_flow_rows=on_flow_rows, on_index_tick=on_index_tick,
                                    on_stock_trades=on_stock_trades, quote_targets=vol.fallback.targets,
                                    on_option_quotes=vol.fallback.offer, **(stream_kwargs or {}))
        dealer = DealerGexService(s, hub, nw, **(dealer_kwargs or {}))
        analytics = AnalyticsService(s, hub, klines, flow, chain, main_db, dealer=dealer, **(analytics_kwargs or {}))
        await asyncio.wrap_future(analytics.ensure_schema())
        boot.mark("analytics_schema")
        chain.listeners.append(analytics.on_chain)
        vendor_heatmap = VendorHeatmap(s, hub, nw)
        analytics.vendor_heatmap = vendor_heatmap
        expo = ExposureService(s, hub, main_db, chain, klines, busy=lambda: replay.status == "loading")  # 规格 1.1 五种敞口 / 动态头寸 / 历史快照
        chain.listeners.append(expo.on_chain)
        analytics.positions_fn = lambda t: expo._state.get(t)   # 5.4 本地 VEX 的订单流 Q̂（只读已有状态）
        micro = MicroService(s, hub, main_db, klines, expo)
        micro.iv_hist_fn = lambda t: analytics._iv_hist.get(t, ())
        vol.rnd.walls_fn = micro.wall_inputs   # Flow Pulse / Liq-Flex / 高阶 Greeks（只读，并入单体）
        chain.listeners.append(micro.on_chain)
        structure = StructureService(s, expo, klines, chain, providers=providers, moomoo=moomoo)  # 规格 1.2 结构点位（0 units）
        chain.listeners.append(structure.on_chain)
        micro.smile_fn = vol.surface_view            # 3.txt §2.3：个股 call_rich 取同标的同期限微笑
        micro.wing_days_fn = vol.wing_tod_days       # §2.5：有效双翼 TOD 天数门控
        vol.levels_fn = structure.expiry_levels      # §2.1：指定 expiry 微笑联结同期限 PW/ZG/CW
        heatmap = HeatmapService(s, hub, expo, klines, surface=lambda t: analytics.surface.get(t),
                                 busy=lambda: replay.status == "loading")  # 规格 1.3 时空热力图（0 units）
        analytics.structure, analytics.expo, analytics.heatmap = structure, expo, heatmap
        for filler in (backfill, gapfill):
            filler.listeners += [replay.on_bars_filled, analytics.invalidate_history]

        def last_close(t: str) -> float | None:
            days = klines.days(t) if not in_session(datetime.now(ET)) else []
            return klines.session_close(t, days[-1]) if days else None
        chain.spot_fallback = last_close
        if replay_closed:
            replay.start()  # 后台线程：休市 / 盘前回放上一个完整交易日（只读本地，0 units）
        tape = TapeService(s, replay, analytics, hub, chain)
        time_sales = TimeSalesService(s, hub, tape, flow_universe)  # 规格 2.1 逐笔面板（0 units）
        time_sales.start()
        uoa = UoaService(s, hub, main_db, replay, flow_universe, chain)  # 规格 2.2 异动扫描（0 units）
        if start_sources:
            tape.warm(s.TICKERS, after=flow.core_ready)  # 后台低优先级：只预热核心标的，其余按需
        scanner = ScannerService(s, hub, nw, klines=klines, moomoo=moomoo, dealer=dealer, flow=flow,
                                 analytics=analytics, replay=replay, **(scanner_kwargs or {}))
        scanner.chain = chain
        premarket = PremarketService(s, moomoo, klines)
        router = SourceRouter({"moomoo": moomoo.state, "nightwatch": nw.state,
                               "nightwatch_flow": streams.flow_state, "nightwatch_index": streams.index_state})
        boot.mark("services")
        flow_panel = FlowPanelService(s, hub, main_db, replay, flow, flow_universe)  # 规格 2.3 三层面板（0 units）
        flow.sink = flow_panel  # 必须在 flow.start 之前接上
        flow_panel.start(after=tape.warmed, backfill=start_sources)
        lag = LoopMonitor()
        watchdog = _build_watchdog(s, moomoo=moomoo, streams=streams, backfill=backfill, gapfill=gapfill, providers=providers)
        moomoo.on_connected.append(lambda again: watchdog.reconnected("kline_opend") if again else backfill.kick())
        session = SessionHealth(s.data_root / "cache" / "session_health", flow=flow, main_db=main_db, kdb=kdb, moomoo=moomoo,
                                streams=streams, loop=lag, watchdog=watchdog, gc_keeper=GcKeeper())
        tasks = [asyncio.create_task(lag.run(), name="loop-lag")]
        boot.mark("panel+health")
        flow.replay_listeners += [tape, uoa]       # 启动回放旁路：同一次 json.loads 喂逐笔簿 / 异动扫描
        flow.start(replay_today=replay_flow, core=s.WARM_TICKERS, lazy=start_sources)  # 非核心标的按需加载
        if start_sources:
            tasks.append(asyncio.create_task(moomoo.run(), name="moomoo"))
            tasks.append(asyncio.create_task(chain.run(), name="chain"))
            tasks.append(asyncio.create_task(providers.run(), name="provider-poll"))
            tasks.append(asyncio.create_task(gapfill.run(), name="spx-gap-fill"))
            tasks.append(asyncio.create_task(backfill.run(), name="kline-backfill"))
            boot.mark("sources")
            await nw.restore()
            boot.mark("nw_restore")
            if s.HEATMAP_ENABLED:
                tasks.append(asyncio.create_task(vendor_heatmap.run(), name='vendor-heatmap'))
            tasks.append(asyncio.create_task(dealer.run(), name="dealer-gex"))
            tasks.append(asyncio.create_task(nw.discover(), name="nw-discover"))  # 免费：月度余量 + 能力
            streams.start()
            expo.start(after=tape.warmed)  # 后台线程，排在 HIRO 回放、逐笔簿预热之后，不拖慢首屏
            structure.start(after=tape.warmed)
            heatmap.start(after=tape.warmed)
            uoa.start(after=tape.warmed)
            vol.start(after=tape.warmed)
            tasks.append(asyncio.create_task(watchdog.run(), name="feed-watchdog"))
            tasks.append(asyncio.create_task(session.run(), name="session-health"))
            threading.Thread(target=run_sweep_migration, args=(main_db, lambda: in_session(datetime.now(ET))),
                             name="flow-sweep-migrate", daemon=True).start()
        boot.mark("start_tasks")
        boot.done()
        if analytics_loop:
            tasks.append(asyncio.create_task(_analytics_loop(
                analytics, s, lambda: _save_terminal(s, terminal, dealer, chain, analytics)), name="analytics"))
        if scanner_loop:
            tasks.append(asyncio.create_task(scanner.run(), name="scanner"))
        if start_sources:
            tasks.append(asyncio.create_task(premarket.run(), name="premarket-gex"))
        app.state.__dict__.update(settings=s, main_db=main_db, kdb=kdb, klines=klines, hub=hub, moomoo=moomoo,
                                  nightwatch=nw, router=router, lag=lag, started_at=time.time(), lease=lease,
                                  chain=chain, flow=flow, spx=spx, streams=streams, dealer=dealer,
                                  analytics=analytics, replay=replay, tape=tape, scanner=scanner, providers=providers, gapfill=gapfill,
                                  backfill=backfill, terminal=terminal, exposures=expo, structure=structure,
                                  heatmap=heatmap, time_sales=time_sales, uoa=uoa,
                                  flow_panel=flow_panel, vol=vol, vendor_heatmap=vendor_heatmap, micro=micro,
                                  watchdog=watchdog, session_health=session, premarket=premarket)
        archiver = FlowArchiver(s, main_db, keep_days=s.FLOW_LIVE_KEEP_DAYS)
        app.state.archiver = archiver
        if start_sources and s.FLOW_ARCHIVE_ENABLED:
            tasks.append(asyncio.create_task(archiver.run(), name="flow-archive"))
        paper = PaperService(s.data_root / "paper_trades.db", max(60, s.CHAIN_INTERVAL_S + 60))
        app.state.paper = paper
        paper.engine.fetch_quotes = opend_fetcher(moomoo)          # 成交 / 盯市：≤ 15 s 的实时买卖价
        paper.engine.underlying_close = settlement_spot(klines)    # 到期结算：标的常规时段收盘价
        chain.snapshot_listener = paper.on_snapshot
        if start_sources:
            tasks.append(asyncio.create_task(paper.run(analytics, replay, flow), name="paper-trader"))
        # SQLite reads and feed processing compete for the GIL on Windows.
        previous_interval = sys.getswitchinterval()
        sys.setswitchinterval(min(previous_interval, 0.001))
        try:
            yield
        finally:
            sys.setswitchinterval(previous_interval)
            t_stop = time.monotonic()

            async def step(name, fn, *a, **kw):
                """每一步关闭动作互相隔离：任何一步抛错 / 卡住都不能跳过最后的写队列排空与 DB 关闭（否则逐笔流丢失）。"""
                try:
                    r = fn(*a, **kw)
                    if asyncio.iscoroutine(r):
                        await r
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    logging.getLogger("app.shutdown").exception("关闭步骤失败：%s", name)

            async def tstep(name, fn, *a, **kw):
                await step(name, asyncio.to_thread, fn, *a, **kw)

            # 1) 先断上游入口（不再产生新的逐笔流），2) 引擎线程排空 + 存快照 + 把剩余行送进写队列，
            # 3) 互不依赖的服务并行停止，4) 最后关库：写线程把队列一次事务排空 → TRUNCATE checkpoint
            await step("archiver", archiver.stop)  # 先停归档：不再向写线程排删除批次
            await step("streams", streams.stop)
            await tstep("orderflow", flow.stop, timeout=None)
            if start_sources:
                await tstep("session_health", session.tick)
            for svc in (chain, gapfill, backfill, dealer, vendor_heatmap, scanner, premarket):
                await step(type(svc).__name__, svc.stop)
            await asyncio.gather(
                tstep("providers", providers.stop), tstep("vol", vol.stop), tstep("flow_panel", flow_panel.stop),
                tstep("uoa", uoa.stop), tstep("tape", tape.stop), tstep("time_sales", time_sales.stop), tstep("heatmap", heatmap.stop),
                tstep("structure", structure.stop), tstep("exposures", expo.stop), step("moomoo", moomoo.stop))
            await step("spx", spx.close)
            if ndx is not None:
                await step("ndx", ndx.close)
            await step("lease", lease.release)
            for t in tasks:
                t.cancel()
            for t in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
            paper.stop()
            await step("nightwatch", nw.aclose)
            await tstep("kline_db", kdb.close, timeout=None)
            await tstep("main_db", main_db.close, timeout=None)
            logging.getLogger("app.shutdown").info("优雅关闭完成，用时 %.1f s", time.monotonic() - t_stop)

    app = FastAPI(title="ignition-core", lifespan=lifespan)
    app.include_router(paper_routes)

    def st():
        return app.state

    @app.get("/api/health")
    async def health():
        return await _offload(_health_view)

    def _health_view() -> dict:
        a = st()
        return {
            "ok": True, "uptime_s": round(time.time() - a.started_at, 1),
            "sources": a.router.snapshot(), "moomoo_counters": a.moomoo.counters,
            "nightwatch_units": {"used": a.nightwatch.units_used, "by_bucket": a.nightwatch.units_by_bucket,
                                 "caps": {k: a.nightwatch.cap(k) for k in ('default','dealer_gex','heatmap')},
                                 "total_cap": a.settings.NIGHTWATCH_DAILY_UNITS, "non_heatmap_cap": a.settings.NIGHTWATCH_DAILY_UNITS // 5},
            "stores": {"main": a.main_db.snapshot(), "klines": a.kdb.snapshot()},
            "hub": {"subscribers": a.hub.subscriber_count, "published": a.hub.published},
            "loop_lag_ms": a.lag.snapshot(),
            "warmup": {"flow": a.flow.snap_stats, "flow_core_ready": a.flow.core_ready.is_set()},
            "kline_backfill": a.backfill.state,
            "flow_archive": getattr(app.state, "archiver", None) and app.state.archiver.state,
            "exposures": a.exposures.health(),
            "structure": a.structure.health(),
            "pressure_map": a.heatmap.health(),
            "vendor_heatmap": a.vendor_heatmap.health(),
            "time_sales": a.time_sales.health(),
            "uoa": a.uoa.health(),
            "flow_panel": a.flow_panel.health(),
            "vol_surface": a.vol.health(),
            "rnd": a.vol.rnd.health(),
            "replay": {"day": a.replay.day, "status": a.replay.status, "active": a.replay.active(), "pending": list(a.replay.pending)},
            "spx_gap_fill": {**a.gapfill.state, "gaps_seen": a.spx.gaps_seen},
        }

    @app.get("/api/session-health")
    async def session_health_view(day: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$")):
        """每日数据自检：缺失分钟、写库失败 / 补录、WAL 峰值、OpenD 重连、最大循环卡顿，以及能否计入样本外。只读，0 units。"""
        return await _offload(st().session_health.view, day)

    @app.get("/api/tickers")
    async def tickers():
        a = st()
        out = []
        for t in a.settings.TICKERS:
            has_mm = a.settings.moomoo_code(t) is not None
            caps = {c: a.router.resolve(c, ticker_has_moomoo=has_mm) for c in CAPABILITIES}
            # 只有实时源（非本地历史库）在线才算 live；离线标的前端置灰
            live = caps["quote"]["status"] == "ok" or (
                t == "SPX" and caps["index_cash_spx"]["source"] not in (None, "local"))
            out.append({"ticker": t, "moomoo_code": a.settings.moomoo_code(t), "has_volume": t != "SPX",
                        "live": live, "capabilities": caps})
        return {"tickers": out}

    # ---------------- 行情 / 期权链数据源切换 ----------------
    @app.get("/api/provider/status")
    async def provider_status(probe: bool = False):
        m = st().providers
        if probe:
            await m.probe()
        return m.status()

    @app.post("/api/provider/probe")
    async def provider_probe(request: Request):
        body = await _json_body(request)
        m = st().providers
        name = str(body.get("provider") or m.active_name).lower()
        if name not in m.providers:
            raise HTTPException(400, f"未知数据源: {name}")
        return {"probe": await m.probe(name), "status": m.status()}

    @app.post("/api/provider/switch")
    async def provider_switch(request: Request):
        body = await _json_body(request)
        try:
            return await st().providers.switch(str(body.get("provider") or ""), body.get("config") or {},
                                               force=bool(body.get("force")))
        except ProviderError as e:
            raise HTTPException(400, str(e)) from e

    @app.get("/api/sources")
    async def sources():
        return {"capabilities": CAPABILITIES, "states": st().router.snapshot()}

    @app.get("/api/klines/days")
    async def kline_days(ticker: str):
        return {"ticker": ticker.upper(), "days": await st().klines.adays(ticker)}

    @app.get("/api/klines")
    async def klines(ticker: str, day: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$")):
        a = st()
        t = ticker.upper()
        if t not in a.settings.TICKERS:
            raise HTTPException(404, f"未配置的标的 {t}")
        if day is None:
            days = await a.klines.adays(t)
            if not days:
                return {"ticker": t, "day": None, "bars": [], "status": "unavailable"}
            day = days[-1]
        bars = overlay_live_bar(await a.klines.abars(t, day), a.hub.latest(f"bar:{t}", "1m"), day, t)
        a.backfill.request(t, day)  # 该日不完整 → 后台用当前券商补齐，完成后推送 klines:{T}
        return await _offload(lambda: {"ticker": t, "day": day, "bars": bars, "status": "ok" if bars else "unavailable",
                                       "has_volume": t != "SPX"})

    @app.post("/api/admin/shutdown")
    async def admin_shutdown(request: Request):
        if request.client is None or request.client.host not in ("127.0.0.1", "::1"):
            raise HTTPException(403, "仅限本机")
        server = getattr(app.state, "uvicorn_server", None)
        if server is None:
            raise HTTPException(409, "非 python -m app 启动，无法自停")
        server.should_exit = True
        return {"ok": True, "detail": "正在关闭：排空写队列 → TRUNCATE checkpoint"}

    @app.post("/api/admin/reload-triggers")
    async def admin_reload_triggers(request: Request):
        """从 SQLite 重载当日触发时间线（回放预览写入 / --clean-preview 清理后调用）。仅限本机。"""
        if request.client is None or request.client.host not in ("127.0.0.1", "::1"):
            raise HTTPException(403, "仅限本机")
        return await asyncio.to_thread(st().analytics.reload_triggers)

    @app.get("/api/feed-health")
    async def feed_health():
        return await _offload(_feed_health_view)

    def _feed_health_view() -> dict:
        a = st()
        return {"watchdog": a.watchdog.snapshot(), "streams": a.streams.snapshot(), "moomoo": a.router.snapshot().get("moomoo"),
                "chain": {"runs": a.chain.runs, "errors": a.chain.last_error, "timeouts": a.chain.timeouts, "restarts": a.chain.restarts,
                          "ok_age_s": {k: round(time.monotonic() - v, 1) for k, v in a.chain.last_ok.items()}},
                "orderflow": {"rows": a.flow.rows_processed, "bad_rows": a.flow.bad_rows, "gaps": a.flow.gaps[-10:],
                              "write": a.flow.write_stats},
                "nightwatch": {"discover": a.nightwatch.discover_info, "not_modified_304": a.nightwatch.not_modified,
                               "halted_day": a.nightwatch.halted_day, "last_codes": a.nightwatch.last_codes,
                               "degraded": {k: v[1] for k, v in a.nightwatch.degraded.items()}},
                "dealer_gex": {"requests": a.dealer.requests, "errors": a.dealer.last_error,
                               "units": a.nightwatch.units_by_bucket.get("dealer_gex", 0),
                               "cap": a.nightwatch.cap("dealer_gex")},
                "analytics": {"runs": a.analytics.runs, "errors": a.analytics.errors}}

    def _ticker(t: str) -> str:
        t = t.upper()
        if t not in st().settings.TICKERS:
            raise HTTPException(404, f"未配置的标的 {t}")
        return t

    def _replay(t: str) -> dict | None:
        """休市 / 盘前：上一个完整交易日的回放结果（窗口内或没有回放时为 None）。"""
        rp = getattr(st(), "replay", None)
        return rp.get(t) if rp is not None else None

    def _tag(d: dict, t: str) -> dict:
        return {**d, "replay": st().replay.meta(t)}

    @app.get("/api/flow")
    async def flow_snapshot(ticker: str, series: bool = True, mode: str = "total", next_expiry: bool = False,
                            all_trades: bool = False):
        """规格 2.3：HIRO（全期限 + 0DTE、Call/Put、5/15/60m 窗口）与 Market Tide（含 OTM Only、Δ 加权）。
        实时无数据且处于休市 / 盘前时，回放上一个完整交易日（同一引擎，replay 字段标明）。"""
        t = _ticker(ticker)
        snap = st().flow.snapshot(t)
        if snap is None or snap.get("status") != "ok":
            rp = _replay(t)
            if rp and (rp.get("flow") or {}).get("status") == "ok":
                snap = _tag(rp["flow"], t)
        if snap is None:
            ok = st().router.resolve("option_flow")["status"] == "ok"
            return {"ticker": t, "status": "waiting" if ok else "unavailable"}
        if mode not in ("total", "put_call"):
            raise HTTPException(400, "mode ∈ total|put_call")
        return await _offload(hiro_view, snap, series, mode, next_expiry, all_trades)

    def _levels_for(t: str) -> dict:
        """真实 dealer-gex 优先（核心三标的盘中 60 s + 08:30–09:30 预热 1 次）；没有 → Moomoo 链估算（SPY/QQQ）。"""
        a = st()
        is_dealer = t in a.settings.dealer_gex_tickers()
        lv = a.dealer.levels(t) if is_dealer else None
        if lv is not None and lv.get("status") == "ok":
            return lv
        if a.settings.moomoo_code(t) is None:  # SPX：做市商分布只认 dealer-gex（链只用于曲面 / 合约）
            return lv or {"ticker": t, "status": ("pending" if a.nightwatch.state.enabled else "no_source") if is_dealer
                          else "no_source", "source": "nightwatch_dealer_gex",
                          "detail": f"dealer-gex 盘中每 {a.settings.DEALER_GEX_INTERVAL_S:g} s 拉取（08:30 起预热 1 次）"}
        return a.chain.levels(t)

    def _levels_or_last(t: str) -> dict:
        """实时 → 最近交易日终态 → 本地回放。休市时，接近收盘的终态优先于收盘后用链重算的估算值。"""
        lv = _levels_for(t)
        ok = lv.get("status") == "ok"
        now = datetime.now(ET)
        if ok and (in_session(now) or str(lv.get("source", "")).startswith("nightwatch_dealer_gex")):
            return lv
        term = st().terminal.view("levels", t)
        tday = term["replay"]["day"] if term else ""
        if term and tday == last_session_day(now) and (not ok or term["replay"]["asof"][11:16] >= "15:45"):
            return term
        if ok:
            return lv
        rp = _replay(t)
        if rp and (rp.get("levels") or {}).get("status") == "ok" and (rp.get("day") or "") >= tday:
            return _tag(rp["levels"], t)
        return term or lv

    def _dealer_by_strike(lv: dict) -> dict | None:
        nodes = [n for n in lv.get("nodes") or [] if n.get("net_gex_usd") is not None]
        if not nodes:
            return None
        nodes.sort(key=lambda n: n["strike"])
        return {"strike": [n["strike"] for n in nodes], "gex_usd_1pct": [n["net_gex_usd"] for n in nodes],
                "basis": "dealer-gex net_gex_usd（夜航社真实做市商分布）"}

    @app.get("/api/levels")
    async def levels(ticker: str):
        """模块 1.2 关键点位 + MAG/SUP/RES（module3-5 §0 U1–U3）；SPX 用 dealer-gex（U4）。"""
        t = _ticker(ticker)
        lv = _levels_or_last(t)
        out = {k: v for k, v in lv.items() if k != "by_strike"}
        if "labels" not in out:
            from app.engine.labels import labels_from_chain
            out["labels"] = labels_from_chain(lv)
        return out

    @app.get("/api/surface")
    async def surface(ticker: str):
        """module3-5 §3.1/§3.2 曲面与偏度；附最近到期日 OTM 表。休市 → 回放日最后一帧本地链重算（同一公式）。"""
        t = _ticker(ticker)
        return await _offload(st().tape.surface, t, st().analytics.surface_view(t))

    @app.get("/api/strike-ladder")
    async def strike_ladder(ticker: str = "", symbol: str = "", mode: str = "realtime", rows: int = 10):
        """module2 §2.1/§2.3：按行权价分桶的期权成交（realtime=最近 5 分钟 / day=当日）；oi=Moomoo 链 OI。"""
        t = _ticker(symbol or ticker)
        if mode not in ("realtime", "day", "oi"):
            raise HTTPException(400, "mode ∈ realtime|day|oi")
        return await _offload(st().tape.strike_ladder, t, mode, max(1, min(rows, 20)))

    @app.get("/api/feed")
    async def option_feed(ticker: str = "", symbol: str = "", limit: int = 100, min_usd: float = 0.0):
        """module2 §2.1：近期期权逐笔（四级分类器方向、权利金、Δ）；休市回放上一交易日。"""
        t = _ticker(symbol or ticker)
        return await _offload(st().tape.feed, t, max(1, min(limit, 500)), max(0.0, min_usd))

    @app.get("/api/orderflow/tape")
    async def orderflow_tape(ticker: str = "", symbol: str = "", contract: str = "", limit: int = 300,
                             min_usd: float = 0.0):
        """规格 2.1：逐笔成交明细（四级分类、strict / full 双轨）+ 全日标签分布；实时增量走 WS 主题 tape:{T}。"""
        t = _ticker(symbol or ticker)
        return await _offload(st().time_sales.view, t, contract, max(1, min(limit, 1000)), max(0.0, min_usd))

    @app.get("/api/flow/panel")
    async def flow_panel_view(ticker: str, window: int = 0, otm_only: bool = False):
        """规格 2.3：HIRO（美元 / 股数、Call / Put / 0DTE）+ Market Tide（NCP / NPP / 净额 / Δ 加权）分钟序列 + 量程表。
        ticker 可为标的或篮子（SP500、ALL）；window ∈ 0（日内累计）|5|15|60 分钟；实时采样点走 WS 主题 flowpanel:{ticker}。"""
        t = ticker.strip().upper()
        if t not in st().flow_panel.keys():
            raise HTTPException(404, f"未配置的标的 {t}")
        if window not in (0, 5, 15, 60):
            raise HTTPException(400, "window ∈ 0|5|15|60")
        return await _offload(st().flow_panel.view, t, window=window, otm_only=otm_only)

    def _vol_at(day: str, at: str) -> datetime | None:
        rp = st().replay
        if not day and rp.active() and (start_sources or at):
            day = rp.day or ''
        if not day and not at:
            return None
        try:
            dt = datetime.strptime(f"{day} {at or '16:00'}", '%Y-%m-%d %H:%M').replace(tzinfo=ET)
            if not 570 <= dt.hour * 60 + dt.minute <= 960:
                raise ValueError
            return dt
        except ValueError as exc:
            raise HTTPException(400, '回放需指定交易日 YYYY-MM-DD 和美东时间 09:30–16:00') from exc

    @app.get("/api/vol/surface")
    async def vol_surface_view(ticker: str, day: str = "", at: str = "", expiry: str = ""):
        """规格 3.1：各到期日隐含远期 / q_HTB / R² / 去美式化盘口 IV / eSSVI 参数 / 无套利核验 + 期限结构；实时走 WS 主题 volsurf:{T}。
        expiry=YYYY-MM-DD：只返回该期限微笑，并附同一 expiry 的 PW / ZG / CW（levels）。"""
        return await _offload(st().vol.surface_view, _ticker(ticker), _vol_at(day, at), expiry or None)

    @app.get("/api/vol/rnd")
    async def vol_rnd(ticker: str, expiry: str = "", dte: int | None = Query(None, ge=0),
                      n: int = Query(1000, ge=64, le=10000), low: float = Query(0.25, gt=0, lt=1),
                      high: float = Query(2.50, gt=1, le=10), left: float = Query(-0.10, gt=-1, lt=0),
                      right: float = Query(0.10, gt=0, le=5), day: str = "", at: str = ""):
        """4.1：expiry 或精确日历 dte；low/high 为远期倍数，left/right 为相对现货的收益率。"""
        if expiry and dte is not None:
            raise HTTPException(400, "到期日和剩余天数只能选一个")
        return await st().vol.rnd.query(_ticker(ticker), _vol_at(day, at), expiry=expiry, dte=dte,
                                        n=n, low=low, high=high, left=left, right=right)

    @app.get("/api/vol/cone")
    async def vol_cone_view(ticker: str, event: str = "", move: float | None = None, day: str = "", at: str = ""):
        """规格 3.2：YZ / GK 波动率锥、恒定期限 ATM IV、VRP、事件方差剥离。
        event = 公布日:BMO|DMH|AMC（不给则用 VOL_EVENTS）；move = 历史平均事件跳空（%），给定时反推除事件基础波动率。"""
        ev = None
        if event:
            try:
                ev = parse_events(f"*:{event}")["*"][0]
            except (KeyError, ValueError) as e:
                raise HTTPException(400, "event 格式：YYYY-MM-DD:BMO|DMH|AMC") from e
        if move is not None and not 0 < move < 100:
            raise HTTPException(400, "move ∈ (0, 100)")
        return await _offload(st().vol.cone_view, _ticker(ticker), ev, None if move is None else move / 100, _vol_at(day, at))

    @app.get("/api/vol/micro")
    async def vol_micro_view(ticker: str, season: int = 15, day: str = "", at: str = ""):
        """规格 3.2：Tilt / Richness / Flex / Shear / Liquidity 日内序列 + 13 个半小时段季节性；实时走 WS 主题 volmicro:{T}。"""
        if season not in (15, 30, 45):
            raise HTTPException(400, "season ∈ 15|30|45")
        return await _offload(st().vol.micro_view, _ticker(ticker), season, _vol_at(day, at))

    @app.get("/api/scanner/uoa")
    async def scanner_uoa(ticker: str = "", types: str = "", limit: int = 300, min_usd: float = 0.0):
        """规格 2.2：异动扫描（Sweep / Split / Block / 多腿策略 + 开平仓概率）；实时增量走 WS 主题 uoa:{T}（可订阅 uoa:*）。"""
        t = ticker.strip().upper()
        if t and t not in st().uoa.tickers:
            raise HTTPException(404, f"未配置的标的 {t}")
        ty = [x.strip().upper() for x in types.split(",") if x.strip()]
        return await _offload(st().uoa.view, t, ty, max(1, min(limit, 1000)), max(0.0, min_usd))

    _quotes_cache: dict = {}

    def _quotes_work() -> list[dict]:
        a = st()
        out = []
        for t in a.settings.TICKERS:
            q = a.hub.latest(f"quote:{t}")
            last = prev = None
            src = None
            if q:
                last, prev = q["quote"].get("last_price"), q["quote"].get("prev_close_price")
                src = "live"
            if not last:
                days = a.klines.days(t)
                last = a.klines.session_close(t, days[-1]) if days else None
                prev = (a.klines.session_close(t, days[-2]) if len(days) > 1 else None) or prev
                src = f"本地 1m 收盘 {days[-1]}" if last else None
            out.append({"ticker": t, "last": last, "prev_close": prev, "source": src,
                        "change_pct": (last / prev - 1) * 100 if last and prev else None})
        return out

    @app.get("/api/quotes")
    async def quotes():
        """顶栏多标的条：现价 + 涨跌幅。Moomoo 实时报价优先；没有 → 本地最近交易日 1m 收盘（相对前一交易日收盘）。"""
        now = time.monotonic()
        if _quotes_cache.get("t", -1e9) + 5 < now:
            _quotes_cache.update(t=now, v=await asyncio.to_thread(_quotes_work))
        return {"quotes": _quotes_cache["v"]}

    @app.get("/api/scanner/ambush")
    async def scanner_ambush():
        """埋伏结构标尺卡片（app/scanner/ambush.py 口径）。纯内存快照秒回，绝不在请求里等扫描 / OpenD。"""
        sc = st().scanner
        if sc.result() is None or sc.result().get("from_snapshot"):
            sc.kick()  # 后台算一轮（已在算则忽略）
        return await _offload(sc.snapshot)

    @app.get("/api/premarket/latest")
    async def premarket_latest():
        """最近一次盘前扫描（叠加实时现价 → 卡片状态）。纯内存，不碰 OpenD。"""
        return await _offload(st().premarket.snapshot)

    @app.post("/api/premarket/run")
    async def premarket_run():
        """手动重跑一次（不推 Discord）。同一时刻只允许一次，撞锁返回 409。"""
        r = await st().premarket.run_now()
        if r.get("busy"):
            raise HTTPException(409, "盘前扫描正在运行")
        return r

    @app.get("/api/premarket/tv-config")
    async def premarket_tv_config(symbol: str = "ALL"):
        text = st().premarket.tv_config(symbol)
        if not text:
            raise HTTPException(404, "还没有盘前扫描结果")
        return Response(text, media_type="text/plain; charset=utf-8")

    @app.get("/api/premarket/report")
    async def premarket_report(download: bool = False):
        """最近一次盘前扫描的完整 Markdown 报告（只读文件）。download=1 → 作为附件下载。"""
        r = await asyncio.to_thread(st().premarket.report_md)
        if r is None:
            raise HTTPException(404, "还没有盘前报告")
        name, text = r
        headers = {"Content-Disposition": f'attachment; filename="{name}"'} if download else {}
        return Response(text, media_type="text/markdown; charset=utf-8", headers=headers)

    @app.get("/api/vol-cone")
    async def vol_cone(ticker: str):
        return await _offload(st().analytics.cone_view, _ticker(ticker))

    @app.get("/api/em")
    async def expected_move(ticker: str):
        t = _ticker(ticker)
        cur = st().analytics.em.get(t)
        if not cur or cur.get("status") != "ok":
            cur = st().terminal.view("em", t) or cur
        return cur or {"ticker": t, "status": "no_source" if not st().settings.has_option_chain(t)
                                            else "pending"}

    @app.get("/api/noise")
    async def noise(ticker: str):
        return await _offload(st().analytics.noise_view, _ticker(ticker))

    @app.get("/api/qscore")
    async def qscore(ticker: str):
        return await _offload(st().analytics.qscore_view, _ticker(ticker))

    @app.get("/api/signals")
    async def signals(ticker: str):
        t = _ticker(ticker)
        an = st().analytics
        r = an.signals.get(t) or an.terminal_view(t, "pending")
        r = {k: v for k, v in r.items() if k != "new_events"}
        if r.get("status") != "ok":
            # 非盘中：最近交易日终态（实时进程留存）优先；没有终态或回放日更新 → 本地回放
            rp = _replay(t)
            tday = (r.get("terminal") or {}).get("day") or ""
            if rp and rp.get("signals") and (not (r.get("detectors") or r.get("events")) or tday < (rp.get("day") or "")):
                return _tag(rp["signals"], t)
            snap0 = st().flow.snapshot(t)
            if r.get("terminal") and not (snap0 and snap0.get("status") == "ok"):
                # 重启后实时引擎为空：终态事件 + 同日回放的流向事件（非规格信号），不清空
                fe = [e for e in ((rp or {}).get("signals") or {}).get("events") or []
                      if e.get("detector") == "flow_events" and e.get("day") == tday]
                return {**r, "events": sorted([*(r.get("events") or []), *fe], key=lambda e: e["ts"])}
        # 实时：附上流向事件（非规格信号，engine/flow_events；口径随事件 payload.basis）
        snap = st().flow.snapshot(t)
        if snap and snap.get("status") == "ok":
            from app.timeutil import wall_to_utc
            day = (r.get("terminal") or {}).get("day") or datetime.now(ET).date().isoformat()
            fe = [{"day": day, "ts": wall_to_utc(e["time"]) - 60, "detector": "flow_events", "signal": e["signal"],
                   "payload": e} for e in await asyncio.to_thread(
                       lambda: live_flow_events(snap.get("series") or [], wall(datetime.now(ET))))]
            r = {**r, "events": sorted([*(r.get("events") or []), *fe], key=lambda e: e["ts"])}
        return r

    @app.get("/api/exposures")
    async def exposures_by_strike(ticker: str, model: str = "", basis: str = "oi", scope: str = "all",
                                  metric: str = "gex_usd_1pct"):
        """不带 model：原有默认口径（供应商分布优先）。model=naive|orderflow：本机按规格 1.1 计算，
        可选 0DTE 基数 / 范围 / 指标，并附 10m、30m、60m 历史快照。只读内存。"""
        t = _ticker(ticker)
        if model:
            if not st().chain._has_chain(t):
                return {"ticker": t, "status": "no_source", "model": model, "by_strike": None}
            try:
                return await _offload(lambda: st().exposures.view(
                    t, model=model, basis=basis, scope=scope, metric=metric))
            except ValueError as e:
                raise HTTPException(400, str(e)) from e
        dl = _levels_or_last(t)
        hm = await asyncio.to_thread(heatmap_profile, st().settings.raw_dir, t)
        tag = {"replay": dl["replay"]} if dl.get("replay") else {}
        # heatmap 存档比点位旧（上一交易日）→ 用点位自带的分布，不停留在旧日期
        at = data_time(dl) if dl.get("status") == "ok" else None
        own = _dealer_by_strike(dl) or dl.get("by_strike")
        if hm and not (own and at and str(hm.get("session_date") or "") < at.date().isoformat()):  # 本地 heatmap 存档：全行权价分布（0 units）；总量仍取 dealer-gex
            totals = dl.get("totals") if dl.get("status") == "ok" else {"gex_usd_1pct": sum(hm["gex_usd_1pct"])}
            return {"ticker": t, "status": "ok", "by_strike": hm, "totals": totals,
                    "source": "nightwatch_heatmap_archive", "as_of": hm.get("as_of"), "session_date": hm.get("session_date")}
        if dl.get("status") == "ok" and str(dl.get("source", "")).startswith("nightwatch_dealer_gex"):
            bs = _dealer_by_strike(dl)
            if bs:
                return {"ticker": t, "status": "ok", "by_strike": bs, "totals": dl.get("totals"),
                        "source": "nightwatch_dealer_gex", "fetched_at": dl.get("fetched_at"), **tag}
        lv = st().chain.levels(t)
        if lv.get("status") != "ok" or not lv.get("by_strike"):
            rp = _replay(t)
            if rp and (rp.get("levels") or {}).get("by_strike"):
                lv = _tag(rp["levels"], t)
                return {"ticker": t, "status": lv.get("status"), "by_strike": lv.get("by_strike"),
                        "totals": lv.get("totals"), "params": lv.get("params"), "replay": lv["replay"]}
        return {"ticker": t, "status": lv.get("status"), "by_strike": lv.get("by_strike"),
                "totals": lv.get("totals"), "params": lv.get("params")}

    @app.get("/api/pulse")
    async def flow_pulse_view(ticker: str, day: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$")):
        """任务 1：Flow Pulse 四门脉冲（⚡点火 / ↺反转）+ OTM 翼部 / Bid 卖单遥测 + 事件日志 / 图表标记。只读，OBSERVATION_ONLY。
        day=YYYY-MM-DD 回放该日全天；首次计算较久时先返回 status=building 与 progress。"""
        t = _ticker(ticker)
        try:
            return await _offload(st().micro.pulse_view, t, day)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.get("/api/microstructure")
    async def microstructure_view(ticker: str):
        """任务 2：0DTE Liq/Flex 盘口微结构（含 size_backed 护栏 / 低频采样标记 / 已验证拐点信号）。"""
        return await _offload(st().micro.micro_view, _ticker(ticker))

    @app.get("/api/hgreeks")
    async def hgreeks_view(ticker: str, delta_spot_pct_5m: float | None = None, delta_iv_pts_5m: float | None = None):
        """任务 4：高阶 Greeks / 三因子对冲流（Charm 双口径）/ RND 墙体防坍缩 / Speed Cliff / Zomma Flip / 情景推演。"""
        t = _ticker(ticker)
        return await _offload(lambda: st().micro.hgreeks_view(
            t, delta_spot_pct_5m=delta_spot_pct_5m, delta_iv_pts_5m=delta_iv_pts_5m))

    @app.get("/api/structure-levels")
    async def structure_levels(ticker: str, model: str = "naive"):
        """规格 1.2 关键市场结构点位（本机计算，只读内存）。model=naive|orderflow 为 Q̂ 口径；/api/levels 不变。"""
        t = _ticker(ticker)
        try:
            return await _offload(st().structure.view, t, model=model)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.get('/api/heatmap/snapshot')
    async def cached_heatmap(ticker: str):
        """只读已调度的本地缓存；不按 HTTP 请求刷新。"""
        t = ticker.upper()
        hm = st().vendor_heatmap
        if t not in hm.core + hm.watch:
            raise HTTPException(404, '不在 Heatmap 池')
        item = hm.profiles.get(t)
        return await _offload(lambda: {'ticker': t, 'status': 'ok' if item else 'unavailable', 'profile': item})

    @app.get("/api/pressure-map")
    async def pressure_map(ticker: str, lens: str = "gamma", scope: str = "all", mode: str = "continuous_chain",
                           model: str = "orderflow", granularity: int = 1, at: str | None = None,
                           since: int | None = None):
        """规格 1.3 时空对冲压力热力图（只读内存；回放点未算好时排队并返回 status=computing）。
        矩阵为 base64 小端 float32 / int8，行 = 价格升序，列 = cols。新帧经 /ws `pressure:{T}` 通知。
        since=<上次响应的 version>：只返回当前分钟列的变化（delta=true）；条件不满足时自动退回整图。"""
        t = _ticker(ticker)
        try:
            return await _offload(st().heatmap.view, t, lens=lens, scope=scope, mode=mode, model=model,
                                  granularity=granularity, at=at, since=since)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @app.get("/api/moc")
    async def moc():
        # 总纲 一.4：没有 MOC 付费数据源，保留结构，不编造
        return {"status": "no_source", "label": "无数据源", "side": None, "imbalance_usd": None,
                "imbalance_shares": None, "groups": [], "summary": None}

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        """协议：客户端发 {"op":"subscribe","topics":["bar:SPY","quote:*"]}；服务端推 {"type":"batch","items":[...]}。"""
        await sock.accept()
        a = st()
        sub = a.hub.subscribe(set())
        interval = a.settings.WS_PUSH_INTERVAL_MS / 1000

        async def reader():
            while True:
                msg = await sock.receive_json()
                if msg.get("op") == "subscribe":
                    new = set(msg.get("topics") or [])
                    sub.patterns |= new
                    for (topic, key), m in a.hub._last.items():
                        if any(__import__("fnmatch").fnmatchcase(topic, p) for p in new):
                            sub._offer(topic, key, m, False)
                    await sock.send_json({"type": "subscribed", "topics": sorted(sub.patterns)})
                elif msg.get("op") == "unsubscribe":
                    sub.patterns -= set(msg.get("topics") or [])

        rtask = asyncio.create_task(reader())
        try:
            while not rtask.done():
                items = await sub.next_batch(timeout=interval)
                if items:
                    await _ws_send(sock, {"type": "batch", "items": items}, len(items))
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            sub.close()
            rtask.cancel()
            with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect, Exception):
                await rtask

    _mount_frontend(app)
    return app


FRONTEND_DIST = PROJECT_ROOT / "frontend" / "dist"
_NO_CACHE = {"Cache-Control": "no-cache"}  # index.html：每次向服务器重新校验（ETag），发版即生效
_IMMUTABLE = "public, max-age=31536000, immutable"  # /assets：文件名带内容哈希，长期缓存


def _mount_frontend(app: FastAPI, dist: Path = FRONTEND_DIST) -> None:
    """托管 frontend/dist（npm run build 产物）。在所有 /api、/ws 路由之后注册，不会遮挡它们。
    dist 不存在时只记一条警告（开发时用 vite dev 代理即可）。"""
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles

    index = dist / "index.html"
    if not index.is_file():
        log.warning("未找到前端产物 %s：先在 frontend/ 运行 npm run build", index)
        return

    class _Assets(StaticFiles):
        async def get_response(self, path, scope):
            resp = await super().get_response(path, scope)
            if resp.status_code in (200, 304):
                resp.headers["Cache-Control"] = _IMMUTABLE
            return resp

    if (dist / "assets").is_dir():
        app.mount("/assets", _Assets(directory=dist / "assets"), name="assets")
    root = dist.resolve()

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    async def spa_index():
        return FileResponse(index, headers=_NO_CACHE)

    @app.api_route("/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def spa_files(path: str):
        if path.startswith(("api/", "ws")):
            raise HTTPException(404)
        f = (dist / path).resolve()
        if f.is_file() and f.is_relative_to(root):  # 根目录下的其他静态文件（favicon 等），防目录穿越
            return FileResponse(f, headers=_NO_CACHE)
        return FileResponse(index, headers=_NO_CACHE)  # 前端路由回退到 index.html
