import { describe, expect, it } from 'vitest';
import {
  KL_DEFAULTS, LEVEL_DEFS, atrLast, buildKeyLevels, computeSessionLevels, hitZone, hoverLines, klParams, klSchema, layoutLabels, renderKeyLevels, keyLevelsRight, spreadLabelY, KL_EDGE,
  sideOf, zoneWidth, type KlLevel, type KlRect,
} from '../indicators/keyLevels';
import type { CandleBar } from '../chart/types';

const D14 = Date.UTC(2026, 11, 14) / 1000;   // 周一
const D15 = D14 + 86400;
const D16 = D15 + 86400;
const bar = (day: number, minute: number, h: number, l: number, c = (h + l) / 2, o = c): CandleBar =>
  ({ time: day + minute * 60, open: o, high: h, low: l, close: c, volume: 1, ohlc_valid: true });
const span = (day: number, a: number, b: number, f: (m: number) => [number, number, number?]) =>
  Array.from({ length: b - a }, (_, i) => { const [h, l, c] = f(a + i); return bar(day, a + i, h, l, c); });

/** 12/15：盘前 / RTH / 盘后各有极端值；12/16：盘前、开盘区间、盘中。 */
const prior = [
  ...span(D15, 240, 570, () => [999, 1]),                         // 前一日盘前极端值：不应进 PDH/PDL
  ...span(D15, 570, 960, (m) => [m === 700 ? 120 : 110, m === 800 ? 80 : 90, m === 959 ? 101 : 100]),
  ...span(D15, 960, 1200, () => [888, 2]),                        // 前一日盘后极端值
];
const today = (upto: number) => [
  ...span(D16, 240, 570, (m) => [m === 400 ? 108 : 104, m === 300 ? 96 : 100]),
  ...span(D16, 570, Math.min(upto, 960), (m) => [m === 575 ? 107 : m === 600 ? 112 : 105, m === 572 ? 98 : m === 610 ? 94 : 99, 102]),
];

describe('Key Levels · 时段极值', () => {
  it('PDH / PDL / PDC 只取前一交易日 RTH；PMH / PML 只取当日 04:00–09:30', () => {
    const s = computeSessionLevels([...prior, ...today(600)], 15);
    expect([s.pdh?.price, s.pdl?.price, s.pdc?.price]).toEqual([120, 80, 101]);
    expect([s.pmh?.price, s.pml?.price]).toEqual([108, 96]);
    expect(s.day).toBe(D16 / 86400);
  });
  it('前一交易日跳过没有 RTH 的日子（周末 / 休市）', () => {
    const sat = span(D14 + 5 * 86400, 240, 400, () => [500, 1]);          // 只有盘前的日子
    const s = computeSessionLevels([...prior.map((b) => ({ ...b, time: b.time - 86400 })), ...sat, ...today(600).map((b) => ({ ...b, time: b.time + 4 * 86400 }))], 15);
    expect(s.pdh?.price).toBe(120);
  });
  it('ORB 窗口走完才生效：5 / 15 分钟口径各自的 ORH / ORL', () => {
    const at = (last: number, orb: number) => computeSessionLevels([...prior, ...today(last)], orb);
    expect(at(580, 15).orbReady).toBe(false);                             // 最后一根 09:39，15 分钟窗口（到 09:45）未走完
    expect(at(580, 15).orh).toBeUndefined();
    const r15 = at(586, 15);                                              // 最后一根 09:45
    expect(r15.orbReady).toBe(true);
    expect([r15.orh?.price, r15.orl?.price]).toEqual([107, 98]);
    expect(at(574, 5).orbReady).toBe(false);
    const r5 = at(576, 5);
    expect(r5.orbReady).toBe(true);
    expect([r5.orh?.price, r5.orl?.price]).toEqual([105, 98]);   // 09:35 那根（107）在 5 分钟窗口之外
    expect(r5.orh?.startSec).toBe(D16 + 575 * 60);                        // 从窗口结束处起画
  });
  it('HOD / LOD 随盘中新高新低移动，只算 RTH', () => {
    expect([computeSessionLevels([...prior, ...today(590)], 15).hod?.price, computeSessionLevels([...prior, ...today(590)], 15).lod?.price]).toEqual([107, 98]);
    const s = computeSessionLevels([...prior, ...today(620)], 15);
    expect([s.hod?.price, s.lod?.price]).toEqual([112, 94]);              // 盘前 108 / 96 不计入
    expect(s.hod?.startSec).toBe(D16 + 570 * 60);
  });
  it('盘前时段：没有 HOD / LOD / OR，只有 PD* 与滚动的 PM*', () => {
    const s = computeSessionLevels([...prior, ...today(570).slice(0, 100)], 15);
    expect(s.hod).toBeUndefined(); expect(s.orh).toBeUndefined();
    expect(s.pmh?.price).toBeDefined(); expect(s.pdh?.price).toBe(120);
  });
  it('没有数据 / 残缺 K 线不报错', () => {
    expect(computeSessionLevels([], 15)).toEqual({ day: null, orbReady: false });
    expect(computeSessionLevels([{ ...bar(D16, 600, 1, 1), ohlc_valid: false }], 15).day).toBeNull();
  });
});

describe('Key Levels · ATR / 区间 / 角色 / 标签', () => {
  it('ATR = TR 的 RMA；不足周期时用已有均值；半宽 = max(mintick, ATR × zoneATR)', () => {
    const bs = [bar(D16, 570, 11, 9, 10), bar(D16, 571, 12, 10, 11), bar(D16, 572, 13, 11, 12), bar(D16, 573, 16, 12, 15)];
    // TR: 2, 2, 2, 4（第 4 根 max(4, |16-12|, |12-12|)）
    expect(atrLast(bs.slice(0, 3), 3)).toBeCloseTo(2);
    expect(atrLast(bs, 3)).toBeCloseTo((2 * 2 + 4) / 3);                   // RMA：(prev × (n−1) + TR) / n
    expect(atrLast(bs.slice(0, 2), 14)).toBeCloseTo(2);
    expect(atrLast([], 14)).toBeNull();
    expect(zoneWidth(10, 0.2, 0.01)).toBeCloseTo(2);
    expect(zoneWidth(0.01, 0.2, 0.01)).toBe(0.01);                         // 不小于 mintick
    expect(zoneWidth(null, 0.2, 0.01)).toBe(0.01);
  });
  it('side：收盘 > price + width = Support；< price − width = Resistance；其余 Unresolved；HOD / LOD 用默认', () => {
    expect([sideOf(103, 100, 2), sideOf(97, 100, 2), sideOf(101.9, 100, 2), sideOf(102, 100, 2)]).toEqual([1, -1, 0, 0]);
    expect(sideOf(100, 100, 2, -1)).toBe(-1);
    expect(sideOf(100, 100, 2, 1)).toBe(1);
    expect(sideOf(110, 100, 2, -1)).toBe(1);                               // 真正突破时以收盘为准
  });
  it('buildKeyLevels：区间 [p − w, p + w]、HOD 默认 −1、LOD 默认 1、关掉的价位不出现', () => {
    const chart = Array.from({ length: 30 }, (_, i) => bar(D16, 570 + i * 5, 106, 100, 103));
    const p = klParams();
    const r = buildKeyLevels([...prior, ...today(620)], chart, p);
    const ids = r.levels.map((l) => l.id);
    expect(ids).not.toContain('pdc');                                     // 默认关
    expect(ids).toEqual(['pdh', 'pdl', 'pmh', 'pml', 'orh', 'orl', 'hod', 'lod']);
    expect(r.atr).toBeCloseTo(6); expect(r.width).toBeCloseTo(1.2);
    const pdh = r.levels.find((l) => l.id === 'pdh')!;
    expect([pdh.zlo, pdh.zhi]).toEqual([120 - r.width, 120 + r.width]);
    expect(pdh.side).toBe(-1);                                            // 收盘 103 < 120 − w
    expect(r.levels.find((l) => l.id === 'pdl')!.side).toBe(1);           // 80 + w < 103
    expect(r.levels.find((l) => l.id === 'hod')!.side).toBe(-1);          // 112：收盘在 HOD − w 之下
    expect(r.levels.find((l) => l.id === 'lod')!.side).toBe(1);
    const on = klParams({ pdcOn: true, pdhOn: false, orbMinutes: '5' });
    expect(buildKeyLevels([...prior, ...today(620)], chart, on).levels.map((l) => l.id)).toContain('pdc');
    expect(buildKeyLevels([...prior, ...today(620)], chart, on).levels.map((l) => l.id)).not.toContain('pdh');
  });
  it('标签防重叠：从高到低，间距 ≤ width × 0.8 的合并', () => {
    const L = (id: string, price: number) => ({ id, short: id.toUpperCase(), price, color: '#fff' }) as never;
    const out = layoutLabels([L('a', 100), L('b', 100.7), L('c', 98), L('d', 97.5), L('e', 90)], 1);
    expect(out.map((x) => x.text)).toEqual(['B/A', 'C/D', 'E']);
    expect(out[0].price).toBe(100.7);
    expect(layoutLabels([L('a', 100), L('b', 99.1)], 1).map((x) => x.text)).toEqual(['A', 'B']);   // 间距 0.9 > 0.8
    expect(layoutLabels([L('a', 100), L('b', 99.2)], 1).map((x) => x.text)).toEqual(['A/B']);   // 恰为 0.8：合并（≤）
  });
  it('悬停命中：面积最小者优先；文案为 Support / Resistance / Unresolved · zlo → zhi', () => {
    const lv = (side: 1 | 0 | -1): KlLevel => ({ id: 'pdh', name: 'Prior Day High', short: 'PDH', price: 100, startSec: 0, color: '#759CFF', style: 'Solid', zlo: 98.8, zhi: 101.2, side, zoneColor: '#fff' });
    const big: KlRect = { x1: 0, x2: 200, y1: 0, y2: 100, level: lv(1) }, small: KlRect = { x1: 50, x2: 150, y1: 40, y2: 50, level: lv(-1) };
    expect(hitZone([big, small], 60, 45)?.level.side).toBe(-1);
    expect(hitZone([big, small], 10, 10)?.level.side).toBe(1);
    expect(hitZone([big, small], 300, 10)).toBeNull();
    expect(hoverLines(lv(1))[1]).toBe('Support · 98.80 → 101.20');
    expect(hoverLines(lv(-1))[1]).toBe('Resistance · 98.80 → 101.20');
    expect(hoverLines(lv(0))[1]).toBe('Unresolved · 98.80 → 101.20');
  });
});

describe('Key Levels · 默认值与渲染', () => {
  it('9 条价位的默认开关 / 颜色 / 线型与规格一致；ORB 默认 15、zoneATR 0.20、延伸 12、透明度 89', () => {
    expect(LEVEL_DEFS.map((d) => [d.id, d.on, d.color, d.style])).toEqual([
      ['pdh', true, '#759CFF', 'Solid'], ['pdl', true, '#759CFF', 'Solid'], ['pdc', false, '#759CFF', 'Dotted'],
      ['pmh', true, '#B292FF', 'Dashed'], ['pml', true, '#B292FF', 'Dashed'], ['orh', true, '#FFB76A', 'Dashed'], ['orl', true, '#FFB76A', 'Dashed'],
      ['hod', true, '#F47A9A', 'Dotted'], ['lod', true, '#50C7A6', 'Dotted']]);
    const p = klParams();
    expect([p.orbMinutes, p.zoneATR, p.levelExtension, p.zoneTransp, p.atrLen]).toEqual([15, 0.2, 12, 89, 14]);
    expect(p.colors).toEqual({ support: '#27CE91', resistance: '#F16076', unresolved: '#94A3B8' });
    expect(KL_DEFAULTS.mintick).toBe(0.01);
    expect(klParams({ orbMinutes: 7, zoneATR: -3, pdhStyle: 'zig', pdhColor: 'red' }).orbMinutes).toBe(15);
    expect(klParams({ zoneATR: -3 }).zoneATR).toBe(0);
    expect(klParams({ pdhStyle: 'zig', pdhColor: 'red' }).levels.pdh).toEqual({ on: true, color: '#759CFF', style: 'Solid' });
    expect(klSchema().find((r) => r.key === 'orbMinutes')).toMatchObject({ defval: '15', options: ['5', '15'] });
  });
  it('渲染不报错、返回每个 Zone 的矩形；关闭 Zone / 标签仍画线', () => {
    const chart = Array.from({ length: 30 }, (_, i) => bar(D16, 570 + i * 5, 106, 100, 103));
    const params = klParams();
    const result = buildKeyLevels([...prior, ...today(620)], chart, params);
    const calls: string[] = [];
    const g = new Proxy({}, { get: (_t, k: string) => (k === 'measureText' ? () => ({ width: 40 }) : (..._a: unknown[]) => { calls.push(k); }), set: () => true }) as unknown as CanvasRenderingContext2D;
    const t0 = Date.UTC(2026, 11, 16, 13, 30);
    const bars = chart.map((_, i) => ({ time: t0 + i * 300_000, open: 1, high: 1, low: 1, close: 1 }));
    const coords = { width: 800, logicalToX: (i: number) => 20 + i * 20, priceToY: (p: number) => 400 - (p - 80) * 8, dpr: 1 };
    const args = { bars, coords, scale: {}, bounds: { top: 0, height: 400 }, cursor: { x: 100, y: 400 - (112 - 80) * 8 } } as never;
    const rects = renderKeyLevels(g, args, { result, params, tfMs: 300_000 });
    expect(rects.length).toBeGreaterThan(0);
    expect(calls).toContain('fillRect');
    expect(calls).toContain('fillText');
    calls.length = 0;
    const off = klParams({ showZones: false, showLabels: false });
    renderKeyLevels(g, args, { result, params: off, tfMs: 300_000 });
    expect(calls).toContain('stroke');
    expect(renderKeyLevels(g, args, undefined)).toEqual([]);
  });
});

describe('Key Levels · 线与标签放到最右外列', () => {
  it('线右端 = 画布右边界 − 8px', () => { expect(keyLevelsRight(800)).toBe(800 - KL_EDGE); });
  it('相邻标签纵向避让：间距不足 h+gap 时下推，充足时不动，保持输入顺序', () => {
    expect(spreadLabelY([100, 200], 15, 3)).toEqual([100, 200]);
    expect(spreadLabelY([100, 104, 106], 15, 3)).toEqual([100, 118, 136]);
    expect(spreadLabelY([106, 100], 15, 3)).toEqual([118, 100]);                // 输入乱序也按价格位置排
    expect(spreadLabelY([390, 392], 15, 3, 0, 400)).toEqual([382, 400]);         // 触底后整体上推
  });
  it('渲染：线延伸到右边界，标签右对齐贴边并带圆角底衬', () => {
    const chart = Array.from({ length: 30 }, (_, i) => bar(D16, 570 + i * 5, 106, 100, 103));
    const params = klParams();
    const result = buildKeyLevels([...prior, ...today(620)], chart, params);
    const rec: Array<[string, unknown[]]> = [];
    const g = new Proxy({}, { get: (_t, k: string) => (k === 'measureText' ? () => ({ width: 40 }) : (...a: unknown[]) => { rec.push([k, a]); }), set: () => true }) as unknown as CanvasRenderingContext2D;
    const t0 = Date.UTC(2026, 11, 16, 13, 30);
    const bars = chart.map((_, i) => ({ time: t0 + i * 300_000, open: 1, high: 1, low: 1, close: 1 }));
    const coords = { width: 800, logicalToX: (i: number) => 20 + i * 20, priceToY: (p: number) => 400 - (p - 80) * 8, dpr: 1 };
    const rects = renderKeyLevels(g, { bars, coords, scale: {}, bounds: { top: 0, height: 400 }, cursor: null } as never, { result, params, tfMs: 300_000 });
    expect(rects.length).toBeGreaterThan(0);
    for (const r of rects) expect(r.x2).toBe(800 - KL_EDGE);
    const texts = rec.filter(([k]) => k === 'fillText');
    expect(texts.length).toBeGreaterThan(0);
    for (const [, a] of texts) expect(a[1]).toBe(800 - KL_EDGE - 5);             // 右对齐，文字右端 = 边界 − 内边距
    expect(rec.some(([k]) => k === 'roundRect')).toBe(true);                     // 圆角底衬
  });
});
