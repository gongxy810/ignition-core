import type { ExposuresResp, ModelExposuresResp } from './types';

/** GEX BY STRIKE 面板的口径 / 指标 / 历史对比选择（后端 /api/exposures?model=…，规格 1.1）。默认 = 原有视图。 */

export type ModelKey = 'default' | 'naive:oi' | 'naive:volume' | 'naive:synthetic_oi' | 'orderflow';
export const MODEL_OPTS: Array<{ k: ModelKey; l: string; t: string }> = [
  { k: 'default', l: '默认', t: '原有口径（供应商做市商分布优先）' },
  { k: 'naive:oi', l: '静态 OI', t: 'Call 持仓记正、Put 记负' },
  { k: 'naive:volume', l: '静态 成交量', t: '当日到期合约改用当日成交量作持仓基数，其余用 OI' },
  { k: 'naive:synthetic_oi', l: '静态 合成OI', t: '当日到期合约改用盘中推算的实时 OI，其余用 OI' },
  { k: 'orderflow', l: '订单流', t: '按主动买卖方向与开平仓概率实时校准的做市商持仓（工程近似）' },
];

export const METRIC_OPTS: Array<{ k: string; l: string; name: string; g: '美元' | '股数' }> = [
  { k: 'gex_usd_1pct', l: 'GEX /1%', name: 'GEX', g: '美元' },
  { k: 'gex_usd_1pt', l: 'GEX /1点', name: 'GEX', g: '美元' },
  { k: 'dex_usd', l: 'DEX', name: 'DEX', g: '美元' },
  { k: 'vex_usd', l: 'VEX /1vol', name: 'VEX', g: '美元' },
  { k: 'chex_15m_usd', l: 'CHEX /15m', name: 'CHEX', g: '美元' },
  { k: 'chex_1d_usd', l: 'CHEX /1d', name: 'CHEX', g: '美元' },
  { k: 'spex_usd', l: 'SPEX', name: 'SPEX', g: '美元' },
  { k: 'gex_shares_1pct', l: 'GEX /1% 股', name: 'GEX', g: '股数' },
  { k: 'gex_shares_1pt', l: 'GEX /1点 股', name: 'GEX', g: '股数' },
  { k: 'dex_shares', l: 'DEX 股', name: 'DEX', g: '股数' },
  { k: 'vex_shares', l: 'VEX 股', name: 'VEX', g: '股数' },
  { k: 'chex_15m_shares', l: 'CHEX /15m 股', name: 'CHEX', g: '股数' },
  { k: 'chex_1d_shares', l: 'CHEX /1d 股', name: 'CHEX', g: '股数' },
];

export const HIST = ['10m', '30m', '60m'] as const;
export type HistKey = typeof HIST[number];

export interface ExpoView { model: ModelKey; metric: string; zeroDte: boolean; hist: HistKey[] }
export const DEFAULT_VIEW: ExpoView = { model: 'default', metric: 'gex_usd_1pct', zeroDte: false, hist: [...HIST] };
const KEY = 'ignition.exposureView';

export function parseView(raw: string | null): ExpoView {
  try {
    const o = JSON.parse(raw ?? '{}') as Partial<ExpoView>;
    return {
      model: MODEL_OPTS.some((m) => m.k === o.model) ? o.model! : 'default',
      metric: METRIC_OPTS.some((m) => m.k === o.metric) ? o.metric! : DEFAULT_VIEW.metric,
      zeroDte: o.zeroDte === true,
      hist: Array.isArray(o.hist) ? HIST.filter((h) => o.hist!.includes(h)) : [...HIST],
    };
  } catch { return { ...DEFAULT_VIEW, hist: [...HIST] }; }
}
export const loadView = (): ExpoView => { try { return parseView(localStorage.getItem(KEY)); } catch { return parseView(null); } };
export const saveView = (v: ExpoView) => { try { localStorage.setItem(KEY, JSON.stringify(v)); } catch { /* ignore */ } };

/** 控件点击 → 新选择。默认口径只有供应商 GEX 净值：点了指标 / 0DTE / 历史就自动切到本机「静态 OI」，立即生效。 */
export function applyView(v: ExpoView, p: Partial<ExpoView>): ExpoView {
  if (v.model === 'default' && p.model === undefined) return { model: 'naive:oi', metric: DEFAULT_VIEW.metric, zeroDte: false, hist: [...HIST], ...p };
  return { ...v, ...p };
}
export function toggleHist(v: ExpoView, h: HistKey): ExpoView {
  if (v.model === 'default') return applyView(v, { hist: [h] });
  return applyView(v, { hist: v.hist.includes(h) ? v.hist.filter((x) => x !== h) : HIST.filter((x) => x === h || v.hist.includes(x)) });
}

/** 表格上方的轻提示：说明为什么还没有 / 缺什么；一切正常时为空串。 */
export function hintText(v: ExpoView, r: ModelExposuresResp | null, state: 'loading' | 'ok' | 'error' | 'timeout', err?: string | null): string {
  if (v.model === 'default') return '';
  if (!r) return state === 'loading' ? '加载中…' : state === 'timeout' ? '后端响应慢，仍在等待…' : `请求失败，自动重试中${err ? `（${err}）` : ''}`;
  if (!r.model) return '后端尚未更新，重启后可用';
  if (r.status !== 'ok') return '';  // 表格区域已写明原因
  const out: string[] = [];
  if (r.rebuilding) out.push(`正在重建 ${r.rebuilding.slice(5)} 收盘快照，当前先用现有期权链`);
  const miss = v.hist.filter((h) => !r.history?.[h]);
  if (miss.length) out.push(r.frames ? `暂无 ${miss.map((h) => h.slice(0, 2)).join(' / ')} 分钟前快照` : '暂无历史快照（盘中每分钟留一帧）');
  return out.join(' · ');
}

export function viewQuery(v: ExpoView): Record<string, string> {
  const [model, basis] = v.model.split(':');
  return { model, ...(basis ? { basis } : {}), scope: v.zeroDte ? '0dte' : 'all', metric: v.metric };
}

/** 复用原有对称表：把所选指标放进同一个「净值」列。 */
export function asExposures(r: ModelExposuresResp | null): ExposuresResp | null {
  if (!r?.by_strike?.values) return null;
  return { ticker: r.ticker, status: r.status, by_strike: { strike: r.by_strike.strike, gex_usd_1pct: r.by_strike.values, basis: modelNote(r) } };
}

export interface Dot { h: HistKey; side: 'c' | 'p'; w: number; v: number }
/** 某行权价的历史对比点：位置 = |历史值| / 当前表内最大值（封顶 1）；没有快照不画。 */
export function histDots(r: ModelExposuresResp | null, strike: number, max: number, on: HistKey[]): Dot[] {
  const i = r?.by_strike ? r.by_strike.strike.indexOf(strike) : -1;
  if (i < 0 || !(max > 0)) return [];
  return on.flatMap((h) => {
    const v = r!.history?.[h]?.values[i];
    return typeof v === 'number' && v !== 0 ? [{ h, side: v > 0 ? 'c' as const : 'p' as const, w: Math.min(1, Math.abs(v) / max), v }] : [];
  });
}

export function modelNote(r: ModelExposuresResp): string {
  const c = r.calibration;
  const parts = [MODEL_OPTS.find((m) => m.k === (r.basis ? `${r.model}:${r.basis}` : r.model))?.t ?? ''];
  if (c && (r.model === 'orderflow' || r.basis === 'synthetic_oi')) {
    parts.push(c.init === 'eod' ? `初值：上一交易日收盘估计（${c.contracts_calibrated} 个合约），其余用静态 OI` : '初值：静态 OI（没有上一交易日收盘估计）');
    if (typeof c.coverage === 'number') parts.push(`成交采集覆盖 ${(c.coverage * 100).toFixed(0)}%`);
    parts.push(...(r.degradations ?? []));
  }
  if (r.rebuilt) parts.push('收盘快照由当日逐笔成交重建');
  return parts.filter(Boolean).join(' · ');
}

export function emptyText(r: ModelExposuresResp | null): string {
  if (r && !r.model) return '后端尚未更新，重启后可用';
  switch (r?.status) {
    case 'no_source': return '无数据源';
    case 'no_0dte': return '当前没有当日到期合约';
    case 'insufficient_sample': return '没有可用买价的合约（休市时段常见）';
    case 'rebuilding': return `正在用 ${r.rebuilding?.slice(5) ?? '最近交易日'} 逐笔成交重建收盘快照…`;
    case 'warming': return '正在补算当日成交…';
    default: return '等待期权链';
  }
}
