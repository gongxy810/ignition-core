/** 0DTE SKEW 工作台：布局预设与纯函数（无 React、无网络，便于单测）。 */
import type { FlowPoint, LevelsResp, SignalsResp, TriggerRow } from '../panel/types';
import { signalBadge } from '../panel/format';
import type { Factor, MicroPoint, MicroView, RndView, Tenor, WallProb, WallSource } from './model';

export type Preset = 'five' | 'tilt3' | 'focus' | 'classic';
export const PRESETS: ReadonlyArray<readonly [Preset, string, string]> = [
  ['five', '五宫格', '3D 曲面 | Tilt | Flux ／ 0d Liq | 0d RND'],
  ['tilt3', '3D + Tilt + Flux', '三维共振评估条 + 三列 + 右侧诊断栏'],
  ['focus', '3D 聚焦', '左 3D 放大，中间 Tilt / Flux 堆叠，右侧诊断'],
  ['classic', '经典四宫', '微笑 / 全局曲面 / 波动率锥 / 微观因子（原版）'],
];
export const PRESET_KEY = 'ignition-vol-preset';
export function loadPreset(): Preset {
  try { const v = localStorage.getItem(PRESET_KEY); return PRESETS.some((p) => p[0] === v) ? (v as Preset) : 'five'; } catch { return 'five'; }
}
export function savePreset(p: Preset): void { try { localStorage.setItem(PRESET_KEY, p); } catch { /* ignore */ } }

/** 线性插值取 CDF（行权价网格升序）。越界取端点；输入非法返回 null。 */
export function cdfAt(K: number[], cdf: number[], x: number | null | undefined): number | null {
  if (x == null || !Number.isFinite(x) || K.length < 2 || K.length !== cdf.length) return null;
  if (x <= K[0]) return cdf[0];
  if (x >= K[K.length - 1]) return cdf[cdf.length - 1];
  let i = 1;
  while (K[i] < x) i++;
  const f = (x - K[i - 1]) / (K[i] - K[i - 1] || 1);
  return cdf[i - 1] + f * (cdf[i] - cdf[i - 1]);
}
/** 风险中性概率徽章：P(ST<PW)、P(PW≤ST≤CW)、P(ST>CW)。墙缺失 → 对应项 null（前端显示「—」）。 */
export function rndBadges(v: Pick<RndView, 'K_grid' | 'rnd_cdf'> | null, pw: number | null, cw: number | null) {
  if (!v) return { below: null, inside: null, above: null };
  const lo = cdfAt(v.K_grid, v.rnd_cdf, pw); const hi = cdfAt(v.K_grid, v.rnd_cdf, cw);
  return { below: lo, inside: lo != null && hi != null ? Math.max(0, hi - lo) : null, above: hi != null ? 1 - hi : null };
}

/** 美东分钟序号（自 00:00 起）。ts 为真实 UTC 秒。 */
export function etMinute(tsSec: number): number {
  const p = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', hour12: false, hour: '2-digit', minute: '2-digit' }).formatToParts(new Date(tsSec * 1000));
  const g = (t: string) => Number(p.find((x) => x.type === t)?.value ?? 0);
  return (g('hour') % 24) * 60 + g('minute');
}

/** 5.1 触发 → 盘口撤单琥珀竖带（分钟区间，含两侧各 pad 分钟）。 */
export function cancelBands(triggers: TriggerRow[] | undefined, pad = 2): Array<{ a: number; b: number; label: string }> {
  const rows = (triggers ?? []).filter((t) => (t.module ?? t.detector?.split('_')[0]) === '5.1');
  return rows.map((t) => { const m = etMinute(t.ts); return { a: m - pad, b: m + pad, label: '撤单潮' }; });
}

export interface FluxBar { time: number; d: number }
/** 累计 HIRO → 逐分钟增量；脉冲 = |增量| 超过 3 倍平均绝对增量（至少 8 根样本）。 */
export function fluxImpulses(series: FlowPoint[] | undefined): { bars: FluxBar[]; impulses: FluxBar[] } {
  const bars: FluxBar[] = [];
  const s = (series ?? []).filter((p) => typeof p.hiro_usd === 'number');
  for (let i = 1; i < s.length; i++) bars.push({ time: s[i].time, d: s[i].hiro_usd! - s[i - 1].hiro_usd! });
  if (bars.length < 8) return { bars, impulses: [] };
  const mean = bars.reduce((a, b) => a + Math.abs(b.d), 0) / bars.length;
  return { bars, impulses: bars.filter((b) => Math.abs(b.d) > 3 * mean) };
}

export type DiagTone = 'bull' | 'bear' | 'neutral';
export interface Diagnosis { tone: DiagTone; title: string; text: string; energy: number; source: 'trigger' | 'gamma' | 'none' }
/** 右侧诊断主卡：优先看 30 分钟内最近一次触发（多空），否则看净 GEX 体制；没有数据明说。 */
export function diagnose(signals: SignalsResp | null | undefined, levels: LevelsResp | null | undefined, nowSec: number): Diagnosis {
  const hist = [...(signals?.triggered_history ?? [])].sort((a, b) => b.ts - a.ts);
  const recent = hist.filter((t) => nowSec - t.ts <= 3600).length;
  const last = hist[0];
  if (last && nowSec - (last.last_ts ?? last.ts) <= 1800) {
    const b = signalBadge(last.signal, last.payload);
    const tone: DiagTone = last.direction === 'up' ? 'bull' : last.direction === 'down' ? 'bear' : 'neutral';
    return { tone, title: b.text.replace(/^[▲▼◆]/, ''), text: b.title, energy: Math.min(100, 30 + recent * 20 + (last.active ? 20 : 0)), source: 'trigger' };
  }
  const g = levels?.status === 'ok' ? levels.totals?.gex_usd_1pct : null;
  if (typeof g === 'number' && Number.isFinite(g) && g !== 0)
    return g < 0 ? { tone: 'bear', title: '负 Gamma · 趋势放大', text: '做市商净空 Gamma：顺势对冲放大波动，谨防假突破后的单边', energy: Math.min(100, 25 + recent * 20), source: 'gamma' }
      : { tone: 'neutral', title: '正 Gamma · 区间均值回归', text: '做市商净多 Gamma：逆势对冲压制波动，墙位之间偏震荡', energy: Math.min(100, 15 + recent * 20), source: 'gamma' };
  return { tone: 'neutral', title: '等待模块 5 数据', text: '暂无触发，也没有可用的净 GEX 体制判断', energy: 0, source: 'none' };
}

export type Light = 'ok' | 'warn' | 'hot' | 'na';
export interface TriCard { id: 'skew' | 'flux' | 'liq'; title: string; value: string; light: Light; text: string }
const fmtP = (v: number | null | undefined, d = 1) => (v == null || !Number.isFinite(v) ? '—' : `${v > 0 ? '+' : ''}${(v * 100).toFixed(d)}%`);
const fmtM = (v: number | null | undefined) => (v == null || !Number.isFinite(v) ? '—' : `${v >= 0 ? '+' : '−'}$${(Math.abs(v) / 1e6).toFixed(Math.abs(v) >= 1e8 ? 0 : 1)}M`);
/** Skew · Flux · Liq 三维共振评估：全部由已有字段推导，缺字段就标 na。 */
export function triCards(a: { tiltCall: number | null; tiltPut: number | null; hiro15: number | null;
  liqCall: number | null; liqPut: number | null; cancels: number }): TriCard[] {
  const sk: TriCard = { id: 'skew', title: 'Skew · 偏斜', value: `C ${fmtP(a.tiltCall)} / P ${fmtP(a.tiltPut)}`, light: 'na', text: '没有 Tilt 数据' };
  if (a.tiltCall != null || a.tiltPut != null) {
    const call = a.tiltCall ?? 0; const put = Math.abs(a.tiltPut ?? 0);
    sk.light = Math.max(Math.abs(call), put) >= 0.1 ? 'hot' : Math.max(Math.abs(call), put) >= 0.05 ? 'warn' : 'ok';
    sk.text = call > put ? 'Call 偏贵（买涨溢价）' : put > call ? 'Put 偏贵（买跌保护）' : '两翼均衡';
  }
  const fx: TriCard = { id: 'flux', title: 'Flux · 净流', value: fmtM(a.hiro15), light: 'na', text: '没有 HIRO 数据' };
  if (a.hiro15 != null) {
    fx.light = Math.abs(a.hiro15) >= 3e8 ? 'hot' : Math.abs(a.hiro15) >= 1e8 ? 'warn' : 'ok';
    fx.text = a.hiro15 > 0 ? '近 15 分钟偏多净流' : a.hiro15 < 0 ? '近 15 分钟偏空净流' : '净流持平';
  }
  const lq: TriCard = { id: 'liq', title: 'Liq · 盘口', value: `C ${a.liqCall?.toFixed(1) ?? '—'} / P ${a.liqPut?.toFixed(1) ?? '—'}`, light: 'na', text: '没有盘口深度数据' };
  if (a.liqCall != null || a.liqPut != null) {
    lq.light = a.cancels > 0 ? 'hot' : 'ok';
    lq.text = a.cancels > 0 ? `今日 ${a.cancels} 次撤单潮（5.1）` : '盘口稳定（值越低流动性越好）';
  }
  return [sk, fx, lq];
}


// ------------------------------------------------------------------ 微观因子清洗
/** 接口里 liq_* 来自整链刷新（约每 5–12 分钟一次），期间为 null；超过该时长的缺口才视为真断档。 */
export const MAX_GAP_S = 15 * 60;
const median = (a: number[]) => { const s = [...a].sort((x, y) => x - y); const n = s.length; return n ? (n % 2 ? s[(n - 1) >> 1] : (s[n / 2 - 1] + s[n / 2]) / 2) : 0; };

/**
 * Hampel 滤波：窗口内中位数 ± max(3·1.4826·MAD, floor) 之外的点置 null。
 * 用于剔除「整链刷新帧」带来的口径跳变：这类帧的 Tilt 会整体偏高并连续数分钟保持同一数值，画出来就是方波。
 * 持续超过半窗口的真实水平迁移不会被误删（中位数会跟着迁移）。
 */
export function hampel(col: Array<number | null>, half = 8, floor = 0.015, k = 3): Array<number | null> {
  const idx: number[] = []; const val: number[] = [];
  col.forEach((v, i) => { if (v != null && Number.isFinite(v)) { idx.push(i); val.push(v); } });
  const out = [...col];
  for (let j = 0; j < val.length; j++) {
    const w = val.slice(Math.max(0, j - half), Math.min(val.length, j + half + 1));
    const m = median(w); const mad = median(w.map((x) => Math.abs(x - m)));
    if (Math.abs(val[j] - m) > Math.max(k * 1.4826 * mad, floor)) out[idx[j]] = null;
  }
  return out;
}

/** 相邻两个有效点之间的缺口 ≤ maxGapS 时线性插值直连；更长的缺口保持 null（图上才断开）。首尾缺口不外推。 */
export function bridgeGaps(time: number[], col: Array<number | null>, maxGapS = MAX_GAP_S): Array<number | null> {
  const out = [...col]; let prev = -1;
  for (let i = 0; i < col.length; i++) {
    if (col[i] == null) continue;
    if (prev >= 0 && i - prev > 1 && time[i] - time[prev] <= maxGapS) {
      for (let j = prev + 1; j < i; j++) out[j] = col[prev]! + ((col[i]! - col[prev]!) * (time[j] - time[prev])) / (time[i] - time[prev] || 1);
    }
    prev = i;
  }
  return out;
}

const TILTS: Factor[] = ['tilt_call', 'tilt_put'];
const LIQS: Factor[] = ['liq_otm_call', 'liq_otm_put', 'liq_itm_call', 'liq_itm_put'];
/** 整链刷新帧：带挂单深度（liq_*）。这类帧用整条期权链重新标定，Tilt / Flex / Shear 与逐分钟的 WS 帧口径不同，且会原样重复数分钟。 */
export const isChainFrame = (f: Record<string, number | null | undefined> | undefined): boolean => LIQS.some((k) => f?.[k] != null);
/** Tilt 的缺口放宽到 30 分钟（整链帧被剔除后会出现 10–15 分钟的连续空档）；Liq 按规格 15 分钟。 */
export const TILT_GAP_S = 30 * 60;
/**
 * 退化帧：① 缺帧被默认值填充（flex = 0 且两翼 Tilt ≈ 0）；② 哨兵帧——(Call Tilt 取 3 位小数, Flex 取整) 这一组数在全天分成 ≥3 段、累计 ≥8 分钟重复出现
 * （真实曲面不会在不同时段反复回到同一个值，这是求解器退化到边界后反复吐出的同一个解）。
 */
export function degenerateMask(pts: MicroPoint[], t: Tenor): boolean[] {
  const key = (p: MicroPoint) => { const f = p[t]; return f?.tilt_call == null ? '' : `${f.tilt_call.toFixed(3)}|${(f.flex ?? 0).toFixed(0)}`; };
  const keys = pts.map(key); const runs = new Map<string, { n: number; runs: number }>();
  keys.forEach((k, i) => { if (!k) return; const r = runs.get(k) ?? { n: 0, runs: 0 }; r.n++; if (keys[i - 1] !== k) r.runs++; runs.set(k, r); });
  return pts.map((p, i) => {
    const f = p[t]; const r = keys[i] ? runs.get(keys[i]) : undefined;
    const zero = f?.flex != null && Math.abs(f.flex) < 0.05 && Math.abs(f.tilt_call ?? 0) < 0.01 && Math.abs(f.tilt_put ?? 0) < 0.01;
    return zero || (!!r && r.runs >= 3 && r.n >= 8);
  });
}
/**
 * 返回清洗后的副本（不改原对象）。同一分钟多条取最后一条，时间升序。
 * - Tilt：普通帧覆盖足够时（≥40%）只用普通帧，丢掉整链帧的跳变口径；再 Hampel 去离群，再 ≤30 分钟缺口直连。
 * - Liq：只做 ≤15 分钟缺口直连，更长的断档保持断开。
 */
export function cleanMicro(v: MicroView | null): MicroView | null {
  if (!v || v.status !== 'ok' || !v.points.length) return v;
  const byMin = new Map<number, MicroPoint>();
  for (const p of [...v.points].sort((a, b) => a.time - b.time)) byMin.set(Math.floor(p.time / 60), p);
  const pts = [...byMin.values()];
  const time = pts.map((p) => p.time);
  const next: MicroPoint[] = pts.map((p) => ({ ...p, front: { ...p.front }, '30d': { ...p['30d'] } }));
  for (const t of ['front', '30d'] as Tenor[]) {
    const bad = degenerateMask(pts, t);
    const chain = pts.map((p) => isChainFrame(p[t] as Record<string, number | null> | undefined));
    const dense = chain.filter((c, i) => !c && !bad[i]).length;
    const dropChain = dense >= pts.length * 0.4;
    for (const f of [...TILTS, ...LIQS]) {
      let col = pts.map((p) => p[t]?.[f] ?? null);
      if (TILTS.includes(f)) {
        col = col.map((x, i) => (bad[i] || (dropChain && chain[i]) ? null : x));
        col = bridgeGaps(time, hampel(col), TILT_GAP_S);
      } else col = bridgeGaps(time, col);
      next.forEach((p, i) => { (p[t] as Record<string, number | null>)[f] = col[i]; });
    }
  }
  return { ...v, points: next };
}

// ------------------------------------------------------------------ RND 视野与徽章区间
/** CDF 反函数（线性插值）。 */
export function cdfQuantile(K: number[], cdf: number[], q: number): number {
  if (!K.length) return NaN;
  if (q <= cdf[0]) return K[0];
  for (let i = 1; i < K.length; i++) if (cdf[i] >= q) return K[i - 1] + ((q - cdf[i - 1]) / (cdf[i] - cdf[i - 1] || 1)) * (K[i] - K[i - 1]);
  return K[K.length - 1];
}
/** 向后端请求聚焦网格：以远期为中心 ±7σ（σ = √θ），夹在 ±1.5% ~ ±30%，按 0.5% 量化。默认网格 0.25F~2.5F 对 0DTE 分辨率不够，会被压成针。 */
export function rndGrid(theta: number | null | undefined): { low: string; high: string } {
  const sd = typeof theta === 'number' && theta > 0 ? Math.sqrt(theta) : 0.02;
  const w = Math.min(0.3, Math.max(0.015, Math.ceil((7 * sd) / 0.005 - 1e-9) * 0.005)); // 0.5% 一档，避免 θ 的微小波动触发反复重取
  return { low: Math.exp(-w).toFixed(4), high: Math.exp(w).toFixed(4) };
}
/** 取数后的视野：CDF 0.5%–99.5% 两侧各留 15%，并保证包含现价。 */
export function rndWindow(v: Pick<RndView, 'K_grid' | 'rnd_cdf' | 'spot'>): [number, number] {
  const a = cdfQuantile(v.K_grid, v.rnd_cdf, 0.005); const b = cdfQuantile(v.K_grid, v.rnd_cdf, 0.995);
  const pad = (b - a) * 0.15 || v.spot * 0.005;
  return [Math.max(v.K_grid[0], Math.min(a - pad, v.spot - pad)), Math.min(v.K_grid[v.K_grid.length - 1], Math.max(b + pad, v.spot + pad))];
}
export interface BadgeBasis { lo: number | null; hi: number | null; kind: 'wall' | 'em' | 'none'; names: [string, string, string] }
/**
 * 徽章区间：Put Wall < Call Wall 且间距 ≥ 现价 0.05% 才用墙位；
 * 墙位缺失 / 重合（如 PW=CW=6900）/ 颠倒时退回 4.2 的 ±1SD 轨道；都没有则 none（显示「—」）。
 */
export function badgeBasis(pw: number | null, cw: number | null, emLo: number | null, emHi: number | null, spot: number | null): BadgeBasis {
  const eps = (spot ?? 0) * 0.0005;
  if (pw != null && cw != null && cw - pw > eps) return { lo: pw, hi: cw, kind: 'wall', names: ['P(<PW)', 'P(墙内)', 'P(>CW)'] };
  if (emLo != null && emHi != null && emHi > emLo) return { lo: emLo, hi: emHi, kind: 'em', names: ['P(<EM−)', 'P(EM内)', 'P(>EM+)'] };
  return { lo: null, hi: null, kind: 'none', names: ['P(<PW)', 'P(墙内)', 'P(>CW)'] };
}

// ------------------------------------------------------------------ 拆墙优先 / EM 兜底（后端统一口径）
export const WALL_SOURCE_LABEL: Record<'given' | 'strike_profile' | 'em_1sd' | 'levels' | 'none', string> = {
  given: '上下墙：现有 Put/Call Wall',
  strike_profile: '上下墙：strike_profile 防坍缩重拆（单执行价 GEX）',
  em_1sd: '墙位无法分离 → 4.2 ±1SD EM 轨道',
  levels: '上下墙：本地价位卡（后端未提供拆墙结果）',
  none: '没有可用的墙位或 EM 轨道',
};
export interface ResolvedBasis extends BadgeBasis { source: keyof typeof WALL_SOURCE_LABEL; title: string }
/**
 * RND 概率徽章区间：优先采用后端 wall_prob（strike_profile 拆墙 → EM），旧后端缺字段时退回本地 badgeBasis。
 * title = 悬停提示（所用壁 / 轨道来源 + 数值）。
 */
export function resolveBasis(wp: WallProb | null | undefined, pw: number | null, cw: number | null, emLo: number | null, emHi: number | null, spot: number | null): ResolvedBasis {
  const names = (kind: BadgeBasis['kind']): BadgeBasis['names'] => (kind === 'em' ? ['P(<EM−)', 'P(EM内)', 'P(>EM+)'] : ['P(<PW)', 'P(墙内)', 'P(>CW)']);
  const fmt = (x: number | null) => (x == null ? '—' : x.toFixed(0));
  if (wp) {
    const src: WallSource = wp.source;
    if ((src === 'given' || src === 'strike_profile') && wp.put_wall != null && wp.call_wall != null) {
      return { lo: wp.put_wall, hi: wp.call_wall, kind: 'wall', names: names('wall'), source: src, title: `${WALL_SOURCE_LABEL[src]} · PW ${fmt(wp.put_wall)} / CW ${fmt(wp.call_wall)}` };
    }
    if (src === 'em_1sd' && wp.put_wall != null && wp.call_wall != null) {
      return { lo: wp.put_wall, hi: wp.call_wall, kind: 'em', names: names('em'), source: src, title: `${WALL_SOURCE_LABEL.em_1sd} · ${fmt(wp.put_wall)}–${fmt(wp.call_wall)}` };
    }
    return { lo: null, hi: null, kind: 'none', names: names('none'), source: 'none', title: WALL_SOURCE_LABEL.none };
  }
  const b = badgeBasis(pw, cw, emLo, emHi, spot);
  const source = b.kind === 'wall' ? 'levels' : b.kind === 'em' ? 'em_1sd' : 'none';
  return { ...b, source, title: `${WALL_SOURCE_LABEL[source]}${b.lo != null ? ` · ${fmt(b.lo)}–${fmt(b.hi)}` : ''}` };
}
/** 概率卡（RndPanel）用：P(<PW)/P(>CW)（EM 兜底时改名 EM−/EM+），缺失显示「—」。 */
export function wallProbItems(wp: WallProb | null | undefined): Array<{ label: string; value: number | null; title: string }> {
  const b = resolveBasis(wp, null, null, null, null, null);
  const em = b.kind === 'em';
  return [
    { label: em ? 'P(<EM−)' : 'P(<PW)', value: wp?.p_below_pw ?? null, title: b.title },
    { label: em ? 'P(>EM+)' : 'P(>CW)', value: wp?.p_above_cw ?? null, title: b.title },
  ];
}
/** 基线 / 采样状态徽章：只出状态，不锁死象限展示。 */
export interface StatusBadge { key: 'provisional' | 'low_freq'; text: string; title: string }
export function statusBadges(info: { baseline?: { baseline_mode?: string | null; days?: number; need?: number } | null; low_freq_sampling?: boolean | null } | null | undefined): StatusBadge[] {
  const out: StatusBadge[] = [];
  const b = info?.baseline;
  if (b?.baseline_mode === 'cold_start_1d') out.push({ key: 'provisional', text: '临时基线', title: `冷启动基线：本地仅 ${b.days ?? '?'} / ${b.need ?? 5} 个交易日，只出日级 RR25_z / IV_Rank（象限仍展示，仅供参考）` });
  if (info?.low_freq_sampling === true) out.push({ key: 'low_freq', text: '低频采样', title: '链快照刷新较慢（>30s），Liq/Flex 已自适应放宽断档阈值，信号延迟 / 稀疏' });
  return out;
}
