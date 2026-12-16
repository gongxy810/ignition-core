import { describe, expect, it, beforeEach } from 'vitest';
import { cdfAt, rndBadges, fluxImpulses, cancelBands, diagnose, triCards, loadPreset, savePreset, PRESET_KEY, etMinute, hampel, bridgeGaps, cleanMicro, degenerateMask, badgeBasis, rndGrid, rndWindow, cdfQuantile } from '../vol/wk';
import { ivColor, type MicroView } from '../vol/model';
import type { FlowPoint, SignalsResp, TriggerRow } from '../panel/types';

const trig = (p: Partial<TriggerRow>): TriggerRow => ({ ts: 0, signal: 'BEARISH_GAMMA_AIR_POCKET', direction: 'down', module: '5.1', ...p } as TriggerRow);

describe('wk 纯函数', () => {
  const K = [100, 110, 120, 130]; const cdf = [0, 0.25, 0.75, 1];
  it('cdfAt 线性插值并夹紧', () => {
    expect(cdfAt(K, cdf, 115)).toBeCloseTo(0.5);
    expect(cdfAt(K, cdf, 50)).toBe(0);
    expect(cdfAt(K, cdf, 999)).toBe(1);
    expect(cdfAt(K, cdf, null)).toBeNull();
    expect(cdfAt([1], [1], 1)).toBeNull();
  });
  it('rndBadges：三个概率之和为 1，墙缺失则对应项为 null', () => {
    const b = rndBadges({ K_grid: K, rnd_cdf: cdf }, 110, 120);
    expect(b.below).toBeCloseTo(0.25); expect(b.inside).toBeCloseTo(0.5); expect(b.above).toBeCloseTo(0.25);
    expect((b.below ?? 0) + (b.inside ?? 0) + (b.above ?? 0)).toBeCloseTo(1);
    expect(rndBadges({ K_grid: K, rnd_cdf: cdf }, null, 120)).toMatchObject({ below: null, inside: null });
    expect(rndBadges(null, 1, 2)).toEqual({ below: null, inside: null, above: null });
  });
  it('etMinute：冬令时 14:30Z = 09:30 ET', () => {
    expect(etMinute(Date.UTC(2026, 11, 15, 14, 30) / 1000)).toBe(570);
  });
  it('cancelBands 只取 5.1，区间按分钟展开', () => {
    const t = Date.UTC(2026, 11, 15, 18, 46) / 1000; // 13:46 ET
    const bands = cancelBands([trig({ ts: t }), trig({ ts: t, module: '5.2' })]);
    expect(bands).toHaveLength(1);
    expect(bands[0]).toMatchObject({ a: 13 * 60 + 44, b: 13 * 60 + 48 });
    expect(cancelBands(undefined)).toEqual([]);
  });
  it('fluxImpulses：样本不足不报脉冲；尖峰被识别', () => {
    const mk = (n: number, spikeAt = -1): FlowPoint[] => { let acc = 0; return Array.from({ length: n }, (_, i) => { acc += i === spikeAt ? 5e8 : 1e6; return { time: 1000 + i * 60, hiro_usd: acc } as FlowPoint; }); };
    expect(fluxImpulses(mk(5)).impulses).toEqual([]);
    const r = fluxImpulses(mk(40, 20));
    expect(r.impulses).toHaveLength(1);
    expect(r.impulses[0].d).toBeGreaterThan(4e8);
    expect(fluxImpulses(undefined).bars).toEqual([]);
  });
  it('diagnose：近期触发 > Gamma 体制 > 无数据', () => {
    const now = 100000;
    const sig = { triggered_history: [trig({ ts: now - 60, direction: 'up' })] } as unknown as SignalsResp;
    expect(diagnose(sig, null, now)).toMatchObject({ tone: 'bull', source: 'trigger' });
    const old = { triggered_history: [trig({ ts: now - 7200 })] } as unknown as SignalsResp;
    expect(diagnose(old, { status: 'ok', totals: { gex_usd_1pct: -5 } } as never, now)).toMatchObject({ tone: 'bear', source: 'gamma' });
    expect(diagnose(null, null, now)).toMatchObject({ tone: 'neutral', source: 'none', energy: 0 });
  });
  it('triCards：缺数据为 na，撤单潮为 hot', () => {
    const na = triCards({ tiltCall: null, tiltPut: null, hiro15: null, liqCall: null, liqPut: null, cancels: 0 });
    expect(na.map((c) => c.light)).toEqual(['na', 'na', 'na']);
    const hot = triCards({ tiltCall: 0.12, tiltPut: -0.02, hiro15: -4e8, liqCall: 1, liqPut: 2, cancels: 2 });
    expect(hot.map((c) => c.light)).toEqual(['hot', 'hot', 'hot']);
    expect(hot[0].text).toContain('Call');
  });
});

describe('布局预设持久化', () => {
  beforeEach(() => { try { localStorage.clear(); } catch { /* ignore */ } });
  it('默认五宫格；保存后读回；非法值回退', () => {
    expect(loadPreset()).toBe('five');
    savePreset('focus'); expect(loadPreset()).toBe('focus');
    localStorage.setItem(PRESET_KEY, 'bogus'); expect(loadPreset()).toBe('five');
  });
});

const mkMicro = (n: number, f: (i: number) => Record<string, number | null>): MicroView => ({
  ticker: 'SPX', status: 'ok', day: '2026-12-15', season: null,
  points: Array.from({ length: n }, (_, i) => ({ time: 1_000_000 + i * 60, front: f(i), '30d': f(i) })),
} as unknown as MicroView);

describe('微观因子清洗', () => {
  it('bridgeGaps：≤15 分钟直连（线性），更长保持断开，首尾不外推', () => {
    const t = Array.from({ length: 40 }, (_, i) => i * 60);
    const col: Array<number | null> = Array(40).fill(null); col[2] = 1; col[7] = 6; col[30] = 9;
    const r = bridgeGaps(t, col);
    expect(r[4]).toBeCloseTo(3); expect(r[0]).toBeNull(); expect(r[39]).toBeNull();
    expect(r[15]).toBeNull(); // 7→30 相隔 23 分钟
  });
  it('hampel：孤立尖峰置 null，持续的水平迁移保留', () => {
    const a: Array<number | null> = Array.from({ length: 30 }, (_, i) => 0.05 + (i % 3) * 0.001); a[10] = 0.4;
    expect(hampel(a)[10]).toBeNull(); expect(hampel(a)[11]).not.toBeNull();
    const step = Array.from({ length: 40 }, (_, i) => (i < 12 ? 0.05 : 0.2));
    expect(hampel(step).slice(25).every((x) => x != null)).toBe(true);
  });
  it('degenerateMask：缺帧默认值（flex=0、Tilt≈0）和跨时段重复的哨兵值', () => {
    const pts = mkMicro(60, (i) => (i >= 5 && i < 8 ? { tilt_call: 0.004, tilt_put: 0.004, flex: 0 }
      : [10, 11, 12, 30, 31, 32, 50, 51, 52].includes(i) ? { tilt_call: -0.1046, tilt_put: -0.42, flex: 11.4 } : { tilt_call: 0.01 * (i % 7), tilt_put: -0.2, flex: 5 })).points;
    const m = degenerateMask(pts, 'front');
    expect([5, 6, 7].every((i) => m[i])).toBe(true);
    expect([10, 31, 52].every((i) => m[i])).toBe(true);
    expect(m[20]).toBe(false);
  });
  it('cleanMicro：整链帧的高位 Tilt 被剔除，曲线不再是方波；Liq 稀疏缺口被连成连续线', () => {
    const v = mkMicro(120, (i) => { const chain = i % 10 >= 6; return { tilt_call: chain ? 0.2 : 0.05 + 0.0005 * i, tilt_put: chain ? -0.3 : -0.18, flex: 5, liq_otm_call: chain ? 1.5 : null, liq_otm_put: chain ? 1.4 : null }; });
    const c = cleanMicro(v)!;
    const tc = c.points.map((p) => p.front!.tilt_call!);
    expect(Math.max(...tc.filter((x) => x != null))).toBeLessThan(0.12);
    expect(tc.slice(0, 116).every((x) => x != null)).toBe(true); // 末尾被剔除的帧没有后续有效点，不外推
    const lq = c.points.map((p) => p.front!.liq_otm_call);
    expect(lq.slice(6, 110).every((x) => x != null)).toBe(true); // 4 分钟缺口被直连
    expect(v.points[0].front!.tilt_call).toBe(0.05); // 原对象不被修改
  });
  it('cleanMicro：同一分钟多条取最后一条；非 ok 原样返回', () => {
    const v = mkMicro(3, () => ({ tilt_call: 0.05, tilt_put: -0.2, flex: 5 }));
    v.points.push({ ...v.points[2], time: v.points[2].time + 10, front: { tilt_call: 0.06, tilt_put: -0.2, flex: 5 } } as never);
    expect(cleanMicro(v)!.points).toHaveLength(3);
    const bad = { ...v, status: 'no_data' } as MicroView; expect(cleanMicro(bad)).toBe(bad); expect(cleanMicro(null)).toBeNull();
  });
});

describe('RND 视野与徽章', () => {
  it('badgeBasis：PW=CW 重合 / 颠倒 / 缺失时不用墙位', () => {
    expect(badgeBasis(6850, 6950, 6800, 7000, 6900).kind).toBe('wall');
    expect(badgeBasis(6900, 6900, 6880, 6920, 6895)).toMatchObject({ kind: 'em', lo: 6880, hi: 6920 });
    expect(badgeBasis(6950, 6850, 6880, 6920, 6895).kind).toBe('em');
    expect(badgeBasis(null, 6900, null, null, 6895).kind).toBe('none');
  });
  it('rndGrid：按 √θ 取 ±7σ，量化到 0.5%，夹在 1.5%–30%', () => {
    const g = rndGrid(0.0001); // σ=1% → 7% → 向上取 7%
    expect(Number(g.low)).toBeCloseTo(Math.exp(-0.07), 3); expect(Number(g.high)).toBeCloseTo(Math.exp(0.07), 3);
    expect(Number(rndGrid(1e-9).high)).toBeCloseTo(Math.exp(0.015), 3);
    expect(Number(rndGrid(4).high)).toBeCloseTo(Math.exp(0.3), 3);
    expect(Number(rndGrid(null).high)).toBeGreaterThan(1);
  });
  it('cdfQuantile / rndWindow：视野落在 0.5%–99.5% 分位两侧且包含现价', () => {
    const K = Array.from({ length: 101 }, (_, i) => 6800 + i * 2); // 6800..7000
    const cdf = K.map((k) => Math.min(1, Math.max(0, (k - 6850) / 100))); // 6850..6950 线性
    expect(cdfQuantile(K, cdf, 0.5)).toBeCloseTo(6900, 0);
    const [lo, hi] = rndWindow({ K_grid: K, rnd_cdf: cdf, spot: 6900 });
    expect(lo).toBeLessThan(6851); expect(hi).toBeGreaterThan(6949); expect(lo).toBeGreaterThanOrEqual(6800); expect(hi).toBeLessThanOrEqual(7000);
  });
  it('ivColor：低 IV 偏蓝、高 IV 偏红', () => {
    const rgb = (c: string) => c.match(/\d+/g)!.map(Number);
    expect(rgb(ivColor(0))[2]).toBeGreaterThan(rgb(ivColor(0))[0]);
    expect(rgb(ivColor(1))[0]).toBeGreaterThan(rgb(ivColor(1))[2]);
    expect(ivColor(-5)).toBe(ivColor(0));
  });
});
