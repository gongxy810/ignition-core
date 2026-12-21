/**
 * 规格 1.3 时空热力图：接口类型与纯函数（解码、坐标、色盘、K 线聚合、等高线、微标抽样）。无 DOM 依赖。
 * X：0…391 分钟（09:30 = 0；第 m 列占 [m, m + 列宽)）；Y：标的价格，行 r 的中心 = lo + r·step。
 */
export type Lens = 'gamma' | 'delta_pressure' | 'charm';
export type Scope = 'all' | '0dte';
export type StrikeMode = 'discrete_strike' | 'continuous_chain';
export type QModel = 'orderflow' | 'naive';
export const LENSES: ReadonlyArray<readonly [Lens, string, string]> = [
  ['gamma', 'Gamma', '正 = 做市商逆势对冲（减速、钉住），负 = 顺势对冲（加速）'],
  ['delta_pressure', 'Delta Pressure', '价格移到该处时做市商需净买入（蓝）/ 卖出（红）的正股美元'],
  ['charm', 'Charm', '价格不动、时间走 10 分钟带来的被动买入（蓝）/ 卖出（红）美元'],
];
/** 列来源：0 缺失 1 当分钟快照 2 重建 / 沿用最近快照 3 前瞻 */
export const SRC_LABEL = ['无快照', '分钟快照', '重建或沿用（10 分钟内）', '前瞻 · 冻结头寸与曲面', '桥接（缺口沿用 / 插值）'] as const;
export const N_MIN = 391;

export type Candle = [time: number, o: number, h: number, l: number, c: number];
export interface PressureResp {
  ticker: string; status: string; lens: Lens; scope: Scope; mode: StrikeMode; mode_applied: StrikeMode; model: QModel;
  granularity: number; at: string | null; day?: string | null; rebuilding?: boolean; limitation?: string;
  definitions?: Record<string, string>; replay_points?: string[];
  live?: boolean; stale?: boolean; replay?: boolean; as_of?: string; now_idx?: number; last_idx?: number; spot?: number;
  grid?: { lo: number; step: number; n: number; open: number; open_source: string; sigma_atm: number; sigmas: number };
  cols?: number[]; src?: number[]; Z?: string; C?: string; speed?: string; vex_dir?: string;
  strikes?: { strike: number[]; values: number[]; spot: number };
  candles?: Candle[];
  baseline?: { days: number; need: number; used: boolean };
  vol?: { essvi_expiries: number; expiries: number };
  quality?: { archived: number; rebuilt: number; missing: number };
  /** 增量协议：整图带 version / base；since=<version> 命中时返回 delta=true 与变化列（pos = 列位置）。 */
  version?: number; base?: number; delta?: boolean; pos?: number[];
  /** 仅客户端：已解码的帧（整图由 usePressure 解码一次；增量就地改列）。 */
  _f?: HeatFrame;
}
export interface HeatFrame {
  n: number; nc: number; lo: number; step: number; colW: number; cols: number[]; src: number[]; now: number;
  Z: Float32Array; C: Float32Array; speed: Float32Array; vex: Int8Array;
  /** 每列修订号：增量就地改某列时 +1；渲染缓存据此只更新变化的列。 */
  rev: Uint32Array;
}

function bytes(b64: string): ArrayBuffer {
  const s = atob(b64);
  const u = new Uint8Array(s.length);
  for (let i = 0; i < s.length; i++) u[i] = s.charCodeAt(i);
  return u.buffer;
}

/** 状态非 ok / no_0dte，或矩阵尺寸不符 → null（不画，不猜）。 */
export function decode(r: PressureResp | null): HeatFrame | null {
  if (!r || (r.status !== 'ok' && r.status !== 'no_0dte') || !r.grid || !r.cols || !r.src || !r.Z || !r.C || !r.speed || !r.vex_dir) return null;
  const f: HeatFrame = {
    n: r.grid.n, nc: r.cols.length, lo: r.grid.lo, step: r.grid.step, colW: r.granularity, cols: r.cols, src: r.src, now: r.now_idx ?? 0,
    Z: new Float32Array(bytes(r.Z)), C: new Float32Array(bytes(r.C)), speed: new Float32Array(bytes(r.speed)), vex: new Int8Array(bytes(r.vex_dir)),
    rev: new Uint32Array(r.cols.length),
  };
  const size = f.n * f.nc;
  if (!(size > 0 && [f.Z, f.C, f.speed, f.vex].every((a) => a.length === size) && f.src.length === f.nc)) return null;
  return bridgeGaps(f);
}

/** 增量列（base64，形状 n × k 行主序）写回帧的 pos 列。尺寸 / 位置不符 → null（调用方退回整图）。 */
export function patchFrame(f: HeatFrame, d: PressureResp): HeatFrame | null {
  const pos = d.pos ?? [];
  const k = pos.length;
  if (!k) return f;
  if (!d.Z || !d.C || !d.speed || !d.vex_dir || !d.src || d.src.length !== k || pos.some((p) => !Number.isInteger(p) || p < 0 || p >= f.nc)) return null;
  const z = new Float32Array(bytes(d.Z)); const c = new Float32Array(bytes(d.C)); const sp = new Float32Array(bytes(d.speed)); const vx = new Int8Array(bytes(d.vex_dir));
  if (![z, c, sp, vx].every((a) => a.length === f.n * k)) return null;
  pos.forEach((p, j) => {
    for (let r = 0; r < f.n; r++) {
      const i = r * f.nc + p; const q = r * k + j;
      f.Z[i] = z[q]; f.C[i] = c[q]; f.speed[i] = sp[q]; f.vex[i] = vx[q];
    }
    f.src[p] = d.src![j];
    f.rev[p]++;
  });
  return { ...f, now: d.now_idx ?? f.now };
}

/** 把增量响应并进上一份整图响应：标量（spot / as_of / strikes / candles …）取新值，矩阵由 patchFrame 就地改列。 */
export function mergeDelta(prev: PressureResp, d: PressureResp): PressureResp | null {
  if (!prev._f || prev.version === undefined || d.lens !== prev.lens || d.granularity !== prev.granularity || d.scope !== prev.scope
    || d.model !== prev.model || d.mode !== prev.mode || (d.now_idx ?? -1) !== (prev.now_idx ?? -2) || d.base !== prev.base) return null;
  const f = patchFrame(prev._f, d);
  if (!f) return null;
  return {
    ...prev, live: d.live, stale: d.stale, replay: d.replay, as_of: d.as_of, now_idx: d.now_idx, last_idx: d.last_idx, spot: d.spot,
    strikes: d.strikes, candles: d.candles, version: d.version, base: d.base, status: d.status, _f: f,
  };
}

/** 单列的纹理字节（与 encodeTexture 同式），供 texSubImage2D 只更新变化列。 */
export function encodeColumn(f: HeatFrame, c: number): Uint8Array {
  const t = new Uint8Array(f.n * 4);
  for (let r = 0; r < f.n; r++) {
    const v = f.C[r * f.nc + c];
    if (!Number.isFinite(v)) { t[r * 4] = 127; continue; }
    t[r * 4] = Math.round((Math.max(-1, Math.min(1, v)) + 1) * 127);
    t[r * 4 + 3] = 255;
  }
  return t;
}

const BRIDGE_MAX_MIN = 90;
/** 历史列缺口兜底：「当前时刻」之前、整列无数据（src=0）且左侧 ≤ 90 分钟内有有效列 → 沿用左侧列并标 src=4，
 *  图上不再出现斜纹黑柱。右侧前瞻区 / 超长缺口不动。 */
export function bridgeGaps(f: HeatFrame): HeatFrame {
  let last = -1;
  for (let c = 0; c < f.nc; c++) {
    const live = f.cols[c] <= f.now;
    if (!live) break;
    if (f.src[c] !== 0) { last = c; continue; }
    if (last < 0 || (f.cols[c] - f.cols[last]) > BRIDGE_MAX_MIN) continue;
    for (let r = 0; r < f.n; r++) {
      const i = r * f.nc;
      f.Z[i + c] = f.Z[i + last]; f.C[i + c] = f.C[i + last]; f.speed[i + c] = f.speed[i + last]; f.vex[i + c] = 0; // 桥接列不画 Vanna 标记
    }
    f.src[c] = 4;
  }
  return f;
}

// ---------------- 坐标 ----------------
export interface Box { x: number; y: number; w: number; h: number }
/** 价格轴覆盖全部行（含半格边缘）。左栏与热力图用同一个函数，天然对齐。 */
export const priceRange = (f: Pick<HeatFrame, 'lo' | 'step' | 'n'>): [number, number] => [f.lo - f.step / 2, f.lo + (f.n - 0.5) * f.step];

export function autoPriceRange(r: PressureResp, f: HeatFrame): [number, number] {
  const strikes = r.strikes?.strike ?? [];
  const values = r.strikes?.values ?? [];
  const peak = values.reduce((m, v) => Number.isFinite(v) ? Math.max(m, Math.abs(v)) : m, 0);
  const prices = strikes.filter((k, i) => Number.isFinite(k) && peak > 0 && Number.isFinite(values[i]) && Math.abs(values[i]) >= peak * .05);
  for (const [, , high, low] of r.candles ?? []) {
    if (Number.isFinite(high)) prices.push(high);
    if (Number.isFinite(low)) prices.push(low);
  }
  if (Number.isFinite(r.spot)) prices.push(r.spot!);
  if (!prices.length) return priceRange(f);
  const unique = [...new Set(strikes.filter(Number.isFinite))].sort((a, b) => a - b);
  const gaps = unique.slice(1).map((k, i) => k - unique[i]).filter(x => x > 0);
  const spacing = gaps.length ? Math.min(...gaps) : Math.abs(f.step);
  const lo = Math.min(...prices), hi = Math.max(...prices);
  const pad = Math.max((hi - lo) * .1, 2 * spacing, Math.max(Math.abs(lo), 1) * 1e-6);
  return [lo - pad, hi + pad];
}
export const yOf = (p: number, rg: [number, number], b: Pick<Box, 'y' | 'h'>): number => b.y + b.h * (1 - (p - rg[0]) / (rg[1] - rg[0]));
export const priceAt = (y: number, rg: [number, number], b: Pick<Box, 'y' | 'h'>): number => rg[0] + (1 - (y - b.y) / b.h) * (rg[1] - rg[0]);
export const xOf = (min: number, b: Pick<Box, 'x' | 'w'>): number => b.x + (min / N_MIN) * b.w;
export const minuteAt = (x: number, b: Pick<Box, 'x' | 'w'>): number => ((x - b.x) / b.w) * N_MIN;
export const hhmm = (min: number): string => { const m = 570 + Math.floor(min); return `${String(Math.floor(m / 60)).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`; };
/** 美东挂钟秒 → 距 09:30 的分钟数 */
export const sessionMin = (wall: number): number => (wall % 86400) / 60 - 570;
export const dayOf = (wall: number): string => new Date(wall * 1000).toISOString().slice(0, 10);

export function cellAt(f: HeatFrame, min: number, price: number): { r: number; c: number; z: number; v: number; src: number } | null {
  const r = Math.round((price - f.lo) / f.step);
  const c = Math.floor(min / f.colW);
  if (r < 0 || r >= f.n || c < 0 || c >= f.nc) return null;
  return { r, c, z: f.Z[r * f.nc + c], v: f.C[r * f.nc + c], src: f.src[c] };
}

// ---------------- 发散色盘：红 #D93025 ← 黑 → 蓝 #1A73E8 → 青 #12B5CB ----------------
export const NEG: RGB = [217, 48, 37];
export const ZERO: RGB = [0, 0, 0];
export const POS: RGB = [26, 115, 232];
export const POS_HI: RGB = [18, 181, 203];
export const POS_KNEE = 0.6;
type RGB = [number, number, number];
const mix = (a: RGB, b: RGB, t: number): RGB => [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t];
// ---------------- TRACE 色板（SpotGamma TRACE 风格：电光紫 / 黑曜石 / 绯红）----------------
export type Palette = 'trace' | 'classic';
export type CandleStyle = 'mono' | 'color';
/** 自零值向外的色标：u = |v|^γ 落在这些位置（γ = 1.85 时对应 |v| ≈ 0 / 0.25 / 0.55 / 0.70 / 1）。正 = 紫，负 = 绯红。
 *  |v| < 0.25 近乎底色；0.25–0.55 极暗紫 / 暗酒红（#1A0E2E / #260B18）；> 0.70 才亮起，
 *  终点 = 底色向 #7C2AE8 / #E11D5A 走 78%（亮度上限 0.78，底色不受影响）。 */
export const TRACE_BG = '#0B0C10';
export const TRACE_PEAK = 0.78;
export const TRACE_GAMMA = 1.85;
export const TRACE_STOPS = [0, 0.08, 0.33, 0.52, 1] as const;
const BG: RGB = [11, 12, 16];
const peak = (c: RGB): RGB => mix(BG, c, TRACE_PEAK).map(Math.round) as RGB;
export const TRACE_POS: readonly RGB[] = [BG, [13, 12, 20], [26, 14, 46], [38, 18, 70], peak([124, 42, 232])];
export const TRACE_NEG: readonly RGB[] = [BG, [15, 12, 17], [38, 11, 24], [58, 13, 32], peak([225, 29, 90])];
function ramp(stops: readonly RGB[], u: number): RGB {
  const x = Math.max(0, Math.min(1, u));
  let k = 0;
  while (k < TRACE_STOPS.length - 2 && x > TRACE_STOPS[k + 1]) k++;
  const t = (x - TRACE_STOPS[k]) / (TRACE_STOPS[k + 1] - TRACE_STOPS[k]);
  return mix(stops[k], stops[k + 1], t);
}
/** 与着色器同式（TRACE）。 */
export function divergingTrace(v: number): RGB {
  const c = Math.max(-1, Math.min(1, v));
  return ramp(c < 0 ? TRACE_NEG : TRACE_POS, Math.pow(Math.abs(c), TRACE_GAMMA)).map(Math.round) as RGB;
}
export const paletteColor = (v: number, p: Palette): RGB => (p === 'trace' ? divergingTrace(v) : diverging(v));
/** 与着色器同式（无 WebGL 时的 2D 回退与色标条用）。 */
export function diverging(v: number): RGB {
  const c = Math.max(-1, Math.min(1, v));
  const m = c < 0 ? mix(ZERO, NEG, -c) : c < POS_KNEE ? mix(ZERO, POS, c / POS_KNEE) : mix(POS, POS_HI, (c - POS_KNEE) / (1 - POS_KNEE));
  return m.map(Math.round) as RGB;
}

/** C ∈ [−1, 1] → 纹理字节：R = 量化值（127.5 = 0），A = 该格是否有数据。 */
export function encodeTexture(f: HeatFrame): Uint8Array {
  const t = new Uint8Array(f.n * f.nc * 4);
  for (let i = 0; i < f.C.length; i++) {
    const v = f.C[i];
    if (!Number.isFinite(v)) { t[i * 4] = 127; continue; }      // 缺失格：值取 0（线性插值时不向邻格渗红），A = 0 标记无数据
    t[i * 4] = Math.round((Math.max(-1, Math.min(1, v)) + 1) * 127);   // 0 恰为 127，不偏色
    t[i * 4 + 3] = 255;
  }
  return t;
}

// ---------------- 蜡烛 ----------------
/** 1m（分钟末标注）→ n 分钟；返回 [起始分钟, 结束分钟, o, h, l, c]。 */
export function aggregate(c: Candle[], n: 1 | 5): Array<[number, number, number, number, number, number]> {
  const out: Array<[number, number, number, number, number, number]> = [];
  for (const [t, o, h, l, cl] of c) {
    const end = Math.round(sessionMin(t));
    const a = Math.floor((end - 1) / n) * n;
    const last = out[out.length - 1];
    if (last && last[0] === a) { last[3] = Math.max(last[3], h); last[4] = Math.min(last[4], l); last[5] = cl; } else out.push([a, a + n, o, h, l, cl]);
  }
  return out;
}

// ---------------- 等高线（marching squares）----------------
export type Seg = [x1: number, y1: number, x2: number, y2: number];
/** 把 Speed 按列峰值归一，得到各时刻可比的梯度强度；整列为 0 / 缺失 → NaN。 */
export function columnScaled(a: Float32Array, n: number, nc: number): Float32Array {
  const out = new Float32Array(a.length).fill(NaN);
  for (let c = 0; c < nc; c++) {
    let m = 0;
    for (let r = 0; r < n; r++) { const v = Math.abs(a[r * nc + c]); if (Number.isFinite(v) && v > m) m = v; }
    if (m > 0) for (let r = 0; r < n; r++) out[r * nc + c] = a[r * nc + c] / m;
  }
  return out;
}
/** 坐标单位：x = 列号，y = 行号。任一角缺失的格子跳过。 */
export function contour(a: Float32Array, n: number, nc: number, level: number, c0 = 0, c1 = nc - 2): Seg[] {
  const out: Seg[] = [];
  for (let r = 0; r < n - 1; r++) for (let c = Math.max(0, c0); c <= Math.min(c1, nc - 2); c++) {
    const v = [a[r * nc + c], a[r * nc + c + 1], a[(r + 1) * nc + c + 1], a[(r + 1) * nc + c]];
    if (!v.every(Number.isFinite)) continue;
    const P: Array<[number, number]> = [[c, r], [c + 1, r], [c + 1, r + 1], [c, r + 1]];
    const hit: Array<[number, number]> = [];
    for (let e = 0; e < 4; e++) {
      const p = v[e]; const q = v[(e + 1) % 4];
      if ((p >= level) === (q >= level)) continue;
      const t = (level - p) / (q - p); const A = P[e]; const B = P[(e + 1) % 4];
      hit.push([A[0] + (B[0] - A[0]) * t, A[1] + (B[1] - A[1]) * t]);
    }
    for (let k = 0; k + 1 < hit.length; k += 2) out.push([hit[k][0], hit[k][1], hit[k + 1][0], hit[k + 1][1]]);
  }
  return out;
}

export const CONTOUR_LEVELS: Array<readonly [number, number]> = [[0.35, 0.45], [0.7, 0.9], [-0.35, 0.45], [-0.7, 0.9]];
interface ContourEntry { speed: Float32Array; n: number; nc: number; rev: Uint32Array; scaled: Float32Array; segs: Seg[][][] }
const contourCache = new WeakMap<Float32Array, ContourEntry>();
/** 各档等高线（按格子列分组）。同一份 speed 数组上只按 rev 变化的列增量重算（该列及左邻格子），其余沿用缓存。 */
export function contourSegs(f: HeatFrame): Seg[] [] {
  let e = contourCache.get(f.speed);
  const cell = (en: ContourEntry, li: number, c: number) => contour(en.scaled, f.n, f.nc, CONTOUR_LEVELS[li][0], c, c);
  if (!e || e.n !== f.n || e.nc !== f.nc) {
    const scaled = columnScaled(f.speed, f.n, f.nc);
    e = { speed: f.speed, n: f.n, nc: f.nc, rev: f.rev.slice(), scaled, segs: CONTOUR_LEVELS.map(() => Array.from({ length: Math.max(0, f.nc - 1) }, () => [] as Seg[])) };
    CONTOUR_LEVELS.forEach((_, li) => { for (let c = 0; c < f.nc - 1; c++) e!.segs[li][c] = cell(e!, li, c); });
    contourCache.set(f.speed, e);
  } else {
    for (let c = 0; c < f.nc; c++) {
      if (e.rev[c] === f.rev[c]) continue;
      e.rev[c] = f.rev[c];
      let m = 0;
      for (let r = 0; r < f.n; r++) { const v = Math.abs(f.speed[r * f.nc + c]); if (Number.isFinite(v) && v > m) m = v; }
      for (let r = 0; r < f.n; r++) e.scaled[r * f.nc + c] = m > 0 ? f.speed[r * f.nc + c] / m : NaN;
      for (let li = 0; li < CONTOUR_LEVELS.length; li++) for (const cc of [c - 1, c]) if (cc >= 0 && cc < f.nc - 1) e.segs[li][cc] = cell(e, li, cc);
    }
  }
  return e.segs.map((perCol) => perCol.flat());
}

/** Vanna 微标抽样：间距不小于 minPx，避免糊成一片。 */
export function vannaMarks(f: HeatFrame, pxPerCol: number, pxPerRow: number, minPx = 16): Array<[c: number, r: number, dir: number]> {
  const sc = Math.max(1, Math.ceil(minPx / Math.max(pxPerCol, 1e-6)));
  const sr = Math.max(1, Math.ceil(minPx / Math.max(pxPerRow, 1e-6)));
  const out: Array<[number, number, number]> = [];
  for (let r = Math.floor(sr / 2); r < f.n; r += sr) for (let c = Math.floor(sc / 2); c < f.nc; c += sc) {
    const d = f.vex[r * f.nc + c];
    if (d) out.push([c, r, d]);
  }
  return out;
}

// ---------------- HIRO 子面板 ----------------
/** 只取与热力图同一交易日、常规时段、不晚于回放时刻的点。 */
export function hiroPoints(series: Array<{ time: number; hiro_usd?: number }> | undefined, day: string | null | undefined, upto: number): Array<[min: number, v: number]> {
  if (!series || !day) return [];
  return series.filter((p) => typeof p.hiro_usd === 'number' && Number.isFinite(p.hiro_usd) && dayOf(p.time) === day)
    .map((p): [number, number] => [sessionMin(p.time), p.hiro_usd as number]).filter(([m]) => m >= 0 && m <= Math.min(upto, N_MIN));
}

// ---------------- 控件状态 ----------------
export interface HeatOpts {
  lens: Lens; scope: Scope; mode: StrikeMode; model: QModel; granularity: 1 | 10; candle: 0 | 1 | 5; contour: boolean; vanna: boolean;
  /** 视觉：TRACE / 经典色板；K 线单色 / 彩色。纯前端，不进请求。 */
  palette: Palette; cstyle: CandleStyle;
  /** HIRO：false（默认）= 叠加在主图并带右侧独立纵轴；true = 回到底部独立副图。 */
  hiroSub: boolean;
}
export const HEAT_VERSION = 2;   // v2：TRACE 色板、等高线与单色 K 线成为默认
export const HEAT_KEY = 'ignition-heatmap';
export const HEAT_DEFAULTS: HeatOpts = {
  lens: 'gamma', scope: 'all', mode: 'continuous_chain', model: 'orderflow', granularity: 1, candle: 5, contour: true, vanna: false,
  palette: 'trace', cstyle: 'mono', hiroSub: false,
};
const oneOf = <T,>(v: unknown, all: readonly T[], d: T): T => (all.includes(v as T) ? (v as T) : d);
export function loadHeatOpts(): HeatOpts {
  let o: Partial<HeatOpts> & { v?: number } = {};
  try { o = (JSON.parse(localStorage.getItem(HEAT_KEY) ?? '{}') ?? {}) as Partial<HeatOpts>; } catch { /* 损坏的存档用默认 */ }
  const d = HEAT_DEFAULTS;
  if (o.v !== HEAT_VERSION) o = { ...o, contour: d.contour, palette: d.palette, cstyle: d.cstyle };   // 旧存档：视觉项一次性取新默认
  return {
    lens: oneOf(o.lens, ['gamma', 'delta_pressure', 'charm'], d.lens), scope: oneOf(o.scope, ['all', '0dte'], d.scope),
    mode: oneOf(o.mode, ['discrete_strike', 'continuous_chain'], d.mode), model: oneOf(o.model, ['orderflow', 'naive'], d.model),
    granularity: oneOf(o.granularity, [1, 10], d.granularity), candle: oneOf(o.candle, [0, 1, 5], d.candle),
    contour: oneOf(o.contour, [true, false], d.contour), vanna: oneOf(o.vanna, [true, false], d.vanna),
    palette: oneOf(o.palette, ['trace', 'classic'], d.palette), cstyle: oneOf(o.cstyle, ['mono', 'color'], d.cstyle),
    hiroSub: oneOf(o.hiroSub, [true, false], d.hiroSub),
  };
}
export function saveHeatOpts(o: HeatOpts): void { try { localStorage.setItem(HEAT_KEY, JSON.stringify({ ...o, v: HEAT_VERSION })); } catch { /* ignore */ } }
export function heatQuery(o: HeatOpts, at: string | null): Record<string, string> {
  return { lens: o.lens, scope: o.scope, mode: o.mode, model: o.model, granularity: String(o.granularity), ...(at ? { at } : {}) };
}
export const STATUS_TEXT: Record<string, string> = {
  pending: '等待第一份分钟快照…', rebuilding: '正在用本机成交重建当日快照，完成后自动显示…', computing: '正在计算该回放时刻…',
  no_snapshot: '该时刻没有快照', warming: '动态头寸正在补算，可先切到 Naive 口径', no_0dte: '当日没有 0DTE 合约',
};

// ---------------- 色标条真实量纲 / 刻度 ----------------
/** C = ±1 对应的真实量纲：取 0.1<|C|<0.9 且 Z 有效的格子的 |Z|/|C| 中位数（C 为 Z 按基准归一化后截断），缺则退回 max|Z|。 */
export function colorScale(f: HeatFrame): number {
  const rs: number[] = []; let mx = 0;
  const step = Math.max(1, Math.floor(f.C.length / 4000));
  for (let i = 0; i < f.C.length; i += step) {
    const z = Math.abs(f.Z[i]); const c = Math.abs(f.C[i]);
    if (!Number.isFinite(z) || !Number.isFinite(c)) continue;
    if (z > mx) mx = z;
    if (c > 0.1 && c < 0.9) rs.push(z / c);
  }
  if (rs.length >= 5) { rs.sort((a, b) => a - b); return rs[rs.length >> 1]; }
  return mx;
}
/** 无 $ 的紧凑量纲，最多一位小数：47.5B / 6B / -1.1B / 850K。 */
export function fmtScale(v: number): string {
  const a = Math.abs(v); const s = v < 0 ? '-' : '';
  const f = (x: number) => x.toFixed(1).replace(/\.0$/, '');
  return a >= 1e9 ? `${s}${f(a / 1e9)}B` : a >= 1e6 ? `${s}${f(a / 1e6)}M` : a >= 1e3 ? `${s}${f(a / 1e3)}K` : a < 0.5 ? '0' : `${s}${a.toFixed(0)}`;
}
/** 主刻度：取整步长（优先 1 / 2 / 2.5 / 5 × 10ⁿ），使 [lo, hi] 内落 6–8 个刻度；都不合适才用 1.5 / 3 / 4 / 7.5。 */
export function axisTicks(lo: number, hi: number): number[] {
  const span = hi - lo;
  if (!(span > 0) || !Number.isFinite(span)) return [0];
  const mag = Math.pow(10, Math.floor(Math.log10(span / 7)));
  const at = (step: number) => {
    const out: number[] = [];
    for (let k = Math.ceil(lo / step - 1e-9); k * step <= hi + step * 1e-9; k++) out.push(k === 0 ? 0 : Number((k * step).toPrecision(12)));
    return out;
  };
  const pick = (ms: number[]) => ms.map((m) => at(m * mag)).sort((a, b) => Math.abs(a.length - 7) - Math.abs(b.length - 7))[0];
  const good = pick([1, 2, 2.5, 5, 10]);
  if (good.length >= 6 && good.length <= 8) return good;
  const alt = pick([1.5, 3, 4, 7.5]);
  return alt.length >= 6 && alt.length <= 8 ? alt : good;
}
