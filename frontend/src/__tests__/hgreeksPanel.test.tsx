// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../services/api';
import { HgreeksPanel } from '../vol/HgreeksPanel';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const conv = (c: number) => ({ net_gex_1pct: 0, vanna_shares_per_vol_pt: 0, charm_shares_per_day: 0, gamma_demand_usd: 0, vanna_demand_usd: 0, charm_demand_usd: c, total_3factor_demand_usd: 0 });
const HG = {
  ticker: 'AAPL', status: 'ok', baseline: { baseline_mode: 'cold_start_1d', days: 2, need: 5 }, low_freq_sampling: true,
  three_factor: { status: 'ok', conventions: { street_oi: conv(2e6), customer_long_0dte: conv(-2e6) } },
  speed_cliff: { status: 'ok', speed_cliff_strike: 230, speed_usd_per_pt: 1e5 }, zomma_flip: { status: 'ok', zomma_flip_shift_per_vol_pt: 1.4 },
};

describe('HgreeksPanel', () => {
  let root: Root; let host: HTMLDivElement;
  const q = (s: string) => host.querySelector(`[data-testid="${s}"]`) as HTMLElement | null;
  const tick = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  beforeEach(() => { vi.useFakeTimers(); host = document.createElement('div'); document.body.append(host); root = createRoot(host); });
  afterEach(() => { act(() => root.unmount()); host.remove(); vi.useRealTimers(); vi.restoreAllMocks(); });

  it('个股：临时基线 + 低频采样 + CALL_SQUEEZE + Charm 分歧高亮 + Speed / Zomma', async () => {
    vi.spyOn(api, 'hgreeks').mockResolvedValue(HG as never);
    vi.spyOn(api, 'pulse').mockResolvedValue({ ticker: 'AAPL', call_split: { state: 'CALL_SQUEEZE_BULL', iv_unavailable: false } } as never);
    act(() => root.render(<HgreeksPanel ticker="AAPL" />)); await tick(10);
    expect(q('badge-provisional')?.textContent).toBe('临时基线');
    expect(q('badge-low_freq')?.textContent).toBe('低频采样');
    expect(q('call-split')?.textContent).toBe('CALL_SQUEEZE');
    expect(q('hg-diverge')).not.toBeNull();
    expect(q('hg-charm')?.className).toContain('is-diverge');
    expect(q('hg-speed')?.textContent).toContain('230');
    expect(q('hg-zomma')?.textContent).toContain('+1.4');
  });
  it('三因子缺 5 分钟历史：null 渲染为 — 并带 missing 提示，不出现 NaN', async () => {
    const nul = { ...conv(-5e5), gamma_demand_usd: null, vanna_demand_usd: null, total_3factor_demand_usd: null };
    vi.spyOn(api, 'hgreeks').mockResolvedValue({ ...HG, ticker: 'SPX', three_factor: { status: 'ok', input_mode: 'observed_5m', complete: false,
      missing: ['delta_spot_pct_5m', 'delta_iv_pts_5m'], conventions: { street_oi: nul, customer_long_0dte: nul } } } as never);
    vi.spyOn(api, 'pulse').mockResolvedValue(null as never);
    act(() => root.render(<HgreeksPanel ticker="SPX" />)); await tick(10);
    expect(q('hg-3f-gamma')?.textContent).toBe('—'); expect(q('hg-3f-vanna')?.textContent).toBe('—'); expect(q('hg-3f-total')?.textContent).toBe('—');
    expect(q('hg-3f-missing')).not.toBeNull(); expect(q('hg-3f')?.title).toContain('5 分钟现货变动');
    expect(host.textContent).not.toContain('NaN');
  });
  it('指数不查 pulse；同向不高亮；回放日不请求', async () => {
    const hg = vi.spyOn(api, 'hgreeks').mockResolvedValue({ ...HG, ticker: 'SPX', baseline: { baseline_mode: 'tod_ready' }, low_freq_sampling: false, three_factor: { status: 'ok', conventions: { street_oi: conv(1), customer_long_0dte: conv(2) } } } as never);
    const pu = vi.spyOn(api, 'pulse').mockResolvedValue(null as never);
    act(() => root.render(<HgreeksPanel ticker="SPX" />)); await tick(10);
    expect(pu).not.toHaveBeenCalled(); expect(q('call-split')).toBeNull(); expect(q('hg-diverge')).toBeNull(); expect(q('badge-provisional')).toBeNull();
    hg.mockClear();
    act(() => root.render(<HgreeksPanel ticker="SPX" live={false} />)); await tick(10);
    expect(hg).not.toHaveBeenCalled(); expect(host.textContent).toContain('回放日不提供');
  });
});
