import React from 'react';
import type { MocResp, QuoteItem } from './types';
import { DASH, fmtPrice, fmtUsdM } from './format';
import { fmtPct, usePoll } from './workbench';
import { api } from '../services/api';

const QUOTES_MS = 10_000;
/** 报价轮询（10 s）：只在用到的组件里订阅，App 顶层不再因报价刷新整树重绘。 */
export function useQuotes(): QuoteItem[] {
  return usePoll(() => api.quotes(), [], QUOTES_MS) ?? [];
}

/**
 * 顶部第 1 层（32px）：视图切换 · 标题 · LIVE / 休市回放点 · MOC 开关 · 标的名（点开搜索）+ 现价 · 今日信号数 · 布局模式。
 * 原第 2 层 TICKERS 横向列表已移除，改为 TradingView 式搜索框（TickerPicker.tsx）。
 */
export type ViewName = 'chart' | 'heatmap' | 'ambush' | 'desk' | 'uoa' | 'flow' | 'vol' | 'paper';
export type LayoutMode = 'standard' | 'wide' | 'chart';
export const LAYOUTS: Array<{ k: LayoutMode; l: string }> = [{ k: 'standard', l: '标准' }, { k: 'wide', l: '宽屏双右栏' }, { k: 'chart', l: '纯图' }];

interface HeaderProps {
  view: ViewName; onView: (v: ViewName) => void;
  layout: LayoutMode; onLayout: (l: LayoutMode) => void;
  ticker: string; signalsToday: number | null;
  /** 不传 = 组件内部轮询报价（默认） */
  quote?: QuoteItem;
  live: boolean; replayDay: string | null; moc: MocResp | null;
  /** 点标的名 → TradingView 风格搜索框 */
  onPickTicker: () => void;
  /** MOC 看板默认收起，点状态标签手动唤出 / 收起 */
  mocOpen: boolean; onToggleMoc: () => void;
}

export const HeaderBar: React.FC<HeaderProps> = React.memo(({ view, onView, layout, onLayout, ticker, quote: quoteProp, signalsToday, live, replayDay, moc, onPickTicker, mocOpen, onToggleMoc }) => {
  const quotes = useQuotes();
  const quote = quoteProp ?? quotes.find((q) => q.ticker === ticker);
  const mocOk = moc?.status === 'ok';
  return (
    <div className="hdr1" data-testid="header">
      <div className="seg view-tabs" role="tablist">
        <button type="button" role="tab" className={`chip ${view === 'chart' ? 'is-active' : ''}`} onClick={() => onView('chart')}>主图</button>
        <button type="button" role="tab" data-testid="tab-heatmap" className={`chip ${view === 'heatmap' ? 'is-active' : ''}`} onClick={() => onView('heatmap')}>热力图</button>
        <button type="button" role="tab" data-testid="tab-flow" className={`chip ${view === 'flow' ? 'is-active' : ''}`} onClick={() => onView('flow')}>对冲流</button>
        <button type="button" role="tab" data-testid="tab-vol" className={`chip ${view === 'vol' ? 'is-active' : ''}`} onClick={() => onView('vol')}>波动率</button>
        <button type="button" role="tab" aria-selected={view === 'paper'} className={`chip ${view === 'paper' ? 'is-active' : ''}`} onClick={() => onView('paper')}>Paper Bot</button>
        <button type="button" role="tab" data-testid="tab-ambush" className={`chip ${view === 'ambush' ? 'is-active' : ''}`} onClick={() => onView('ambush')}>埋伏标尺</button>
        <button type="button" role="tab" data-testid="tab-desk" className={`chip ${view === 'desk' ? 'is-active' : ''}`} onClick={() => onView('desk')}>盘前结构台</button>
        <button type="button" role="tab" data-testid="tab-uoa" className={`chip ${view === 'uoa' ? 'is-active' : ''}`} onClick={() => onView('uoa')}>异动扫描</button>
      </div>
      <div className="brand">IGNITION FLOW WORKSTATION</div>
      {replayDay ? <span className="live-dot is-replay" title="休市回放上一交易日"><i />回放 {replayDay}</span>
        : <span className={`live-dot ${live ? 'is-live' : ''}`}><i />{live ? 'LIVE' : '离线'}</span>}
      <button type="button" data-testid="moc-toggle" aria-pressed={mocOpen} onClick={onToggleMoc}
        className={`badge moc-toggle ${mocOk ? 'tone-warn' : 'tone-mute'} ${mocOpen ? 'is-on' : ''}`}
        title={`MOC 尾盘失衡（无付费数据源时不编造）· 点击${mocOpen ? '收起' : '展开'} MOC 看板`}>
        MOC {mocOk ? fmtUsdM(moc?.imbalance_usd) : '· 无数据源'}</button>
      <span className="spacer" />
      {view !== 'ambush' && view !== 'uoa' && view !== 'desk' && <>
        <span className="hdr-px mono"><button type="button" className="hdr-tk" data-testid="ticker-open" onClick={onPickTicker}
          title="搜索 / 切换标的（Ctrl+K 或 /）">{ticker} ▾</button> {fmtPrice(quote?.last)}
          <em className={quote?.change_pct == null ? 'dim' : quote.change_pct >= 0 ? 'up' : 'down'}> {fmtPct(quote?.change_pct, 2, true)}</em></span>
        <span className="hdr-sig mono">SIGNALS <b>{signalsToday ?? DASH}</b></span>
        {view === 'chart' && <div className="seg">
          {LAYOUTS.map((x) => <button key={x.k} type="button" className={`chip sm ${layout === x.k ? 'is-active' : ''}`} onClick={() => onLayout(x.k)}>{x.l}</button>)}
        </div>}
      </>}
    </div>
  );
});
HeaderBar.displayName = 'HeaderBar';
