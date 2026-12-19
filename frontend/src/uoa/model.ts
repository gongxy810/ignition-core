/** 规格 2.2 §4 异动扫描台：类型与纯函数。缺字段为 null → 「—」，不推测。 */
export type Bias = 'BULLISH' | 'BEARISH' | 'NEUTRAL';
export interface OpenClose { p_open: number; eta: number; label: string; likely: string; guaranteed_open: number; missing: string[] }
export interface UoaLeg {
  contract: string; expiry: string; strike: number; right: 'C' | 'P'; d: -1 | 0 | 1 | null; size: number; price: number | null; prem: number;
  fills: number; delta: number | null; iv: number | null; oi: number | null; prior_vol: number | null; vol_oi: number | null; open_close: OpenClose | null;
}
export interface UoaCard {
  id: string; ts: number; ticker: string; kind: 'single' | 'multi'; type: string; fills: number; exch_cnt: number | null; size: number; prem: number;
  net_prem: number | null; net_delta: number | null; bias: Bias | null; vol_oi: number | null; open_close: OpenClose | null; note: string | null; legs: UoaLeg[];
}
export interface UoaResp {
  status: string; detail?: string | null; loading?: boolean; day: string | null; replay?: { day?: string } | null; min_premium?: number; total?: number;
  by_type?: Record<string, number>; cards: UoaCard[]; notes?: string[];
}
export interface UoaMsg { day: string; cards: UoaCard[]; removed: string[] }

export const MAX_CARDS = 400;
export const FLUSH_MS = 100;
export const BIAS_COLOR: Record<Bias, string> = { BULLISH: '#81C995', BEARISH: '#D93025', NEUTRAL: '#AAAAAA' };
export const BADGE_COLOR = { sweep: '#FCC934', block: '#C58AF9', strategy: '#8FB3BF', plain: '#94A3B8' } as const;

const STRATEGY: Record<string, string> = {
  VERTICAL_SPREAD: 'VERTICAL', RATIO_SPREAD: 'RATIO', CALENDAR_ROLL: 'CALENDAR ROLL', DIAGONAL_ROLL: 'DIAGONAL ROLL', IRON_CONDOR: 'IRON CONDOR',
  BUTTERFLY: 'BUTTERFLY', STRADDLE: 'STRADDLE', STRANGLE: 'STRANGLE', RISK_REVERSAL: 'RISK REVERSAL', SYNTHETIC: 'SYNTHETIC',
  STOCK_CONTINGENT: '连带正股', MULTI_LEG_OTHER: '多腿组合', UNPAIRED_LEG: '待配对子腿',
};
/** 执行徽章。扫单只有上游标记、没有条件码或跨所证据时写 SWEEP，不写 ISO。 */
export function badgeOf(c: Pick<UoaCard, 'type' | 'note'>): { text: string; color: string; capsule: boolean } {
  if (c.type === 'ISO_SWEEP') return { text: c.note ? 'SWEEP' : 'ISO SWEEP', color: BADGE_COLOR.sweep, capsule: false };
  if (c.type === 'BLOCK') return { text: 'BLOCK', color: BADGE_COLOR.block, capsule: false };
  if (STRATEGY[c.type]) return { text: STRATEGY[c.type], color: BADGE_COLOR.strategy, capsule: true };
  return { text: c.type === 'SPLIT' ? 'SPLIT' : c.type === 'MULTI_FILL' ? '多笔成交' : '未分类', color: BADGE_COLOR.plain, capsule: false };
}

export type UoaFilter = 'all' | 'sweep' | 'block' | 'fills' | 'multi';
export const FILTERS: Array<{ k: UoaFilter; l: string; types: string[] }> = [
  { k: 'all', l: '全部', types: [] }, { k: 'sweep', l: 'SWEEP', types: ['ISO_SWEEP'] }, { k: 'block', l: 'BLOCK', types: ['BLOCK'] },
  { k: 'fills', l: 'SPLIT / 多笔', types: ['SPLIT', 'MULTI_FILL'] }, { k: 'multi', l: '多腿策略', types: Object.keys(STRATEGY) },
];
export const pass = (c: UoaCard, f: UoaFilter, minUsd: number): boolean =>
  c.prem >= minUsd && (f === 'all' || !!FILTERS.find((x) => x.k === f)?.types.includes(c.type));

const OC: Record<string, string> = { BTO: '买入开仓', STO: '卖出开仓', BTC: '买入平仓', STC: '卖出平仓', OPEN: '开仓', CLOSE: '平仓' };
/** 概率环中心文字与说明；不暴露内部标签。 */
export function ringOf(o: OpenClose | null): { text: string; pct: number | null; tone: 'open' | 'close' | 'mixed' | 'none'; title: string } {
  if (!o) return { text: '—', pct: null, tone: 'none', title: '缺少隔夜持仓或此前成交量，不计算开仓概率' };
  const k = o.label.split('_').pop() ?? '';
  const text = k === 'OPEN' ? '开' : k === 'CLOSE' ? '平' : k in OC ? k : '混合';
  const miss = o.missing.map((m) => (m === 'delta' ? 'Delta' : '报价 IV 跳变')).join('、');
  return {
    text, pct: o.p_open, tone: ['BTO', 'STO', 'OPEN'].includes(k) ? 'open' : ['BTC', 'STC', 'CLOSE'].includes(k) ? 'close' : 'mixed',
    title: [`开仓概率 ${(o.p_open * 100).toFixed(0)}% · ${OC[k] ?? '开平不明'}（估算）`, `持仓变动系数 ${o.eta >= 0 ? '+' : ''}${o.eta.toFixed(2)}`,
      o.guaranteed_open > 0 ? `至少 ${Math.round(o.guaranteed_open).toLocaleString('en-US')} 张必为新开仓（超过账面持仓上限）` : '', miss ? `${miss} 缺失，该项按 0 计` : ''].filter(Boolean).join('\n'),
  };
}

/** Vol/OI 倍数条：5 倍满格。 */
export const voiWidth = (v: number | null): number => (v === null || !Number.isFinite(v) ? 0 : Math.max(2, Math.min(100, (v / 5) * 100)));

export function describe(c: UoaCard): string {
  const L = c.legs;
  if (!L.length) return '上游未提供子腿';
  const exps = [...new Set(L.map((x) => x.expiry.slice(2)))].join(' / ');
  if (L.length === 1) return `${L[0].right} ${exps} · ${L[0].strike}`;
  return `${exps} · ${[...new Set(L.map((x) => `${x.strike}${x.right}`))].join(' / ')}`;
}

/** 卡片集合：先撤回再并入；快照整体替换，但请求途中收到的推送会补放一次。 */
export class UoaStore {
  day: string | null = null;
  list: UoaCard[] = [];
  private map = new Map<string, UoaCard>();
  private inflight: UoaMsg[] | null = null;
  private dirty = false;

  begin(): void { this.inflight = []; }
  fail(): void { this.inflight = null; }
  snapshot(day: string | null, cards: UoaCard[]): void {
    const late = this.inflight ?? [];
    this.inflight = null;
    this.day = day;
    this.map = new Map(cards.map((c) => [c.id, c]));
    this.dirty = true;
    for (const m of late) if (m.day === day) this.merge(m);
  }
  /** 返回 false 表示推送属于另一天，调用方应重取快照。 */
  push(m: UoaMsg): boolean {
    this.inflight?.push(m);
    if (this.day !== m.day) return false;
    this.merge(m);
    return true;
  }
  private merge(m: UoaMsg): void {
    if (!m.removed.length && !m.cards.length) return;
    for (const id of m.removed) this.map.delete(id);
    for (const c of m.cards) this.map.set(c.id, c);
    this.dirty = true;
  }
  flush(): UoaCard[] {
    if (!this.dirty) return this.list;
    this.dirty = false;
    this.list = [...this.map.values()].sort((a, b) => b.ts - a.ts || (a.id < b.id ? 1 : -1));
    for (const c of this.list.slice(MAX_CARDS)) this.map.delete(c.id);
    this.list = this.list.slice(0, MAX_CARDS);
    return this.list;
  }
}

// ---------------- 虚拟滚动（卡片高度不一：已测高优先，否则按折叠 / 展开估算） ----------------
export const CARD_EST_H = 41;   // 折叠卡片 38px + 3px 间距
export const LEG_EST_H = 34;

/** 每张卡片的顶端偏移（长度 n+1，末项 = 总高）。 */
export function cardOffsets(ids: string[], heightOf: (id: string, i: number) => number): number[] {
  const out = new Array<number>(ids.length + 1);
  out[0] = 0;
  for (let i = 0; i < ids.length; i++) out[i + 1] = out[i] + heightOf(ids[i], i);
  return out;
}

/** 可见区间 [from, to)：二分找首个可见卡片，前后各多渲染 overscan 张。height<=0（未布局 / jsdom）→ 全部渲染。 */
export function visibleRange(offsets: number[], scrollTop: number, height: number, overscan = 6): { from: number; to: number } {
  const n = offsets.length - 1;
  if (height <= 0 || n <= 0) return { from: 0, to: Math.max(0, n) };
  let lo = 0, hi = n;
  while (lo < hi) { const mid = (lo + hi) >> 1; if (offsets[mid + 1] <= scrollTop) lo = mid + 1; else hi = mid; }
  let to = lo;
  while (to < n && offsets[to] < scrollTop + height) to++;
  return { from: Math.max(0, lo - overscan), to: Math.min(n, to + overscan) };
}
