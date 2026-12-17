import { describe, expect, it } from 'vitest';
import { TIDE_DEFAULTS, alignToBars, computeTideSpread, defaultMinUsd, fmtTideM, sanitizeTideOpts } from '../indicators/marketTideSpread';

const M = 1e6;
const DAY = 86400 * 20000;   // 任意整日偏移：只有 (t % 86400) 参与分钟计算
const wall = (min: number) => DAY + min * 60;
/** 从 09:31（分钟末）起每分钟一点：基线 spread ≈ 0.5M 量级的缓慢累计，overrides 按「分钟序号」覆盖 [ncp, npp]。 */
function series(n: number, over: Record<number, [number, number]> = {}) {
  const time: number[] = []; const ncp: number[] = []; const npp: number[] = [];
  for (let i = 0; i < n; i++) {
    const min = 571 + i;                       // 09:31 = 571
    time.push(wall(min));
    const [a, b] = over[min] ?? [min * 800, min * 300];
    ncp.push(a); npp.push(b);
  }
  return { time, ncp, npp };
}
const run = (s: ReturnType<typeof series>, ticker = 'SPY', o = TIDE_DEFAULTS) => computeTideSpread(s.time, s.ncp, s.npp, ticker, o);

describe('computeTideSpread · 触发条件', () => {
  it('异号剪刀差大张口：看多，标 ✂，生成区间与标记', () => {
    const r = run(series(90, { 650: [60 * M, -30 * M] }));
    const p = r.pts.find((x) => x.t === wall(650))!;
    expect(p.extreme).toBe(true);
    expect(p.dir).toBe('bull');
    expect(p.opposite).toBe(true);
    expect(r.marks[0].text).toBe('▲ Tide张口 +$90.0M ✂');
    expect(r.runs[0]).toMatchObject({ dir: 'bull', from: wall(650) });
  });

  it('同号大张口：触发；开启「仅异号」后被过滤', () => {
    const s = series(90, { 650: [80 * M, 40 * M] });
    const p = run(s).pts.find((x) => x.t === wall(650))!;
    expect(p.extreme).toBe(true);
    expect(p.opposite).toBe(false);
    expect(run(s, 'SPY', { ...TIDE_DEFAULTS, oppositeOnly: true }).marks).toHaveLength(0);
  });

  it('看空张口：NPP > NCP → bear，文案为 ▼ 且为负额', () => {
    const r = run(series(90, { 650: [-5 * M, 70 * M] }));
    expect(r.pts.find((x) => x.t === wall(650))!.dir).toBe('bear');
    expect(r.marks[0].text.startsWith('▼ Tide张口 -$75.0M')).toBe(true);
  });

  it('开盘预热 15 分钟内一律屏蔽，预热结束后同样的张口才触发', () => {
    const early = run(series(30, { 575: [90 * M, 0] }));   // 09:35：开盘 5 分钟
    expect(early.pts.some((x) => x.extreme)).toBe(false);
    const late = run(series(60, { 590: [90 * M, 0] }));    // 09:50：开盘 20 分钟
    expect(late.pts.find((x) => x.t === wall(590))!.extreme).toBe(true);
  });

  it('最小绝对额底线：指数 $20M、个股 $5M，可手动覆盖', () => {
    const s = series(90, { 650: [12 * M, 0] });
    expect(defaultMinUsd('SPX')).toBe(20 * M);
    expect(defaultMinUsd('NVDA')).toBe(5 * M);
    expect(run(s, 'SPX').pts.find((x) => x.t === wall(650))!.extreme).toBe(false);   // 12M < 20M
    expect(run(s, 'NVDA').pts.find((x) => x.t === wall(650))!.extreme).toBe(true);   // 12M ≥ 5M
    expect(run(s, 'SPX', { ...TIDE_DEFAULTS, minM: 10 }).pts.find((x) => x.t === wall(650))!.extreme).toBe(true);
  });

  it('未达分布高极值不触发：持续大张口之后的小幅回落点', () => {
    // 先有一段 80M 张口，随后降到 25M（> 底线，但低于 P85）
    const over: Record<number, [number, number]> = {};
    for (let m = 640; m <= 660; m++) over[m] = [80 * M, 0];
    over[670] = [25 * M, 0];
    expect(run(series(120, over), 'SPY').pts.find((x) => x.t === wall(670))!.extreme).toBe(false);
  });

  it('因果：只用当前及之前的点，追加未来数据不改变已有判定', () => {
    const base = series(90, { 650: [60 * M, -30 * M] });
    const more = series(150, { 650: [60 * M, -30 * M], 700: [400 * M, 0] });
    const a = run(base).pts.map((x) => x.extreme);
    const b = run(more).pts.slice(0, a.length).map((x) => x.extreme);
    expect(b).toEqual(a);
  });
});

describe('computeTideSpread · 标记去重（10 分钟冷却 + 峰值刷新）', () => {
  it('同方向冷却期内再次张口不重复打标；扩大 ≥20% 才再标', () => {
    const r = run(series(120, {
      650: [40 * M, 0],
      655: [44 * M, 0],      // +10% < 20%，且距上次仅 5 分钟 → 抑制
      660: [50 * M, 0],      // 50/40 = +25% ≥ 20% → 允许
    }));
    expect(r.marks.map((m) => m.t)).toEqual([wall(650), wall(660)]);
  });

  it('冷却期结束（≥10 分钟）后同量级张口可再次打标', () => {
    const r = run(series(140, { 650: [40 * M, 0], 662: [41 * M, 0] }));
    expect(r.marks.map((m) => m.t)).toEqual([wall(650), wall(662)]);
  });

  it('同一区间内：首次进入 + 峰值各一枚；峰值只比入口大 <20% 时不重复', () => {
    const grow = run(series(120, { 650: [30 * M, 0], 651: [35 * M, 0], 652: [55 * M, 0], 653: [45 * M, 0] }));
    expect(grow.runs).toHaveLength(1);
    expect(grow.runs[0]).toMatchObject({ from: wall(650), to: wall(653), peakSpread: 55 * M });
    expect(grow.marks.map((m) => [m.kind, m.t])).toEqual([['enter', wall(650)], ['peak', wall(652)]]);
    const flat = run(series(120, { 650: [30 * M, 0], 651: [32 * M, 0], 652: [34 * M, 0] }));
    expect(flat.marks.map((m) => m.kind)).toEqual(['enter']);
  });

  it('多空方向互不冷却', () => {
    const r = run(series(120, { 650: [40 * M, 0], 652: [0, 60 * M] }));
    expect(r.marks.map((m) => m.dir)).toEqual(['bull', 'bear']);
  });
});

describe('alignToBars · 多周期对齐', () => {
  const t0 = Date.UTC(2026, 11, 15, 14, 30);   // 任意分钟起点（ms）
  const times = Array.from({ length: 20 }, (_, i) => t0 + i * 60_000);
  const vals = times.map((_, i) => i * 10);
  it('1m：逐分钟一一对应', () => {
    expect(alignToBars(times, vals, times.slice(0, 3), 60_000)).toEqual([0, 10, 20]);
  });
  it('5m：每根 K 线取其最后一分钟（收盘前最新）的值', () => {
    const bars = [t0, t0 + 5 * 60_000, t0 + 10 * 60_000];
    expect(alignToBars(times, vals, bars, 5 * 60_000)).toEqual([40, 90, 140]);
  });
  it('K 线早于首个采样点 → null，不编造', () => {
    expect(alignToBars(times, vals, [t0 - 120 * 60_000], 60_000)).toEqual([null]);
  });
  it('晚于最后采样点 → 沿用最后值（实时尾部）', () => {
    expect(alignToBars(times, vals, [t0 + 30 * 60_000], 60_000)).toEqual([190]);
  });
});

describe('设置与格式', () => {
  it('sanitize 收敛非法值', () => {
    const o = sanitizeTideOpts({ mode: 'bogus', pct: 5000, sigma: -3, minM: 'x', bands: 'y' } as never);
    expect(o).toMatchObject({ mode: 'pctSigma', pct: 99.9, sigma: 0, bands: true });
    expect(o.minM).toBe(0);
    expect(sanitizeTideOpts(null)).toEqual(TIDE_DEFAULTS);
  });
  it('金额格式', () => {
    expect(fmtTideM(12_340_000)).toBe('+$12.3M');
    expect(fmtTideM(-1_250_000_000)).toBe('-$1.25B');
  });
});
