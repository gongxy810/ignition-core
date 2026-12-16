import { describe, expect, it } from 'vitest';
import {
  DASH, dedupeEvents, flowDeltas, fmtPrice, fmtShares, fmtUsdM, gammaRegime, gexLookupFrom, impliedMove, levelItems,
  sessionPhase, signalBadge,
} from '../panel/format';
import type { EmResp, LevelsResp } from '../panel/types';

const lvOk: LevelsResp = {
  status: 'ok', spot: 703.5,
  labels: {
    CW: { value: 750 }, PW: { value: 700 }, FLIP: { value: 732.83 }, VT: { value: 744.12 }, MAG: { value: 700 },
    SUP: { value: 703 }, RES: { value: 704, fallback: true },
  },
  totals: { gex_usd_1pct: -9.27e9 },
};
const lvNoSource: LevelsResp = {
  status: 'no_source',
  labels: { CW: { value: null }, PW: { value: null }, FLIP: { value: null }, MAG: { value: null }, SUP: { value: null }, RES: { value: null } },
};
const emOk: EmResp = { status: 'ok', spot: 703.5, horizons: { today_close: { em_1sd: 1.2846, rails: { upper_1sd: 704.45, lower_1sd: 701.68 } } } };

describe('formatting never invents numbers', () => {
  it('missing → —', () => {
    for (const f of [fmtPrice, fmtUsdM, fmtShares]) {
      expect(f(null)).toBe(DASH);
      expect(f(undefined)).toBe(DASH);
      expect(f(NaN)).toBe(DASH);
    }
  });
  it('USD in $M / $B like 17.jpg', () => {
    expect(fmtUsdM(-7161.86e6)).toBe('-$7.16B');
    expect(fmtUsdM(-301.25e6)).toBe('-$301.25M');
    expect(fmtUsdM(182.5e6)).toBe('+$182.50M');
    expect(fmtShares(249_000)).toBe('+249k');
  });
});

describe('levelItems', () => {
  it('maps backend labels and EM rails; CL has no source', () => {
    const it = levelItems(lvOk, emOk);
    const v = Object.fromEntries(it.map((x) => [x.key, x.value]));
    expect(v).toMatchObject({ FLIP: 732.83, SPOT: 703.5, CL: null, MAG: 700, CW: 750, PW: 700, SUP: 703, RES: 704, VT: 744.12, 'IM+': 704.45, 'IM-': 701.68 });
    expect(it.find((x) => x.key === 'RES')!.fallback).toBe(true);
  });
  it('no_source → every value null (UI shows —, chart draws nothing)', () => {
    const it = levelItems(lvNoSource, { status: 'no_source' });
    expect(it.every((x) => x.value === null)).toBe(true);
  });
  it('attaches per-strike GEX only where it exists', () => {
    const gex = gexLookupFrom({ strike: [700, 750], gex_usd_1pct: [-301.25e6, null] });
    const it = levelItems(lvOk, emOk, gex);
    expect(it.find((x) => x.key === 'PW')!.gexUsd).toBe(-301.25e6);
    expect(it.find((x) => x.key === 'CW')!.gexUsd).toBeNull();
    expect(it.find((x) => x.key === 'SPOT')!.gexUsd).toBeNull();
  });
  it('SPX dealer-gex nodes feed the lookup', () => {
    expect(gexLookupFrom(null, [{ strike: 7050, net_gex_usd: 1.5e9 }])(7050)).toBe(1.5e9);
  });
  it('impliedMove / gammaRegime', () => {
    expect(impliedMove(emOk)).toBeCloseTo(1.2846);
    expect(impliedMove({ status: 'pending' })).toBeNull();
    expect(gammaRegime(lvOk)).toBe('neg');
    expect(gammaRegime(lvNoSource)).toBeNull();
  });
});

describe('signal badges', () => {
  it('known signals → Chinese short badge, never the raw id', () => {
    const b = signalBadge('BULLISH_0DTE_GAMMA_SQUEEZE');
    expect(b.text).toBe('▲γ挤压');
    expect(b.text).not.toMatch(/[A-Z_]{6,}/);
  });
  it('unknown signal → neutral badge without exposing id', () => {
    const b = signalBadge('SOME_NEW_INTERNAL_SIGNAL', { direction: 'down' });
    expect(b.text).toBe('▼信号');
    expect(JSON.stringify(b)).not.toContain('SOME_NEW_INTERNAL_SIGNAL');
  });
  it('dedupes same signal in the same minute and caps count', () => {
    const e = (ts: number, signal = 'X') => ({ day: 'd', ts, detector: 'x', signal });
    expect(dedupeEvents([e(60), e(60), e(120)]).length).toBe(2);
    expect(dedupeEvents(Array.from({ length: 50 }, (_, i) => e(i * 60)), 10).length).toBe(10);
  });
});

describe('session phase & flow', () => {
  it('phases by ET minute', () => {
    expect(sessionPhase(15 * 60 + 30).label).toBe('15:00-16:00 尾盘Gamma/Charm');
    expect(sessionPhase(10 * 60).tone).toBe('live');
    expect(sessionPhase(23 * 60).label).toBe('休市');
    expect(sessionPhase(11 * 60, true).label).toBe('休市');
  });
  it('flowDeltas turns cumulative HIRO into per-minute deltas', () => {
    expect(flowDeltas([{ time: 60, hiro_usd: 10, hiro_0dte_usd: 1 }, { time: 120, hiro_usd: 4, hiro_0dte_usd: 3 }]))
      .toEqual([{ time: 60, hiro: 10, hiro0: 1 }, { time: 120, hiro: -6, hiro0: 2 }]);
    expect(flowDeltas(null)).toEqual([]);
  });
});

describe('level badge stacking', async () => {
  const { stackTags } = await import('../indicators/overlays');
  it('pushes overlapping badges apart, keeps order, stays inside canvas', () => {
    const out = stackTags([{ y: 100 }, { y: 104 }, { y: 300 }, { y: 103 }], 16, 1000);
    expect(out.map((t) => t.y)).toEqual([100, 116, 132, 300]);
    expect(stackTags([{ y: 990 }, { y: 995 }], 16, 1000).map((t) => t.y)).toEqual([990, 1000]);
  });
});
