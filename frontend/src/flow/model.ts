import type { ApiBar } from '../chart/types';

/** 规格 2.3 §4 三层同步面板：类型与纯函数。时间一律为分钟末美东挂钟秒；缺数据为 null。 */
export const OPEN_MIN = 570;  // 09:30
export const CLOSE_MIN = 960; // 16:00
export const COLORS = { total: '#C58AF9', call: '#FA903E', put: '#1A73E8', ncp: '#81C995', npp: '#D93025' } as const;
export type Unit = 'usd' | 'sh';
export type Win = 0 | 5 | 15 | 60;
export const WINDOWS: ReadonlyArray<readonly [Win, string]> = [[0, '日内累计'], [5, '5m'], [15, '15m'], [60, '60m']];

type Col = Array<number | null> | null;
export interface FlowSeries {
  time: number[]; total_usd: Col; call_usd: Col; put_usd: Col; total_sh: Col; call_sh: Col; put_sh: Col; dte0_usd: Col; dte0_sh: Col;
  ncp: Col; npp: Col; net: Col; dw: Col;
}
export type SeriesKey = Exclude<keyof FlowSeries, 'time'>;
export interface Gauge {
  current: number | null; days: number; range_30d: [number, number] | null; range_5d: [number, number] | null;
  pct_30d: number | null; pct_5d: number | null; beyond: boolean | null; status: 'ok' | 'partial' | 'insufficient_sample';
}
export interface FlowPanelResp {
  ticker: string; status: string; detail?: string; day: string | null; members: string[]; missing: string[]; basket: boolean; partial?: boolean;
  replay?: { day?: string } | null; series: FlowSeries | null; gauge: { usd: Gauge; shares: Gauge } | null; degradations?: string[];
}
/** WS 采样点：当前分钟的累计值（后端 FIELDS）。 */
export interface FlowPointMsg { time: number; [k: string]: number | null }

const KEYS: SeriesKey[] = ['total_usd', 'call_usd', 'put_usd', 'total_sh', 'call_sh', 'put_sh', 'dte0_usd', 'dte0_sh', 'ncp', 'npp', 'net', 'dw'];
export const minuteOf = (t: number): number => Math.floor((t % 86400) / 60);

/** 采样点并入累计序列：同一分钟覆盖，新分钟追加；更早的点忽略。 */
export function mergePoint(s: FlowSeries, p: FlowPointMsg, otm: boolean): FlowSeries {
  const n = s.time.length;
  const last = n ? s.time[n - 1] : -Infinity;
  if (p.time < last) return s;
  const sfx = otm ? '_otm' : '';
  const add = (a: number | null | undefined, b: number | null | undefined, k = 1) => (a == null || b == null ? null : a + k * b);
  const ncp = p[`ncp${sfx}`] ?? null; const npp = p[`npp${sfx}`] ?? null;
  const v: Record<SeriesKey, number | null> = {
    call_usd: p.call_usd ?? null, put_usd: p.put_usd ?? null, total_usd: add(p.call_usd, p.put_usd),
    call_sh: p.call_sh ?? null, put_sh: p.put_sh ?? null, total_sh: add(p.call_sh, p.put_sh),
    dte0_usd: p.dte0_usd ?? null, dte0_sh: p.dte0_sh ?? null, ncp, npp, net: add(ncp, npp, -1), dw: p[`dw${sfx}`] ?? null,
  };
  const keep = p.time === last ? n - 1 : n;
  const out = { time: [...s.time.slice(0, keep), p.time] } as FlowSeries;
  for (const k of KEYS) out[k] = s[k] === null && v[k] === null ? null : [...(s[k] ?? new Array<null>(n).fill(null)).slice(0, keep), v[k]];
  return out;
}

/** X_W(t) = X(t) − X(t − W)；窗口起点早于首个采样点时基数为 0（与后端一致）。 */
export function rolling(time: number[], cum: Col, w: Win): Col {
  if (!cum || !w) return cum;
  let j = -1;
  return cum.map((v, i) => {
    while (j + 1 <= i && time[j + 1] <= time[i] - w * 60) j++;
    const base = j >= 0 ? cum[j] : 0;
    return v === null || base === null ? null : v - base;
  });
}

export interface Range { a: number; b: number }
export const FULL: Range = { a: OPEN_MIN, b: CLOSE_MIN };
const MIN_SPAN = 15;
/** 以 at 为中心缩放；始终夹在 09:30–16:00 内。 */
export function zoom(r: Range, at: number, k: number): Range {
  const span = Math.max(MIN_SPAN, Math.min(CLOSE_MIN - OPEN_MIN, (r.b - r.a) * k));
  const a = at - ((at - r.a) / (r.b - r.a)) * span;
  return clampRange({ a, b: a + span });
}
export function clampRange(r: Range): Range {
  const span = r.b - r.a;
  const a = Math.max(OPEN_MIN, Math.min(CLOSE_MIN - span, r.a));
  return { a, b: a + span };
}
export const xOf = (m: number, r: Range, w: number): number => ((m - r.a) / (r.b - r.a)) * w;
export const minuteAt = (x: number, r: Range, w: number): number => Math.round(r.a + (x / w) * (r.b - r.a));
export const hhmm = (m: number): string => `${String(Math.floor(m / 60)).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`;
export function timeTicks(r: Range): number[] {
  const step = [5, 10, 15, 30, 60].find((s) => (r.b - r.a) / s <= 14) ?? 60;
  const out: number[] = [];
  for (let m = Math.ceil(r.a / step) * step; m <= r.b; m += step) out.push(m);
  return out;
}

/** Y 轴范围：含 0（zero = true），四周留 6%。没有数据返回 null。 */
export function extent(cols: Col[], time: number[], r: Range, zero = true): [number, number] | null {
  let lo = Infinity; let hi = -Infinity;
  time.forEach((t, i) => {
    const m = minuteOf(t);
    if (m < r.a || m > r.b) return;
    for (const c of cols) { const v = c?.[i]; if (v != null && Number.isFinite(v)) { lo = Math.min(lo, v); hi = Math.max(hi, v); } }
  });
  if (lo === Infinity) return null;
  if (zero) { lo = Math.min(lo, 0); hi = Math.max(hi, 0); }
  const pad = (hi - lo) * 0.06 || Math.abs(hi) * 0.06 || 1;
  return [lo - pad, hi + pad];
}
export const yOf = (v: number, e: [number, number], h: number): number => h - ((v - e[0]) / (e[1] - e[0])) * h;

export function niceTicks([lo, hi]: [number, number], n = 4): number[] {
  const raw = (hi - lo) / n;
  const p = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((k) => k * p).find((s) => s >= raw) ?? 10 * p;
  const out: number[] = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(Math.abs(v) < step * 1e-6 ? 0 : v);
  return out;
}

/** 断流判定：相邻两个有成交分钟相隔 > GAP_MIN 分钟（盘中活跃标的不会这么久没有任何成交）。 */
export const GAP_MIN = 4;
export interface Gap { a: number; b: number }
/** 两个有数据点之间的无成交区间（分钟，含两端）。time 为分钟末美东挂钟秒。 */
export function findGaps(time: number[], minGap = GAP_MIN): Gap[] {
  const out: Gap[] = [];
  for (let i = 1; i < time.length; i++) {
    const a = minuteOf(time[i - 1]); const b = minuteOf(time[i]);
    if (a >= OPEN_MIN && b <= CLOSE_MIN && b - a > minGap) out.push({ a, b });
  }
  return out;
}

/** 折线路径。断流区间不画实线（避免把「没数据」误读成「净流为 0 的水平线」）；
 *  bridge=true 时只输出跨断流的连接线（画成虚线）。 */
export function linePath(time: number[], col: Col, r: Range, w: number, e: [number, number], h: number, bridge = false): string {
  if (!col) return '';
  let d = ''; let pen = false; let prev: { m: number; v: number } | null = null;
  time.forEach((t, i) => {
    const v = col[i]; const m = minuteOf(t);
    if (v == null || m < OPEN_MIN || m > CLOSE_MIN) { pen = false; prev = null; return; }
    const x = xOf(m, r, w).toFixed(1); const y = yOf(v, e, h).toFixed(1);
    const jump = prev !== null && m - prev.m > GAP_MIN;
    if (bridge) {
      if (jump) d += `M${xOf(prev!.m, r, w).toFixed(1)},${yOf(prev!.v, e, h).toFixed(1)}L${x},${y}`;
    } else {
      d += `${pen && !jump ? 'L' : 'M'}${x},${y}`;
      pen = true;
    }
    prev = { m, v };
  });
  return d;
}

/** 光标所在分钟（null = 最后一个盘中点）的取值下标：取不晚于该分钟的最近一点。 */
export function indexAt(time: number[], minute: number | null): number {
  const lim = minute ?? CLOSE_MIN;
  for (let i = time.length - 1; i >= 0; i--) if (minuteOf(time[i]) <= lim) return i;
  return -1;
}

export function rthBars(bars: ApiBar[]): ApiBar[] {
  return bars.filter((b) => { const m = minuteOf(b.time); return m > OPEN_MIN && m <= CLOSE_MIN; });
}
export function upsertBar(bars: ApiBar[], b: ApiBar): ApiBar[] {
  const i = bars.findIndex((x) => x.time >= b.time);
  if (i < 0) return [...bars, b];
  return bars[i].time === b.time ? [...bars.slice(0, i), b, ...bars.slice(i + 1)] : bars;
}

/** 量表刻度：当日值可能超出历史区间，刻度取两者并集；返回 0–1（0 在底部）。 */
export function gaugeScale(g: Gauge): ((v: number) => number) | null {
  const vs = [...(g.range_30d ?? []), ...(g.current === null ? [] : [g.current])];
  if (!g.range_30d || vs.length < 3) return null;
  const lo = Math.min(...vs); const hi = Math.max(...vs);
  return hi > lo ? (v) => (v - lo) / (hi - lo) : null;
}
export function gaugeNote(g: Gauge): string {
  if (g.status === 'ok') return '30 日区间';
  return g.status === 'partial' ? `历史 ${g.days}/30 日` : `历史不足：${g.days}/30 日，满 5 日后给百分位`;
}

export function fmtVal(v: number | null | undefined, unit: Unit): string {
  if (v == null || !Number.isFinite(v)) return '—';
  const s = v < 0 ? '-' : v > 0 ? '+' : ''; const a = Math.abs(v);
  if (unit === 'usd') return `${s}$${a >= 1e8 ? Math.round(a / 1e6).toLocaleString('en-US') : (a / 1e6).toFixed(a >= 1e7 ? 1 : 2)}M`;
  return a >= 1e6 ? `${s}${(a / 1e6).toFixed(2)}M 股` : a >= 1e3 ? `${s}${(a / 1e3).toFixed(1)}K 股` : `${s}${a.toFixed(0)} 股`;
}
