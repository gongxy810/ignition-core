// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../services/api';
import { liveSocket, type WsItem } from '../services/ws';
import { VolView } from '../vol/VolView';
import {
  COL, axisX, conePos, deltaTickX, deltaX, essviW, fmtDelta, interpEssvi, ivAt, mergeMicro, ncdf, project, putSign, smileCurve, surfaceMesh,
  type ConeView, type Factor, type MicroView, type Season, type Slice, type SurfaceView,
} from '../vol/model';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const DAY = '2026-12-14';
const T = (m: number) => Date.UTC(2026, 11, 14) / 1000 + m * 60;

const slice = (expiry: string, dte: number, iv = 0.18): Slice => {
  const tau = Math.max(dte, 0.5) / 252; const theta = iv * iv * tau; const F = 700;
  const s = { expiry, dte, tau, r: 0.04, F, points: 40, rmse_iv: 0.0012, is_0dte: dte === 0, forward: { F, q_htb: 0.0123, r2: 0.99987, pairs: 12, shrunk: false },
    escrow: { s_esc: F, n_div: 0, n_occ_adjusted: 0 }, dropped: { bid0: 0, wide: 0 }, essvi: { theta, rho: -0.5, psi: 0.5 * Math.sqrt(theta), success: true }, quotes: [], shear: 1,
    skew: { atm_iv: iv, rr25: -0.021, bf25: 0.004, iv_25c: iv, iv_25p: iv, tilt_call: 0.1, tilt_put: -0.2, flex: 3,
      grid: [-0.1, -0.2, -0.3, -0.4, 0, 0.4, 0.3, 0.2, 0.1].map((delta) => ({ delta, label: '', iv, ratio: 1 })) } } as Slice;
  const sd = Math.sqrt(theta);
  s.quotes = Array.from({ length: 21 }, (_, i) => { const k = (i - 10) * 0.3 * sd; const v = ivAt(k, s); return { strike: F * Math.exp(k), cb: v - 0.002, ca: v + 0.002, pb: v - 0.002, pa: v + 0.002 }; });
  return s;
};
const surface = (p: Partial<SurfaceView> = {}): SurfaceView => ({ ticker: 'SPY', status: 'ok', at: `${DAY}T10:00:05-05:00`, day: DAY, spot: 699.5, live: true, source: 'moomoo',
  clock: { session: 390, m_rem: 360, late: false }, slices: [slice('2026-12-14', 0, 0.25), slice('2026-12-18', 4), slice('2027-01-15', 22)],
  term: { tenors: { '30d': { ...slice('x', 20).skew, tau: 0.08 }, '60d': null, '90d': null }, contango_60_30: 0.011, forward_iv: [{ from: '2026-12-14', to: '2026-12-18', sigma_fwd: 0.17 }] },
  arb: { ok: true, by_expiry: [{ expiry: '2026-12-14', butterfly_min: 0.3, calendar_min: null, iv_inverted: false, theta_repaired: false },
    { expiry: '2026-12-18', butterfly_min: 0.3, calendar_min: 0.001, iv_inverted: true, theta_repaired: false }] },
  atm_0dte: { mode: 'live', value: 0.25 }, notes: ['说明'], ...p });
const win = { yz: 0.15, gk: 0.14, samples: 252, status: 'ok', cone: { min: 0.08, p25: 0.11, median: 0.14, p75: 0.18, max: 0.3 } };
const all = <X,>(v: X) => Object.fromEntries([5, 10, 20, 30, 60, 90].map((n) => [`${n}d`, v]));
const cone = (p: Partial<ConeView> = {}): ConeView => ({ ticker: 'SPY', status: 'ok', day: DAY, asof: '2026-12-11', days: 357, daily_source: 'opend', windows: all(win), atm: { ...all(0.17), '90d': null },
  event: { status: 'ok', event: { day: '2026-12-16', timing: 'DMH', name: 'FOMC', effective: '2026-12-16' }, sigma_base: 0.16, sigma_event: 0.5, move_pct: 2.51, base_from: ['a'],
    by_expiry: [{ expiry: '2026-12-18', dte: 4.2, iv: 0.22, base_iv: 0.16 }, { expiry: '2027-01-15', dte: 22, iv: 0.19, base_iv: 0.16 }, { expiry: '2027-06-18', dte: 130, iv: 0.19, base_iv: 0.18 }] },
  ex_event_rv: null, vrp: { overnight: 0.021, overnight_ex: null, intraday: -0.01, atm_30d: 0.171, yz_20d: 0.15, atm_0dte: { mode: 'live', value: 0.25 }, gk_intraday: 0.26 }, ...p });
const FACTORS: Factor[] = ['tilt_call', 'tilt_put', 'richness_call', 'richness_put', 'flex', 'shear', 'liq_otm_call', 'liq_otm_put', 'liq_itm_call', 'liq_itm_put'];
const sea = (mean: number): Season => ({ window: 15, days: 15, status: 'ok', buckets: Array.from({ length: 13 }, (_, bucket) => ({ bucket, n: 15, mean, sd: 0.02 })) });
const fx = { tilt_call: 0.12, tilt_put: -0.2, richness_call: null, richness_put: null, flex: 3, shear: 1.5, liq_otm_call: 0.5, liq_otm_put: 0.6, liq_itm_call: 0.3, liq_itm_put: 0.2 };
const season = () => { const o = Object.fromEntries(FACTORS.map((f) => [f, sea(f === 'tilt_put' ? -0.18 : 0.1)])) as Record<Factor, Season>; return { front: o, '30d': o }; };
const micro = (p: Partial<MicroView> = {}): MicroView => ({ ticker: 'SPY', status: 'ok', day: DAY, step: 'live', season_days: 15, season_window: 15, season: season(),
  points: [571, 572, 573].map((m) => ({ time: T(m), front: { ...fx }, '30d': { ...fx, flex: 9 } })), ...p });

describe('波动率模型', () => {
  it('eSSVI 与坐标轴换算', () => {
    const s = slice('2027-01-15', 22);
    expect(essviW(0, s.essvi)).toBeCloseTo(s.essvi.theta, 12);
    expect(ivAt(0, s)).toBeCloseTo(0.18, 10);
    expect(ivAt(-0.05, s)).toBeGreaterThan(ivAt(0.05, s)); // ρ < 0：左翼更高
    expect(ncdf(0)).toBeCloseTo(0.5, 7); expect(ncdf(1.96)).toBeCloseTo(0.975, 4); expect(ncdf(-1.96)).toBeCloseTo(0.025, 4);
    expect([axisX(0, s, 'K'), axisX(0.1, s, 'k')]).toEqual([700, 0.1]);
    const xs = smileCurve(s).map(([k]) => deltaX(k, s.essvi));
    expect(xs.every((x, i) => !i || x > xs[i - 1])).toBe(true);
    expect([deltaTickX(-0.1), deltaTickX(0), deltaTickX(0.25)]).toEqual([0.1, 0.5, 0.75]);
    expect([fmtDelta(0.1), fmtDelta(0.5), fmtDelta(0.75)]).toEqual(['10P', 'ATM', '25C']);
  });
  it('三维网格：总方差对期限线性，单期限不画，不外推', () => {
    const sl = surface().slices!;
    const mid = interpEssvi(sl, (sl[1].tau + sl[2].tau) / 2)!;
    expect(mid.essvi.theta).toBeCloseTo((sl[1].essvi.theta + sl[2].essvi.theta) / 2, 12);
    expect(interpEssvi(sl, 1)).toBeNull();
    const m = surfaceMesh(sl)!;
    expect([m.taus.length, m.iv[0].length]).toEqual([22, 33]);
    expect(m.iv[0][16]).toBeCloseTo(0.25, 3);
    expect(surfaceMesh(sl.slice(0, 1))).toBeNull();
    expect(project(0, 0, 0, 1, 0.5, 400, 300).slice(0, 2)).toEqual([200, 144]);
    expect(project(0, 0, 1, 0, 0.3, 400, 300)[1]).toBeLessThan(144); // z 朝上
  });
  it('锥横轴等距；采样点并入；Invert Puts', () => {
    expect([5, 10, 25, 90].map(conePos)).toEqual([0, 1, 2.5, 5]);
    expect(conePos(91)).toBeNull();
    const m = micro(); const p = { time: T(573), front: { flex: 8 } };
    expect(mergeMicro(m, p).points.length).toBe(3);
    expect(mergeMicro(m, { ...p, time: T(574) }).points.length).toBe(4);
    expect(mergeMicro(m, { ...p, time: T(500) })).toBe(m);
    expect([putSign('tilt_put', true), putSign('tilt_put', false), putSign('tilt_call', false)]).toEqual([1, -1, 1]);
  });
});

describe('波动率页', () => {
  let root: Root; let host: HTMLDivElement; let emits: Array<(it: WsItem) => void>; let subs: string[];
  const q = (s: string) => host.querySelector(`[data-testid="${s}"]`) as HTMLElement;
  const btn = (t: string) => [...host.querySelectorAll('button')].find((b) => b.textContent === t) as HTMLButtonElement;
  const tick = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  const emit = (it: WsItem) => act(() => emits.forEach((f) => f(it)));
  const mount = async () => { act(() => root.render(<VolView ticker="SPY" />)); await tick(10); };
  const mock = (s = surface(), c = cone(), m = micro()) => ({
    s: vi.spyOn(api, 'volSurface').mockResolvedValue(s), c: vi.spyOn(api, 'volCone').mockResolvedValue(c), m: vi.spyOn(api, 'volMicro').mockResolvedValue(m) });

  beforeEach(() => {
    vi.useFakeTimers(); emits = []; subs = []; localStorage.clear();
    localStorage.setItem('ignition-vol-preset', 'classic'); // 本文件验证经典四宫；新工作台见 skewWorkbenchRender.test.tsx
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null);
    vi.spyOn(liveSocket, 'subscribe').mockImplementation((t) => { subs.push(...t); return () => undefined; });
    vi.spyOn(liveSocket, 'onItem').mockImplementation((f) => { emits.push(f); return () => { emits = emits.filter((x) => x !== f); }; });
    host = document.body.appendChild(document.createElement('div')); root = createRoot(host);
  });
  afterEach(() => { act(() => root.unmount()); host.remove(); vi.restoreAllMocks(); vi.useRealTimers(); });

  it('状态栏：隐含远期、借券率、平价 R²；换到期日', async () => {
    mock(); await mount();
    expect(subs).toEqual(['volsurf:SPY', 'volmicro:SPY']);
    const t = () => q('vol-status').textContent!;
    for (const x of ['隐含远期 700.00', '借券率 1.23%', '平价 R² 0.99987', '无套利', '10:00:05']) expect(t()).toContain(x);
    expect(t()).not.toContain('期限倒挂');
    const sel = host.querySelector('select[aria-label="到期日"]') as HTMLSelectElement;
    act(() => { sel.value = '2026-12-18'; sel.dispatchEvent(new Event('change', { bubbles: true })); });
    expect(t()).toContain('期限倒挂');
  });

  it('微笑图：报价四色点、拟合曲线、三种横轴与归一化', async () => {
    mock(); await mount();
    expect(host.querySelectorAll('.q-call').length).toBe(42);
    expect(host.querySelector('.q-call')!.getAttribute('stroke')).toBe(COL.call);
    expect(host.querySelector('.q-put')!.getAttribute('stroke')).toBe(COL.put);
    const d = () => q('essvi').getAttribute('d')!;
    const a = d();
    expect(a).toMatch(/^M.*L/);
    expect(a).not.toContain('NaN');
    act(() => btn('固定 Δ').click());
    expect(q('smile').dataset.axis).toBe('delta');
    expect(host.querySelectorAll('[data-testid=grid9]').length).toBe(9);
    for (const x of ['10P', '40P', 'ATM', '10C']) expect(q('smile').textContent).toContain(x);
    expect(d()).not.toBe(a);
    act(() => btn('ln(K/F)').click());
    expect(q('smile').dataset.axis).toBe('k');
    act(() => btn('ATM 归一化').click());
    expect(q('smile').textContent).toContain('1.00×');
    expect(host.textContent).toContain('RR25 -2.10%');
  });

  it('三维曲面：有网格；只有一个到期日时说明原因', async () => {
    const m = mock(); await mount();
    expect(q('surface3d').querySelector('canvas')).not.toBeNull();
    expect(host.textContent).toContain('60−30 +1.10%');
    m.s.mockResolvedValue(surface({ slices: [slice('2026-12-14', 0)], live: false }));
    await tick(30_100);
    expect(q('surface3d')).toBeNull();
    expect(host.textContent).toContain('只有 1 个到期日');
    expect(q('vol-status').textContent).toContain('回放 12-14 10:00');
  });

  it('波动率锥：扇形、橙色虚线、亮蓝实线、事件实心 / 空心点', async () => {
    mock(); await mount();
    for (const k of ['fan-outer', 'fan-inner']) expect(q(k).getAttribute('d')).toMatch(/Z$/);
    expect([q('rv').getAttribute('stroke'), q('rv').getAttribute('stroke-dasharray')]).toEqual([COL.rv, '6 4']);
    expect([q('atm').getAttribute('stroke'), q('atm').getAttribute('stroke-dasharray')]).toEqual(['#1A73E8', null]);
    expect(q('atm').getAttribute('d')!.match(/[ML]/g)!.length).toBe(5); // 90D 没有 IV，不外推
    expect(host.querySelectorAll('[data-testid=ev-raw]').length).toBe(2); // 130 日超出横轴
    expect(host.querySelector('[data-testid=ev-base]')!.getAttribute('fill')).not.toBe(host.querySelector('[data-testid=ev-raw]')!.getAttribute('fill'));
    for (const x of ['隔夜 VRP +2.10%', '日内 VRP -1.00%', 'FOMC 12-16 σ 50.0%', '±2.51%', 'Base IV 16.0%']) expect(q('vrp').textContent).toContain(x);
  });

  it('事件输入：带公布时段重新查询并记住', async () => {
    const m = mock(); await mount();
    const set = (sel: string, v: string) => act(() => {
      const el = host.querySelector(sel) as HTMLInputElement;
      Object.getOwnPropertyDescriptor(el instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype, 'value')!.set!.call(el, v);
      el.dispatchEvent(new Event(el instanceof HTMLSelectElement ? 'change' : 'input', { bubbles: true }));
    });
    set('[aria-label="事件公布日"]', '2026-12-17'); set('[aria-label="公布时段"]', 'BMO'); set('[aria-label="历史平均跳空"]', '4.5'); await tick(10);
    expect(m.c.mock.calls[m.c.mock.calls.length - 1]).toEqual(['SPY', { event: '2026-12-17:BMO', move: '4.5' }]);
    expect(JSON.parse(localStorage.getItem('ignition-vol-event-SPY')!)).toEqual({ day: '2026-12-17', timing: 'BMO', move: '4.5' });
  });

  it('在经典 Vol 页并排显示恒定期限、拐点和新增 VRP 行', async () => {
    const seven = { ...slice('x', 7, .20).skew, tau: .02, nrr: .105, nbf: .02 };
    const thirty = { ...seven, atm_iv: .25, tau: .08, nrr: .084, nbf: .016 };
    const kink = { from: '2026-12-18', to: '2026-12-25', iv_jump: .09, fwd_ratio: 1.46 };
    mock(surface({ const_7d: seven, const_30d: thirty, event_kinks: [
      { ...kink, matched_event: { day: '2026-12-22', effective: '2026-12-23', timing: 'AMC', name: '财报' } },
      { ...kink, from: '2026-12-25', to: '2027-01-01', matched_event: null },
    ] }), cone({ vrp: { ...cone().vrp!, vrp_intraday_5m: -.011, rv_5m: .21, bpv_5m: .18, jump_5m: null, iv_rv_ratio: 1.14 } }));
    await mount();
    const tenors = host.querySelector('[aria-label="恒定期限"]')!.textContent!;
    for (const x of ['7D', '30D', 'ATM 20.00%', 'ATM 25.00%', 'RR25 -2.10%', 'BF25 +0.40%', 'nRR +0.105', 'nBF +0.016']) {
      expect(tenors).toContain(x);
    }
    const kinks = host.querySelector('[aria-label="事件拐点"]')!.textContent!;
    for (const x of ['2026-12-18 → 2026-12-25', '+9.00 vol pts', '1.46×', '财报', '2026-12-23', '未排期拐点']) {
      expect(kinks).toContain(x);
    }
    const vrp = q('vrp').textContent!;
    for (const x of ['隔夜 VRP +2.10%', '日内 VRP -1.00%', '5m VRP -1.10%', '21.00% / 18.00% / —', 'IV/RV 1.14×']) {
      expect(vrp).toContain(x);
    }
  });

  it('微观因子：四个窗口、季节性区间、Invert Puts、期限与窗口切换', async () => {
    const m = mock(); await mount();
    for (const k of ['tilt', 'flex', 'shear', 'liq']) { expect(q(`micro-${k}`)).not.toBeNull(); expect(q(`micro-${k}`).querySelectorAll('[data-testid=season]').length).toBe(13); }
    expect(q('micro-tilt').querySelectorAll('[data-testid=season] rect').length).toBe(26); // 每段 ±1σ 与 ±2σ
    expect(q('micro-tilt').textContent).toContain('Put -20.0%');
    act(() => btn('Invert Puts').click());
    expect(q('micro-tilt').textContent).toContain('Put +20.0%');
    act(() => btn('30 天').click());
    expect(q('micro-flex').textContent).toContain('9.00');
    act(() => btn('Richness').click());
    expect(q('micro-rich').textContent).toContain('Call —');
    act(() => btn('45 日').click()); await tick(10);
    expect(m.m.mock.calls[m.m.mock.calls.length - 1]).toEqual(['SPY', 45]);
    expect(host.textContent).toContain('历史仅 15 日');
  });

  it('实时推送：曲面与采样点更新、换日清空、他标的忽略、尾盘锁定提示', async () => {
    mock(); await mount();
    emit({ type: 'volmicro', ticker: 'SPY', day: DAY, point: { time: T(574), front: { ...fx, flex: 7 } } });
    expect(q('micro-flex').textContent).toContain('7.00');
    emit({ type: 'volmicro', ticker: 'QQQ', day: DAY, point: { time: T(575), front: { ...fx, flex: 1 } } });
    expect(q('micro-flex').textContent).toContain('7.00');
    emit({ type: 'volmicro', ticker: 'SPY', day: '2026-12-15', point: { time: T(571) + 86400, front: { ...fx, flex: 2 } } });
    expect(q('mline-flex').getAttribute('d')!.match(/[ML]/g)!.length).toBe(1);
    const next = surface({ at: `${DAY}T15:20:00-05:00`, spot: 701, clock: { session: 390, m_rem: 40, late: true }, atm_0dte: { mode: 'locked', value: 0.25 } });
    emit({ type: 'volsurf', ticker: 'SPY', surface: next } as WsItem);
    expect(q('vol-status').textContent).toContain('现价 701.00');
    expect(q('vol-status').textContent).toContain('0DTE 基准 尾盘锁定');
  });

  it('接口失败重试；等待链时给出原因', async () => {
    const m = mock();
    m.s.mockReset(); m.s.mockRejectedValueOnce(new Error('500')).mockResolvedValueOnce({ ticker: 'SPY', status: 'warming', detail: '等待期权链快照' }).mockResolvedValue(surface());
    await mount();
    expect(host.textContent).toContain('接口错误，自动重试中');
    await tick(3100); expect(host.textContent).toContain('等待期权链快照');
    await tick(3100); expect(q('smile')).not.toBeNull();
  });
  it('回放固定同一截点，不接实盘；无盘口时只画历史 IV，单期限不生成虚假网格', async () => {
    const sl = slice(DAY, 0);
    const observations = sl.quotes.map(x => ({ strike: x.strike, iv: x.ca! }));
    const m = mock(surface({ live: false, degraded_mode: true, slices: [{ ...sl, quotes: [], degraded_mode: true, method: ['trade'], observations,
      forward: { ...sl.forward, F: null, q_htb: null, r2: null } }] }), cone({ days: 64, sample_status: 'insufficient_sample' }));
    act(() => root.render(<VolView ticker="SPY" replayDay={DAY} />)); await tick(20);
    expect(subs).toEqual([]);
    expect(q('vol-status').textContent).toContain('回放降级 · 成交反解 IV');
    expect(host.textContent).toContain('日线 64 日，历史样本不足');
    expect(q('single-slice').querySelector('path')!.getAttribute('d')).toContain('L');
    expect(q('historical-iv')).not.toBeNull();
    expect(host.querySelector('.q-call,.q-put')).toBeNull();
    const slider = host.querySelector('input[type=range]')!;
    act(() => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(slider, '660');
      slider.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await tick(200);
    const at = { day: DAY, at: '11:00' };
    expect(m.s).toHaveBeenLastCalledWith('SPY', at);
    expect(m.c).toHaveBeenLastCalledWith('SPY', at);
    expect(m.m).toHaveBeenLastCalledWith('SPY', 15, at);
  });

  it('概率分布：两条同轴曲线、矩、风险中性尾部、样条降级和阈值切换', async () => {
    mock();
    const data = { status: 'ok', ticker: 'SPY', mode: 'malz' as const, degraded_mode: true, model_forward: false, expiry: DAY,
      spot: 100, F: 101, K_grid: [80,90,100,110,120], rnd_pdf: [0,.02,.06,.02,0], rnd_cdf: [0,.1,.5,.9,1], benchmark: [0,.01,.08,.01,0],
      moments: { mean: 101, sigma: 8, variance: 64, skew: -.36, ex_kurt: .5 },
      tails: { left: -.1, right: .1, left_k: 90, right_k: 110, p_left: .1, p_right: .1, p_left_10: .1 } };
    const get = vi.spyOn(api,'rnd').mockResolvedValue(data);
    await mount(); act(() => btn('概率分布').click()); await tick(10);
    for (const id of ['rnd-cdf','rnd-pdf']) expect(q(id).getAttribute('d')).toMatch(/^M.*L/);
    for (const txt of ['Malz 样条降级','均值 μ101.00','偏度-0.360','超额峰度+0.500','跌幅 ≥ 10%10.000%','不是历史发生频率']) expect(q('rnd-panel').textContent).toContain(txt);
    const left = host.querySelector('select[aria-label="左尾"]') as HTMLSelectElement;
    act(() => { left.value = '-0.05'; left.dispatchEvent(new Event('change',{bubbles:true})); }); await tick(10);
    expect(get).toHaveBeenLastCalledWith('SPY', expect.objectContaining({ left: '-0.05', expiry: DAY }));
  });

});
