import { useEffect, useState } from 'react';
import type { VelaWorkspace } from '@luxalgo/vela/workspace';

/**
 * 顶栏 ↔ Vela 图表的控制：周期、线型、复位视图、指标开关。只调 Vela 公开 API。
 */
export interface TfButton { label: string; tf?: string; preset?: '1D' }

/** 17.jpg 第一行：1m 2m 3m 5m FULL 1H 2H 4H（FULL = 当日全时段视图）。 */
export const TF_BUTTONS: TfButton[] = [
  { label: '1m', tf: '1' }, { label: '2m', tf: '2' }, { label: '3m', tf: '3' }, { label: '5m', tf: '5' },
  { label: 'FULL', preset: '1D' }, { label: '1H', tf: '60' }, { label: '2H', tf: '120' }, { label: '4H', tf: '240' },
];

export type PriceStyleName = 'candles' | 'line';

const tfMinutes = (tf: string) => (/^\d+$/.test(tf) ? Number(tf) : tf === '1D' ? 390 : 1950);

export function setTimeframe(ws: VelaWorkspace, tf: string): void {
  if (ws.chart.market.timeframe !== tf) void ws.chart.setMarket({ timeframe: tf });
}

export function showFullSession(ws: VelaWorkspace): void {
  ws.chart.setVisibleRangePreset('1D');
}

export function setPriceStyle(ws: VelaWorkspace, style: PriceStyleName): void {
  ws.chart.renderer.set('priceStyle', style);
}

/** 复位视图：最近 120 根。 */
export function resetView(ws: VelaWorkspace): void {
  const vr = ws.chart.getVisibleRange();
  if (!vr) return;
  const tf = ws.chart.market.timeframe ?? '1';
  ws.chart.setVisibleRange({ from: vr.to - 120 * tfMinutes(tf) * 60_000, to: vr.to });
}

export function hasIndicator(ws: VelaWorkspace, type: string): boolean {
  return ws.chart.indicators().some((h) => h.nativeType === type);
}

export function toggleIndicator(ws: VelaWorkspace, type: string, on?: boolean): void {
  const hs = ws.chart.indicators().filter((h) => h.nativeType === type);
  const want = on ?? !hs.length;
  if (want && !hs.length) ws.chart.addNativeIndicator(type);
  if (!want) hs.forEach((h) => h.remove());
}

/** 图表状态快照（周期 / 线型 / 已开指标），图表事件触发时刷新。 */
export interface ChartState { tf: string; style: string; indicators: Set<string> }

export function useChartState(ws: VelaWorkspace | null): ChartState | null {
  const [st, setSt] = useState<ChartState | null>(null);
  useEffect(() => {
    if (!ws) { setSt(null); return; }
    const read = () => setSt({
      tf: ws.chart.market.timeframe ?? '1',
      style: String(ws.chart.renderer.get('priceStyle') ?? 'candles'),
      indicators: new Set(ws.chart.indicators().map((h) => h.nativeType ?? '').filter(Boolean)),
    });
    read();
    const offs = (['market:changed', 'load:end', 'indicator:added', 'indicator:removed'] as const)
      .map((ev) => ws.chart.on(ev, () => queueMicrotask(read)));
    const id = window.setInterval(read, 2000); // 线型等无事件的状态兜底
    return () => { offs.forEach((o) => o()); window.clearInterval(id); };
  }, [ws]);
  return st;
}
