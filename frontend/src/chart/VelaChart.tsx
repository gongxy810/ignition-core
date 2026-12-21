import React, { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { VelaWorkspace } from '@luxalgo/vela/workspace';
import { IgnitionProvider, hasVolume, toVelaBars, velaTimeOf, type MarketDemand } from './ignitionProvider';
import { VELA_TIMEFRAMES, barsStore, marketKey, tickerOf } from './marketStore';
import { displayBarsFor, marketData, type TickerSeries } from './marketData';
import { registerIgnitionTheme } from './theme';
import { volumeAction } from './volumeSync';
import { panelStore, usePanelOf } from '../panel/panelStore';
import { chartVisible, onChartVisible } from './visibility';
import { registerAio } from '../indicators/ictAio/plugin';
import { EMA_TYPE, registerEmaIndicator } from '../indicators/ema';
import { ICT_LP_TYPE, LP_AVAILABLE, registerIctIndicators } from '../indicators/indicators';
import { setIctAlertSink } from '../indicators/alerts';
import { VOLUME_TYPE, registerVolumeIndicator } from '../indicators/volume';
import { registerTideIndicator } from '../indicators/marketTide';
import { PULSE_TYPE, registerMicroIndicators } from '../indicators/microLayers';
import { KEYLEVELS_TYPE, registerKeyLevels } from '../indicators/keyLevels';
import { EVENTS_TYPE, FLOWLINES_TYPE, FLOW_TYPE, LEVELS_TYPE, registerOverlayIndicators } from '../indicators/overlays';
import { replayBanner } from '../panel/format';
import { liveSocket, type BarMsg } from '../services/ws';
import { workstation } from '../styles/tokens';

/**
 * 主图：Vela 工作台（单图）。数据只来自本机后端：
 *   /api/klines（最近 5 个交易日 1m）+ /ws `bar:{T}` 实时 → chart/marketData → displayBarsFor → IgnitionProvider。
 * 默认指标：EMA 13/48/200、Liquidity Paradigm、Volume（Ignition 版；Vela 内置 'volume' 关闭并从布局里剔除）。
 * 无成交量标的（SPX）：自动移除 Volume 指标，切回有量标的时再加回——不会出现 0.00。
 */

// 插件约定：先注册，再建图
registerEmaIndicator();
registerIctIndicators();
registerAio();
registerVolumeIndicator();
registerOverlayIndicators();
registerTideIndicator();
registerMicroIndicators();
registerKeyLevels();
registerIgnitionTheme();

const PROVIDER = 'ignition';
export const DEFAULT_INDICATORS = [EMA_TYPE, ...(LP_AVAILABLE ? [ICT_LP_TYPE] : []), KEYLEVELS_TYPE, LEVELS_TYPE, FLOWLINES_TYPE, EVENTS_TYPE, VOLUME_TYPE, FLOW_TYPE, PULSE_TYPE];

/**
 * 默认视口的右端：最后一个常规时段（09:30–16:00 ET）里的最后一根 K 线（开盘时刻 ms）。
 * 盘后 / 夜盘的零星 K 线不算，免得常规时段被挤到半屏。没有常规时段 K 线时返回 null。
 */
export function lastRthBarMs(bars: Array<{ time: number; _startChartTs?: number }>, timeOf: (b: never) => number): number | null {
  for (let i = bars.length - 1; i >= 0; i--) {
    const b = bars[i];
    const m = Math.floor((((b._startChartTs ?? b.time - 60) % 86400) + 86400) % 86400 / 60);
    if (m >= 570 && m < 960) return timeOf(b as never);
  }
  return null;
}
/** 不允许出现的原生指标：Vela 内置量能（会把缺失量画成 0）。 */
export const FORBIDDEN_INDICATORS = ['volume'];

/** 从保存的布局 JSON 里去掉引用这些原生指标类型的条目。读不懂时原样返回。 */
export function stripIndicators(saved: string, types: string[]): string {
  if (!types.length) return saved;
  const bad = new Set(types);
  const refs = (o: unknown): boolean => !!o && typeof o === 'object' && !Array.isArray(o) &&
    Object.values(o as Record<string, unknown>).some((v) => (typeof v === 'string' && bad.has(v)) || (v && typeof v === 'object' && !Array.isArray(v) && refs(v)));
  const walk = (v: unknown): unknown => {
    if (Array.isArray(v)) return v.filter((x) => !refs(x)).map(walk);
    if (v && typeof v === 'object') return Object.fromEntries(Object.entries(v as Record<string, unknown>).map(([k, x]) => [k, walk(x)]));
    return v;
  };
  try { return JSON.stringify(walk(JSON.parse(saved))); } catch { return saved; }
}

const safeStorage = {
  get(key: string) { try { return localStorage.getItem(key); } catch { return null; } },
  set(key: string, value: string) { try { localStorage.setItem(key, value); } catch { /* 配额满：放弃这次保存 */ } },
  remove(key: string) { try { localStorage.removeItem(key); } catch { /* ignore */ } },
};

/** 订阅一个标的的 1m 序列（加载历史 + 实时推送），返回序列与版本号（变化即重渲染）。 */
function useTickerSeries(ticker: string | null, visible: boolean): TickerSeries | null {
  const series = useMemo(() => (ticker ? marketData.get(ticker, hasVolume(ticker)) : null), [ticker]);
  useSyncExternalStore(
    (cb) => (visible && series ? series.onChange(cb) : () => {}),
    () => (series ? series.version : -1),
  );
  useEffect(() => {
    if (!series) return;
    const ac = new AbortController();
    if (series.status === 'idle' || series.status === 'error') void series.load();
    else if (series.status !== 'loading') void series.resync(ac.signal);
    const off = liveSocket.subscribe([`bar:${series.ticker}`, `klines:${series.ticker}`]);
    // 断线 → 重连：补拉当日 K 线（断线期间漏收的分钟 / 后端缺口补齐的结果），图上不留人为缺口
    let wasDown = false;
    const offSt = liveSocket.onStatus((st) => {
      if (st !== 'open') { wasDown = true; return; }
      if (wasDown) { wasDown = false; void series.resync(ac.signal); }
    });
    return () => { off(); offSt(); ac.abort(); };
  }, [series]);
  return series;
}

// 全局：/ws 的 bar 推送写进对应标的的序列（只更新已建的序列）
liveSocket.onItem((it) => {
  if (it.type === 'klines' && typeof it.ticker === 'string' && 'day' in it && typeof it.day === 'string') {
    void marketData.peek(it.ticker)?.reloadDay(it.day);
    return;
  }
  if (it.type !== 'bar') return;
  const m = it as BarMsg;
  marketData.peek(m.ticker)?.applyLive(m.bar);
});

export interface VelaChartProps {
  ticker: string;
  onTickerChange: (ticker: string) => void;
  persistKey?: string;
  /** 图表就绪（或销毁时传 null）：主面板顶栏用它切周期 / 线型 / 复位视图、开关指标。 */
  onReady?: (ws: VelaWorkspace | null) => void;
  /** 主图视图可见（切到其他页时 false）：隐藏期间不向 Vela 推新 K 线（不重绘），切回立即补推最新。实例保留不卸载。 */
  visible?: boolean;
}

export const VelaChart: React.FC<VelaChartProps> = ({ ticker, onTickerChange, persistKey = 'ignition-main-v1', onReady, visible = true }) => {
  const hostRef = useRef<HTMLDivElement | null>(null);
  const wsRef = useRef<VelaWorkspace | null>(null);
  const providerRef = useRef<IgnitionProvider>(new IgnitionProvider());
  const readyRef = useRef(false);
  const depthFlipRef = useRef(false);
  const tickerRef = useRef(ticker);
  tickerRef.current = ticker;
  const onReadyRef = useRef(onReady);
  onReadyRef.current = onReady;
  const onTickRef = useRef(onTickerChange);
  onTickRef.current = onTickerChange;
  const [demand, setDemand] = useState<MarketDemand | null>(null);
  const [err, setErr] = useState('');

  // 建图一次
  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    let saved = safeStorage.get(persistKey);
    if (saved) {
      const clean = stripIndicators(saved, FORBIDDEN_INDICATORS);
      if (clean !== saved) { safeStorage.set(persistKey, clean); saved = clean; }
      try {
        const doc = JSON.parse(saved) as { charts?: Array<{ symbol?: string }> };
        if (doc.charts?.[0] && tickerOf(doc.charts[0].symbol ?? '') !== ticker) {
          doc.charts[0].symbol = `${PROVIDER}:${ticker}`;
          safeStorage.set(persistKey, JSON.stringify(doc));
        }
      } catch { /* 读不懂的状态交给 Vela 自己丢弃 */ }
    }
    const provider = providerRef.current;
    provider.onDemand = (d) => {
      setDemand((p) => (p && p.ticker === d.ticker && p.tf === d.tf && p.session === d.session ? p : d));
      if (readyRef.current && d.ticker !== tickerRef.current) onTickRef.current(d.ticker);
    };
    let ws: VelaWorkspace;
    try {
      ws = new VelaWorkspace(host, {
        layout: false,
        symbol: `${PROVIDER}:${ticker}`,
        timeframe: '1',
        session: 'extended',
        bars: 20000,
        live: true,
        volume: false, // 内置量能关闭：用 ignition_volume（null 不当 0）
        providers: { [PROVIDER]: () => provider },
        theme: 'ignition',
        timezone: 'America/New_York',
        timeframes: VELA_TIMEFRAMES,
        persist: persistKey,
        storage: safeStorage,
        locale: 'zh-CN',
        hourCycle: 'h23',
        symbolMenuFromKey: true,
        topbar: { left: [], right: [] }, // 顶栏由主面板双层控制条接管（17.jpg）
        bottombar: false,
      } as ConstructorParameters<typeof VelaWorkspace>[1]);
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
      return;
    }
    wsRef.current = ws;
    (window as unknown as { __velaWs?: VelaWorkspace }).__velaWs = ws; // 调试 / 验收脚本用
    let alive = true;
    let volumeAutoRemoved = false;

    /** 无量标的移除 Volume，切回有量标的时加回（只恢复我们自己移除的，用户手动删的不加回）。 */
    const syncVolume = () => {
      if (!alive) return;
      const chart = ws.chart;
      const hv = hasVolume(chart.market.symbol ?? '');
      const handles = chart.indicators().filter((h) => h.nativeType === VOLUME_TYPE);
      const act = volumeAction(hv, handles.length, volumeAutoRemoved);
      if (act === 'remove') { handles.forEach((h) => h.remove()); volumeAutoRemoved = true; }
      else if (act === 'add') { chart.addNativeIndicator(VOLUME_TYPE); volumeAutoRemoved = false; }
    };
    /** 流向副图同理：/api/flow 无数据（无数据源 / 等待）时收起，不留一块空白副图；有数据时恢复。 */
    let flowAutoRemoved = false;
    const syncFlow = () => {
      if (!alive || !readyRef.current) return;
      const chart = ws.chart;
      const f = panelStore.get(tickerOf(chart.market.symbol ?? '')).flow;
      const handles = chart.indicators().filter((h) => h.nativeType === FLOW_TYPE);
      const act = volumeAction(f?.status === 'ok' && !!f.series?.length, handles.length, flowAutoRemoved);
      if (act === 'remove') { handles.forEach((h) => h.remove()); flowAutoRemoved = true; }
      else if (act === 'add') { chart.addNativeIndicator(FLOW_TYPE); flowAutoRemoved = false; }
    };
    const offPanel = panelStore.onChange(() => { if (chartVisible()) syncFlow(); });
    const offVis = onChartVisible((v) => { if (v) syncFlow(); });
    const offLoad = ws.chart.on('load:end', (e: { timeframe: string; bars: number }) => {
      if (!alive) return;
      syncVolume();
      syncFlow();
      if (!e.bars) return;
      const vr = ws.chart.getVisibleRange();
      if (!vr) return;
      const tfMin = /^\d+$/.test(e.timeframe) ? Number(e.timeframe) : e.timeframe === '1D' ? 390 : 1950;
      let to = vr.to;
      if (tfMin < 390) { // 日内周期：聚焦最后一个常规时段的收盘段
        const m = ws.chart.market;
        const mb = barsStore.get(marketKey(tickerOf(m.symbol ?? ''), e.timeframe, (m as { session?: string }).session === 'regular' ? 'regular' : 'extended'));
        const last = mb ? lastRthBarMs(mb.displayBars as never, velaTimeOf as never) : null;
        if (last !== null) to = last + tfMin * 60_000;
      }
      ws.chart.setVisibleRange({ from: to - 120 * tfMin * 60_000, to });
    });
    void ws.chart.ready().then(async () => {
      if (!alive) return;
      const chart = ws.chart;
      for (const h of chart.indicators()) if (h.nativeType && FORBIDDEN_INDICATORS.includes(h.nativeType)) h.remove();
      const flag = `ignition-auto-v1|${persistKey}`;
      const done = new Set((safeStorage.get(flag) ?? '').split(',').filter(Boolean));
      const present = new Set(chart.presentNativeIndicators());
      for (const t of DEFAULT_INDICATORS) if (!done.has(t) && !present.has(t)) chart.addNativeIndicator(t);
      DEFAULT_INDICATORS.forEach((t) => done.add(t));
      safeStorage.set(flag, [...done].join(','));
      if (tickerOf(chart.market.symbol ?? '') !== tickerRef.current) await chart.setMarket({ symbol: `${PROVIDER}:${tickerRef.current}` });
      readyRef.current = true;
      syncVolume();
      syncFlow();
      setIctAlertSink((msg) => ws.toast(msg, 'info', 6000));
      onReadyRef.current?.(ws);
    }).catch((e: unknown) => setErr(e instanceof Error ? e.message : String(e)));
    const ro = new ResizeObserver(() => ws.resize());
    ro.observe(host);
    return () => {
      alive = false;
      offLoad();
      offPanel();
      offVis();
      readyRef.current = false;
      ro.disconnect();
      provider.onDemand = null;
      setIctAlertSink(null);
      onReadyRef.current?.(null);
      ws.destroy();
      wsRef.current = null;
    };
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  // App 的标的变了：图表跟着切
  useEffect(() => {
    const ws = wsRef.current;
    if (!ws || !readyRef.current) return;
    if (tickerOf(ws.chart.market.symbol ?? '') !== ticker) void ws.chart.setMarket({ symbol: `${PROVIDER}:${ticker}` });
  }, [ticker]);

  // ---- K 线：图表要的市场 → 1m 序列 → 周期 / 时段 → provider ----
  const series = useTickerSeries(demand?.ticker ?? null, visible);
  const version = series?.version ?? -1;
  const displayBars = useMemo(() => {
    if (!visible || !demand || !series || series.ticker !== demand.ticker || !series.bars.length) return null;
    return displayBarsFor(series.bars, demand.tf, demand.session);
  }, [series, version, demand, visible]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!visible || !demand || !displayBars) return;
    const key = marketKey(demand.ticker, demand.tf, demand.session);
    barsStore.set(key, { displayBars, timesMs: displayBars.map((b) => (b.ohlc_valid === false ? null : velaTimeOf(b))) });
    const bars = toVelaBars(displayBars);
    if (!bars.length) return;
    const res = providerRef.current.publish(demand.ticker, demand.tf, demand.session, bars);
    const ws = wsRef.current;
    if (res === 'reset' && ws) {
      const m = ws.chart.market;
      if (tickerOf(m.symbol ?? '') !== demand.ticker) return;
      // Vela 0.11.1 没有公开的「清缓存重取」接口：改一下 bars 深度触发一次只改深度的重载（不发 market:changed）
      depthFlipRef.current = !depthFlipRef.current;
      void ws.chart.setMarket({ bars: depthFlipRef.current ? 20001 : 20000 });
    }
  }, [displayBars, demand, visible]);

  const pp = usePanelOf(ticker);   // 只订阅当前标的（其他标的 / 全局刷新不重渲染主图）
  const replay = replayBanner(pp.flow, pp.levels, pp.signals, pp.exposures);

  const status = series?.status;
  const overlay = err ? `Vela 初始化失败：${err}`
    : status === 'error' ? `K 线加载失败：${series?.error}（后端未启动？）`
    : status === 'empty' ? `${series?.ticker} 暂无 K 线数据`
    : status === 'loading' || status === 'idle' ? '加载 K 线…' : '';

  return (
    <div className="vela-host" data-testid="vela-chart" style={{ background: workstation.color.page }}>
      <div ref={hostRef} className="vela-canvas" />
      {replay && <div className="replay-banner" title="休市 / 盘前：显示上一个完整交易日快照；09:30 后收到当日首笔实盘推送自动切换">{replay}</div>}
      {overlay && <div className={`chart-overlay ${status === 'error' || err ? 'is-error' : ''}`}>{overlay}</div>}
    </div>
  );
};

export default VelaChart;
