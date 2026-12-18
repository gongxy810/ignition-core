import type { PmItem, PmNodes } from './types';

/** 盘前计划卡片的纯函数（筛选 / 排序 / 主图同步），便于单测。 */
export type PmFilter = 'all' | 'long' | 'short' | 'aplus' | 'rocket' | 'drop';
const GRADE: Record<string, number> = { 'A+': 4, A: 3, B: 2, C: 1 };
export const INDEXES = ['SPXW', 'SPY', 'QQQ'] as const;

export function filterItems(items: PmItem[], f: PmFilter, hideNarrow: boolean): PmItem[] {
  return items.filter((i) => {
    const c = i.card;
    if (!c) return f === 'all' && !hideNarrow;
    if (hideNarrow && c.narrow_magnet) return false;
    switch (f) {
      case 'long': return c.direction === 'LONG';
      case 'short': return c.direction === 'SHORT';
      case 'aplus': return c.grade === 'A+';
      case 'rocket': return !!c.radar.rocket;
      case 'drop': return !!c.radar.drop;
      default: return true;
    }
  });
}

export function sortItems(items: PmItem[], by: 'rr' | 'grade'): PmItem[] {
  const k = (i: PmItem) => {
    const c = i.card;
    if (!c) return -1e9;
    const radar = Math.max(c.radar.rocket?.score ?? 0, c.radar.drop?.score ?? 0);
    return by === 'rr' ? (c.rr_t2 ?? 0) * 1000 + radar : (GRADE[c.grade ?? ''] ?? 0) * 1e6 + radar * 1000 + (c.rr_t2 ?? 0);
  };
  return [...items].sort((a, b) => k(b) - k(a));
}

/** 主图代码：SPXW → SPX，其余同名。 */
export const chartTicker = (sym: string) => (sym === 'SPXW' ? 'SPX' : sym);

export interface SyncTag { key: string; price: number; color: string; text: string }
const SYNC_KEY = 'ign.premarket.sync';
const NODE_COLOR: Record<string, string> = { CALL: '#22c55e', PUT: '#ef4444', FLIP: '#3b82f6', MAG: '#a855f7', RES: '#f59e0b', SUP: '#14b8a6' };
const NODE_LABEL: Record<string, string> = { CALL: 'CW', PUT: 'PW', FLIP: 'FLIP', MAG: 'MAG', RES: 'RES', SUP: 'SUP' };

export function syncTags(it: PmItem): SyncTag[] {
  const n = it.nodes as PmNodes | undefined;
  if (!n) return [];
  const out: SyncTag[] = [];
  for (const k of ['CALL', 'PUT', 'FLIP', 'MAG', 'RES', 'SUP'] as const) {
    const v = n[k];
    if (typeof v === 'number' && Number.isFinite(v)) {
      const lab = k === 'MAG' && it.flags?.mag_label === 'NODE' ? 'NODE' : NODE_LABEL[k];
      out.push({ key: `盘前${lab}`, price: v, color: NODE_COLOR[k], text: `盘前${lab} ${v}` });
    }
  }
  const c = it.card;
  if (c?.entry != null) out.push({ key: '盘前入场', price: c.entry, color: '#38BDF8', text: `盘前入场 ${c.entry}` });
  return out;
}

/** 写入 localStorage：{ 主图代码: { date, tags } }，主图「关键价位」指标读它叠加画线。 */
export function saveSync(it: PmItem, store: Pick<Storage, 'getItem' | 'setItem'> = localStorage): void {
  let all: Record<string, { date: string; tags: SyncTag[] }> = {};
  try { all = JSON.parse(store.getItem(SYNC_KEY) ?? '{}'); } catch { all = {}; }
  all[chartTicker(it.symbol)] = { date: it.date, tags: syncTags(it) };
  try { store.setItem(SYNC_KEY, JSON.stringify(all)); } catch { /* 配额满：放弃 */ }
}

/** 读当日同步的价位（日期不是 today 的不画）。 */
export function loadSync(ticker: string, today: string, store: Pick<Storage, 'getItem'> | null = typeof localStorage === 'undefined' ? null : localStorage): SyncTag[] {
  if (!store) return [];
  try {
    const all = JSON.parse(store.getItem(SYNC_KEY) ?? '{}') as Record<string, { date: string; tags: SyncTag[] }>;
    const x = all[ticker.toUpperCase()];
    return x && x.date === today ? x.tags : [];
  } catch { return []; }
}

export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand('copy');
      ta.remove();
      return ok;
    } catch { return false; }
  }
}

export const fmt = (v: number | null | undefined, d?: number) => {
  if (typeof v !== 'number' || !Number.isFinite(v)) return '—';
  const nd = d ?? (Math.abs(v) >= 1000 ? 1 : 2);
  const s = v.toFixed(nd);
  return s.includes('.') ? s.replace(/\.?0+$/, '') : s;
};

export const REGIME_CN: Record<string, string> = { POSITIVE: '正γ', MIXED: '混合γ', NEGATIVE: '负γ' };
export const TIER_CN: Record<string, string> = { EXTREME: '极端波动', HIGH: '高波动', MEDIUM: '中波动', LOW: '低波动' };
