// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../services/api';
import { liveSocket, type WsItem } from '../services/ws';
import { FlowView } from '../flow/FlowView';
import {
  COLORS, FULL, clampRange, extent, fmtVal, gaugeNote, gaugeScale, indexAt, linePath, mergePoint, minuteAt, niceTicks, rolling, xOf, zoom,
  type FlowPanelResp, type FlowSeries, type Gauge,
} from '../flow/model';
import type { LevelsResp } from '../panel/types';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const DAY = '2026-12-11';
const D0 = Date.UTC(2026, 11, 11) / 1000;
const T = (m: number) => D0 + m * 60;
const series = (p: Partial<FlowSeries> = {}): FlowSeries => {
  const c = (a: number, b: number, d: number) => [a, b, d];
  return { time: [T(571), T(572), T(573)], call_usd: c(1e6, 2e6, 9e6), put_usd: c(-1e6, -1e6, -4e6), total_usd: c(0, 1e6, 5e6),
    call_sh: c(1000, 2000, 9000), put_sh: c(-1000, -1000, -4000), total_sh: c(0, 1000, 5000), dte0_usd: c(0, 0, 1e6), dte0_sh: c(0, 0, 10),
    ncp: c(1e6, 2e6, 3e6), npp: c(5e5, 5e5, -1e6), net: c(5e5, 1.5e6, 4e6), dw: c(0, 0, 1e5), ...p };
};
const g = (p: Partial<Gauge> = {}): Gauge => ({ current: 5e6, days: 12, range_30d: [-1e7, 1e7], range_5d: [-5e6, 8e6], pct_30d: 75, pct_5d: 76.9, beyond: false, status: 'partial', ...p });
const resp = (p: Partial<FlowPanelResp> = {}): FlowPanelResp => ({ ticker: 'SPY', status: 'ok', day: DAY, members: ['SPY'], missing: [], basket: false, replay: null,
  series: series(), gauge: { usd: g(), shares: g({ current: 5000, range_30d: [-1e4, 1e4], range_5d: [-1e3, 8e3] }) }, degradations: ['d'], ...p });
const point = (m: number, p: Record<string, number | null> = {}) => ({ time: T(m), call_usd: 2e7, put_usd: -5e6, call_sh: 2e4, put_sh: -5e3, dte0_usd: 0, dte0_sh: 0, ncp: 8e6, npp: -2e6, ncp_otm: 1e6, npp_otm: -1e6, dw: 1, dw_otm: 2, ...p });

describe('三层面板纯函数', () => {
  it('采样点：同分钟覆盖、新分钟追加、旧点忽略、OTM 取对应口径', () => {
    const s = series();
    const a = mergePoint(s, point(573), false);
    expect(a.time.length).toBe(3);
    expect([a.total_usd![2], a.ncp![2], a.net![2]]).toEqual([1.5e7, 8e6, 1e7]);
    const b = mergePoint(a, point(574), true);
    expect([b.time.length, b.ncp![3], b.net![3], b.dw![3]]).toEqual([4, 1e6, 2e6, 2]);
    expect(mergePoint(s, point(572), false)).toBe(s);
    const basket = mergePoint(series({ total_sh: null, call_sh: null, put_sh: null }), point(574, { call_sh: null, put_sh: null }), false);
    expect(basket.total_sh).toBeNull();
  });
  it('滚动窗与后端一致：t − W 取之前最近一点，开头基数为 0', () => {
    const t = Array.from({ length: 70 }, (_, i) => (i + 1) * 60); const c = t.map((_, i) => i + 1);
    for (const w of [5, 15, 60] as const) { const r = rolling(t, c, w)!; expect([r[0], r[w - 1], r[69]]).toEqual([1, w, w]); }
    expect(rolling([60, 600], [5, 9], 5)).toEqual([5, 4]);
    expect(rolling(t, c, 0)).toBe(c);
    expect(rolling(t, null, 5)).toBeNull();
  });
  it('共享 X 轴：坐标互逆，缩放平移不越过 09:30–16:00', () => {
    expect(minuteAt(xOf(700, FULL, 800), FULL, 800)).toBe(700);
    const z = zoom(FULL, 600, 0.5);
    expect(z.b - z.a).toBeCloseTo(195);
    expect(zoom(z, 600, 10)).toEqual(FULL);
    expect(clampRange({ a: 500, b: 600 })).toEqual({ a: 570, b: 670 });
    expect(zoom({ a: 600, b: 616 }, 608, 0.1).b - 600).toBeGreaterThan(10);
  });
  it('路径遇缺值断开、只画盘中；极值、刻度、读数', () => {
    const p = linePath([T(570 + 1), T(572), T(573), T(970)], [1, null, 2, 3], FULL, 390, [0, 4], 100);
    expect(p.match(/M/g)!.length).toBe(2);
    expect(p).not.toContain('L');
    expect(extent([[1, 2]], [T(600), T(601)], FULL)![0]).toBeLessThan(0);
    expect(extent([null], [T(600)], FULL)).toBeNull();
    expect(niceTicks([-5, 5])).toContain(0);
    expect(indexAt([T(571), T(580), T(970)], null)).toBe(1);
    expect(fmtVal(-8.234e9, 'usd')).toBe('-$8,234M');
    expect([fmtVal(-2.5e6, 'usd'), fmtVal(12_300, 'sh'), fmtVal(null, 'usd')]).toEqual(['-$2.50M', '+12.3K 股', '—']);
  });
  it('量程：超出历史时刻度取并集；历史不足有说明', () => {
    expect(gaugeScale(g())!(0)).toBeCloseTo(0.5);
    expect(gaugeScale(g({ current: 3e7 }))!(3e7)).toBe(1);
    expect(gaugeScale(g({ range_30d: null }))).toBeNull();
    expect(gaugeNote(g({ status: 'insufficient_sample', days: 1 }))).toContain('1/30');
  });
});

describe('三层面板', () => {
  let root: Root; let host: HTMLDivElement; let emits: Array<(it: WsItem) => void>; let subs: string[];
  const q = (s: string) => host.querySelector(`[data-testid="${s}"]`) as HTMLElement;
  const btn = (t: string) => [...host.querySelectorAll('button')].find((b) => b.textContent === t) as HTMLButtonElement;
  const tick = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  const emit = (it: WsItem) => act(() => emits.forEach((f) => f(it)));
  const levels = { status: 'ok', labels: {} } as LevelsResp;
  const mount = async () => { act(() => root.render(<FlowView ticker="SPY" tickers={['SPX', 'SPY']} levels={levels} />)); await tick(10); };

  beforeEach(() => {
    vi.useFakeTimers(); emits = []; subs = [];
    vi.spyOn(liveSocket, 'subscribe').mockImplementation((t) => { subs.push(...t); return () => undefined; });
    vi.spyOn(liveSocket, 'onItem').mockImplementation((f) => { emits.push(f); return () => { emits = emits.filter((x) => x !== f); }; });
    vi.spyOn(api, 'klines').mockResolvedValue({ ticker: 'SPY', day: DAY, status: 'ok', bars: [571, 572, 960, 961].map((m) => ({ time: T(m), open: 700, high: 702, low: 699, close: 701, volume: 1 })) });
    host = document.body.appendChild(document.createElement('div')); root = createRoot(host);
  });
  afterEach(() => { act(() => root.unmount()); host.remove(); vi.restoreAllMocks(); vi.useRealTimers(); });

  it('三层三色线、K 线与量程表', async () => {
    vi.spyOn(api, 'flowPanel').mockResolvedValue(resp());
    await mount();
    expect(subs).toEqual(['flowpanel:SPY', 'bar:SPY']);
    expect(COLORS).toEqual({ total: '#C58AF9', call: '#FA903E', put: '#1A73E8', ncp: '#81C995', npp: '#D93025' });
    for (const [k, c] of Object.entries(COLORS)) {
      expect(q(`line-${k}`).getAttribute('stroke')).toBe(c);
      expect(q(`line-${k}`).getAttribute('d')).toMatch(/^M.*L/);
    }
    expect(q('candles').querySelector('path')!.getAttribute('d')!.match(/M/g)!.length).toBe(3); // 16:01 的不画
    for (const k of ['g30', 'g5', 'g-ring']) expect(q(k)).not.toBeNull();
    expect(q('gauge').textContent).toContain('历史 12/30 日');
    expect(q('pane-tide').textContent).toContain('NCP +$3.00M');
  });

  it('墙体线：区间内画线，区间外只在标题标方向；篮子不画', async () => {
    vi.spyOn(api, 'flowPanel').mockResolvedValue(resp());
    const lv = { status: 'ok', labels: { CW: { value: 701 }, PW: { value: 650 }, FLIP: { value: 700 } } } as unknown as LevelsResp;
    act(() => root.render(<FlowView ticker="SPY" tickers={['SPX', 'SPY']} levels={lv} />)); await tick(10);
    expect(q('wall-CW')).not.toBeNull();
    expect(q('wall-FLIP')).not.toBeNull();
    expect(q('wall-PW')).toBeNull();
    expect(q('pane-price').textContent).toContain('PW 650.00 ↓');
    act(() => btn('S&P 500 篮子').click()); await tick(10);
    expect(q('wall-CW')).toBeNull();
  });

  it('三层共用时间区间与光标', async () => {
    vi.spyOn(api, 'flowPanel').mockResolvedValue(resp());
    await mount();
    const body = host.querySelector('.fl-body')!;
    const ranges = () => ['price', 'hiro', 'tide'].map((k) => `${q(`pane-${k}`).dataset.from}-${q(`pane-${k}`).dataset.to}`);
    expect(new Set(ranges())).toEqual(new Set(['570-960']));
    act(() => { body.dispatchEvent(new WheelEvent('wheel', { deltaY: -100, clientX: 0, bubbles: true, cancelable: true })); });
    expect(new Set(ranges())).toEqual(new Set(['570-895']));
    act(() => { body.dispatchEvent(new MouseEvent('pointermove', { clientX: 0, bubbles: true })); });
    const xs = [...host.querySelectorAll('[data-testid=cross]')].map((e) => e.getAttribute('x1'));
    expect(xs.length).toBe(3);
    expect(new Set(xs).size).toBe(1);
    act(() => { body.dispatchEvent(new MouseEvent('dblclick', { bubbles: true })); });
    expect(new Set(ranges())).toEqual(new Set(['570-960']));
  });

  it('Shares / $M 切换、滚动窗口、OTM Only', async () => {
    const spy = vi.spyOn(api, 'flowPanel').mockResolvedValue(resp());
    await mount();
    expect(q('pane-hiro').textContent).toContain('Total +$5.00M');
    act(() => btn('Shares').click());
    expect(q('pane-hiro').textContent).toContain('Total +5.0K 股');
    expect(q('pane-tide').textContent).toContain('NCP +$3.00M');
    act(() => btn('$M').click());
    act(() => btn('5m').click());
    expect(btn('5m').className).toContain('is-active');
    act(() => btn('OTM Only').click());
    await tick(10);
    expect(spy.mock.calls[spy.mock.calls.length - 1]).toEqual(['SPY', { otm_only: 'true' }]);
  });

  it('每秒采样点更新线条与圆环；换日重取', async () => {
    const spy = vi.spyOn(api, 'flowPanel').mockResolvedValue(resp());
    await mount();
    const before = q('line-total').getAttribute('d'); const ring = q('g-ring').getAttribute('cy');
    emit({ type: 'flowpanel', ticker: 'SPY', day: DAY, point: point(574) });
    expect(q('pane-hiro').textContent).toContain('Total +$15.0M');
    expect(q('line-total').getAttribute('d')).not.toBe(before);
    expect(q('g-ring').getAttribute('cy')).not.toBe(ring);
    await tick(1000);
    emit({ type: 'flowpanel', ticker: 'SPY', day: DAY, point: point(574, { call_usd: 3e7 }) });
    expect(q('pane-hiro').textContent).toContain('Total +$25.0M');
    emit({ type: 'flowpanel', ticker: 'QQQ', day: DAY, point: point(575, { call_usd: 9e9 }) });
    expect(q('pane-hiro').textContent).toContain('Total +$25.0M');
    act(() => { host.querySelector('.fl-body')!.dispatchEvent(new WheelEvent('wheel', { deltaY: -100, clientX: 400, bubbles: true, cancelable: true })); });
    expect(q('pane-hiro').dataset.from).not.toBe('570');
    expect(q('pane-tide').textContent).toContain('当前时间范围内没有数据');
    expect(q('pane-hiro').textContent).not.toContain('股数不可相加');
    const n = spy.mock.calls.length;
    spy.mockResolvedValue(resp({ day: '2026-12-14' }));
    emit({ type: 'flowpanel', ticker: 'SPY', day: '2026-12-14', point: point(571) });
    expect(spy.mock.calls.length).toBe(n + 1);
    await tick(10);
    expect(q('pane-hiro').dataset.from).toBe('570'); // 换日复位缩放
  });

  it('篮子：股数不可选、标明缺少的成员；历史不足不给百分位', async () => {
    const gi = g({ status: 'insufficient_sample', days: 1, pct_30d: null, pct_5d: null });
    vi.spyOn(api, 'flowPanel').mockResolvedValue(resp({ ticker: 'SP500', basket: true, missing: ['XSP'], series: series({ total_sh: null, call_sh: null, put_sh: null }), gauge: { usd: gi, shares: gi } }));
    await mount();
    act(() => btn('S&P 500 篮子').click());
    await tick(10);
    expect(btn('Shares').disabled).toBe(true);
    expect(host.textContent).toContain('缺 XSP');
    expect(q('gauge').textContent).toContain('历史不足：1/30 日');
    expect(q('pane-price').textContent).toContain('SPX 1m');
  });

  it('接口失败自动重试；等待数据给出原因', async () => {
    vi.spyOn(api, 'flowPanel').mockRejectedValueOnce(new Error('500')).mockResolvedValueOnce(resp({ status: 'waiting', series: null, gauge: null, detail: '等待当日期权成交' })).mockResolvedValue(resp());
    await mount();
    expect(host.textContent).toContain('接口错误，自动重试中');
    await tick(3100);
    expect(host.textContent).toContain('等待当日期权成交');
    await tick(3100);
    expect(q('line-total')).not.toBeNull();
  });

  it('在途请求去重 + 超时后保留上次数据，不叠加请求', async () => {
    let n = 0;
    vi.spyOn(api, 'flowPanel').mockImplementation(() => { n += 1; return new Promise(() => undefined); });
    await mount();
    expect(n).toBe(1);
    await tick(3100);   // 旧 3 s 超时 + 重试已不存在：仍只有 1 个在途请求
    expect(n).toBe(1);
  });
});

describe('断流区间与真实 0 净流区分', () => {
  const T0 = 1_797_300_000 - (1_797_300_000 % 86400);   // 当日 00:00（挂钟秒）
  const t = (m: number) => T0 + m * 60;
  it('findGaps：相邻有成交分钟相隔 > 4 分钟才算断流', async () => {
    const { findGaps } = await import('../flow/model');
    expect(findGaps([t(571), t(572), t(575), t(576)])).toEqual([]);                  // 3 分钟间隔：正常稀疏
    expect(findGaps([t(596), t(597), t(643), t(644)])).toEqual([{ a: 597, b: 643 }]);
  });
  it('linePath：断流处不连实线，bridge 模式只输出跨断流虚线', async () => {
    const { linePath } = await import('../flow/model');
    const time = [t(596), t(597), t(643), t(644)];
    const col = [1, 2, 2, 3];
    const r = { a: 570, b: 960 };
    const solid = linePath(time, col, r, 390, [0, 4], 100);
    expect(solid.match(/M/g)?.length).toBe(2);              // 断成两段
    const bridge = linePath(time, col, r, 390, [0, 4], 100, true);
    expect(bridge.match(/M/g)?.length).toBe(1);
    expect(bridge).toContain('L');
  });
});
