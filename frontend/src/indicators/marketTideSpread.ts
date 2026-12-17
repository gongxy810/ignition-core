import { OPEN_MIN } from '../flow/model';

/**
 * Market Tide「红绿线极端张口」检测（纯函数，无 DOM / 无网络）。
 *
 * 输入是对冲流面板 /api/flow/panel 的累计序列：time = 分钟末美东挂钟秒，ncp / npp = 当日累计净权利金（USD）。
 * 每个时间点：net = NCP − NPP，spread = |net|。极端张口 = 同时满足
 *   (a) 当日截至当前（因果、不看未来）的分布高极值：默认 spread ≥ P85 且 ≥ 均值 + 1.2σ（也可切纯分位 / 纯 Z）；
 *   (b) 不低于按标的分档的最小绝对额底线（指数 / ETF 与个股不同）；
 *   (c) 可选：只标记 NCP、NPP 异号的剪刀差。
 * 且开盘预热期（默认 15 分钟）内不触发。方向：net > 0 看多（绿在上），net < 0 看空（红在上）。
 */
export type TideDir = 'bull' | 'bear';
export type TideMode = 'pctSigma' | 'pct' | 'z';

export interface TideOpts {
  mode: TideMode;
  /** 分位门槛（0–100），pctSigma / pct 模式用 */
  pct: number;
  /** σ 倍数，pctSigma（均值 + σ·std）/ z 模式用 */
  sigma: number;
  /** 最小张口金额（$M）；null = 按标的自动分档 */
  minM: number | null;
  /** 只标记 NCP × NPP < 0 的异号剪刀差 */
  oppositeOnly: boolean;
  /** 显示极值区间背景竖带 */
  bands: boolean;
  warmupMin: number;
  /** 同方向冷却（分钟） */
  cooldownMin: number;
  /** 冷却期内再次标记所需的最小扩大比例（0.2 = +20%） */
  regrowth: number;
}

export const TIDE_DEFAULTS: TideOpts = {
  mode: 'pctSigma', pct: 85, sigma: 1.2, minM: null, oppositeOnly: false, bands: true,
  warmupMin: 15, cooldownMin: 10, regrowth: 0.2,
};

const INDEX_LIKE = new Set(['SPX', 'SPY', 'QQQ', 'IWM', 'XSP', 'NDX', 'DIA']);
/** 最小张口底线默认值：指数 / 大 ETF $20M，个股 $5M。 */
export const defaultMinUsd = (ticker: string): number => (INDEX_LIKE.has(ticker.toUpperCase()) ? 20e6 : 5e6);
export const minUsdOf = (o: TideOpts, ticker: string): number => (o.minM !== null && Number.isFinite(o.minM) ? Math.max(0, o.minM) * 1e6 : defaultMinUsd(ticker));

const num = (v: unknown, lo: number, hi: number, d: number): number => (typeof v === 'number' && Number.isFinite(v) ? Math.min(hi, Math.max(lo, v)) : d);
/** 把外部（localStorage / 表单）的任意输入收敛成合法设置。 */
export function sanitizeTideOpts(o: Partial<Record<keyof TideOpts, unknown>> | null | undefined): TideOpts {
  const x = o ?? {};
  const d = TIDE_DEFAULTS;
  return {
    mode: x.mode === 'pct' || x.mode === 'z' ? x.mode : 'pctSigma',
    pct: num(x.pct, 50, 99.9, d.pct),
    sigma: num(x.sigma, 0, 6, d.sigma),
    minM: x.minM === null || x.minM === undefined ? null : num(x.minM, 0, 100_000, 0),
    oppositeOnly: typeof x.oppositeOnly === 'boolean' ? x.oppositeOnly : d.oppositeOnly,
    bands: typeof x.bands === 'boolean' ? x.bands : d.bands,
    warmupMin: num(x.warmupMin, 0, 120, d.warmupMin),
    cooldownMin: num(x.cooldownMin, 0, 120, d.cooldownMin),
    regrowth: num(x.regrowth, 0, 5, d.regrowth),
  };
}

export interface SpreadPoint {
  /** 分钟末美东挂钟秒（与输入一致） */
  t: number; ncp: number; npp: number; net: number; spread: number;
  /** 是否为异号剪刀差 */
  opposite: boolean;
  extreme: boolean;
  dir: TideDir | null;
}
export interface TideRun { dir: TideDir; from: number; to: number; peak: number; peakSpread: number }
export interface TideMark {
  t: number; dir: TideDir; kind: 'enter' | 'peak'; net: number; spread: number; opposite: boolean; text: string;
}
export interface TideSpread { pts: SpreadPoint[]; runs: TideRun[]; marks: TideMark[]; minUsd: number }

/** 「+$12.3M」「-$1.25B」（1 位小数的 M，≥1B 用 B）。 */
export function fmtTideM(v: number): string {
  const s = v < 0 ? '-' : '+';
  const a = Math.abs(v);
  return a >= 1e9 ? `${s}$${(a / 1e9).toFixed(2)}B` : `${s}$${(a / 1e6).toFixed(1)}M`;
}

function quantile(sorted: number[], p: number): number {
  if (sorted.length === 1) return sorted[0];
  const pos = (sorted.length - 1) * p;
  const i = Math.floor(pos);
  return sorted[i] + (sorted[Math.min(i + 1, sorted.length - 1)] - sorted[i]) * (pos - i);
}

function insertSorted(a: number[], v: number): void {
  let lo = 0; let hi = a.length;
  while (lo < hi) { const m = (lo + hi) >> 1; if (a[m] < v) lo = m + 1; else hi = m; }
  a.splice(lo, 0, v);
}

const RUN_GAP_S = 180;   // 两点相隔超过 3 分钟（断流）则区间断开
const MIN_SAMPLES = 5;

export function computeTideSpread(time: number[], ncp: Array<number | null> | null, npp: Array<number | null> | null,
  ticker: string, optsIn: TideOpts = TIDE_DEFAULTS): TideSpread {
  const o = optsIn;
  const minUsd = minUsdOf(o, ticker);
  const out: TideSpread = { pts: [], runs: [], marks: [], minUsd };
  if (!ncp || !npp) return out;
  const sorted: number[] = [];
  let n = 0; let sum = 0; let sum2 = 0;
  let run: TideRun | null = null;
  let prevT = -Infinity;
  for (let i = 0; i < time.length; i++) {
    const a = ncp[i]; const b = npp[i]; const t = time[i];
    if (typeof a !== 'number' || typeof b !== 'number' || !Number.isFinite(a) || !Number.isFinite(b)) continue;
    const net = a - b;
    const spread = Math.abs(net);
    // 因果分布：只含当前及之前的点
    insertSorted(sorted, spread); n++; sum += spread; sum2 += spread * spread;
    const mean = sum / n;
    const sd = Math.sqrt(Math.max(0, sum2 / n - mean * mean));
    const mins = Math.floor((t % 86400) / 60) - OPEN_MIN;   // 分钟末 − 09:30 = 已开盘分钟数
    const opposite = a * b < 0;
    let extreme = false;
    if (mins >= o.warmupMin && n >= MIN_SAMPLES && spread >= minUsd && spread > 0 && (!o.oppositeOnly || opposite)) {
      const passPct = spread >= quantile(sorted, o.pct / 100);
      const passSig = sd > 0 && spread >= mean + o.sigma * sd;
      extreme = o.mode === 'pct' ? passPct : o.mode === 'z' ? passSig : passPct && passSig;
    }
    const dir: TideDir | null = extreme ? (net > 0 ? 'bull' : 'bear') : null;
    const idx = out.pts.length;
    out.pts.push({ t, ncp: a, npp: b, net, spread, opposite, extreme, dir });
    if (dir && run && run.dir === dir && t - prevT <= RUN_GAP_S) {
      run.to = t;
      if (spread > run.peakSpread) { run.peakSpread = spread; run.peak = idx; }
    } else if (dir) {
      run = { dir, from: t, to: t, peak: idx, peakSpread: spread };
      out.runs.push(run);
    } else run = null;
    prevT = t;
  }
  // 标记：区间首次进入 + 区间内张口峰值；同方向冷却，除非较上次标记扩大 ≥ regrowth
  const cand: TideMark[] = [];
  const mk = (p: SpreadPoint, kind: 'enter' | 'peak'): TideMark => ({
    t: p.t, dir: p.dir as TideDir, kind, net: p.net, spread: p.spread, opposite: p.opposite,
    text: `${p.net >= 0 ? '▲' : '▼'} Tide张口 ${fmtTideM(p.net)}${p.opposite ? ' ✂' : ''}`,
  });
  const byT = new Map(out.pts.map((p) => [p.t, p]));
  for (const r of out.runs) {
    const first = byT.get(r.from);
    const peak = out.pts[r.peak];
    if (first) cand.push(mk(first, 'enter'));
    if (peak && peak.t !== r.from) cand.push(mk(peak, 'peak'));
  }
  cand.sort((x, y) => x.t - y.t);
  const last: Partial<Record<TideDir, TideMark>> = {};
  for (const m of cand) {
    const l = last[m.dir];
    if (!l || m.t - l.t >= o.cooldownMin * 60 || m.spread >= l.spread * (1 + o.regrowth)) { out.marks.push(m); last[m.dir] = m; }
  }
  return out;
}

/**
 * 把分钟级序列对齐到任意周期的 K 线：每根 K 线取「开盘时刻 ≤ 该线最后一分钟」的最近一个点（≤ 收盘前最新值）。
 * times / barTimes 为同一时间轴（ms，分钟开盘时刻）；tfMs 为 K 线周期。无数据（早于首点）→ null。
 */
export function alignToBars(times: number[], vals: Array<number | null>, barTimes: number[], tfMs: number): Array<number | null> {
  const res: Array<number | null> = [];
  let j = -1;
  for (const bt of barTimes) {
    const limit = bt + Math.max(60_000, tfMs) - 60_000;
    while (j + 1 < times.length && times[j + 1] <= limit) j++;
    res.push(j >= 0 && times[j] >= bt - 3600_000 * 24 ? vals[j] : null);
  }
  return res;
}
