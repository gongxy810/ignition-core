// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../services/api';
import { HeatmapView } from '../heatmap/HeatmapView';
import { createHeatRenderer } from '../heatmap/glHeat';
import * as heatDraw from '../heatmap/draw';
import { marketData, normalizeApiBar } from '../chart/marketData';
import { AXIS_H, GUTTER, drawOverlay, longDay, railWidth, strikesWidth } from '../heatmap/draw';
import {
  HEAT_DEFAULTS, HEAT_KEY, N_MIN, TRACE_BG, divergingTrace, paletteColor, aggregate, cellAt, columnScaled, contour, contourSegs, decode, encodeColumn, mergeDelta, patchFrame, diverging, encodeTexture, heatQuery, hhmm, hiroPoints,
  axisTicks, autoPriceRange, colorScale, fmtScale, loadHeatOpts, minuteAt, priceAt, priceRange, vannaMarks, xOf, yOf, type Candle, type PressureResp,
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
  it('默认价格范围剔除5%以下远端噪声，并包含蜡烛、现货和至少两档边距', () => {
    const r = resp({ strikes: { strike: [500, 699, 700, 701, 900], values: [.01, 10, -100, 6, .01], spot: 703 },
      spot: 703, candles: [[OPEN + 60, 700, 704, 698, 703]] });
    expect(autoPriceRange(r, decode(r)!)).toEqual([696, 706]);
    expect(autoPriceRange(resp({ strikes: undefined, candles: [], spot: undefined }), decode(resp())!)).toEqual([698.5, 701.5]);
  });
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
    expect(HEAT_DEFAULTS).toMatchObject({ palette: 'trace', cstyle: 'mono', contour: true });
    // v1 旧存档（无 v）：等高线 / 色板 / K 线风格一次性取新默认；v2 存档保留用户的选择
    localStorage.setItem(HEAT_KEY, JSON.stringify({ contour: false, palette: 'classic', cstyle: 'color', vanna: true }));
    expect(loadHeatOpts()).toMatchObject({ contour: true, palette: 'trace', cstyle: 'mono', vanna: true });
    localStorage.setItem(HEAT_KEY, JSON.stringify({ v: 2, contour: false, palette: 'classic', cstyle: 'color' }));
    expect(loadHeatOpts()).toMatchObject({ contour: false, palette: 'classic', cstyle: 'color' });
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

  it('实时共享Store的forming bar独立于热力图快照，左右同轴且手动范围保持', async () => {
    vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(1000);
    vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(600);
    vi.spyOn(heatDraw, 'prep').mockReturnValue({} as CanvasRenderingContext2D);
    vi.spyOn(heatDraw, 'drawHiro').mockImplementation(() => {});
    const overlay = vi.spyOn(heatDraw, 'drawOverlay').mockImplementation(() => {});
    const strikes = vi.spyOn(heatDraw, 'drawStrikes').mockImplementation(() => {});
    const pressure = vi.spyOn(api, 'pressureMap').mockResolvedValue(resp({ live: false, stale: true }));
    vi.spyOn(api, 'quotes').mockResolvedValue([]);
    vi.spyOn(api, 'klineDays').mockResolvedValue([]);
    const series = marketData.get('SPY', true);
    const raw = { time: OPEN + 120, open: 700, high: 702, low: 699, close: 701, volume: 1, event_ms: 10 };
    series.bars = [normalizeApiBar(raw, true)!]; series.status = 'ready'; series.version++;
    act(() => root.render(<HeatmapView ticker="SPY" flow={null} />));
    await flush();
    expect(overlay.mock.lastCall![1].candles![0][4]).toBe(701);
    act(() => series.applyLive({ ...raw, high: 705, close: 704, event_ms: 20 }));
    await flush(20);
    expect(pressure).toHaveBeenCalledTimes(1);
    expect(overlay.mock.lastCall![1].candles![0][4]).toBe(704);
    expect(overlay.mock.lastCall![3]).toEqual(strikes.mock.lastCall![2]);
    const body = el.querySelector('.hm-body')!;
    act(() => body.dispatchEvent(new WheelEvent('wheel', { deltaY: -300, clientY: 100, bubbles: true, cancelable: true })));
    let manual = overlay.mock.lastCall![3];
    act(() => {
      body.dispatchEvent(new MouseEvent('pointerdown', { button: 0, clientX: 10, clientY: 100, bubbles: true }));
      body.dispatchEvent(new MouseEvent('pointermove', { clientX: 10, clientY: 150, bubbles: true }));
      body.dispatchEvent(new MouseEvent('pointerup', { bubbles: true }));
    });
    const panned = overlay.mock.lastCall![3];
    expect(panned[0]).not.toBe(manual[0]);
    expect(panned[1] - panned[0]).toBeCloseTo(manual[1] - manual[0]);
    manual = panned;
    act(() => series.applyLive({ ...raw, high: 710, close: 709, event_ms: 30 }));
    await flush(20);
    expect(overlay.mock.lastCall![3]).toEqual(manual);
    act(() => btn('重置视图').click());
    expect(overlay.mock.lastCall![3]).not.toEqual(manual);
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
    act(() => document.dispatchEvent(new Event('visibilitychange')));
    const paints = overlay.mock.calls.length;
    act(() => series.applyLive({ ...raw, high: 712, close: 711, event_ms: 40 }));
    await flush(20);
    expect(overlay).toHaveBeenCalledTimes(paints);
    hidden.mockReturnValue(false);
    act(() => document.dispatchEvent(new Event('visibilitychange')));
    expect(overlay.mock.lastCall![1].candles![0][4]).toBe(711);
    const slider = q('hm-slider') as HTMLInputElement;
    act(() => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(slider, '0');
      slider.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(overlay.mock.lastCall![1].candles).toEqual([]);
    act(() => series.applyLive({ ...raw, close: 715, event_ms: 50 }));
    await flush(20);
    expect(overlay.mock.lastCall![1].candles).toEqual([]);
  });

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
    expect(loadHeatOpts()).toMatchObject({ contour: false, vanna: true, lens: 'charm' });   // 等高线默认已开，这次点击把它关了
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

// ---------------- 增量协议（方案 C）----------------
const delta = (p: Partial<PressureResp> = {}): PressureResp => ({
  ticker: 'SPY', status: 'ok', delta: true, lens: 'gamma', scope: 'all', mode: 'continuous_chain', mode_applied: 'continuous_chain',
  model: 'orderflow', granularity: 10, at: null, now_idx: 10, last_idx: 390, spot: 701, live: true, version: 6, base: 5, pos: [1], src: [1],
  Z: b64(new Float32Array([7, 8, 9])), C: b64(new Float32Array([0.1, 0.2, -0.3])), speed: b64(new Float32Array([2, 3, 4])),
  vex_dir: b64(new Int8Array([1, 0, -1])), strikes: { strike: [699], values: [3], spot: 701 }, candles: [], ...p,
});
const base = (): PressureResp => { const r = resp({ version: 5, base: 5, src: [1, 1, 3] }); r._f = decode(r)!; return r; };

describe('热力图增量列', () => {
  it('patchFrame 只改 pos 列、rev+1，其余列不动；尺寸 / 位置不符返回 null', () => {
    const r = base(); const f = r._f!;
    const before = Array.from(f.C);
    const g = patchFrame(f, delta())!;
    expect(Array.from(g.C.slice(0, 9)).filter((_, i) => i % 3 === 1)).toEqual([0.1, 0.2, -0.3].map(Math.fround));
    expect([0, 2, 3, 5, 6, 8].map((i) => g.C[i])).toEqual([0, 2, 3, 5, 6, 8].map((i) => before[i]).map((v) => v));
    expect(Array.from(g.rev)).toEqual([0, 1, 0]);
    expect(g.vex[1]).toBe(1); expect(g.vex[7]).toBe(-1);
    expect(patchFrame(f, delta({ pos: [5] }))).toBeNull();
    expect(patchFrame(f, delta({ Z: b64(new Float32Array(2)) }))).toBeNull();
  });
  it('mergeDelta 合并标量；参数 / 分钟 / base 对不上返回 null', () => {
    const m = mergeDelta(base(), delta())!;
    expect(m.spot).toBe(701); expect(m.version).toBe(6); expect(m.strikes!.spot).toBe(701); expect(m._f!.n).toBe(3);
    expect(mergeDelta(base(), delta({ lens: 'charm' }))).toBeNull();
    expect(mergeDelta(base(), delta({ now_idx: 20 }))).toBeNull();
    expect(mergeDelta(base(), delta({ base: 9 }))).toBeNull();
    expect(mergeDelta({ ...base(), _f: undefined }, delta())).toBeNull();
    expect(mergeDelta(base(), delta({ pos: [] }))!.version).toBe(6);
  });
  it('encodeColumn 与 encodeTexture 对应列一致', () => {
    const f = decode(resp())!;
    const all = encodeTexture(f);
    for (let c = 0; c < f.nc; c++) {
      const col = encodeColumn(f, c);
      for (let r = 0; r < f.n; r++) expect([...col.slice(r * 4, r * 4 + 4)]).toEqual([...all.slice((r * f.nc + c) * 4, (r * f.nc + c) * 4 + 4)]);
    }
  });
  it('等高线按 rev 增量重算，结果与整体重算一致', () => {
    const n = 6; const nc = 5;
    const sp = new Float32Array(n * nc).map((_, i) => Math.sin(i * 0.9) * (1 + (i % nc)));
    const mk = (a: Float32Array) => ({ n, nc, lo: 0, step: 1, colW: 1, cols: [0, 1, 2, 3, 4], src: [1, 1, 1, 1, 1], now: 4, Z: a, C: a, speed: a, vex: new Int8Array(n * nc), rev: new Uint32Array(nc) });
    const f = mk(sp);
    contourSegs(f);                                         // 建缓存
    for (let r = 0; r < n; r++) sp[r * nc + 2] = Math.cos(r * 1.3) * 7;   // 就地改第 2 列
    f.rev[2]++;
    const inc = contourSegs(f);
    const full = contourSegs(mk(Float32Array.from(sp)));
    expect(inc.map((l) => l.length)).toEqual(full.map((l) => l.length));
    expect(JSON.stringify(inc)).toBe(JSON.stringify(full));
  });
});

describe('热力图 WebGL 局部更新', () => {
  const stubGl = () => {
    const calls: string[] = [];
    const gl = new Proxy({} as Record<string, unknown>, {
      get: (_t, k: string) => {
        if (/^[A-Z0-9_]+$/.test(k)) return k.length;
        if (k === 'isContextLost') return () => false;
        if (k === 'getShaderParameter' || k === 'getProgramParameter') return () => true;
        if (k === 'getUniformLocation') return (_p: unknown, name: string) => name;
        return (...a: unknown[]) => { calls.push(k === 'uniform2f' ? `u:${a[0]}:${a[1]}:${a[2]}` : k === 'texSubImage2D' ? `sub:${a[2]}` : k === 'texParameteri' ? `tp:${a[1]}:${a[2]}` : k); return 1; };
      },
    });
    return { gl, calls };
  };
  it('同一份矩阵只对 rev 变化的列 texSubImage2D；换矩阵 / 换尺寸整张重传', () => {
    const { gl, calls } = stubGl();
    const cv = { width: 100, height: 50, getContext: () => gl, addEventListener: () => undefined, removeEventListener: () => undefined } as unknown as HTMLCanvasElement;
    const r = createHeatRenderer(cv);
    expect(r.kind).toBe('webgl');
    const f = decode(resp())!;
    r.draw(f, true, 391);
    expect(calls.filter((c) => c === 'texImage2D')).toHaveLength(1);
    calls.length = 0;
    r.draw(f, true, 391);                                   // 没有变化列：不上传
    expect(calls.filter((c) => c === 'texImage2D' || c.startsWith('sub:'))).toHaveLength(0);
    const g = patchFrame(f, delta())!;
    r.draw(g, true, 391);
    expect(calls.filter((c) => c.startsWith('sub:'))).toEqual(['sub:1']);   // 只补第 1 列
    expect(calls.filter((c) => c === 'texImage2D')).toHaveLength(0);
    calls.length = 0;
    r.draw(decode(resp())!, true, 391);                     // 新整图（新数组）→ 整张重传
    expect(calls.filter((c) => c === 'texImage2D')).toHaveLength(1);
  });
  it('价格范围只改变WebGL取样坐标，2D单元格中心与共用Y轴一致', () => {
    const { gl, calls } = stubGl();
    const cv = { width: 100, height: 60, getContext: () => gl, addEventListener: () => {}, removeEventListener: () => {} } as unknown as HTMLCanvasElement;
    const renderer = createHeatRenderer(cv), frame = decode(resp())!;
    renderer.draw(frame, true, 391);
    calls.length = 0;
    renderer.draw(frame, true, 391, 'trace', [697, 703]);
    expect(calls).toContain('u:yrange:-0.5:1.5');
    expect(calls.filter(c => c === 'texImage2D' || c.startsWith('sub:'))).toEqual([]);
    const fillRect = vi.fn(), clearRect = vi.fn();
    const context = { fillRect, clearRect };
    const fallback = createHeatRenderer({ width: 100, height: 60,
      getContext: (kind: string) => kind === '2d' ? context : null } as unknown as HTMLCanvasElement);
    fallback.draw(frame, false, 391, 'trace', [697, 703]);
    const row = fillRect.mock.calls.find(c => c[0] === 0 && c[1] === 25)!;
    expect(row[1] + row[3] / 2).toBe(yOf(700, [697, 703], { y: 0, h: 60 }));
    clearRect.mockClear();
    fallback.draw(frame, false, 391, 'trace', [696, 704]);
    expect(clearRect).toHaveBeenCalled();
  });
  it('连续场纹理用 LINEAR 平滑，离散行权价块用 NEAREST；色板切换只改 uniform', () => {
    const { gl, calls } = stubGl();
    const cv = { width: 100, height: 50, getContext: () => gl, addEventListener: () => undefined, removeEventListener: () => undefined } as unknown as HTMLCanvasElement;
    const r = createHeatRenderer(cv);
    const f = decode(resp())!;
    r.draw(f, true, 391, 'trace');
    expect(calls).toContain(`tp:${'TEXTURE_MIN_FILTER'.length}:${'LINEAR'.length}`);
    expect(calls).toContain(`tp:${'TEXTURE_MAG_FILTER'.length}:${'LINEAR'.length}`);
    calls.length = 0;
    r.draw(f, false, 391, 'classic');
    expect(calls).toContain(`tp:${'TEXTURE_MIN_FILTER'.length}:${'NEAREST'.length}`);
    expect(calls.filter((c) => c === 'texImage2D' || c.startsWith('sub:'))).toHaveLength(0);   // 换色板 / 滤波不重传纹理
  });
});

describe('热力图页增量轮询', () => {
  let root: Root; let el: HTMLElement;
  beforeEach(() => { vi.useFakeTimers(); localStorage.clear(); HTMLCanvasElement.prototype.getContext = (() => null) as never; el = document.createElement('div'); document.body.append(el); root = createRoot(el); });
  afterEach(() => { act(() => root.unmount()); el.remove(); vi.useRealTimers(); vi.restoreAllMocks(); });
  const flush = async (ms = 0) => { await act(async () => { await vi.advanceTimersByTimeAsync(ms); }); };

  it('首次整图；兜底轮询 60 s 并带 since；增量对不上时立即退回整图', async () => {
    let n = 0;
    const spy = vi.spyOn(api, 'pressureMap').mockImplementation(async (_t, p) => {
      n += 1;
      if (!p.since) return resp({ version: 5, base: 5 });
      return n === 2 ? delta({ version: 6 }) : delta({ now_idx: 20, version: 7 });   // 第 3 次：分钟对不上
    });
    act(() => root.render(<HeatmapView ticker="SPY" flow={null} />));
    await flush();
    expect(spy.mock.calls).toHaveLength(1);
    expect(spy.mock.calls[0][1].since).toBeUndefined();
    await flush(59_000);
    expect(spy.mock.calls).toHaveLength(1);                 // 兜底轮询不再是 30 s
    await flush(1_500);
    expect(spy.mock.calls).toHaveLength(2);
    expect(spy.mock.calls[1][1].since).toBe('5');
    await flush(60_500);
    expect(spy.mock.calls[2][1].since).toBe('6');           // 合并后 version 前移
    expect(spy.mock.calls[3][1].since).toBeUndefined();     // 对不上 → 紧接着整图
  });
});

describe('TRACE 色板', () => {
  it('底色 #0B0C10；终点为规格色的 78% 亮度上限；着色器与 2D 同一条曲线', () => {
    expect(TRACE_BG).toBe('#0B0C10');
    expect(divergingTrace(0)).toEqual([11, 12, 16]);
    expect(divergingTrace(1)).toEqual([99, 35, 184]);        // 底色 → #7C2AE8 的 78%
    expect(divergingTrace(-1)).toEqual([178, 25, 74]);       // 底色 → #E11D5A 的 78%
    expect(divergingTrace(9)).toEqual(divergingTrace(1));    // 越界截断
    expect(paletteColor(0.6, 'classic')).toEqual([26, 115, 232]);   // 原色板仍可用
  });
  it('压暗分段：<0.25 近乎底色，0.25–0.55 不亮过 #1A0E2E / #260B18，>0.70 才亮起且单调', () => {
    const le = (c: number[], m: number[]) => c.every((x, i) => x <= m[i] + 1);
    for (const t of [0.05, 0.15, 0.24]) for (const s of [1, -1]) expect(le(divergingTrace(s * t), [15, 12, 20]), String(s * t)).toBe(true);
    for (const t of [0.25, 0.4, 0.549]) { expect(le(divergingTrace(t), [26, 14, 46])).toBe(true); expect(le(divergingTrace(-t), [38, 12, 24])).toBe(true); }
    const lum = (v: number) => { const [r, g, b] = divergingTrace(v); return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
    expect(lum(0.7)).toBeLessThan(0.6 * lum(1));
    for (const s of [1, -1]) { let prev = -1; for (let v = 0; v <= 1.0001; v += 0.05) { const l = lum(s * v); expect(l).toBeGreaterThanOrEqual(prev - 0.5); prev = l; } }
  });
});

describe('TRACE 版面：分栏 / 刻度', () => {
  it('分栏宽度：GEX 20%（200–280）、Y 轴 72、HIRO 62、色标 108，时间轴 42', () => {
    expect([600, 1200, 2400].map(strikesWidth)).toEqual([200, 240, 280]);
    expect([GUTTER, AXIS_H, railWidth(true), railWidth(false)]).toEqual([72, 42, 170, 108]);
    expect(longDay('2026-12-16')).toBe('Dec 16, 2026');
  });
  it('axisTicks：任意范围都是 6–8 个整刻度；fmtScale 最多一位小数', () => {
    expect(axisTicks(6820, 6970)).toEqual([6820, 6840, 6860, 6880, 6900, 6920, 6940, 6960]);
    for (const [lo, hi] of [[6750, 7050], [680, 700.5], [-1.1e9, 5.8e9], [0, 16e9], [-3.3e8, 4.4e8], [6801.5, 6893.5], [0, 1]]) {
      const t = axisTicks(lo, hi);
      expect(t.length, `${lo}..${hi}: ${t}`).toBeGreaterThanOrEqual(6); expect(t.length, `${lo}..${hi}: ${t}`).toBeLessThanOrEqual(8);
      expect(t.every((x) => x >= lo && x <= hi)).toBe(true);
    }
    expect(axisTicks(0, 0)).toEqual([0]);
    expect([77.12e9, 6e9, -1.1e9, 850, 0].map(fmtScale)).toEqual(['77.1B', '6B', '-1.1B', '850', '0']);
  });
  it('实际绘制：轴标题 / 整点 / 日期 / Last Closing / 胶囊齐全，且刻度不越出各自列', () => {
    const texts: Array<{ s: string; x: number }> = []; let tx = 0;
    const g = new Proxy({} as Record<string, unknown>, {
      get: (o, k) => k === 'measureText' ? (s: string) => ({ width: s.length * 6.9 }) : k === 'createLinearGradient' ? () => ({ addColorStop: () => undefined })
        : k === 'translate' ? (x: number) => { tx = x; } : k === 'restore' ? () => { tx = 0; }
          : k === 'fillText' ? (s: string, x: number) => { texts.push({ s, x: x + tx }); } : k in o ? o[k as string] : () => undefined,
      set: (o, k, v) => { o[k as string] = v; return true; },
    }) as unknown as CanvasRenderingContext2D;
    const r = { ...resp(), day: '2026-12-16' }; const f = decode(r)!; const rg = priceRange(f);
    drawOverlay(g, r, f, rg, { x: GUTTER, y: 0, w: 900, h: 600 }, HEAT_DEFAULTS, { pts: [[0, 0], [60, 6e9]], prevClose: (rg[0] + rg[1]) / 2 });
    const at = (s: string) => texts.find((t) => t.s === s)!;
    for (const s of ['Strike / Price ($)', 'HIRO', 'Gamma ($ Notional)', 'Last Closing', 'Dec 16, 2026', '10:00', '13:00', '16:00', '6B']) expect(at(s), s).toBeTruthy();
    expect(at('10:30')).toBeUndefined();
    expect(at('Strike / Price ($)').x).toBeLessThan(GUTTER / 2);
    expect((at('Last Closing').x - GUTTER) / 900).toBeCloseTo(0.8, 2);
    expect(at('HIRO').x).toBeGreaterThan(GUTTER + 900); expect(at('HIRO').x).toBeLessThan(GUTTER + 900 + 62);
    expect(at('Gamma ($ Notional)').x).toBeLessThan(GUTTER + 900 + 170);
  });
  it('colorScale 取 |Z|/|C| 中位数（C 为按基准归一化的截断值）', () => {
    const n = 40; const Z = new Float32Array(n); const Cc = new Float32Array(n);
    for (let i = 0; i < n; i++) { Z[i] = (i + 1) * 1e8; Cc[i] = Math.min(1, Z[i] / 2e9); }
    expect(colorScale({ Z, C: Cc } as never)).toBeCloseTo(2e9, -6);
  });
});
