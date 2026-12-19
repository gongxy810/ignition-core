// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { PanelActive, useLiveKick, usePollState } from '../panel/workbench';
import { panelStore, usePanelOf } from '../panel/panelStore';
import { chartVisible, onChartVisible, setChartVisible } from '../chart/visibility';
import { CARD_EST_H, cardOffsets, visibleRange } from '../uoa/model';
import { FEED_MAX_ROWS } from '../panel/FeedPlaybook';
import { liveSocket } from '../services/ws';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;
beforeEach(() => { vi.useFakeTimers(); host = document.createElement('div'); document.body.appendChild(host); root = createRoot(host); });
afterEach(() => { act(() => root.unmount()); host.remove(); vi.useRealTimers(); });

describe('F：面板按标的订阅', () => {
  it('别的标的 / 全局更新不重渲染当前标的组件；本标的更新才重渲染', () => {
    let renders = 0;
    const Probe: React.FC = () => { renders++; usePanelOf('ZZTEST'); return null; };
    act(() => root.render(<Probe />));
    const base = renders;
    act(() => { panelStore.patch('OTHER1', { em: null }); panelStore.patchGlobal({ backendOk: true }); panelStore.touch(); });
    expect(renders).toBe(base);
    act(() => panelStore.patch('ZZTEST', { signals: { ticker: 'ZZTEST', events: [] } as never }));
    expect(renders).toBe(base + 1);
  });
});

describe('G：隐藏视图暂停轮询与 WS 订阅，切回立即补拉且不清空', () => {
  it('usePollState：隐藏期间不请求；切回立刻请求一次，旧值保留', async () => {
    const fn = vi.fn(async () => fn.mock.calls.length);
    let seen: { v: number | null; state: string } = { v: null, state: '' };
    const Probe: React.FC = () => { const q = usePollState(fn, ['k'], 1000); seen = q; return null; };
    const show = (on: boolean) => act(() => root.render(<PanelActive.Provider value={on}><Probe /></PanelActive.Provider>));
    show(true);
    await act(async () => { await Promise.resolve(); });
    expect(fn).toHaveBeenCalledTimes(1);
    show(false);
    await act(async () => { vi.advanceTimersByTime(5000); await Promise.resolve(); });
    expect(fn).toHaveBeenCalledTimes(1);                 // 隐藏：没有轮询
    expect(seen.v).toBe(1);                              // 旧值保留
    show(true);
    expect(seen.v).toBe(1);                              // 切回不闪空
    await act(async () => { await Promise.resolve(); });
    expect(fn).toHaveBeenCalledTimes(2);                 // 切回立即补拉
  });

  it('useLiveKick：隐藏时退订 WS 主题，切回重新订阅', () => {
    const sub = vi.spyOn(liveSocket, 'subscribe');
    const offs: Array<ReturnType<typeof vi.fn>> = [];
    sub.mockImplementation(() => { const f = vi.fn(); offs.push(f); return f; });
    const Probe: React.FC = () => { useLiveKick('flow:SPY'); return null; };
    const show = (on: boolean) => act(() => root.render(<PanelActive.Provider value={on}><Probe /></PanelActive.Provider>));
    show(true);
    expect(sub).toHaveBeenCalledTimes(1);
    show(false);
    expect(offs[0]).toHaveBeenCalledTimes(1);
    show(true);
    expect(sub).toHaveBeenCalledTimes(2);
    sub.mockRestore();
  });

  it('主图可见性：只在变化时通知', () => {
    const seen: boolean[] = [];
    const off = onChartVisible((v) => seen.push(v));
    setChartVisible(true);
    setChartVisible(false);
    setChartVisible(false);
    expect(chartVisible()).toBe(false);
    setChartVisible(true);
    off();
    expect(seen).toEqual([false, true]);
  });
});

describe('H：虚拟滚动与 FEED 上限', () => {
  it('可见区间二分 + overscan；未布局（高度 0）时全部渲染', () => {
    const ids = Array.from({ length: 400 }, (_, i) => `c${i}`);
    const off = cardOffsets(ids, (_id, i) => (i === 10 ? 200 : CARD_EST_H));
    expect(off[400]).toBe(399 * CARD_EST_H + 200);
    const r = visibleRange(off, 50 * CARD_EST_H, 600);
    expect(r.from).toBeGreaterThanOrEqual(40);
    expect(r.to - r.from).toBeLessThan(40);              // 400 张里只渲染约 15 + 12
    expect(visibleRange(off, 0, 0)).toEqual({ from: 0, to: 400 });
    expect(visibleRange(off, off[400] + 999, 600).to).toBe(400);
  });
  it('大单流最多渲染 200 行', () => {
    expect(FEED_MAX_ROWS).toBe(200);
  });
});
