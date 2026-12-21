import { afterEach, describe, expect, it, vi } from 'vitest';
import { displayBarsFor, TickerSeries } from '../chart/marketData';
import { api } from '../services/api';

const bar = (time: number, close = 1) => ({ time, open: 1, high: 2, low: 0, close, volume: 5 });
afterEach(() => { vi.restoreAllMocks(); });

describe('实时 K 线先于历史到达', () => {
  it('rejects non-authoritative tick frames without poisoning ordering and accepts official corrections', () => {
    const s = new TickerSeries('SPY', true);
    const official = { time: 34260, open: 100, high: 101, low: 99, close: 100, volume: 10,
      authoritative: true, msg_type: 'CurKline', event_ms: 100 };
    s.applyLive(official);
    s.applyLive({ ...official, time: 34320, low: 1, msg_type: 'Ticker', authoritative: false, event_ms: 200 });
    s.applyLive({ ...official, low: 1, event_ms: 99 });
    expect(s.bars[0].low).toBe(99);
    s.applyLive({ ...official, low: 90, close: 91, event_ms: 101 });
    expect(s.bars[0].low).toBe(90);
    s.applyLive({ ...official, event_ms: 102 });
    expect(s.bars[0].low).toBe(99);
  });
  it('历史到齐前不通知图表；到齐后一次给全，且同一分钟以实时为准', async () => {
    let give: (v: unknown) => void = () => undefined;
    vi.spyOn(api, 'klineDays').mockResolvedValue(['2026-12-11']);
    vi.spyOn(api, 'klines').mockReturnValue(new Promise((r) => { give = r as never; }) as never);
    const s = new TickerSeries('SPY', true); const seen: number[] = [];
    s.onChange(() => seen.push(s.bars.length));
    const done = s.load();
    s.applyLive(bar(300, 9) as never);
    expect(seen).toEqual([]);
    await new Promise((r) => setTimeout(r));
    give({ bars: [bar(180), bar(240), bar(300)] });
    await done;
    expect(seen).toEqual([3]);
    expect(s.bars[2].close).toBe(9);
    s.applyLive(bar(360) as never);
    expect(seen).toEqual([3, 4]);
  });
});

it('SPX 2m advances on the first tick, ignores duplicates and protects live bars from reload', async () => {
  const s = new TickerSeries('SPX', false);
  const open = 34200;
  s.applyLive(bar(open + 60, 2) as never);
  s.applyLive(bar(open + 60, 2) as never);
  expect(s.version).toBe(1);
  vi.spyOn(api, 'klines').mockResolvedValue({ bars: [bar(open + 60), bar(open + 120)] } as never);
  const reload = s.reloadDay('2026-12-15');
  s.applyLive(bar(open + 120, 3) as never);
  s.applyLive(bar(open + 180, 4) as never);
  await reload;
  const two = displayBarsFor(s.bars, '2', 'regular');
  expect(two.map(b => [b.time, b.close])).toEqual([[open, 3], [open + 120, 4]]);
  expect(s.bars[1].close).toBe(3);
});

it('rejects older minute and older same-minute WS snapshots', () => {
  const s = new TickerSeries('QQQ', true);
  s.applyLive({ ...bar(600, 9), event_ms: 1234 });
  s.applyLive({ ...bar(600, 2), event_ms: 1200 });
  s.applyLive(bar(600));
  s.applyLive(bar(540));
  expect(s.version).toBe(1);
  expect(s.bars.map(b => b.close)).toEqual([9]);
});

it('REST snapshot lagging behind memory never overwrites the recent live bars', async () => {
  const s = new TickerSeries('SPY', true);
  s.applyLive(bar(600, 5));
  s.applyLive(bar(660, 7));
  vi.spyOn(Date, 'now').mockReturnValue(Date.UTC(1970, 0, 1, 5, 0, 700)); // 实时流进行中：time 660 的分钟刚走完
  vi.spyOn(api, 'klines').mockResolvedValue({ bars: [bar(540, 4), bar(600, 1), bar(660, 1)] } as never);
  await s.reloadDay('2026-12-15');
  expect(s.bars.map(b => b.close)).toEqual([4, 5, 7]); // 600/660 保留实时值；更早的 540 在 live 窗口外，属于补缺
});
