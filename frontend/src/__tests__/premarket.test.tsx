// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../services/api';
import { rulerLayout } from '../scanner/PriceRuler';
import { PremarketGrid } from '../scanner/premarket/PremarketGrid';
import { PremarketDesk } from '../scanner/premarket/PremarketDesk';
import { filterItems, fmt, loadSync, saveSync, sortItems, syncTags } from '../scanner/premarket/model';
import type { PmItem, PmResp } from '../scanner/premarket/types';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const item = (symbol: string, p: Partial<PmItem> = {}, card: Partial<NonNullable<PmItem['card']>> = {}): PmItem => ({
  symbol, kind: 'stock', date: '2026-12-18', expiry: '2026-12-18', trading_days: 0, spot: 100, quote_source: 'PRE', step: 1,
  nodes: { CALL: 105, PUT: 95, FLIP: 99.6, MAG: 105, RES: null, SUP: null, ACC: [95] },
  flags: { pw_inverted: false, no_reliable_flip: false, above_cw: false, mag_label: 'MAG' },
  regime: { pos_ratio: 0.5, label: 'MIXED' }, vol: { atm_iv: 0.35, move_pct: 0.022, move_abs: 2.2, tier: 'HIGH' },
  walls: { near_cw: false, near_pw: false, in_zone_cw: false, in_zone_pw: false },
  card: {
    direction: 'LONG', is_range_dominant: false, entry: 101, sl: 99.6, tp1: 102, tp2: 103, rr_t1: 0.71, rr_t2: 1.43, grade: 'B',
    trigger_text: '突破 101 回踩企稳买多', narrow_magnet: false, radar: { rocket: null, drop: null },
    bias: { bull: 38, range: 31, bear: 31 }, up_trig: 101, down_trig: 99.6, risk_on: 101, risk_off: 99.6, grid_up: 101, grid_dn: 99, ...card,
  },
  opportunities: [
    { kind: 'pullback_call', label: '回踩 Call', side: 'CALL', entry: 99.6, sl: 98.6, tp1: 101, tp2: 105, rr_t1: 1.4, rr_t2: 5.4, trigger: '回踩 99.6 守住买 Call', visible: true },
    { kind: 'defend_call', label: '防守 Call', side: 'CALL', entry: 95, sl: 94, tp1: 96, tp2: 99.6, rr_t1: 1, rr_t2: 4.6, trigger: '回落', visible: false },
  ],
  contract: { code: 'US.X', expiry: '2026-12-18', strike: 100, type: 'CALL', mid_price: null, iv: 0.35, delta: 0.508, spread_pct: null, liquidity_checked: false },
  contract_label: `${symbol} 12/18 $100C — | IV 35% | Δ 0.51`, watch_low: { from: 94, to: 95, basis: 'Put Wall' },
  branches: ['高开', '平开', '低开'], ...p,
});

describe('premarket model', () => {
  const items = [
    item('AAA', {}, { grade: 'A+', radar: { rocket: { score: 80, reasons: ['x'] }, drop: null } }),
    item('BBB', {}, { direction: 'SHORT', narrow_magnet: true, radar: { rocket: null, drop: { score: 60, reasons: ['y'] } } }),
    item('CCC', { card: undefined, error: '期权链为空' }),
  ];
  it('filters by direction / radar / narrow magnet', () => {
    expect(filterItems(items, 'long', false).map((i) => i.symbol)).toEqual(['AAA']);
    expect(filterItems(items, 'rocket', false).map((i) => i.symbol)).toEqual(['AAA']);
    expect(filterItems(items, 'drop', false).map((i) => i.symbol)).toEqual(['BBB']);
    expect(filterItems(items, 'all', true).map((i) => i.symbol)).toEqual(['AAA']);
    expect(filterItems(items, 'all', false)).toHaveLength(3);
  });
  it('sorts by grade with failed last', () => {
    expect(sortItems(items, 'grade').map((i) => i.symbol)).toEqual(['AAA', 'BBB', 'CCC']);
  });
  it('fmt keeps integers intact', () => {
    expect(fmt(100)).toBe('100');
    expect(fmt(7200, 0)).toBe('7200');
    expect(fmt(99.6)).toBe('99.6');
    expect(fmt(null)).toBe('—');
  });
  it('sync tags round-trip through storage, SPXW maps to SPX', () => {
    const mem: Record<string, string> = {};
    const store = { getItem: (k: string) => mem[k] ?? null, setItem: (k: string, v: string) => { mem[k] = v; } };
    const it0 = item('SPXW');
    saveSync(it0, store);
    const tags = loadSync('SPX', '2026-12-18', store);
    expect(tags).toEqual(syncTags(it0));
    expect(tags.map((t) => t.key)).toContain('盘前FLIP');
    expect(loadSync('SPX', '2026-12-19', store)).toEqual([]);
  });
  it('ruler places FLIP / MAG ticks inside the track', () => {
    const l = rulerLayout({ direction: 'LONG', spot: 100, entry: 101, sl: 99.6, tp1: 102, tp2: 103, ticks: [{ label: 'FLIP', price: 99.6, color: '#3B82F6' }, { label: 'MAG', price: 105, color: '#A855F7' }] });
    expect(l.ticks.map((t) => t.label)).toEqual(['FLIP', 'MAG']);
    expect(l.ticks.every((t) => t.x >= 0 && t.x <= 100)).toBe(true);
    expect(rulerLayout({ direction: 'LONG', spot: 100, entry: 101, sl: 99, tp1: 102, tp2: 103 }).ticks).toEqual([]);
  });
});

describe('premarket views', () => {
  let host: HTMLDivElement, root: Root;
  const resp: PmResp = {
    state: { running: false, stage: 'done', last_error: null, last_run_at: null }, live_at: null,
    result: {
      date: '2026-12-18', generated_at: '2026-12-18T09:14:50-05:00',
      items: [item('SPXW', { kind: 'index' }), item('SPY', { kind: 'etf', live_price: 101.5, status: '已触发', risk_state: 'ON' }),
        item('QQQ', { kind: 'etf' }, { radar: { rocket: { score: 77, reasons: ['突破上墙挤压'] }, drop: null } }), item('NVDA', { card: undefined, error: '期权链为空' })],
      summary: { total: 4, ok: 3, failed: ['NVDA'], fallback: [], regime: { POSITIVE: 0, MIXED: 3, NEGATIVE: 0 }, rocket: ['QQQ'], drop: [],
        near_walls: [{ symbol: 'SPY', wall: 'CW', in_zone: true, dist: 0.2 }], move_top: [{ symbol: 'SPY', move_pct: 0.022, tier: 'HIGH' }],
        top_long: ['SPY'], top_short: [], top_magnet: [] },
    },
  };
  beforeEach(() => {
    host = document.createElement('div');
    document.body.appendChild(host);
    root = createRoot(host);
    vi.spyOn(api, 'premarket').mockResolvedValue(resp);
    vi.spyOn(api, 'premarketTv').mockResolvedValue('META | SPY');
    Object.assign(navigator, { clipboard: { writeText: vi.fn().mockResolvedValue(undefined) } });
  });
  afterEach(() => { act(() => root.unmount()); host.remove(); vi.restoreAllMocks(); });
  const flush = async () => { for (let i = 0; i < 5; i++) await act(async () => { await Promise.resolve(); }); };

  it('renders cards, index bar, filters and drawer copy', async () => {
    act(() => root.render(<PremarketGrid onChart={() => {}} />));
    await flush();
    expect(host.querySelector('[data-testid="pm-index-bar"]')!.textContent).toContain('SPXW');
    expect(host.querySelectorAll('.ab-card')).toHaveLength(4);
    expect(host.querySelector('[data-testid="pm-SPY"] .ab-foot')!.textContent).toContain('已触发');
    expect(host.querySelector('[data-testid="pm-QQQ"]')!.textContent).toContain('🚀 77');
    expect(host.querySelectorAll('[data-testid="ruler-tick-FLIP"]').length).toBeGreaterThan(0);
    const chip = [...host.querySelectorAll('button')].find((b) => b.textContent === '🚀')!;
    act(() => chip.click());
    expect(host.querySelectorAll('.ab-card')).toHaveLength(1);
    const sym = host.querySelector('[data-testid="pm-QQQ"] .ab-sym') as HTMLButtonElement;
    act(() => sym.click());
    const drawer = host.querySelector('[data-testid="pm-drawer"]')!;
    expect(drawer.textContent).toContain('6 类交易机会');
    expect(drawer.textContent).toContain('PW 倒挂，隐藏');
    const copy = [...drawer.querySelectorAll('button')].find((b) => b.textContent?.includes('复制单标的 TV 配置'))!;
    await act(async () => { copy.click(); });
    await flush();
    expect(api.premarketTv).toHaveBeenCalledWith('QQQ');
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith('META | SPY');
  });

  it('desk renders 4 modules with readable levels and opens the drawer', async () => {
    const onAmbush = vi.fn();
    act(() => root.render(<PremarketDesk onAmbush={onAmbush} onChart={() => {}} />));
    await flush();
    const meta = host.querySelector('[data-testid="pmd-meta"]')!.textContent!;
    expect(meta).toContain('交易日 2026-12-18');
    expect(meta).toContain('成功 3/4');
    expect(meta).toContain('条件偏向均值');
    expect(host.querySelector('[data-testid="pmd-market"]')!.textContent).toContain('接受 101');
    expect(host.querySelector('[data-testid="pmd-radar"]')!.textContent).toContain('突破上墙挤压');
    expect(host.querySelector('[data-testid="pmd-top9"]')!.textContent).toContain('接受 101 → 103');
    expect(host.querySelector('[data-testid="pmd-vol"]')!.textContent).toContain('SPY (2.2%)');
    const cell = host.querySelector('[data-testid="pm-cell-QQQ"]')!;
    expect(cell.textContent).toContain('上墙 105');
    expect(cell.textContent).toContain('下墙 95');
    expect(cell.textContent).toContain('↑ 101 → 102');
    expect(host.querySelectorAll('.pmd-card')).toHaveLength(4);
    const rocket = [...host.querySelectorAll('[data-testid="pmd-grid"] button')].find((b) => b.textContent?.startsWith('🚀 飞升'))!;
    act(() => (rocket as HTMLButtonElement).click());
    expect(host.querySelectorAll('.pmd-card')).toHaveLength(1);
    act(() => (cell as HTMLButtonElement).click());
    const drawer = host.querySelector('[data-testid="pm-drawer"]')!;
    expect(drawer.textContent).toContain('核心参数');
    act(() => ([...drawer.querySelectorAll('button')].find((b) => b.textContent?.includes('去埋伏标尺'))! as HTMLButtonElement).click());
    expect(onAmbush).toHaveBeenCalledWith('QQQ');
  });
});
