import { beforeEach, describe, expect, it } from 'vitest';
import { normalizeApiBar, TickerSeries, upsertBars } from '../chart/marketData';
import { hasVolume, setTickerMeta, toVelaBars } from '../chart/ignitionProvider';
import { volumeAction } from '../chart/volumeSync';
import { formatVolume, volumeMa, volumePoints } from '../indicators/volume';
import type { ApiBar, TickerInfo } from '../chart/types';

const bar = (time: number, volume: number | null, o = 100, c = 101): ApiBar =>
  ({ time, open: o, high: Math.max(o, c) + 1, low: Math.min(o, c) - 1, close: c, volume });

const meta = (ticker: string, has_volume: boolean): TickerInfo =>
  ({ ticker, moomoo_code: null, has_volume, live: true, capabilities: {} });

beforeEach(() => setTickerMeta([meta('SPY', true), meta('QQQ', true), meta('SPX', false)]));

describe('normalizeApiBar', () => {
  it('keeps a finite volume for volume tickers', () => {
    expect(normalizeApiBar(bar(60_000, 1234), true)?.volume).toBe(1234);
  });
  it('null volume stays null, never 0', () => {
    expect(normalizeApiBar(bar(60_000, null), true)?.volume).toBeNull();
  });
  it('NaN / non-number volume becomes null', () => {
    expect(normalizeApiBar({ ...bar(60_000, 1), volume: NaN }, true)?.volume).toBeNull();
    expect(normalizeApiBar({ ...bar(60_000, 1), volume: '5' as unknown as number }, true)?.volume).toBeNull();
  });
  it('has_volume=false drops even a numeric volume (SPX)', () => {
    expect(normalizeApiBar(bar(60_000, 999), false)?.volume).toBeNull();
  });
  it('labels bar at open time (label − 60)', () => {
    const n = normalizeApiBar(bar(60_000, 1), true)!;
    expect(n.time).toBe(59_940);
    expect(n._endChartTs).toBe(60_000);
  });
  it('rejects bars with invalid OHLC', () => {
    expect(normalizeApiBar({ ...bar(60_000, 1), close: NaN }, true)).toBeNull();
  });
});

describe('toVelaBars', () => {
  it('omits volume key when null (Vela must not see 0)', () => {
    const [a, b] = toVelaBars([normalizeApiBar(bar(60_000, null), true)!, normalizeApiBar(bar(60_060, 500), true)!]);
    expect('volume' in a).toBe(false);
    expect(b.volume).toBe(500);
  });
});

describe('volumePoints / volumeMa / formatVolume', () => {
  const bars = toVelaBars([
    normalizeApiBar(bar(60_000, 100, 100, 101), true)!,
    normalizeApiBar(bar(60_060, null), true)!,
    normalizeApiBar(bar(60_120, 300, 102, 99), true)!,
  ]);
  it('null volume → value null (gap), never 0', () => {
    const pts = volumePoints(bars, true);
    expect(pts.map((p) => p.value)).toEqual([100, null, 300]);
    expect(pts[0].color).not.toBe(pts[2].color); // up vs down colour
  });
  it('hasVol=false → no points at all', () => {
    expect(volumePoints(bars, false)).toEqual([]);
  });
  it('MA ignores nulls and is null on null bars', () => {
    expect(volumeMa(volumePoints(bars, true), 3).map((p) => p.value)).toEqual([100, null, 200]);
  });
  it('formatVolume shows — for missing, never 0.00', () => {
    expect(formatVolume(null)).toBe('—');
    expect(formatVolume(undefined)).toBe('—');
    expect(formatVolume(NaN)).toBe('—');
    expect(formatVolume(0)).toBe('0');
    expect(formatVolume(1_500_000)).toBe('1.50M');
  });
});

describe('has_volume switching', () => {
  it('hasVolume follows /api/tickers meta (and provider prefixes)', () => {
    expect(hasVolume('SPY')).toBe(true);
    expect(hasVolume('ignition:QQQ')).toBe(true);
    expect(hasVolume('SPX')).toBe(false);
    setTickerMeta([meta('SPY', false)]);
    expect(hasVolume('SPY')).toBe(false);
  });
  it('SPY → SPX → SPY removes then restores the Volume pane', () => {
    let present = 1, auto = false;
    const step = (t: string) => {
      const a = volumeAction(hasVolume(t), present, auto);
      if (a === 'remove') { present = 0; auto = true; }
      if (a === 'add') { present = 1; auto = false; }
      return a;
    };
    expect(step('SPY')).toBe('none');
    expect(step('SPX')).toBe('remove');
    expect(present).toBe(0);
    expect(step('SPX')).toBe('none');
    expect(step('QQQ')).toBe('add');
    expect(present).toBe(1);
  });
  it('user-removed Volume is not re-added automatically', () => {
    expect(volumeAction(true, 0, false)).toBe('none');
  });
  it('TickerSeries for SPX never stores numeric volume from live bars', () => {
    const s = new TickerSeries('SPX', false);
    s.applyLive(bar(60_000, 42));
    expect(s.bars[0].volume).toBeNull();
  });
  it('upsertBars replaces same minute, keeps order', () => {
    const a = normalizeApiBar(bar(60_000, 1), true)!;
    const b = normalizeApiBar(bar(60_060, 2), true)!;
    const b2 = { ...b, volume: null };
    expect(upsertBars([a, b], [b2]).map((x) => x.volume)).toEqual([1, null]);
  });
  it('断线重连 resync：补上漏收 / 后端已补齐的分钟，不覆盖已有实时值', async () => {
    const s = new TickerSeries('SPX', false);
    s.applyLive(bar(60_000, null as never));
    s.applyLive(bar(60_240, null as never));
    const live = s.bars[1];
    const orig = globalThis.fetch;
    globalThis.fetch = (async (u: string) => ({
      ok: true,
      json: async () => (String(u).includes('/days') ? { ticker: 'SPX', days: ['2026-12-11'] }
        : { bars: [60_000, 60_060, 60_120, 60_180, 60_240].map((t) => ({ ...bar(t, null as never), close: 1 })) }),
    })) as never;
    expect(await s.resync()).toBe(3);
    globalThis.fetch = orig;
    expect(s.bars.map((b) => b.time - s.bars[0].time)).toEqual([0, 60, 120, 180, 240]);  // 连续 5 分钟，无缺口
    expect(s.bars[4]).toBe(live);  // 实时那根不被历史覆盖
  });
});
