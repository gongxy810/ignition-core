import { describe, expect, it } from 'vitest';
import { aggregateCoarse } from '../chart/ignitionProvider';
import { displayBarsFor } from '../chart/marketData';
import { TF_BUTTONS } from '../panel/chartControl';
import { VELA_TIMEFRAMES } from '../chart/marketStore';
import type { CandleBar } from '../chart/types';

const D15 = Date.UTC(2026, 11, 15) / 1000;        // 周二
const D16 = Date.UTC(2026, 11, 16) / 1000;
const bar = (day: number, minute: number, o = 100, h = 101, l = 99, c = 100, v: number | null = 10): CandleBar =>
  ({ time: day + minute * 60, open: o, high: h, low: l, close: c, volume: v, ohlc_valid: true, _startChartTs: day + minute * 60, _endChartTs: day + minute * 60 + 60 });
const run = (day: number, from: number, to: number, f: (m: number) => Partial<CandleBar> = () => ({})) =>
  Array.from({ length: to - from }, (_, i) => ({ ...bar(day, from + i), ...f(from + i) }));
const hm = (sec: number) => { const m = Math.floor((sec % 86400) / 60); return `${String(Math.floor(m / 60)).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`; };
const spans = (bs: CandleBar[]) => bs.map((b) => `${hm(b._startChartTs!)}-${hm(b._endChartTs!)}`);

describe('周期按钮', () => {
  it('顶栏周期 = 1m 2m 3m 5m 15m 30m 1h 4h day，且全部是图表支持的周期', () => {
    expect(TF_BUTTONS.map((b) => b.label)).toEqual(['1m', '2m', '3m', '5m', '15m', '30m', '1h', '4h', 'day']);
    expect(TF_BUTTONS.map((b) => b.tf)).toEqual(['1', '2', '3', '5', '15', '30', '60', '240', '1D']);
    for (const b of TF_BUTTONS) expect(VELA_TIMEFRAMES).toContain(b.tf);
  });
});

describe('1 分钟 → 粗周期（美东，按时段分段）', () => {
  const all = [...run(D15, 240, 1200)];            // 04:00–20:00 整日
  it('15m / 30m 以段首为锚，不跨 09:30 与 16:00', () => {
    const m15 = aggregateCoarse(all, '15');
    expect(spans(m15)).toContain('09:15-09:30');
    expect(spans(m15)).toContain('09:30-09:45');
    expect(spans(m15)).toContain('15:45-16:00');
    expect(spans(m15)).toContain('16:00-16:15');
    const m30 = aggregateCoarse(all, '30');
    expect(spans(m30).slice(0, 2)).toEqual(['04:00-04:30', '04:30-05:00']);
    expect(spans(m30)).toContain('09:00-09:30');
    expect(spans(m30)).toContain('15:30-16:00');
    for (const b of [...m15, ...m30]) expect(b._endChartTs! > b._startChartTs!).toBe(true);
  });
  it('1h：常规时段 09:30 起每小时，最后一根 15:30–16:00；盘前 04:00 起', () => {
    const h = spans(aggregateCoarse(all, '60'));
    expect(h.slice(0, 2)).toEqual(['04:00-05:00', '05:00-06:00']);
    expect(h).toContain('09:00-09:30');
    expect(h.slice(h.indexOf('09:30-10:30'), h.indexOf('09:30-10:30') + 7)).toEqual(['09:30-10:30', '10:30-11:30', '11:30-12:30', '12:30-13:30', '13:30-14:30', '14:30-15:30', '15:30-16:00']);
    expect(h[h.length - 1]).toBe('19:00-20:00');
  });
  it('4h：RTH = 09:30–13:30 / 13:30–16:00；盘前 04:00–08:00 / 08:00–09:30；盘后 16:00–20:00', () => {
    const s = spans(aggregateCoarse(all, '240'));
    expect(s).toEqual(['04:00-08:00', '08:00-09:30', '09:30-13:30', '13:30-16:00', '16:00-20:00']);
  });
  it('OHLCV 聚合正确（开=首根开、收=末根收、高低极值、量求和、全空量保持 null）', () => {
    const xs = [bar(D15, 570, 10, 12, 9, 11, 5), bar(D15, 571, 11, 15, 10, 14, 7), bar(D15, 572, 14, 14, 8, 9, 3)];
    const [b] = aggregateCoarse(xs, '3');
    expect([b.open, b.high, b.low, b.close, b.volume]).toEqual([10, 15, 8, 9, 15]);
    const [n] = aggregateCoarse(xs.map((x) => ({ ...x, volume: null })), '3');
    expect(n.volume).toBeNull();
    expect(aggregateCoarse([{ ...xs[0], ohlc_valid: false }], '3')).toEqual([]);
  });
  it('日线：只取常规时段，按美东交易日归并；盘前盘后不进入 OHLC', () => {
    const day = (d: number, base: number) => [
      ...run(d, 240, 570, () => ({ high: base + 50, low: base - 50 })),                // 盘前极端值
      ...run(d, 570, 960, (m) => ({ open: base + (m === 570 ? 1 : 0), high: base + 5, low: base - 5, close: base + (m === 959 ? 3 : 0), volume: 1 })),
      ...run(d, 960, 1200, () => ({ high: base + 80, low: base - 80 })),               // 盘后极端值
    ];
    const bars = [...day(D15, 100), ...day(D16, 200)];
    const d1 = aggregateCoarse(bars, '1D');
    expect(d1).toHaveLength(2);
    expect(d1.map((b) => [b.open, b.high, b.low, b.close, b.volume])).toEqual([[101, 105, 95, 103, 390], [201, 205, 195, 203, 390]]);
    expect(d1[0]._startChartTs).toBe(D15);
    expect(displayBarsFor(bars, '1D', 'extended').map((b) => b.high)).toEqual([105, 205]);
    expect(displayBarsFor(bars, '1D', 'regular').map((b) => b.high)).toEqual([105, 205]);
  });
  it('只有盘前数据的日子没有日线；周线按周一归并', () => {
    expect(aggregateCoarse(run(D16, 240, 400), '1D')).toEqual([]);
    const wk = aggregateCoarse([...run(D15, 570, 580), ...run(D16, 570, 580)], '1W');
    expect(wk).toHaveLength(1);
    expect(hm(wk[0]._startChartTs!)).toBe('00:00');
    expect(new Date(wk[0]._startChartTs! * 1000).getUTCDay()).toBe(1);
  });
  it('各周期都不会生出时间倒退或重叠的桶', () => {
    const bars = [...run(D15, 240, 1200), ...run(D16, 240, 1200)];
    for (const tf of ['2', '3', '5', '15', '30', '60', '240', '1D', '1W']) {
      const o = aggregateCoarse(bars, tf);
      for (let i = 1; i < o.length; i++) expect(o[i]._startChartTs! >= o[i - 1]._endChartTs!).toBe(true);
    }
  });
});
