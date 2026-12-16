import { describe, expect, it } from 'vitest';
import { TickerSeries, displayBarsFor } from '../chart/marketData';
import { noSignalText, signalDay } from '../panel/format';

const b = (t: number, c: number) => ({ time: t, open: c, high: c, low: c, close: c, volume: 1 }) as never;

describe('最近交易日展示', () => {
  it('无事件文案写明日期；数据没到时不误报「无触发」', () => {
    expect(noSignalText(null)).toBe('信号数据加载中…');
    expect(noSignalText({ status: 'closed', detectors: {} })).toBe('信号数据加载中…');
    expect(noSignalText({ status: 'replay', replay: { day: '2026-12-11' } })).toBe('12-11 全天无触发');
    expect(noSignalText({ status: 'closed', terminal: { day: '2026-12-11' } })).toBe('12-11 全天无触发');
    expect(noSignalText({ status: 'ok' })).toBe('今日暂无触发');
    expect(signalDay({ status: 'ok' } as never)).toBeNull();
  });

  it('reloadDay：后端补齐后整日覆盖，缺口消失、半根被定稿替换', async () => {
    const s = new TickerSeries('SPY', true);
    s.applyLive(b(60_000, 1));
    s.applyLive(b(60_240, 1));
    const orig = globalThis.fetch;
    globalThis.fetch = (async () => ({ ok: true, json: async () => ({ bars: [60_000, 60_060, 60_120, 60_180, 60_240].map((t) => b(t, 9)) }) })) as never;
    await s.reloadDay('2026-12-11');
    globalThis.fetch = orig;
    expect(s.bars.map((x) => x.close)).toEqual([9, 9, 9, 9, 9]);
    expect(s.bars.every((x, i) => i === 0 || x.time - s.bars[i - 1].time === 60)).toBe(true);
  });

  it('补齐后 2m / 3m / 5m 由完整 1m 重新聚合', async () => {
    const d0 = Date.UTC(2026, 11, 11) / 1000, m = (hh: number, mm: number) => d0 + hh * 3600 + mm * 60;
    const all = Array.from({ length: 15 }, (_, i) => m(10, 11 + i)); // 10:11–10:25（分钟末）
    const s = new TickerSeries('SPY', true);
    for (const t of all.filter((t) => t < m(10, 16) || t > m(10, 22))) s.applyLive(b(t, 1));
    const vol = (tf: string) => displayBarsFor(s.bars, tf, 'extended').map((x) => x.volume);
    expect(vol('5')).toEqual([5, 3]);
    const orig = globalThis.fetch;
    globalThis.fetch = (async () => ({ ok: true, json: async () => ({ bars: all.map((t) => b(t, 1)) }) })) as never;
    await s.reloadDay('2026-12-11');
    globalThis.fetch = orig;
    expect(vol('5')).toEqual([5, 5, 5]);
    expect(vol('3').reduce((a, x) => a! + x!, 0)).toBe(15);
    expect(vol('2').reduce((a, x) => a! + x!, 0)).toBe(15);
  });
});
