import { expect, it } from 'vitest';
import { mergeLiveFlow } from '../panel/panelStore';
import type { FlowResp } from '../panel/types';

it('applies a live HIRO tail with the selected trade scope without changing other lines', () => {
  const bar = (time: number, c: number) => ({ time, o: c, h: c, l: c, c });
  const first = bar(60, 4);
  const base: FlowResp = {
    status: 'ok', published_at: 1, series: [{ time: 60 }, { time: 120 }],
    hiro_view: {
      mode: 'put_call', all_trades: true, next_expiry: true, unit: 'USD',
      series: [first, bar(120, 5)], last_usd: 5, call_usd: null, put_usd: null,
    },
  };
  const msg = {
    published_at: 2, tail: [{ time: 120, hiro_usd: 9 }, { time: 180, hiro_usd: 10 }],
    hiro_tail: {
      'all:next': [bar(120, 7), { ...bar(180, 8), call: bar(180, 11), put: bar(180, -3) }],
      'single:next': [bar(120, 3), bar(180, 5)],
    },
  };
  const live = mergeLiveFlow(base, msg)!;
  expect(live.hiro_view?.series.map(p => p.c)).toEqual([4, 7, 8]);
  expect(live.hiro_view).toMatchObject({ last_usd: 8, call_usd: 11, put_usd: -3 });
  expect(live.hiro_lines?.total_next_expiry.last_usd).toBe(5);
  expect(mergeLiveFlow(live, { ...msg, published_at: 1 })).toBe(live);
  expect(mergeLiveFlow(live, { ...msg, tail: [{ time: 86460 }] })).toBeNull();
});
