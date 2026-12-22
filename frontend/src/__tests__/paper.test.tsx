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
    expect(host.textContent).not.toContain('单笔仓位上限');  // 旧后端配置没有新字段：不显示、不回传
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

it('shows account risk, breaker state, partial positions and settlement source', async () => {
  const config = {
    ticker: 'SPY', right: 'AUTO', dte: 0, selection: 'delta', target_delta: .3,
    target_price_min: .25, target_price_max: 2, budget_per_trade: 500,
    sl_pct: 25, tp_pct: 50, trail_pct: null, force_close_et: '15:55',
    fill_mode: 'mid', max_open_per_ticker: 1, cooldown_s: 300, signal_names: [], sources: ['module5', 'flow_marker'],
    initial_equity: 5000, max_position_pct: .12, daily_loss_limit_pct: .06, tp1_fraction: .8, max_spread_pct: .25,
  };
  const stats = { trades: 1, win_rate_pct: 100, avg_planned_rr: 2, avg_realized_r: 1, profit_factor: null, gross_profit: 250,
    cumulative_pnl_usd: 250, cumulative_roi_pct: 62.5 };
  const base = { ticker: 'SPY', right: 'CALL', strike: 600, expiry: '2026-12-21', cost: 400, entry_at: 1, entry_price: 2,
    signal: 'FLOW_TURN_UP', source: 'flow_marker', planned_rr: 2, realized_r: 1, roi_pct: 50 };
  const positions = [{ ...base, id: 2, qty: 6, qty_open: 2, mark: 2.5, exit_price: null, closed_at: null, exit_reason: null,
    pnl_usd: 200, stop_price: 2, tp1_at: 10 }];
  const history = [{ ...base, id: 1, qty: 2, mark: 3.25, exit_price: 3.25, closed_at: 2, exit_reason: 'expired',
    exit_quote_source: 'intrinsic', pnl_usd: 250 }];
  const account = { initial_equity: 5000, current_equity: 4550, realized_pnl_usd: -450, day_pnl_usd: -450,
    daily_loss_limit_usd: -300, max_position_usd: 546, halted: true };
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true,
    json: async () => ({ config, enabled: true, stats, positions, history, account }) })));
  const host = document.body.appendChild(document.createElement('div'));
  const root = createRoot(host);
  try {
    await act(async () => root.render(<PaperView tickers={['SPY']} />));
    const text = host.textContent ?? '';
    expect(text).toContain('已触发单日亏损熔断');
    expect(text).toContain('$4,550.00');
    expect(text).toContain('2 / 6');
    expect(text).toContain('尾仓止损 2.00');
    expect(text).toContain('到期结算');
    expect(text).toContain('按收盘内在价值');
    const cap = Array.from(host.querySelectorAll('label')).find(l => l.textContent?.startsWith('单笔仓位上限'));
    expect(cap?.querySelector('input')?.value).toBe('12');
  } finally {
    act(() => root.unmount());
    host.remove();
  }
});
