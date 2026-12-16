import { describe, expect, it } from 'vitest';
import { replayBanner, signalBadge, spikeIndexes } from '../panel/format';
import { lastRthBarMs } from '../chart/VelaChart';

describe('replay overlays', () => {
  it('banner only when any payload carries replay', () => {
    expect(replayBanner(null, { replay: { day: null } })).toBeNull();
    expect(replayBanner(null, { replay: { day: '2026-12-10' } })).toBe('■ 上交易日最后一帧 2026-12-10 · 首笔实盘到达自动切换');
    expect(replayBanner({ replay: { day: '2026-12-10', mode: 'premarket_standby' } })).toBe('■ 盘前待开盘（上日快照）· 09:30 首笔实盘到达自动切换');
  });
  it('flow badges are Chinese and carry basis in tooltip', () => {
    const b = signalBadge('FLOW_TURN_UP', { basis: '非规格信号' });
    expect(b.text).toBe('▲流向拐头');
    expect(b.title).toContain('非规格信号');
    expect(signalBadge('FLOW_EXTREME_DOWN').tone).toBe('down');
  });
  it('spikeIndexes flags robust outliers, needs samples', () => {
    const v: Array<number | null> = Array.from({ length: 40 }, (_, i) => (i % 2 ? 1 : -1) * (1 + (i % 5)));
    v[20] = 500; v[3] = null;
    expect(spikeIndexes(v)).toEqual([20]);
    expect(spikeIndexes(v.slice(0, 10))).toEqual([]);
  });
  it('lastRthBarMs skips after-hours bars', () => {
    const d = 86400 * 20000;
    const bars = [{ time: d + 15 * 3600 + 60 }, { time: d + 15 * 3600 + 59 * 60 + 60 }, { time: d + 17 * 3600 + 60 }];
    expect(lastRthBarMs(bars, ((b: { time: number }) => b.time) as never)).toBe(d + 15 * 3600 + 59 * 60 + 60);
    expect(lastRthBarMs([{ time: d + 18 * 3600 }], ((b: { time: number }) => b.time) as never)).toBeNull();
  });
});
