import { describe, expect, it } from 'vitest';

// Liquidity Paradigm 为本地私有文件（.gitignore 忽略）；公开仓库没有它时本测试整体跳过。
// 类型也不能 import 它：干净克隆里文件不存在，tsc 会报 TS2307。
// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Mod = any;
const mods = import.meta.glob<Mod>('../indicators/liquidityParadigm.ts', { eager: true });
const m = Object.values(mods)[0];

const hv = (title = 'Buyside Liquidity') => ({ title, low: '100.00', high: '101.50', tf: '5m', formed: '2026-12-16 10:05', htf: '60m', status: 'Unfilled' });
const R = (x1: number, x2: number, y1: number, y2: number, order: number) => ({ x1, x2, y1, y2, order, hover: hv(`B${order}`) });

describe.skipIf(!m)('Liquidity Paradigm hover', () => {
  it('命中带区内/外', () => {
    const rs = [R(10, 100, 50, 80, 0)];
    expect(m.hitTestBands(rs, 20, 60)?.hover.title).toBe('B0');
    expect(m.hitTestBands(rs, 5, 60)).toBeNull();
    expect(m.hitTestBands(rs, 20, 90)).toBeNull();
  });
  it('重叠取面积更小；面积相同取更晚形成', () => {
    const big = R(0, 200, 0, 200, 5), small = R(10, 50, 10, 30, 1);
    expect(m.hitTestBands([big, small], 20, 20)?.hover.title).toBe('B1');
    const a = R(0, 100, 0, 100, 1), b = R(0, 100, 0, 100, 7);
    expect(m.hitTestBands([a, b], 5, 5)?.hover.title).toBe('B7');
    expect(m.hitTestBands([b, a], 5, 5)?.hover.title).toBe('B7');
  });
  it('y 反向（top/bottom 颠倒）也能命中', () => {
    expect(m.hitTestBands([R(0, 10, 80, 50, 0)], 5, 60)).not.toBeNull();
  });
  it('格式化：区间显示 low – high，HTF 缺失时省略', () => {
    const rows = m.formatLpHover(hv());
    expect(rows.map((r: [string, string]) => r[0])).toEqual(['', 'Price:', 'Timeframe:', 'Formed:', 'HTF:', 'Status:']);
    expect(rows[1][1]).toBe('100.00 – 101.50');
    const no = m.formatLpHover({ ...hv(), htf: undefined });
    expect(no.some((r: [string, string]) => r[0] === 'HTF:')).toBe(false);
    expect(m.formatLpHover({ ...hv(), high: '100.00' })[1][1]).toBe('100.00');
  });
  it('卡片摆放：默认在上方居中；顶部放不下翻下方；左右夹边', () => {
    const c = m.placeHoverCard(300, 200, 100, 80, 800, 600);
    expect(c.above).toBe(true); expect(c.left).toBe(250); expect(c.top).toBe(110);
    expect(m.placeHoverCard(300, 40, 100, 80, 800, 600).above).toBe(false);
    const l = m.placeHoverCard(2, 200, 100, 80, 800, 600);
    expect(l.left).toBe(4); expect(l.arrow).toBe(10);
    const r = m.placeHoverCard(799, 200, 100, 80, 800, 600);
    expect(r.left).toBe(696); expect(r.arrow).toBe(90);
  });
  it('引擎输出的影线带携带悬浮数据', () => {
    const bars = Array.from({ length: 80 }, (_, i) => {
      const c = 100 + Math.sin(i / 3) * 3;
      return { t: 1_800_000_000_000 + i * 300_000, et: 1_800_000_000 + i * 300, o: c - 0.3, h: c + 1.2, l: c - 1.2, c: c + 0.3 };
    });
    const r = m.runLiquidityParadigm(bars, { ...m.LP_DEFAULTS } as never, { tfSec: 300, mintick: 0.01, session: 'regular', lastConfirmed: false } as never);
    const wicks = r.boxes.filter((b: { kind: string }) => b.kind === 'wick');
    expect(wicks.length).toBeGreaterThan(0);
    for (const b of wicks) {
      expect(b.hover?.tf).toBe('5m');
      expect(b.hover?.status).toBe('Unfilled');
      expect(b.hover?.formed).toMatch(/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/);
    }
  });
});
