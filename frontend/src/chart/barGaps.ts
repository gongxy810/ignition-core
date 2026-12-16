/**
 * K 线缺口与按时间对齐（stabilize-1207 §3）。纯函数，只管「哪个时刻落在哪根 K 线上」和「哪里缺 K 线」，不涉及任何指标公式。
 *
 * Vela 按 K 线序号排版：缺了的分钟不留空，缺口两边的 K 线会挨在一起。所以在同一美东交易日 09:30–16:00 之内，
 * 相邻两根 K 线之间缺的周期补一根「缺口占位」（OHLC 全为 NaN，Vela 不画），图上就留出真实的时间宽度；
 * 叠加层再把这些占位画成灰色竖条，并且线不跨过它们。
 */

export interface TimeBar { time: number; close: number }

/** 缺口占位 K 线：收盘价不是有限数。 */
export const isGapBar = (b: { close: number } | undefined): boolean => !!b && !Number.isFinite(b.close);

/** 缺口占位（Vela 的 OHLCV，time 为开盘时刻 epoch 毫秒）。 */
export const gapBar = (time: number) => ({ time, open: NaN, high: NaN, low: NaN, close: NaN });

/**
 * 同一美东日 09:30–16:00 内，上一根 K 线结束（prevEndWall）到下一根开始（nextStartWall）之间缺的周期开盘时刻（美东墙钟秒）。
 * 跨日、周期非正或不在常规时段内的部分不补。
 */
export function missingSlots(prevEndWall: number, nextStartWall: number, stepSec: number): number[] {
  if (!(stepSec > 0) || nextStartWall <= prevEndWall) return [];
  const day = Math.floor(prevEndWall / 86400);
  if (Math.floor((nextStartWall - 1) / 86400) !== day) return [];
  const open = day * 86400 + 9 * 3600 + 30 * 60, close = day * 86400 + 16 * 3600;
  const out: number[] = [];
  for (let s = prevEndWall; s + stepSec <= nextStartWall; s += stepSec) if (s >= open && s < close) out.push(s);
  return out;
}

/** 一根 K 线的周期（毫秒）：相邻 K 线开盘时刻之差的最小正值（缺口占位也算，所以缺口不会把它放大）。 */
export function stepMsOf(bars: ReadonlyArray<{ time: number }>): number {
  let s = Infinity;
  for (let i = 1; i < bars.length; i++) { const d = bars[i].time - bars[i - 1].time; if (d > 0 && d < s) s = d; }
  return Number.isFinite(s) ? s : 60_000;
}

/**
 * 按时间把分钟归到 K 线：第 i 根 K 线收 [time, min(time + 周期, 下一根 time)) 内的分钟（minuteMs 升序，epoch 毫秒）。
 * 缺口占位和没有分钟的 K 线为 null；落在任何 K 线之外的分钟不归到任何 K 线（不画）。
 */
export function bucketize(bars: ReadonlyArray<TimeBar>, minuteMs: ReadonlyArray<number>): Array<{ from: number; to: number } | null> {
  const step = stepMsOf(bars);
  const out: Array<{ from: number; to: number } | null> = new Array(bars.length).fill(null);
  let j = 0;
  for (let i = 0; i < bars.length; i++) {
    if (isGapBar(bars[i])) continue;
    const a = bars[i].time, b = Math.min(a + step, i + 1 < bars.length ? bars[i + 1].time : Infinity);
    while (j < minuteMs.length && minuteMs[j] < a) j++;
    let k = j;
    while (k < minuteMs.length && minuteMs[k] < b) k++;
    if (k > j) out[i] = { from: j, to: k - 1 };
    j = k;
  }
  return out;
}

/** 某个时刻（epoch 毫秒）所在的 K 线序号；落在缺口占位上或不在任何 K 线的周期内时为 -1。 */
export function barIndexAt(bars: ReadonlyArray<TimeBar>, ms: number, step = stepMsOf(bars)): number {
  let lo = 0, hi = bars.length - 1, ans = -1;
  while (lo <= hi) { const mid = (lo + hi) >> 1; if (bars[mid].time <= ms) { ans = mid; lo = mid + 1; } else hi = mid - 1; }
  if (ans < 0 || isGapBar(bars[ans]) || ms >= bars[ans].time + step) return -1;
  return ans;
}

/** 连续缺口占位的区间（K 线序号，含两端），限定在 [from, to] 内。 */
export function gapRuns(bars: ReadonlyArray<TimeBar>, from = 0, to = bars.length - 1): Array<{ i0: number; i1: number }> {
  const out: Array<{ i0: number; i1: number }> = [];
  let s = -1;
  for (let i = Math.max(0, from); i <= Math.min(to, bars.length - 1) + 1; i++) {
    const g = i <= Math.min(to, bars.length - 1) && isGapBar(bars[i]);
    if (g && s < 0) s = i;
    if (!g && s >= 0) { out.push({ i0: s, i1: i - 1 }); s = -1; }
  }
  return out;
}

const etFmt = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', hourCycle: 'h23', hour: '2-digit', minute: '2-digit' });
/** epoch 毫秒 → 美东 hh:mm。 */
export const etHmOfMs = (ms: number): string => etFmt.format(new Date(ms));

/** 缺口标注文字「K 线缺失 hh:mm–hh:mm」：真实时间区间，从第一根占位的开盘到最后一根占位的收盘（与图表时间轴同一口径）。 */
export function gapLabel(bars: ReadonlyArray<TimeBar>, run: { i0: number; i1: number }, step = stepMsOf(bars)): string {
  return `K 线缺失 ${etHmOfMs(bars[run.i0].time)}–${etHmOfMs(bars[run.i1].time + step)}`;
}

/**
 * 分钟序列（/api/ws 的 minutes、signals、背离线）的 t 是收盘标注：t = 09:31 的那一行是 09:30:00–09:30:59
 * （backend/spx_index.py apply_index_tick 取「分钟取整 + 1 分钟」；OpenD 分钟线同样是收盘时间）。
 * 图上 K 线按开盘时刻排（utils/displayBars.ts 的 shift = 60）。按时间对齐时先减去这 60 秒。
 */
export const MINUTE_LABEL_SHIFT_SEC = 60;
export const minuteOpenWall = (t: number): number => t - MINUTE_LABEL_SHIFT_SEC;

/**
 * 把一组按 K 线排好的点切成「K 线序号连续、值都有定义」的段：线只在段内连，不跨缺口、不跨缺失值。
 * bi 为点所在的 K 线序号。
 */
export function contiguousRuns<T extends { bi: number }>(pts: ReadonlyArray<T>, has: (p: T, k: number) => boolean): T[][] {
  const out: T[][] = [];
  let cur: T[] = [];
  pts.forEach((p, k) => {
    const ok = has(p, k);
    if (!ok || (cur.length && p.bi !== cur[cur.length - 1].bi + 1)) { if (cur.length) out.push(cur); cur = []; }
    if (ok) cur.push(p);
  });
  if (cur.length) out.push(cur);
  return out;
}
