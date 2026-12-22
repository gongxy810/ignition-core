// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { PaperView } from '../paper/PaperView';

afterEach(() => vi.unstubAllGlobals());
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

it('loads only paper APIs and submits a simulated manual order', async () => {
  const config = {
    ticker: 'SPY', right: 'AUTO', dte: 0, selection: 'delta', target_delta: .3,
    target_price_min: .25, target_price_max: 2, budget_per_trade: 500,
    sl_pct: 25, tp_pct: 50, trail_pct: null, force_close_et: '15:55',
    fill_mode: 'mid', max_open_per_ticker: 1, cooldown_s: 300, signal_names: [],
  };
  const stats = { trades: 0, win_rate_pct: null, avg_planned_rr: null, avg_realized_r: null,
    profit_factor: null, gross_profit: 0, cumulative_pnl_usd: 0, cumulative_roi_pct: null };
  const fetch = vi.fn(async (path: string, _init: RequestInit) => ({
    ok: true,
    json: async () => path.includes('test-order') ? {} : { config, enabled: false, stats, positions: [], history: [] },
  }));
  vi.stubGlobal('fetch', fetch);
  const host = document.body.appendChild(document.createElement('div'));
  const root = createRoot(host);
  try {
    await act(async () => root.render(<PaperView tickers={['SPY', 'QQQ']} />));
    expect(host.textContent).toContain('策略配置');
    const buy = Array.from(host.querySelectorAll('button')).find(b => b.textContent === '测试买入 Call');
    expect(buy).toBeDefined();
    await act(async () => buy?.click());
    expect(host.textContent).toContain('模拟 Call 已开仓');
    expect(fetch.mock.calls.some(([path, init]) =>
      path.endsWith('/api/paper/test-order') && init.method === 'POST' && init.body === '{"right":"CALL"}',
    )).toBe(true);
    expect(fetch.mock.calls.every(([path]) => path.includes('/api/paper/'))).toBe(true);
  } finally {
    act(() => root.unmount());
    host.remove();
  }
});

it('filters stats by signal source and shows the per-source comparison', async () => {
  const config = {
    ticker: 'SPY', right: 'AUTO', dte: 0, selection: 'delta', target_delta: .3,
    target_price_min: .25, target_price_max: 2, budget_per_trade: 500,
    sl_pct: 25, tp_pct: 50, trail_pct: null, force_close_et: '15:55',
    fill_mode: 'mid', max_open_per_ticker: 1, cooldown_s: 300, signal_names: ['FLOW_*'], sources: ['flow_marker'],
  };
  const stats = (trades: number) => ({ trades, win_rate_pct: trades ? 100 : null, avg_planned_rr: null, avg_realized_r: null,
    profit_factor: null, gross_profit: trades * 10, cumulative_pnl_usd: trades * 10, cumulative_roi_pct: null });
  const fetch = vi.fn(async (_path: string, _init?: RequestInit) => ({
    ok: true,
    json: async () => ({ config, enabled: true, stats: stats(3), positions: [], history: [],
      stats_by_source: { module5: stats(1), flow_marker: stats(2), manual: stats(0) } }),
  }));
  vi.stubGlobal('fetch', fetch);
  const host = document.body.appendChild(document.createElement('div'));
  const root = createRoot(host);
  try {
    await act(async () => root.render(<PaperView tickers={['SPY']} />));
    const boxes = Array.from(host.querySelectorAll<HTMLInputElement>('.paper-sources input'));
    expect(boxes.map(b => b.checked)).toEqual([false, true]);
    expect(host.querySelector('table[aria-label="按来源对比"]')?.textContent).toContain('流向事件 FLOW_*');
    const select = host.querySelector<HTMLSelectElement>('select[aria-label="按信号来源筛选"]')!;
    await act(async () => {
      select.value = 'flow_marker';
      select.dispatchEvent(new Event('change', { bubbles: true }));
    });
    expect(fetch.mock.calls.some(([path]) => path.includes('state?') && path.includes('source=flow_marker'))).toBe(true);
  } finally {
    act(() => root.unmount());
    host.remove();
  }
});
