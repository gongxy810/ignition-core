// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../services/api';
import { liveSocket, type WsItem } from '../services/ws';
import { TimeSales } from '../tape/TimeSales';
import { LABEL_COLOR, ROW_H, TapeBuffer, etMs, insertedAbove, rowTint, rowTitle, windowOf, type TapeResp, type TapeRow } from '../tape/model';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const T0 = Date.UTC(2026, 11, 11, 15, 0, 0, 7);
const row = (i: number, p: Partial<TapeRow> = {}): TapeRow => ({
  uid: `u${i}`, seq: i, ts: T0 + i, contract: 'O:SPY261218C00700000', expiry: '2026-12-18', strike: 700, right: 'C', bid: 1, ask: 1.2,
  price: 1.2, size: 10, prem: 1200, exch: null, cond: null, d_strict: 1, d_full: 1, exec_tag: 'AT_NEAR_ASK', label: 'BUY',
  multi_leg: false, stock_leg: false, ...p,
});
const z = { n: 0, size: 0, prem: 0 };
const resp = (rows: TapeRow[], p: Partial<TapeResp> = {}): TapeResp => ({
  ticker: 'SPY', contract: null, status: 'ok', day: '2026-12-11', rows, notes: ['n'], replay: null,
  stats: { total: { n: 3, size: 3, prem: 400 }, excluded: z, strict: { buy: { n: 1, size: 1, prem: 300 }, sell: { n: 1, size: 1, prem: 100 }, mid: z },
    full: { buy: z, sell: z, none: z }, by_tag: {} }, ...p,
});

describe('逐笔成交流纯函数', () => {
  it('四类整行底色；其余标签与多腿不着色', () => {
    expect(rowTint(row(1, { right: 'C', exec_tag: 'BELOW_BID' }))).toBe('red');
    expect(rowTint(row(1, { right: 'P', exec_tag: 'ABOVE_ASK' }))).toBe('red');
    expect(rowTint(row(1, { right: 'C', exec_tag: 'ABOVE_ASK' }))).toBe('green');
    expect(rowTint(row(1, { right: 'P', exec_tag: 'BELOW_BID' }))).toBe('green');
    for (const t of ['AT_NEAR_ASK', 'AT_NEAR_BID', 'MID_TICK_UP', 'OUTLIER']) expect(rowTint(row(1, { exec_tag: t }))).toBeNull();
    expect(rowTint(row(1, { exec_tag: 'ABOVE_ASK', multi_leg: true }))).toBeNull();
  });
  it('毫秒时间、提示不暴露内部标签', () => {
    expect(etMs(T0)).toBe('10:00:00.007');
    const t = rowTitle(row(1, { exec_tag: 'MID_TICK_UP', d_strict: 0, d_full: 1 }));
    expect(t).toContain('净权利金口径：不计；对冲流口径：买');
    expect(t).not.toMatch(/MID_TICK/);
    expect(rowTitle(row(1, { exec_tag: 'SOMETHING_NEW' }))).not.toMatch(/SOMETHING/);
  });
  it('缓冲：倒序、同 uid 修订取新、截断、无新数据返回同一引用', () => {
    const b = new TapeBuffer(3);
    b.push([row(1), row(3), row(2)]);
    expect(b.rows).toEqual([]);                           // flush 之前不生效
    expect(b.flush().map((r) => r.uid)).toEqual(['u3', 'u2', 'u1']);
    const same = b.rows;
    expect(b.flush()).toBe(same);
    b.push([row(2)]);
    expect(b.flush()).toBe(same);                         // 重复行不触发重绘
    b.push([row(2, { seq: 9, size: 99 }), row(4)]);
    expect(b.flush().map((r) => [r.uid, r.size])).toEqual([['u4', 10], ['u3', 10], ['u2', 99]]);
    b.push([row(2, { seq: 5, size: 1 })]);                // 迟到的旧版本不覆盖
    expect(b.flush()[2].size).toBe(99);
  });
  it('虚拟窗口与滚动锚定', () => {
    expect(windowOf(0, 200, 3000)).toEqual({ from: 0, to: 18 });
    expect(windowOf(1000, 200, 3000)).toEqual({ from: 42, to: 68 });
    expect(windowOf(0, 200, 5)).toEqual({ from: 0, to: 5 });
    const a = [row(3), row(2), row(1)];
    expect(insertedAbove(a, [row(5), row(4), ...a], 1)).toBe(2);
    expect(insertedAbove(a, [], 1)).toBe(0);
  });
});

describe('逐笔成交流面板', () => {
  let root: Root; let host: HTMLDivElement; let emit: (it: WsItem) => void; let subs: string[];
  const uids = () => [...host.querySelectorAll<HTMLElement>('[data-uid]')].map((e) => e.dataset.uid);
  const el = (u: string) => host.querySelector(`[data-uid=${u}]`) as HTMLElement;
  const tick = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  const push = (rows: TapeRow[], day = '2026-12-11') => act(() => emit({ type: 'tape', ticker: 'SPY', day, rows }));

  beforeEach(() => {
    vi.useFakeTimers();
    subs = [];
    vi.spyOn(liveSocket, 'subscribe').mockImplementation((t) => { subs.push(...t); return () => undefined; });
    vi.spyOn(liveSocket, 'onItem').mockImplementation((f) => { emit = f; return () => undefined; });
    host = document.body.appendChild(document.createElement('div')); root = createRoot(host);
  });
  afterEach(() => { act(() => root.unmount()); host.remove(); vi.restoreAllMocks(); vi.useRealTimers(); });

  it('倒序渲染、标签颜色、四类底色、缺条件码显示「—」', async () => {
    vi.spyOn(api, 'tape').mockResolvedValue(resp([
      row(1), row(2, { label: 'SELL', exec_tag: 'BELOW_BID' }), row(3, { label: 'MID', exec_tag: 'MID_TICK_UP' }),
      row(4, { right: 'P', label: 'BUY', exec_tag: 'ABOVE_ASK' }), row(5, { exec_tag: 'ABOVE_ASK' }),
      row(6, { right: 'P', label: 'SELL', exec_tag: 'BELOW_BID' }), row(7, { label: null, multi_leg: true, exec_tag: 'ABOVE_ASK' }),
    ]));
    act(() => root.render(<TimeSales ticker="SPY" />));
    await tick(100);
    expect(subs).toEqual(['tape:SPY']);
    expect(uids()).toEqual(['u7', 'u6', 'u5', 'u4', 'u3', 'u2', 'u1']);
    const rgb = (h: string) => `rgb(${[1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16)).join(', ')})`;
    expect((el('u1').querySelector('.ts-side') as HTMLElement).style.color).toBe(rgb('#81C995'));
    expect((el('u2').querySelector('.ts-side') as HTMLElement).style.color).toBe(rgb('#D93025'));
    expect((el('u3').querySelector('.ts-side') as HTMLElement).style.color).toBe(rgb('#AAAAAA'));
    expect(LABEL_COLOR).toEqual({ BUY: '#81C995', SELL: '#D93025', MID: '#AAAAAA' });
    expect(['u1', 'u2', 'u3', 'u4', 'u5', 'u6', 'u7'].map((u) => el(u).dataset.tint)).toEqual([undefined, 'red', undefined, 'red', 'green', 'green', undefined]);
    expect(el('u2').style.background).toContain('217, 48, 37');
    expect(el('u7').textContent).toContain('多腿');
    expect(el('u1').textContent).toContain('1.00 × 1.20');
    expect(el('u1').children[6].textContent).toBe('—');
    expect(host.textContent).toContain('BUY 75%');
  });

  it('推送每 100 ms 才渲染一次，多条推送合成一次', async () => {
    vi.spyOn(api, 'tape').mockResolvedValue(resp([row(1)]));
    act(() => root.render(<TimeSales ticker="SPY" />));
    await tick(100);
    await tick(10);
    push([row(2)]); push([row(3)]);
    await tick(80);
    expect(uids()).toEqual(['u1']);
    await tick(20);
    expect(uids()).toEqual(['u3', 'u2', 'u1']);
  });

  it('只渲染可见窗口；点合约只看该合约；换日先重取', async () => {
    const spy = vi.spyOn(api, 'tape').mockResolvedValue(resp(Array.from({ length: 1000 }, (_, i) => row(i))));
    act(() => root.render(<TimeSales ticker="SPY" />));
    await tick(100);
    expect(uids().length).toBeLessThan(40);
    expect((host.querySelector('.ts-body > div') as HTMLElement).style.height).toBe(`${1000 * ROW_H}px`);
    const n = spy.mock.calls.length;
    push([row(5000)], '2026-12-14');
    expect(spy.mock.calls.length).toBe(n + 1);
    await tick(100);
    expect(uids()).not.toContain('u5000');
    act(() => (el('u999').querySelector('.ts-ct') as HTMLButtonElement).click());
    expect(spy.mock.calls[spy.mock.calls.length - 1][1]).toMatchObject({ contract: 'O:SPY261218C00700000' });
    await tick(100);
    push([row(6000), row(6001, { contract: 'O:SPY261218P00700000' })]);
    await tick(100);
    expect(uids()[0]).toBe('u6000');
    expect(uids()).not.toContain('u6001');
  });

  it('接口失败给出原因，2 s 后自动重试并恢复', async () => {
    vi.spyOn(api, 'tape').mockRejectedValueOnce(new Error('500')).mockResolvedValue(resp([row(1)]));
    act(() => root.render(<TimeSales ticker="SPY" />));
    await tick(100);
    expect(host.textContent).toContain('接口错误，自动重试中');
    await tick(2100);
    expect(uids()).toEqual(['u1']);
  });
});
