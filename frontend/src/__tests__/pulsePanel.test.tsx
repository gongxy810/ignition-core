// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { buildPulseTags, pulseChip, pulseHistory, tagIcon, type PulseMarker, type PulseResp } from '../flow/microModel';
import { beepsFor, loadPrefs, newBeeps, pulseStore } from '../flow/pulseStore';
import { PULSE_TYPE, visibleDays } from '../indicators/microLayers';
import { DEFAULT_INDICATORS } from '../chart/VelaChart';
import { PulsePanel } from '../panel/PulsePanel';
import { api } from '../services/api';

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const T = Date.UTC(2026, 11, 16, 15, 0);                        // 10:00 ET
const gates = { C: { g1: 5, g2: 4, g3: 0, g4: 3 }, P: { g1: 21, g2: 10, g3: 16, g4: 11 } };
const mk = (ts: number, p: Partial<PulseMarker> = {}): PulseMarker => ({ ts_ms: ts, state: 'TREND_IGNITION', direction: 'down', lead_score: 67, tier: 'STANDARD', gates: [21, 10, 16, 20], ...p });
const resp = (p: Partial<PulseResp> = {}): PulseResp => ({
  ticker: 'SPX', day: '2026-12-16', status: 'ok', replay: false, markers: [mk(T)], wing_events: [{ ts_ms: T + 60_000, kind: 'P_PANIC' }], turns: [],
  pulse: { state: 'TREND_WATCH', lead_side: 'P', lead_score: 58, margin: 46, scores: { C: 12, P: 58 }, gates, trigger: { path: 'ignition', score_gap: 7, margin_gap: 0, blockers: ['gates_lt_3'] }, ts_ms: T }, ...p });

describe('状态芯片', () => {
  it('状态、四门、差多少分与未满足条件', () => {
    const c = pulseChip(resp())!;
    expect(c).toMatchObject({ state: '点火观察', tone: 'down', gates: [21, 10, 16, 11], score: 58, gap: '差 7 分', icon: '' });
    expect(c.title).toContain('同向门不足 3 个'); expect(c.title).toContain('10:00:00 ET');
  });
  it('触发后显示共振图标、不再显示差距；补算 / 断流 / 无数据各有说明', () => {
    const fired = resp(); fired.pulse = { ...fired.pulse, state: 'REVERSAL_CONFIRMED', resonance_icon: '★' };
    expect(pulseChip(fired)).toMatchObject({ state: '↺反转', icon: '★', gap: '' });
    expect(pulseChip(resp({ status: 'building', progress: 0.42 }))!.state).toBe('补算中 42%');
    expect(pulseChip(resp({ pulse: { state: 'WARMING', reason: 'tape_gap' } }))!.state).toBe('断流热身');
    expect(pulseChip(resp({ status: 'building', stage: 'read', progress: 0.2 }))!.state).toBe('读取成交 20%');
    expect(pulseChip(resp({ status: 'error', error: 'OperationalError: disk I/O' }))!.title).toContain('OperationalError: disk I/O');
    expect(pulseChip(resp({ status: 'no_data' }))!.state).toBe('无成交数据');
    expect(pulseChip(null)).toBeNull();
  });
});

describe('历史列表 / 标记 / 提示音', () => {
  it('新的在前；关掉翼部与拐点时只列点火与反转；Put 预警不上主图', () => {
    const r = resp({ markers: [mk(T), mk(T + 600_000, { state: 'REVERSAL_CONFIRMED', direction: 'up' })] });
    expect(pulseHistory(r, false).map((x) => [x.hm, x.text])).toEqual([['10:10', '↺反转'], ['10:00', '⚡点火']]);
    expect(pulseHistory(r, false)[1].detail).toBe('空 67 分 · 21/10/16/20');
    expect(pulseHistory(r, true).map((x) => x.text)).toContain('P恐慌');
    expect(buildPulseTags(r).map((x) => x.text)).not.toContain('P恐慌');
    const w = resp({ wing_events: [{ ts_ms: T, kind: 'C_UP_UP' }], turns: [{ ts_ms: T, kind: 'P_TIDE_TURN_UP' }] });
    expect(buildPulseTags(w, false).map((x) => x.text)).toEqual(['⚡点火']); expect(buildPulseTags(w, true)).toHaveLength(3);
  });
  it('隐藏文字只留图标', () => {
    expect(['⚡点火', '★↻反转', '⚠', 'C▲▲', 'C▼OTM', '◇Call平仓空'].map(tagIcon)).toEqual(['⚡', '★', '⚠', 'C▲', 'C▼', '◇']);
  });
  it('★ 两声、普通一声、⚠ 静音；首次载入 / 回放 / 换日 / 旧信号不响', () => {
    expect([beepsFor({ tier: 'REV_MICRO_CONFIRMED' }), beepsFor({ tier: 'STANDARD' }), beepsFor({ tier: 'CAUTION_CONFLICT' })]).toEqual([2, 1, 0]);
    const a = resp(), b = resp({ markers: [mk(T), mk(T + 300_000, { tier: 'REV_MICRO_CONFIRMED' })] }), now = T + 330_000;
    expect(newBeeps(a, b, now)).toBe(2);
    expect(newBeeps(b, b, now)).toBe(0);
    expect(newBeeps(null, b, now)).toBe(0);
    expect(newBeeps(a, { ...b, replay: true }, now)).toBe(0);
    expect(newBeeps({ ...a, day: '2026-12-15' }, b, now)).toBe(0);
    expect(newBeeps(a, b, now + 600_000)).toBe(0);
  });
  it('默认：文字开、翼部与拐点关、仅高置信度关、折叠 30m、提示音关；旧偏好迁移一次，之后手动修改不再被覆盖', () => {
    expect(DEFAULT_INDICATORS).toContain(PULSE_TYPE);
    expect(pulseStore.get().prefs).toEqual({ text: true, sound: false, extra: false, fold: 30, strong: false });
    localStorage.clear();
    localStorage.setItem('ignition-pulse-v1', JSON.stringify({ text: false, sound: true, extra: true, fold: 15, strong: true }));
    expect(loadPrefs()).toEqual({ text: false, sound: true, extra: false, fold: 30, strong: false });
    localStorage.setItem('ignition-pulse-v1', JSON.stringify({ text: false, sound: true, extra: true, fold: 15, strong: true }));
    expect(loadPrefs()).toEqual({ text: false, sound: true, extra: true, fold: 15, strong: true });
    localStorage.clear();
  });
  it('可视区间 → 需要回放的历史日，不含最新日，最多 3 天', () => {
    const D = 86_400_000, times = [5, 4, 3, 2, 1, 0].map((k) => T - k * D);
    expect(visibleDays(times, T - 9 * D, T + D, '2026-12-16')).toEqual(['2026-12-15', '2026-12-14', '2026-12-13']);
    expect(visibleDays(times, T - D - 1, T, '2026-12-16')).toEqual(['2026-12-15']);
    expect(visibleDays(times, T - 1, T, '2026-12-16')).toEqual([]);
  });
});

describe('补算轮询', () => {
  afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });
  const mount = async () => {
    const el = document.body.appendChild(document.createElement('div')), root = createRoot(el);
    await act(async () => root.render(<PulsePanel ws={null} ticker="SPX" />));
    await act(async () => el.querySelector<HTMLButtonElement>('[data-testid=pulse-chip]')!.click());
    const sel = el.querySelector<HTMLSelectElement>('[aria-label=交易日]')!;
    await act(async () => { sel.value = '2026-12-15'; sel.dispatchEvent(new Event('change', { bubbles: true })); });
    return { el, text: () => el.querySelector('[data-testid=pulse-list]')!.textContent, off: () => { act(() => root.unmount()); el.remove(); } };
  };
  it('补算中每 1.8 秒再问，进度推进直到出结果', async () => {
    vi.useFakeTimers();
    vi.spyOn(api, 'klineDays').mockResolvedValue(['2026-12-15', '2026-12-16']);
    const hist = (p: Partial<PulseResp>) => resp({ day: '2026-12-15', replay: true, markers: [], wing_events: [], ...p });
    const pulse = vi.spyOn(api, 'pulse').mockResolvedValueOnce(hist({ status: 'building', stage: 'read', progress: 0.1 }))
      .mockResolvedValueOnce(hist({ status: 'building', stage: 'eval', progress: 0.7 })).mockResolvedValue(hist({ markers: [mk(T)] }));
    const m = await mount();
    expect(m.text()).toContain('读取成交 10%');
    await act(async () => { await vi.advanceTimersByTimeAsync(1800); }); expect(m.text()).toContain('补算中 70%');
    await act(async () => { await vi.advanceTimersByTimeAsync(1800); }); expect(m.text()).toContain('⚡点火');
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000); }); expect(pulse).toHaveBeenCalledTimes(3);
    m.off();
  });
  it('失败时显示后端报错原文', async () => {
    vi.spyOn(api, 'klineDays').mockResolvedValue(['2026-12-15']);
    vi.spyOn(api, 'pulse').mockResolvedValue(resp({ status: 'error', error: 'OperationalError: database is locked', markers: [], wing_events: [] }));
    const m = await mount();
    expect(m.text()).toContain('OperationalError: database is locked');
    m.off();
  });
});

describe('PulsePanel', () => {
  afterEach(() => { vi.restoreAllMocks(); act(() => pulseStore.setLive(null)); localStorage.clear(); });
  it('芯片展开列表，点一行定位主图；选历史日请求该日回放；开关写入偏好', async () => {
    vi.spyOn(api, 'klineDays').mockResolvedValue(['2026-12-15', '2026-12-16']);
    const pulse = vi.spyOn(api, 'pulse').mockResolvedValue(resp({ day: '2026-12-15', replay: true, wing_events: [], markers: [mk(T - 86_400_000, { direction: 'up' })] }));
    const setVisibleRange = vi.fn();
    const ws = { chart: { getVisibleRange: () => ({ from: T, to: T + 7_200_000 }), setVisibleRange } } as never;
    const el = document.body.appendChild(document.createElement('div')), root = createRoot(el);
    pulseStore.setLive(resp({ wing_events: [] }));
    await act(async () => root.render(<PulsePanel ws={ws} ticker="SPX" />));
    const chip = el.querySelector<HTMLButtonElement>('[data-testid=pulse-chip]')!;
    expect(chip.textContent).toContain('点火观察'); expect(chip.textContent).toContain('21/10/16/11'); expect(chip.textContent).toContain('差 7 分');
    await act(async () => chip.click());
    const row = () => el.querySelector<HTMLButtonElement>('[data-testid=pulse-list] button')!;
    act(() => row().click());
    expect(setVisibleRange).toHaveBeenCalledWith({ from: T - 3_600_000, to: T + 3_600_000 });
    const sel = el.querySelector<HTMLSelectElement>('[aria-label=交易日]')!;
    await act(async () => { sel.value = '2026-12-15'; sel.dispatchEvent(new Event('change', { bubbles: true })); });
    expect(pulse).toHaveBeenCalledWith('SPX', '2026-12-15'); expect(row().textContent).toContain('多 67 分');
    act(() => el.querySelector<HTMLInputElement>('input[type=checkbox]')!.click());
    expect(pulseStore.get().prefs.text).toBe(false);
    act(() => { document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' })); });
    expect(el.querySelector('[data-testid=pulse-panel]')).toBeNull();
    act(() => { pulseStore.setPrefs({ text: true }); root.unmount(); }); el.remove();
  });
});
