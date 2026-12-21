import React, { lazy, Suspense, useCallback, useEffect, useMemo, useState } from 'react';
import type { VelaWorkspace } from '@luxalgo/vela/workspace';
import type { TickerInfo } from './chart/types';
import { setTickerMeta } from './chart/ignitionProvider';
import { VelaChart } from './chart/VelaChart';
import { api } from './services/api';
import { liveSocket, type WsStatus } from './services/ws';
import { TopBar } from './panel/TopBar';
import { MocCard } from './panel/MocCard';
import { SideColumn } from './panel/SideColumn';
import { useGlobalPanel, usePanel } from './panel/panelStore';
import { HeaderBar, useQuotes, type LayoutMode, type ViewName } from './panel/Header';
import { TickerPicker, isPickerShortcut } from './panel/TickerPicker';
import { PanelActive } from './panel/workbench';
import { setChartVisible } from './chart/visibility';
import { GexByStrike, IvSkew, SignalRadar, StrikeLadder } from './panel/SidePanels';
import { EmCard } from './panel/EmCard';
import { FeedPlaybook } from './panel/FeedPlaybook';
import { AmbushPage } from './scanner/AmbushPage';
import { PremarketDesk } from './scanner/premarket/PremarketDesk';
import { UoaView } from './uoa/UoaView';
import { FlowView } from './flow/FlowView';
import { VolView } from './vol/VolView';
import { HeatmapView } from './heatmap/HeatmapView';

const PaperView = lazy(() => import('./paper/PaperView').then(({ PaperView }) => ({ default: PaperView })));

/**
 * 工作台（12/11）：顶部 3 层（标题 / 多标的 Tab / 流向汇总与工具栏）+ 主体 Grid：
 * 左：Vela 主图（K 线 / EMA 云 / 价位 / 流向叠加 / MOC 浮卡）+ 底部 FEED · PLAYBOOK；
 * 右 1：STRIKE LADDER + IV SKEW；右 2（宽屏双右栏或屏宽 ≥ 1600px）：GEX BY STRIKE + 信号脉冲 · 雷达。
 * 顶栏最左可切到「埋伏标尺」页（独立视图；主图保持挂载，切回不重建）。
 * - 标的列表与成交量口径来自后端（has_volume / live）；live=false 的标的置灰但可看历史，不报错。
 * - 后端没起来：显示「后端未连接」并每 5 秒重试，不白屏。
 */
const TICKER_KEY = 'ignition-ticker';
const LAYOUT_KEY = 'ignition-layout';
const MOC_KEY = 'ignition-moc-open';

function useWide(px = 1600): boolean {
  const [w, setW] = useState(() => window.innerWidth >= px);
  useEffect(() => { const f = () => setW(window.innerWidth >= px); window.addEventListener('resize', f); return () => window.removeEventListener('resize', f); }, [px]);
  return w;
}
const REFRESH_MS = 30_000;

/** 搜索框打开时才轮询报价（App 顶层不再持有报价状态）。 */
const LiveTickerPicker: React.FC<Omit<React.ComponentProps<typeof TickerPicker>, 'quotes'>> = (p) => <TickerPicker {...p} quotes={useQuotes()} />;

function useTickers() {
  const [tickers, setTickers] = useState<TickerInfo[] | null>(null);
  const [error, setError] = useState('');
  useEffect(() => {
    let alive = true;
    let timer = 0;
    const load = async () => {
      try {
        const list = await api.tickers();
        if (!alive) return;
        setTickerMeta(list);
        setTickers(list);
        setError('');
        timer = window.setTimeout(load, REFRESH_MS);
      } catch (e) {
        if (!alive) return;
        setError(e instanceof Error ? e.message : String(e));
        timer = window.setTimeout(load, 5000);
      }
    };
    void load();
    return () => { alive = false; window.clearTimeout(timer); };
  }, []);
  return { tickers, error };
}

function useWsStatus(): WsStatus {
  const [s, setS] = useState<WsStatus>(liveSocket.status);
  useEffect(() => {
    liveSocket.start();
    const off = liveSocket.onStatus(setS);
    return () => { off(); };
  }, []);
  return s;
}

export const App: React.FC = () => {
  const { tickers, error } = useTickers();
  const wsStatus = useWsStatus();
  const [ws, setWs] = useState<VelaWorkspace | null>(null);
  const [ticker, setTicker] = useState<string>(() => {
    try { return localStorage.getItem(TICKER_KEY) ?? 'SPY'; } catch { return 'SPY'; }
  });
  const choose = useCallback((t: string) => {
    setTicker(t);
    try { localStorage.setItem(TICKER_KEY, t); } catch { /* ignore */ }
  }, []);
  useEffect(() => {
    if (tickers?.length && !tickers.some((t) => t.ticker === ticker)) choose(tickers[0].ticker);
  }, [tickers, ticker, choose]);

  const panel = usePanel(ticker);
  const global = useGlobalPanel();
  const ready = !!tickers?.length && tickers.some((t) => t.ticker === ticker);
  // MOC 卡片只对可交易 ETF / 正股有意义（17.jpg 为 SPY）；SPX 现金指数沿用 SPY 参考
  const mocTicker = ticker === 'SPX' ? 'SPY' : ticker;
  const [view, setView] = useState<ViewName>('chart');
  const [layout, setLayoutS] = useState<LayoutMode>(() => {
    try { return (localStorage.getItem(LAYOUT_KEY) as LayoutMode) || 'standard'; } catch { return 'standard'; }
  });
  const setLayout = useCallback((l: LayoutMode) => { setLayoutS(l); try { localStorage.setItem(LAYOUT_KEY, l); } catch { /* ignore */ } }, []);
  const [mocOpen, setMocOpen] = useState<boolean>(() => { try { return localStorage.getItem(MOC_KEY) === '1'; } catch { return false; } });  // 默认收起
  const toggleMoc = useCallback(() => setMocOpen((o) => { const n = !o; try { localStorage.setItem(MOC_KEY, n ? '1' : '0'); } catch { /* ignore */ } return n; }), []);
  const [picking, setPicking] = useState(false);
  useEffect(() => {
    const f = (e: KeyboardEvent) => { if (isPickerShortcut(e)) { e.preventDefault(); setPicking(true); } };
    window.addEventListener('keydown', f);
    return () => window.removeEventListener('keydown', f);
  }, []);
  const wide = useWide();
  const chartOn = view === 'chart';
  useEffect(() => { setChartVisible(chartOn); }, [chartOn]);   // 主图被切走：叠加层 / 副图指标暂停
  const pickTicker = useCallback(() => setPicking(true), []);
  const replayDay = panel.flow?.replay?.day ?? panel.levels?.replay?.day ?? panel.signals?.replay?.day ?? null;
  const showCol1 = layout !== 'chart';
  const showCol2 = layout === 'wide' || (layout === 'standard' && wide);
  const onSymbol = (t: string) => { choose(t); setView('chart'); };
  const [pmFocus, setPmFocus] = useState<string | null>(null);  // 盘前结构台点标的 → 埋伏页打开详情
  const clearFocus = useCallback(() => setPmFocus(null), []);
  const { levels, exposures, em, signals, flow } = panel;
  const sideRender = useMemo(() => ({       // 引用稳定：SideColumn（memo）只在当前标的数据变化时重渲染
    ladder: () => <StrikeLadder ticker={ticker} />,
    skew: () => <IvSkew ticker={ticker} />,
    gex: () => <GexByStrike ticker={ticker} levels={levels} exposures={exposures} />,
    em: () => <EmCard em={em} />,
    radar: () => <SignalRadar signals={signals} flow={flow} />,
  }), [ticker, levels, exposures, em, signals, flow]);

  return (
    <div className="app">
      <HeaderBar view={view} onView={setView} layout={layout} onLayout={setLayout} ticker={ticker}
        signalsToday={panel.signals ? panel.signals.events.length : null}
        live={wsStatus === 'open'} replayDay={replayDay} moc={global.moc}
        onPickTicker={pickTicker} mocOpen={mocOpen} onToggleMoc={toggleMoc} />
      {picking && <LiveTickerPicker tickers={tickers ?? []} current={ticker} onPick={choose} onClose={() => setPicking(false)} />}
      <PanelActive.Provider value={chartOn}>
      <div className="view-chart" hidden={!chartOn}>
        <TopBar tickers={tickers ?? []} ticker={ticker} onTicker={choose} ws={ws} wsStatus={wsStatus} panel={panel} global={global} />
        <div className="ws-body">
          <div className="ws-main">
            <main className="chart-area">
              {error && !tickers && <div className="banner is-error">后端未连接（{error}），5 秒后重试…</div>}
              {ready ? <VelaChart ticker={ticker} onTickerChange={choose} onReady={setWs} visible={chartOn} /> : !error && <div className="banner">加载标的…</div>}
              {ready && mocOpen && <MocCard moc={global.moc} ticker={mocTicker} />}
            </main>
            {ready && layout !== 'chart' && <FeedPlaybook ticker={ticker} signals={panel.signals} />}
          </div>
          {ready && showCol1 && <SideColumn col={0} render={sideRender} />}
          {ready && showCol2 && <SideColumn col={1} render={sideRender} />}
        </div>
      </div>
      </PanelActive.Provider>
      {view === 'heatmap' && (
        <div className="view-chart">
          {ready ? <HeatmapView ticker={ticker} flow={panel.flow} /> : <div className="banner">{error ? `后端未连接（${error}），5 秒后重试…` : '加载标的…'}</div>}
        </div>)}
      {view === 'flow' && (
        <div className="view-chart">
          {ready ? <FlowView ticker={ticker} tickers={(tickers ?? []).map((t) => t.ticker)} levels={panel.levels} /> : <div className="banner">{error ? `后端未连接（${error}），5 秒后重试…` : '加载标的…'}</div>}
        </div>)}
      {view === 'vol' && (
        <div className="view-chart">
          {ready ? <VolView ticker={ticker} replayDay={replayDay} /> : <div className="banner">{error ? `后端未连接（${error}），5 秒后重试…` : '加载标的…'}</div>}
        </div>)}
      {view === 'uoa' && <UoaView />}
      {view === 'paper' && <Suspense fallback={<div className="banner" role="status">加载 Paper Bot…</div>}>
        <PaperView tickers={(tickers ?? []).map(t => t.ticker)} />
      </Suspense>}
      {view === 'ambush' && <AmbushPage onSymbol={onSymbol} focus={pmFocus} onFocusDone={clearFocus} />}
      {view === 'desk' && <PremarketDesk onAmbush={(s) => { setPmFocus(s); setView('ambush'); }} onChart={onSymbol} />}
    </div>
  );
};
