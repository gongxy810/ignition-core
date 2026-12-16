/**
 * HIRO 控制条状态（参照 SpotGamma HIRO：Total | Put/Call、Next Expiry、All Trades、形态 Line / Candle / OHLC）。
 * 持久化到 localStorage；变化时通知订阅者（panelStore 重拉 /api/flow，主图重绘）。
 */
export type HiroMode = 'total' | 'put_call';
export type HiroStyle = 'line' | 'candle' | 'ohlc';
/** 形态下拉选项（顺序即显示顺序）。 */
export const HIRO_STYLES: ReadonlyArray<readonly [HiroStyle, string]> = [['line', 'Line'], ['candle', 'Candle'], ['ohlc', 'OHLC']];
export interface HiroOpts { mode: HiroMode; nextExpiry: boolean; allTrades: boolean; style: HiroStyle }

export const HIRO_KEY = 'ignition-hiro';
export const HIRO_DEFAULTS: HiroOpts = { mode: 'total', nextExpiry: false, allTrades: true, style: 'line' };

export function loadHiroOpts(): HiroOpts {
  try {
    const o = JSON.parse(localStorage.getItem(HIRO_KEY) ?? '{}') as Partial<HiroOpts>;
    return {
      mode: o.mode === 'put_call' ? 'put_call' : 'total',
      nextExpiry: typeof o.nextExpiry === 'boolean' ? o.nextExpiry : HIRO_DEFAULTS.nextExpiry,
      allTrades: typeof o.allTrades === 'boolean' ? o.allTrades : HIRO_DEFAULTS.allTrades,
      style: o.style === 'candle' || o.style === 'ohlc' ? o.style : 'line',
    };
  } catch { return { ...HIRO_DEFAULTS }; }
}

export const hiroOpts: HiroOpts = loadHiroOpts();
const subs = new Set<() => void>();

export function setHiro(patch: Partial<HiroOpts>): HiroOpts {
  // All Trades 与 Next Expiry 相互独立（可同开 / 同关）
  Object.assign(hiroOpts, patch);
  try { localStorage.setItem(HIRO_KEY, JSON.stringify(hiroOpts)); } catch { /* ignore */ }
  subs.forEach((f) => f());
  return { ...hiroOpts };
}
export function onHiroChange(f: () => void): () => void { subs.add(f); return () => { subs.delete(f); }; }

/** /api/flow 查询参数。 */
export function hiroQuery(o: HiroOpts = hiroOpts): Record<string, string> {
  // 主视图（Total 的 Candle / OHLC 用）：主选口径 = All Trades 开则全到期日，仅开 Next Expiry 时取最近到期日；多腿按规格默认剔除
  return { mode: o.mode, next_expiry: String(!o.allTrades && o.nextExpiry), all_trades: 'false' };
}

/** 读数：-4.11B / +812.5M / -35.2K（真实美元，不归一）。 */
export function fmtHiro(v: number | null | undefined): string {
  if (typeof v !== 'number' || !Number.isFinite(v)) return '—';
  const s = v < 0 ? '-' : '+';
  const a = Math.abs(v);
  if (a >= 1e9) return `${s}${(a / 1e9).toFixed(2)}B`;
  if (a >= 1e6) return `${s}${(a / 1e6).toFixed(1)}M`;
  if (a >= 1e3) return `${s}${(a / 1e3).toFixed(1)}K`;
  return `${s}${a.toFixed(0)}`;
}

// ---------------- HIRO 颜色（SpotGamma 原生默认；Vela 指标设置可改，持久化到 localStorage） ----------------
export type HiroColorKey = 'callsAll' | 'callsNext' | 'putsAll' | 'putsNext' | 'total' | 'totalNext' | 'candleUp' | 'candleDown';
export const HIRO_COLOR_DEFAULTS: Record<HiroColorKey, string> = {
  callsAll: '#F97316', callsNext: '#22C55E', putsAll: '#3B82F6', putsNext: '#93C5FD',
  total: '#818CF8', totalNext: '#C4B5FD', candleUp: '#F4F4F5', candleDown: '#6366F1',
};
export const HIRO_COLOR_LABELS: Record<HiroColorKey, string> = {
  callsAll: 'Calls All', callsNext: 'Calls NextExpiry', putsAll: 'Puts All', putsNext: 'Puts NextExpiry',
  total: 'Total All', totalNext: 'Total NextExpiry', candleUp: 'K 线涨', candleDown: 'K 线跌',
};
export const HIRO_COLORS_KEY = 'ignition-hiro-colors';
const isColor = (v: unknown): v is string => typeof v === 'string' && /^#[0-9a-fA-F]{3,8}$|^rgba?\(/.test(v);

export function loadHiroColors(): Record<HiroColorKey, string> {
  const out = { ...HIRO_COLOR_DEFAULTS };
  try {
    const o = JSON.parse(localStorage.getItem(HIRO_COLORS_KEY) ?? '{}') as Record<string, unknown>;
    for (const k of Object.keys(out) as HiroColorKey[]) if (isColor(o[k])) out[k] = o[k] as string;
  } catch { /* 默认 */ }
  return out;
}
export const hiroColors: Record<HiroColorKey, string> = loadHiroColors();

/** 合并颜色改动（来自 Vela 指标设置），有变化才写 localStorage。返回是否变化。 */
export function setHiroColors(patch: Partial<Record<HiroColorKey, unknown>>): boolean {
  let changed = false;
  for (const k of Object.keys(HIRO_COLOR_DEFAULTS) as HiroColorKey[]) {
    const v = patch[k];
    if (isColor(v) && v !== hiroColors[k]) { hiroColors[k] = v; changed = true; }
  }
  if (changed) try { localStorage.setItem(HIRO_COLORS_KEY, JSON.stringify(hiroColors)); } catch { /* ignore */ }
  return changed;
}
