// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../services/api';
import { HeatmapView } from '../heatmap/HeatmapView';
import {
  HEAT_DEFAULTS, HEAT_KEY, N_MIN, aggregate, cellAt, columnScaled, contour, decode, diverging, encodeTexture, heatQuery, hhmm, hiroPoints,
  loadHeatOpts, minuteAt, priceAt, priceRange, vannaMarks, xOf, yOf, type Candle, type PressureResp,
} from '../heatmap/model';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const b64 = (a: Float32Array | Int8Array) => btoa(String.fromCharCode(...new Uint8Array(a.buffer)));
const OPEN = Date.UTC(2026, 11, 10, 9, 30) / 1000;   // 美东挂钟秒
const resp = (p: Partial<PressureResp> = {}): PressureResp => ({
  ticker: 'SPY', status: 'ok', lens: 'gamma', scope: 'all', mode: 'continuous_chain', mode_applied: 'continuous_chain', model: 'orderflow',
  granularity: 10, at: null, day: '2026-12-10', limitation: '前瞻区假设持仓与波动率曲面冻结', replay_points: ['09:30', '09:40'], live: true,
  now_idx: 10, last_idx: 390, spot: 700.4, grid: { lo: 699, step: 1, n: 3, open: 700, open_source: 'bar', sigma_atm: 0.1, sigmas: 3 },
  cols: [0, 10, 20], src: [1, 0, 3], Z: b64(new Float32Array([1e6, NaN, -1e6, 2e6, NaN, 0, 3e6, NaN, 5e5])),
  C: b64(new Float32Array([0.3, NaN, -1, 0.6, NaN, 0, 1, NaN, 0.5])), speed: b64(new Float32Array(9).fill(1)),
  vex_dir: b64(new Int8Array([1, 0, -1, 0, 0, 0, 1, 0, 0])),
  strikes: { strike: [699, 700], values: [1, -2], spot: 700.4 }, candles: [[OPEN + 60, 700, 701, 699, 700.5]],
  baseline: { days: 3, need: 20, used: false }, quality: { archived: 1, rebuilt: 0, missing: 1 }, ...p,
});

describe('热力图缺口桥接', () => {
  it('当前时刻之前的整列缺口沿用左侧列并标 src=4；前瞻区与超长缺口不动', () => {
    const f = decode(resp())!;   // cols [0,10,20] src [1,0,3] now=10
    expect(f.src[1]).toBe(4);
    expect(f.Z[1]).toBe(f.Z[0]);
    expect(f.src[2]).toBe(3);
    const far = decode(resp({ cols: [0, 100, 200], now_idx: 200, src: [1, 0, 0] }))!;
    expect(far.src[1]).toBe(0);      // 左侧 100 分钟 > 90：如实留空
    expect(Number.isNaN(far.Z[1])).toBe(true);
  });
});

describe('热力图纯函数', () => {
  it('解码矩阵；状态不对或尺寸不符返回 null', () => {
    const f = decode(resp())!;
    expect([f.n, f.nc, f.now]).toEqual([3, 3, 10]);
    expect(decode(resp({ status: 'computing' }))).toBeNull();
    expect(decode(resp({ cols: [0, 10], src: [1, 0] }))).toBeNull();
    expect(decode(null)).toBeNull();
    expect(cellAt(f, 5, 701.4)).toMatchObject({ r: 2, c: 0, z: 3e6, src: 1 });
    expect(cellAt(f, 25, 699)).toMatchObject({ c: 2, z: -1e6, src: 3 });
    expect(cellAt(f, 35, 699)).toBeNull();
    expect(cellAt(f, 5, 702)).toBeNull();
  });
  it('坐标互逆；左栏与热力图同一价格映射', () => {
    const f = decode(resp())!; const rg = priceRange(f); const b = { x: 52, y: 0, w: 800, h: 300 };
    expect(rg).toEqual([698.5, 701.5]);
    expect(yOf(700, rg, b)).toBeCloseTo(150);
    expect(priceAt(yOf(700.3, rg, b), rg, b)).toBeCloseTo(700.3);
    expect(minuteAt(xOf(123, b), b)).toBeCloseTo(123);
    expect(xOf(N_MIN, b)).toBe(852);
    expect([hhmm(0), hhmm(390)]).toEqual(['09:30', '16:00']);
  });
  it('发散色盘：零为纯黑，两端与规格色一致，越界截断', () => {
    expect(diverging(0)).toEqual([0, 0, 0]);
    expect(diverging(-1)).toEqual([217, 48, 37]);
    expect(diverging(0.6)).toEqual([26, 115, 232]);
    expect(diverging(5)).toEqual([18, 181, 203]);
    const t = encodeTexture(decode(resp({ now_idx: 0 }))!);
    expect([t[4 * 5], t[4 * 5 + 3]]).toEqual([127, 255]);   // 0 → 127
    expect(t[4 * 1 + 3]).toBe(0);                            // 缺失透明
    expect([t[4 * 2], t[4 * 6]]).toEqual([0, 254]);
  });
  it('1m → 5m 聚合按分钟末归桶', () => {
    const c = [1, 2, 5, 6].map((m): Candle => [OPEN + m * 60, m, m + 10, m - 10, m + 1]);
    expect(aggregate(c, 5)).toEqual([[0, 5, 1, 15, -9, 6], [5, 10, 6, 16, -4, 7]]);
    expect(aggregate(c, 1)).toHaveLength(4);
  });
  it('等高线插值正确、缺失角跳过；列归一', () => {
    const s = contour(new Float32Array([0, 0, 1, 1]), 2, 2, 0.5);
    expect(s).toHaveLength(1);
    expect([s[0][1], s[0][3]]).toEqual([0.5, 0.5]);
    expect(contour(new Float32Array([0, NaN, 1, 1]), 2, 2, 0.5)).toEqual([]);
    const a = columnScaled(new Float32Array([2, 0, -4, 0]), 2, 2);
    expect([a[0], a[2]]).toEqual([0.5, -1]);
    expect(Number.isNaN(a[1])).toBe(true);
  });
  it('Vanna 微标抽样；HIRO 只取同日且不晚于回放时刻', () => {
    const f = decode(resp())!;
    expect(vannaMarks(f, 20, 20)).toEqual([[0, 0, 1], [2, 0, -1], [0, 2, 1]]);
    expect(vannaMarks(f, 2, 2).length).toBeLessThanOrEqual(1);
    const s = [{ time: OPEN + 300, hiro_usd: 1 }, { time: OPEN + 900, hiro_usd: 2 }, { time: OPEN - 86400, hiro_usd: 9 }, { time: OPEN + 600 }];
    expect(hiroPoints(s, '2026-12-10', 391)).toEqual([[5, 1], [15, 2]]);
    expect(hiroPoints(s, '2026-12-10', 10)).toEqual([[5, 1]]);
    expect(hiroPoints(undefined, '2026-12-10', 10)).toEqual([]);
  });
  it('选项持久化：非法值回默认', () => {
    localStorage.setItem(HEAT_KEY, JSON.stringify({ lens: 'x', scope: '0dte', granularity: 7, contour: true }));
    expect(loadHeatOpts()).toEqual({ ...HEAT_DEFAULTS, scope: '0dte', contour: true });
    for (const bad of ['null', '{oops']) { localStorage.setItem(HEAT_KEY, bad); expect(loadHeatOpts()).toEqual(HEAT_DEFAULTS); }
    expect(heatQuery(HEAT_DEFAULTS, '10:30')).toMatchObject({ lens: 'gamma', granularity: '1', at: '10:30' });
    expect(heatQuery(HEAT_DEFAULTS, null)).not.toHaveProperty('at');
  });
});

describe('热力图页面', () => {
  let root: Root; let el: HTMLElement;
  beforeEach(() => {
    vi.useFakeTimers();
    localStorage.clear();
    HTMLCanvasElement.prototype.getContext = (() => null) as never;
    el = document.createElement('div'); document.body.append(el); root = createRoot(el);
  });
  afterEach(() => { act(() => root.unmount()); el.remove(); vi.useRealTimers(); vi.restoreAllMocks(); });
  const flush = async (ms = 0) => { await act(async () => { await vi.advanceTimersByTimeAsync(ms); }); };
  const btn = (t: string) => [...el.querySelectorAll('button')].find((x) => x.textContent === t)!;
  const q = (id: string) => el.querySelector(`[data-testid=${id}]`);

  it('控件改变请求参数；局限提示与色阶回退标注可见；没有画布上下文也不崩', async () => {
    const spy = vi.spyOn(api, 'pressureMap').mockImplementation(async () => resp());
    act(() => root.render(<HeatmapView ticker="SPY" flow={null} />));
    await flush();
    expect(q('hm-note')!.textContent).toContain('冻结');
    expect(q('hm-meta')!.textContent).toContain('历史 3/20 日');
    expect(q('hm-msg')).toBeNull();
    for (const [label, want] of [['0DTE Only', { scope: '0dte' }], ['离散行权价块', { mode: 'discrete_strike' }],
      ['10 分钟', { granularity: '10' }], ['Charm', { lens: 'charm' }]] as const) {
      act(() => btn(label).click());
      await flush();
      expect(spy.mock.lastCall![1]).toMatchObject(want);
    }
    expect(btn('离散行权价块').disabled).toBe(true);       // 仅 Gamma 透镜有离散模式
    const n = spy.mock.calls.length;
    act(() => btn('Speed 等高线').click());
    act(() => btn('Vanna 增减').click());
    await flush();
    expect(spy.mock.calls.length).toBe(n);                  // 覆盖层开关不重新请求
    expect(loadHeatOpts()).toMatchObject({ contour: true, vanna: true, lens: 'charm' });
  });

  it('回放滑块：停顿后请求，排队时自动重试，可回到最新', async () => {
    let ready = false;
    const spy = vi.spyOn(api, 'pressureMap').mockImplementation(async (_t, p) => (p.at && !ready
      ? resp({ status: 'computing', Z: undefined }) : resp({ replay: !!p.at })));
    act(() => root.render(<HeatmapView ticker="SPY" flow={null} />));
    await flush();
    const s = q('hm-slider') as HTMLInputElement;
    expect(s.max).toBe('2');
    act(() => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(s, '1');
      s.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(spy.mock.lastCall![1].at).toBeUndefined();
    await flush(200);
    expect(spy.mock.lastCall![1].at).toBe('09:40');
    expect(q('hm-msg')!.textContent).toContain('正在计算');
    ready = true;
    await flush(800);
    expect(q('hm-msg')).toBeNull();
    act(() => btn('回到最新').click());
    await flush(200);
    expect(spy.mock.lastCall![1].at).toBeUndefined();
  });

  it('后端出错 / 旧后端没有该接口：提示而不白屏', async () => {
    vi.spyOn(api, 'pressureMap').mockRejectedValue(new Error('HTTP 404'));
    act(() => root.render(<HeatmapView ticker="SPY" flow={null} />));
    await flush();
    expect(q('hm-msg')!.textContent).toContain('读取失败');
  });
});
