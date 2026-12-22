import { describe, expect, it } from 'vitest';
import { GapHealer, firstGap, gapsOf } from '../chart/gapHeal';

const D = 20_000 * 86400; // 某日 00:00（墙钟秒）
const at = (h: number, m: number) => D + h * 3600 + m * 60;
const minutes = (from: number, to: number) => { const o: number[] = []; for (let t = from; t <= to; t += 60) o.push(t); return o; };

describe('gapHeal', () => {
  it('finds an RTH restart gap > 2 min', () => {
    const t = [...minutes(at(9, 31), at(9, 48)), ...minutes(at(10, 16), at(10, 30))];
    expect(firstGap(t)).toEqual([at(9, 48), at(10, 16)]);
  });

  it('ignores 2-minute steps, premarket holes and day boundaries', () => {
    expect(firstGap([at(10, 0), at(10, 2), at(10, 4)])).toBeNull();
    expect(firstGap([at(5, 0), at(8, 0), at(9, 0)])).toBeNull();
    expect(firstGap([at(15, 59), at(16, 0) + 86400])).toBeNull();
    expect(gapsOf([at(9, 0), at(9, 45)])).toEqual([[at(9, 0), at(9, 45)]]); // 跨 09:30 开盘也算
  });

  it('heals each gap at most twice, 60 s apart', () => {
    let now = 0;
    const h = new GapHealer(() => now);
    const t = [at(10, 0), at(10, 30)];
    expect(h.shouldHeal('k', t)).toBe(true);
    expect(h.shouldHeal('k', t)).toBe(false);
    now += 60_000;
    expect(h.shouldHeal('k', t)).toBe(true);
    now += 600_000;
    expect(h.shouldHeal('k', t)).toBe(false);
    expect(h.shouldHeal('other', t)).toBe(true);
  });

  it('moves on to a later gap when the first one is exhausted', () => {
    const h = new GapHealer(() => 0);
    const t = [at(10, 0), ...minutes(at(10, 30), at(11, 0)), at(11, 30)];
    expect(h.shouldHeal('k', t)).toBe(true);  // 10:00 缺口
    expect(h.shouldHeal('k', t)).toBe(true);  // 11:00 缺口
    expect(h.shouldHeal('k', t)).toBe(false);
  });
});
