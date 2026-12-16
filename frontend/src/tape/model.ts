/**
 * 规格 2.1 §4 逐笔成交流（Time & Sales）：类型与纯函数（配色、底色、微批缓冲、虚拟窗口）。
 * 缺字段（OPRA 条件码等）一律 null → 「—」，不推测。
 */
export type TapeLabel = 'BUY' | 'SELL' | 'MID';
export interface TapeRow {
  uid: string; seq: number; ts: number; contract: string; expiry: string; strike: number; right: 'C' | 'P';
  bid: number | null; ask: number | null; price: number; size: number; prem: number;
  exch: string | null; cond: string | null; d_strict: -1 | 0 | 1 | null; d_full: -1 | 0 | 1 | null;
  exec_tag: string; label: TapeLabel | null; multi_leg: boolean; stock_leg: boolean;
}
export interface TapeBucket { n: number; size: number; prem: number }
export interface TapeStats {
  total: TapeBucket; excluded: TapeBucket; strict: Record<'buy' | 'sell' | 'mid', TapeBucket>;
  full: Record<'buy' | 'sell' | 'none', TapeBucket>; by_tag: Record<string, TapeBucket>;
}
export interface TapeResp {
  ticker: string; contract: string | null; status: string; detail?: string; day?: string; rows: TapeRow[];
  stats: TapeStats | null; notes?: string[]; window?: string | null; replay?: { day?: string } | null;
}

export const LABEL_COLOR: Record<TapeLabel, string> = { BUY: '#81C995', SELL: '#D93025', MID: '#AAAAAA' };
export const TINT = { red: 'rgba(217, 48, 37, 0.20)', green: 'rgba(129, 201, 149, 0.18)' } as const;
export const ROW_H = 20;
export const FLUSH_MS = 100;
export const MAX_ROWS = 3000;

/** 整行底色：Call Below_Bid / Put Above_Ask → 浅红；Call Above_Ask / Put Below_Bid → 浅绿；其余（含多腿）不着色。 */
export function rowTint(r: Pick<TapeRow, 'right' | 'exec_tag' | 'multi_leg'>): 'red' | 'green' | null {
  if (r.multi_leg) return null;
  if (r.exec_tag === 'ABOVE_ASK') return r.right === 'C' ? 'green' : 'red';
  if (r.exec_tag === 'BELOW_BID') return r.right === 'C' ? 'red' : 'green';
  return null;
}

const TAG_TEXT: Record<string, string> = {
  ABOVE_ASK: '高于卖一成交', AT_NEAR_ASK: '贴近卖一（价差 70%–100%）', BELOW_BID: '低于买一成交', AT_NEAR_BID: '贴近买一（价差 0–30%）',
  INSIDE_BUY: '价差内偏卖一', INSIDE_SELL: '价差内偏买一', AT_ASK_ZERO_BID: '零买盘，按卖一成交', SUB_ASK_ZERO_BID: '零买盘，低于卖一成交',
  MID_MICRO_SELL: '中点成交，买盘极厚', MID_MICRO_BUY: '中点成交，卖盘极厚', MID_TICK_UP: '中点成交，较前一异价上行',
  MID_TICK_DOWN: '中点成交，较前一异价下行', MID_UNCLASSIFIED: '中点成交，当日无异价前值',
  NO_QUOTE: '无盘口报价', INVALID_QUOTE: '锁盘 / 穿盘报价', OUTLIER: '成交价超出合理边界', BAD_TRADE: '成交价无效', MULTI_LEG: '多腿组合',
};
export const tagText = (t: string): string => TAG_TEXT[t] ?? '未分类';

const dirText = (d: number | null): string => (d === null ? '—' : d > 0 ? '买' : d < 0 ? '卖' : '不明');
export function rowTitle(r: TapeRow): string {
  if (r.multi_leg) return '多腿组合的子腿：单腿方向不可靠，不判定';
  return `${tagText(r.exec_tag)}\n净权利金口径：${r.d_strict === 0 ? '不计' : dirText(r.d_strict)}；对冲流口径：${dirText(r.d_full)}`;
}

const fmt = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', hourCycle: 'h23', hour: '2-digit', minute: '2-digit', second: '2-digit' });
/** 美东 HH:MM:SS.mmm */
export function etMs(ts: number): string {
  return `${fmt.format(new Date(ts))}.${String(((ts % 1000) + 1000) % 1000).padStart(3, '0')}`;
}

export const newestFirst = (a: TapeRow, b: TapeRow): number => b.ts - a.ts || b.seq - a.seq;

/** 微批缓冲：push 只入队；flush 才合并（同 uid 以 seq 大者为准）、倒序、截断。没有新数据时 flush 返回原数组引用。 */
export class TapeBuffer {
  rows: TapeRow[] = [];
  private pending: TapeRow[] = [];
  constructor(private max = MAX_ROWS) {}

  push(rows: TapeRow[]): void {
    for (const r of rows) this.pending.push(r);
    if (this.pending.length > this.max * 4) this.pending = this.pending.slice(-this.max * 2); // 页面在后台时不无限增长
  }

  reset(): void { this.rows = []; this.pending = []; }

  flush(): TapeRow[] {
    if (!this.pending.length) return this.rows;
    const m = new Map<string, TapeRow>();
    for (const r of this.rows) m.set(r.uid, r);
    let changed = false;
    for (const r of this.pending) {
      const old = m.get(r.uid);
      if (!old || r.seq > old.seq) { m.set(r.uid, r); changed = true; }
    }
    this.pending = [];
    if (changed) this.rows = [...m.values()].sort(newestFirst).slice(0, this.max);
    return this.rows;
  }
}

/** 虚拟窗口：只渲染可见行加上下各 overscan 行。 */
export function windowOf(scrollTop: number, height: number, total: number, rowH = ROW_H, overscan = 8): { from: number; to: number } {
  const from = Math.max(0, Math.min(total, Math.floor(scrollTop / rowH)) - overscan);
  return { from, to: Math.min(total, Math.ceil((scrollTop + height) / rowH) + overscan) };
}

/** 列表上方新插入的行数（按原首行定位）：滚动离开顶部时用来保持视线位置不动。 */
export function insertedAbove(prev: TapeRow[], next: TapeRow[], firstVisible: number): number {
  const anchor = prev[firstVisible];
  if (!anchor) return 0;
  const i = next.findIndex((r) => r.uid === anchor.uid);
  return i < 0 ? 0 : i - firstVisible;
}
