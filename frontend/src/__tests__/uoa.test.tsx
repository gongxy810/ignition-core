// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe as group, expect, it, vi } from 'vitest';
import { api } from '../services/api';
import { liveSocket, type WsItem } from '../services/ws';
import { UoaView } from '../uoa/UoaView';
import { UoaStore, badgeOf, describe, pass, ringOf, voiWidth, type OpenClose, type UoaCard, type UoaLeg, type UoaResp } from '../uoa/model';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const T0 = Date.UTC(2026, 11, 11, 15, 0, 0, 7);
const oc = (p: Partial<OpenClose> = {}): OpenClose => ({ p_open: 0.82, eta: 0.64, label: 'EST_BTO', likely: 'BTO_LIKELY', guaranteed_open: 0, missing: [], ...p });
const leg = (p: Partial<UoaLeg> = {}): UoaLeg => ({
  contract: 'O:SPY261218C00700000', expiry: '2026-12-18', strike: 700, right: 'C', d: 1, size: 200, price: 5, prem: 100_000,
  fills: 1, delta: 0.5, iv: 0.18, oi: 50, prior_vol: 0, vol_oi: 4, open_close: oc(), ...p });
const card = (i: number, p: Partial<UoaCard> = {}): UoaCard => ({
  id: `c${i}`, ts: T0 + i, ticker: 'SPY', kind: 'single', type: 'BLOCK', fills: 1, exch_cnt: null, size: 200, prem: 100_000,
  net_prem: 100_000, net_delta: 10_000, bias: 'BULLISH', vol_oi: 4, open_close: oc(), note: null, legs: [leg()], ...p });
const vert = (i: number) => card(i, { kind: 'multi', type: 'VERTICAL_SPREAD', bias: 'BEARISH', net_prem: -30_000,
  legs: [leg({ d: -1 }), leg({ contract: 'O:SPY261218C00705000', strike: 705 })] });
const resp = (cards: UoaCard[], p: Partial<UoaResp> = {}): UoaResp => ({ status: 'ok', day: '2026-12-11', cards, total: cards.length, notes: ['n'], replay: null, ...p });

group('异动扫描纯函数', () => {
  it('徽章颜色与文字；没有条件码证据不写 ISO', () => {
    expect(badgeOf({ type: 'ISO_SWEEP', note: null })).toMatchObject({ text: 'ISO SWEEP', color: '#FCC934' });
    expect(badgeOf({ type: 'ISO_SWEEP', note: '上游扫单标记' }).text).toBe('SWEEP');
    expect(badgeOf({ type: 'BLOCK', note: null }).color).toBe('#C58AF9');
    expect(badgeOf({ type: 'VERTICAL_SPREAD', note: null })).toMatchObject({ text: 'VERTICAL', capsule: true });
    expect(badgeOf({ type: 'CALENDAR_ROLL', note: null })).toMatchObject({ text: 'CALENDAR ROLL', capsule: true });
    expect(badgeOf({ type: 'SOMETHING_X', note: null }).text).toBe('未分类');
  });
  it('概率环：标签、必然开仓张数、缺项说明、缺数据', () => {
    expect(ringOf(oc())).toMatchObject({ text: 'BTO', tone: 'open', pct: 0.82 });
    expect(ringOf(oc({ label: 'EST_STC', p_open: 0.2, eta: -0.6 }))).toMatchObject({ text: 'STC', tone: 'close' });
    expect(ringOf(oc({ label: 'MIXED_UNCERTAIN' }))).toMatchObject({ text: '混合', tone: 'mixed' });
    const g = ringOf(oc({ label: 'GUARANTEED_BTO', guaranteed_open: 1500, missing: ['iv_pop'] }));
    expect(g.title).toContain('至少 1,500 张必为新开仓');
    expect(g.title).toContain('报价 IV 跳变 缺失');
    expect(g.title).not.toMatch(/GUARANTEED|iv_pop/);
    expect(ringOf(null)).toMatchObject({ text: '—', pct: null });
  });
  it('倍数条、组合描述、筛选', () => {
    expect([voiWidth(null), voiWidth(2.5), voiWidth(99)]).toEqual([0, 50, 100]);
    expect(describe(vert(1))).toBe('26-12-18 · 700C / 705C');
    expect(describe(card(1, { legs: [] }))).toBe('上游未提供子腿');
    expect(pass(vert(1), 'multi', 0)).toBe(true);
    expect(pass(card(1), 'multi', 0)).toBe(false);
    expect(pass(card(1), 'all', 100_001)).toBe(false);
  });
  it('集合：撤回后并入、请求途中的推送不丢、换日要求重取', () => {
    const s = new UoaStore();
    s.begin();
    expect(s.push({ day: 'd', cards: [card(2)], removed: ['c1'] })).toBe(false);
    s.snapshot('d', [card(1)]);
    expect(s.flush().map((c) => c.id)).toEqual(['c2']);
    const same = s.list;
    expect(s.flush()).toBe(same);
    expect(s.push({ day: 'd', cards: [card(2, { size: 5 })], removed: ['c2'] })).toBe(true);
    expect(s.flush()[0].size).toBe(5);
  });
});

group('异动扫描台', () => {
  let root: Root;
  let host: HTMLDivElement;
  let emit: (it: WsItem) => void;
  let subs: string[];
  const el = (id: string) => host.querySelector(`[data-id=${id}]`) as HTMLElement;
  const ids = () => [...host.querySelectorAll<HTMLElement>('[data-id]')].map((e) => e.dataset.id);
  const legs = () => host.querySelectorAll('[data-testid=uoa-leg]').length;
  const tick = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  const btn = (t: string) => [...host.querySelectorAll('button')].find((b) => b.textContent === t) as HTMLButtonElement;

  beforeEach(() => {
    vi.useFakeTimers();
    subs = [];
    vi.spyOn(liveSocket, 'subscribe').mockImplementation((t) => { subs.push(...t); return () => undefined; });
    vi.spyOn(liveSocket, 'onItem').mockImplementation((f) => { emit = f; return () => undefined; });
    host = document.body.appendChild(document.createElement('div')); root = createRoot(host);
  });
  afterEach(() => { act(() => root.unmount()); host.remove(); vi.restoreAllMocks(); vi.useRealTimers(); });

  it('默认折叠；点父行展开子腿、再点收起；可切到全部展开', async () => {
    vi.spyOn(api, 'uoa').mockResolvedValue(resp([vert(1), card(2)]));
    act(() => root.render(<UoaView />));
    await tick(100);
    expect(ids()).toEqual(['c2', 'c1']);
    expect(legs()).toBe(0);
    const row = el('c1').querySelector('.uo-row') as HTMLButtonElement;
    expect(row.getAttribute('aria-expanded')).toBe('false');
    act(() => row.click());
    expect(legs()).toBe(2);
    act(() => row.click());
    expect(legs()).toBe(0);
    act(() => btn('展开子腿').click());
    expect(legs()).toBe(3);
  });

  it('徽章与 Delta 方向颜色；缺 Delta 显示「—」', async () => {
    vi.spyOn(api, 'uoa').mockResolvedValue(resp([card(1), vert(2), card(3, { bias: 'NEUTRAL' }), card(4, { bias: null, net_delta: null, type: 'ISO_SWEEP' })]));
    act(() => root.render(<UoaView />));
    await tick(100);
    const color = (id: string, sel: string) => (el(id).querySelector(sel) as HTMLElement | null)?.style.color;
    expect(color('c1', '[data-testid=bias]')).toBe('rgb(129, 201, 149)');
    expect(color('c2', '[data-testid=bias]')).toBe('rgb(217, 48, 37)');
    expect(color('c3', '[data-testid=bias]')).toBe('rgb(170, 170, 170)');
    expect(el('c4').querySelector('[data-testid=bias]')).toBeNull();
    expect(color('c4', '.uo-badge')).toBe('rgb(252, 201, 52)');
    expect(color('c1', '.uo-badge')).toBe('rgb(197, 138, 249)');
    expect(el('c2').querySelector('.is-capsule')).not.toBeNull();
    expect(el('c2').textContent).toContain('-$30');
  });

  it('实时推送：新增、撤回孤腿换成组合；展开状态保留', async () => {
    vi.spyOn(api, 'uoa').mockResolvedValue(resp([card(1, { type: 'UNPAIRED_LEG' }), card(2)]));
    act(() => root.render(<UoaView />));
    await tick(100);
    expect(subs).toEqual(['uoa:*']);
    act(() => (el('c2').querySelector('.uo-row') as HTMLButtonElement).click());
    act(() => emit({ type: 'uoa', ticker: 'SPY', day: '2026-12-11', cards: [vert(9)], removed: ['c1'] }));
    expect(ids()).toEqual(['c2', 'c1']);
    await tick(100);
    expect(ids()).toEqual(['c9', 'c2']);
    expect(legs()).toBe(1);
  });

  it('接口失败后自动恢复；换日推送触发重取；多腿为空说明原因', async () => {
    const spy = vi.spyOn(api, 'uoa').mockRejectedValueOnce(new Error('500')).mockResolvedValue(resp([card(1)]));
    act(() => root.render(<UoaView />));
    await tick(100);
    expect(host.textContent).toContain('接口错误，自动重试中');
    await tick(2100);
    expect(ids()).toEqual(['c1']);
    const n = spy.mock.calls.length;
    act(() => emit({ type: 'uoa', ticker: 'SPY', day: '2026-12-14', cards: [card(5)], removed: [] }));
    expect(spy.mock.calls.length).toBe(n + 1);
    spy.mockResolvedValue(resp([]));
    act(() => btn('多腿策略').click());
    await tick(100);
    expect(host.textContent).toContain('无法还原多腿组合');
  });
});
