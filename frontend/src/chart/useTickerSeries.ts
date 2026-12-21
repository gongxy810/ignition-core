import { useCallback, useEffect, useMemo, useSyncExternalStore } from 'react';
import { hasVolume } from './ignitionProvider';
import { marketData, type TickerSeries } from './marketData';
import { liveSocket, type BarMsg } from '../services/ws';

export function useTickerSeries(ticker: string | null, visible: boolean, enabled = true, coalesce = false): TickerSeries | null {
  const series = useMemo(() => (ticker ? marketData.get(ticker, hasVolume(ticker)) : null), [ticker]);
  const subscribe = useCallback((cb: () => void) => {
    if (!visible || !enabled || !series) return () => {};
    if (!coalesce) return series.onChange(cb);
    let raf = 0;
    const off = series.onChange(() => {
      if (!raf && !document.hidden) raf = requestAnimationFrame(() => { raf = 0; cb(); });
    });
    return () => { off(); cancelAnimationFrame(raf); };
  }, [series, visible, enabled, coalesce]);
  useSyncExternalStore(
    subscribe,
    () => (series ? series.version : -1),
  );
  useEffect(() => {
    if (!series || !enabled) return;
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
  }, [series, enabled]);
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
