/** 规格 3.1 / 3.2 波动率页：类型与纯函数。IV 一律为小数（0.18 = 18%）；缺数据为 null。 */
export interface Essvi { theta: number; rho: number; psi: number; success: boolean }
export interface Skew {
  atm_iv: number; rr25: number | null; bf25: number | null; iv_25c: number | null; iv_25p: number | null; tilt_call: number | null; tilt_put: number | null;
  flex: number | null; grid: Array<{ delta: number; label: string; iv: number | null; ratio: number | null }>;
  nrr?: number | null; nbf?: number | null;
}
export interface Quote { strike: number; cb: number | null; ca: number | null; pb: number | null; pa: number | null }
export interface RndView {
  status: string; detail?: string; mode: 'essvi' | 'malz'; model_forward: boolean; degraded_mode: boolean;
  at?: string; ticker: string; expiry: string; spot: number; F: number;
  K_grid: number[]; rnd_pdf: number[]; rnd_cdf: number[]; benchmark: number[];
  moments: { mean: number; variance: number; sigma: number; skew: number; ex_kurt: number };
  tails: { left: number; right: number; left_k: number; right_k: number; p_left: number | null; p_right: number | null; p_left_10: number | null };
  /** 后端统一拆墙口径（与 /api/hgreeks 同源）：strike_profile 重拆优先 → 4.2 ±1SD EM 兜底 → null（显示「—」）。 */
  wall_prob?: WallProb;
}
export type WallSource = 'given' | 'strike_profile' | 'em_1sd' | null;
export interface WallProb { source: WallSource; put_wall: number | null; call_wall: number | null; zero_gamma?: number | null; p_below_pw: number | null; p_above_cw: number | null }
interface ReplayInfo { pending_surface?: boolean; replay?: { day: string; asof: string } | null; degraded_mode?: boolean; degraded_reason?: string }
export interface Slice extends ReplayInfo {
  observations?: Array<{ strike: number; iv: number }>; method?: string[];
  expiry: string; dte: number; tau: number; r: number; F: number; points: number; rmse_iv: number; is_0dte: boolean;
  forward: { F: number | null; q_htb: number | null; r2: number | null; pairs: number; shrunk: boolean };
  escrow: { s_esc: number; n_div: number; n_occ_adjusted: number };
  dropped: { bid0: number; wide: number; below_intrinsic?: number };
  essvi: Essvi; quotes: Quote[]; skew: Skew; shear: number | null; svi_raw?: { success?: boolean } | null;
}
export interface SurfaceView extends ReplayInfo {
  ticker: string; status: string; detail?: string; at?: string; day?: string; spot?: number; source?: string; live?: boolean; american?: boolean;
  clock?: { session: number; m_rem: number; late: boolean }; slices?: Slice[];
  term?: { tenors: Record<string, ConstantTenor | null>; contango_60_30: number | null; forward_iv: Array<{ from: string; to: string; sigma_fwd: number | null }> } | null;
  const_7d?: ConstantTenor | null; const_30d?: ConstantTenor | null; event_kinks?: EventKink[];
  arb?: { ok: boolean; by_expiry: Array<{ expiry: string; butterfly_min: number; calendar_min: number | null; iv_inverted: boolean; theta_repaired: boolean }> } | null;
  atm_0dte?: { mode: string | null; value: number | null }; notes?: string[]; skipped?: Array<{ expiry: string; detail?: string }>;
}
export type ConstantTenor = Skew & { tau: number };
type CalendarEvent = { day: string; timing: string; name: string; effective: string };
export interface EventKink {
  from: string; to: string; iv_jump: number; fwd_ratio: number; matched_event: CalendarEvent | null;
}
export interface ConeWin { yz: number | null; gk: number | null; samples: number; status: string; cone: { min: number; p25: number; median: number; p75: number; max: number } | null }
export interface EventBlock {
  status: string; detail?: string; event?: CalendarEvent; sigma_base?: number | null; sigma_event?: number | null;
  move_pct?: number; base_from?: string[]; by_expiry?: Array<{ expiry: string; dte: number; iv: number; base_iv: number | null }>;
}
export interface ConeView extends ReplayInfo {
  pending_surface?: boolean; sample_status?: string;
  ticker: string; status: string; detail?: string; day?: string; asof?: string; days?: number; daily_source?: string; windows?: Record<string, ConeWin>;
  atm?: Record<string, number | null>; event?: EventBlock; ex_event_rv?: Record<string, number | null> | null;
  vrp?: {
    overnight: number | null; overnight_ex: number | null; intraday: number | null; atm_30d: number | null; yz_20d: number | null;
    atm_0dte: { mode: string | null; value: number | null }; gk_intraday: number | null;
    rv_5m?: number | null; bpv_5m?: number | null; jump_5m?: number | null; vrp_intraday_5m?: number | null; iv_rv_ratio?: number | null;
  };
}
export type Factor = 'tilt_call' | 'tilt_put' | 'richness_call' | 'richness_put' | 'flex' | 'shear' | 'liq_otm_call' | 'liq_otm_put' | 'liq_itm_call' | 'liq_itm_put';
export type Factors = Partial<Record<Factor, number | null>>;
export type Tenor = 'front' | '30d';
export type MicroPoint = { time: number } & Partial<Record<Tenor, Factors>>;
export interface Season { window: number; days: number; status: string; buckets: Array<{ bucket: number; n: number; mean: number | null; sd: number | null }> }
export interface MicroView extends ReplayInfo {
  ticker: string; status: string; detail?: string; day: string | null; step?: string; points: MicroPoint[];
  season: Record<Tenor, Record<Factor, Season>> | null; season_days?: number; season_window?: number; notes?: string[];
}

export const CONE_DAYS = [5, 10, 20, 30, 60, 90] as const;
export const COL = { call: '#10B981', put: '#3B82F6', fit: '#E2E8F0', atm: '#1A73E8', rv: '#F97316', itmCall: '#D97706', itmPut: '#A855F7' } as const;
export type Axis = 'K' | 'k' | 'delta';

/** eSSVI 总方差 w(k)（与后端同式）。 */
export function essviW(k: number, p: Pick<Essvi, 'theta' | 'rho' | 'psi'>): number {
  const u = p.psi * k + p.rho * p.theta;
  return 0.5 * (p.theta + p.rho * p.psi * k + Math.sqrt(u * u + (1 - p.rho * p.rho) * p.theta * p.theta));
}
export const ivAt = (k: number, s: Pick<Slice, 'essvi' | 'tau'>): number => Math.sqrt(Math.max(essviW(k, s.essvi), 0) / s.tau);

/** 标准正态 CDF（Zelen & Severo 26.2.17，误差 < 7.5e-8）。 */
export function ncdf(x: number): number {
  const t = 1 / (1 + 0.2316419 * Math.abs(x));
  const d = 0.3989422804014327 * Math.exp(-x * x / 2);
  const p = d * t * (0.31938153 + t * (-0.356563782 + t * (1.781477937 + t * (-1.821255978 + t * 1.330274429))));
  return x > 0 ? 1 - p : p;
}
/** Δ 轴横坐标 = 1 − 看涨 Δ：10Δ Put 在 0.1，平值在约 0.5，10Δ Call 在 0.9。 */
export function deltaX(k: number, p: Essvi): number {
  const w = Math.max(essviW(k, p), 1e-12);
  return 1 - ncdf((-k + w / 2) / Math.sqrt(w));
}
export const axisX = (k: number, s: Slice, a: Axis): number => (a === 'K' ? s.F * Math.exp(k) : a === 'k' ? k : deltaX(k, s.essvi));
/** 固定 Δ（Put 为负，0 = ATM）→ Δ 轴横坐标。 */
export const deltaTickX = (d: number): number => (d === 0 ? 0.5 : d > 0 ? 1 - d : -d);
export const fmtDelta = (x: number): string => (Math.abs(x - 0.5) < 0.005 ? 'ATM' : x < 0.5 ? `${Math.round(x * 100)}P` : `${Math.round((1 - x) * 100)}C`);

/** 平滑曲线采样点：[k, iv]。范围取报价覆盖区间，Δ 轴再收到 2Δ 以内。 */
export function smileCurve(s: Slice, n = 161): Array<[number, number]> {
  const ks = (s.degraded_mode ? s.observations ?? [] : s.quotes).map((q) => Math.log(q.strike / s.F));
  if (!ks.length) return [];
  const lim = 4 * Math.sqrt(s.essvi.theta);
  const a = Math.max(Math.min(...ks, 0), -lim); const b = Math.min(Math.max(...ks, 0), lim);
  return Array.from({ length: n }, (_, i) => { const k = a + ((b - a) * i) / (n - 1); return [k, ivAt(k, s)] as [number, number]; });
}

/** 恒定期限插值（θ、ψ、ρψ 对 τ 线性，与后端一致）；越界不外推。 */
export function interpEssvi(sl: Slice[], tau: number): { essvi: Essvi; tau: number } | null {
  for (let i = 0; i + 1 < sl.length; i++) {
    const a = sl[i]; const b = sl[i + 1];
    if (tau < a.tau - 1e-12 || tau > b.tau + 1e-12) continue;
    const l = (tau - a.tau) / (b.tau - a.tau); const mix = (x: number, y: number) => (1 - l) * x + l * y;
    const psi = mix(a.essvi.psi, b.essvi.psi);
    return { tau, essvi: { theta: mix(a.essvi.theta, b.essvi.theta), psi, rho: mix(a.essvi.rho * a.essvi.psi, b.essvi.rho * b.essvi.psi) / psi, success: true } };
  }
  return null;
}
export interface Mesh { xs: number[]; taus: number[]; iv: number[][]; lo: number; hi: number }
/** 全局曲面网格：横轴为标准化虚实度 d = k / √θ，纵深为 √τ 等距。不足两个到期日返回 null。 */
export function surfaceMesh(sl: Slice[], nx = 33, ny = 22, span = 2.5): Mesh | null {
  if (sl.length < 2) return null;
  const xs = Array.from({ length: nx }, (_, i) => -span + (2 * span * i) / (nx - 1));
  const a = Math.sqrt(sl[0].tau); const b = Math.sqrt(sl[sl.length - 1].tau);
  const taus: number[] = []; const iv: number[][] = []; let lo = Infinity; let hi = -Infinity;
  for (let j = 0; j < ny; j++) {
    const tau = Math.min(Math.max((a + ((b - a) * j) / (ny - 1)) ** 2, sl[0].tau), sl[sl.length - 1].tau);
    const p = interpEssvi(sl, tau);
    if (!p) continue;
    const row = xs.map((d) => ivAt(d * Math.sqrt(p.essvi.theta), p));
    for (const v of row) { lo = Math.min(lo, v); hi = Math.max(hi, v); }
    taus.push(tau); iv.push(row);
  }
  return { xs, taus, iv, lo, hi };
}
/** 三维旋转 + 透视投影。x、y、z ∈ [−1, 1]，z 朝上；返回屏幕坐标与深度（越大越近）。 */
export function project(x: number, y: number, z: number, yaw: number, pitch: number, w: number, h: number): [number, number, number] {
  const cx = x * Math.cos(yaw) - y * Math.sin(yaw); const cy = x * Math.sin(yaw) + y * Math.cos(yaw);
  const up = z * Math.cos(pitch) + cy * Math.sin(pitch); const dep = z * Math.sin(pitch) - cy * Math.cos(pitch);
  const s = Math.min(w * 0.27, h * 0.33) * (4 / (4 - dep));
  return [w / 2 + cx * s, h * 0.48 - up * s * 0.8, dep];
}
/** 单色顺序色阶：低 IV 深蓝 → 高 IV 浅蓝。 */
export function seqColor(t: number): string {
  const a = [18, 52, 110]; const b = [186, 224, 253]; const u = Math.max(0, Math.min(1, t));
  return `rgb(${a.map((v, i) => Math.round(v + (b[i] - v) * u)).join(',')})`;
}

/** 多段高对比色阶（低 IV 深蓝 → 青绿 → 黄 → 红）：曲面按 IV 高低着色。 */
const IV_STOPS: Array<[number, number[]]> = [[0, [30, 58, 138]], [0.3, [20, 184, 166]], [0.6, [250, 204, 21]], [1, [239, 68, 68]]];
export function ivColor(t: number): string {
  const u = Math.max(0, Math.min(1, t));
  let i = 1; while (i < IV_STOPS.length - 1 && u > IV_STOPS[i][0]) i++;
  const [t0, a] = IV_STOPS[i - 1]; const [t1, b] = IV_STOPS[i]; const f = (u - t0) / (t1 - t0 || 1);
  return `rgb(${a.map((v, k) => Math.round(v + (b[k] - v) * f)).join(',')})`;
}
export const IV_RAMP = `linear-gradient(90deg, ${IV_STOPS.map(([t, c]) => `rgb(${c.join(',')}) ${t * 100}%`).join(', ')})`;

/** 波动率锥横轴：六个期限等距，中间按交易日线性。返回 0–5，越界为 null。 */
export function conePos(days: number): number | null {
  if (days > 90 || days < 0) return null;
  if (days < 5) return (days / 5) * 0.5 - 0.5;
  for (let i = 0; i + 1 < CONE_DAYS.length; i++) if (days <= CONE_DAYS[i + 1]) return i + (days - CONE_DAYS[i]) / (CONE_DAYS[i + 1] - CONE_DAYS[i]);
  return null;
}

export function mergeMicro(v: MicroView, p: MicroPoint): MicroView {
  const n = v.points.length; const last = n ? v.points[n - 1].time : -Infinity;
  if (p.time < last) return v;
  return { ...v, points: [...(p.time === last ? v.points.slice(0, n - 1) : v.points), p] };
}
/** Invert Puts：开 = 按原文公式（Put 取负号，画在 0 轴下方）；关 = 还原为正数，与 Call 同向比较。 */
export const putSign = (f: Factor, invert: boolean): number => (f === 'tilt_put' && !invert ? -1 : 1);
export const column = (pts: MicroPoint[], t: Tenor, f: Factor, sign = 1): Array<number | null> => pts.map((p) => { const v = p[t]?.[f]; return v == null ? null : v * sign; });

export const pct = (v: number | null | undefined, d = 1, sign = false): string =>
  (v == null || !Number.isFinite(v) ? '—' : `${sign && v > 0 ? '+' : ''}${(v * 100).toFixed(d)}%`);
export const num = (v: number | null | undefined, d = 2, sign = false): string => (v == null || !Number.isFinite(v) ? '—' : `${sign && v > 0 ? '+' : ''}${v.toFixed(d)}`);
export const TAIL_TEXT: Record<string, string> = { live: '实时', locked: '尾盘锁定', next_expiry: '改用次日到期' };
