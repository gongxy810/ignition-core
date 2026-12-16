import type { TickerPanel } from './panelStore';
import type { SignalEvent, SignalsResp, TriggerRow } from './types';

/**
 * 最近交易日终态保留：
 * - 请求失败（null）或返回「无内容」（pending / waiting / 空 detectors…）时，保留上一份有内容的数据，不清空；
 * - 新数据有内容即覆盖（含新交易日首批数据）。
 * - levels / exposures / em / signals 有内容的最后一份写入 localStorage，页面重载时先展示它，再被后端结果覆盖。
 *   flow（HIRO 序列）体积大，不落 localStorage（后端已按最近交易日回放）。
 */
type Key = keyof TickerPanel;
const STORED: Key[] = ['levels', 'exposures', 'em', 'signals'];
const LS = (t: string) => `ignition-terminal:${t}`;

export function hasContent(k: Key, v: unknown): boolean {
  if (!v || typeof v !== 'object') return false;
  const o = v as Record<string, unknown>;
  if (k === 'signals') {
    const det = o.detectors as Record<string, unknown> | undefined;
    return (Array.isArray(o.events) && o.events.length > 0) || (!!det && Object.keys(det).length > 0);
  }
  if (k === 'exposures') {
    const bs = o.by_strike as { strike?: unknown[] } | null | undefined;
    return o.status === 'ok' && !!bs && Array.isArray(bs.strike) && bs.strike.length > 0;
  }
  return o.status === 'ok';
}

/** 合并一次刷新结果：next 有内容 → next；否则 prev 有内容 → prev；都没有 → next（保留后端的 status 说明）。 */
export function retain<T>(k: Key, prev: T | null | undefined, next: T | null | undefined): T | null {
  if (k === 'signals' && hasContent(k, next) && hasContent(k, prev)) return mergeSignals(prev as unknown as SignalsResp, next as unknown as SignalsResp) as unknown as T;
  if (hasContent(k, next)) return next as T;
  if (hasContent(k, prev)) return prev as T;
  return (next ?? prev ?? null) as T | null;
}

export function retainPanel(prev: TickerPanel, patch: Partial<TickerPanel>): Partial<TickerPanel> {
  const out: Partial<TickerPanel> = {};
  for (const k of Object.keys(patch) as Key[]) {
    (out as Record<Key, unknown>)[k] = retain(k, prev[k], patch[k]);
  }
  return out;
}

function storage(): Storage | null {
  try { return typeof localStorage === 'undefined' ? null : localStorage; } catch { return null; }
}

export function loadTerminal(t: string): Partial<TickerPanel> {
  const ls = storage();
  if (!ls) return {};
  try {
    const d = JSON.parse(ls.getItem(LS(t)) ?? 'null') as Partial<TickerPanel> | null;
    if (!d || typeof d !== 'object') return {};
    const out: Partial<TickerPanel> = {};
    for (const k of STORED) if (hasContent(k, d[k])) (out as Record<Key, unknown>)[k] = d[k];
    return out;
  } catch { return {}; }
}

export function saveTerminal(t: string, p: TickerPanel): void {
  const ls = storage();
  if (!ls) return;
  const out: Partial<TickerPanel> = {};
  for (const k of STORED) if (hasContent(k, p[k])) (out as Record<Key, unknown>)[k] = p[k];
  if (!Object.keys(out).length) return;
  try { ls.setItem(LS(t), JSON.stringify(out)); } catch { /* 配额满：只保留内存 */ }
}

/**
 * 信号「只增不减」：WS 推送与 REST 轮询的先后到达、或某次评估瞬时回落，都不能让当日已触发的事件 / 时间线缩水。
 * 同一交易日内按键取并集（同键以 next 为准，保证 active / 峰值是最新的）；next 是更晚的交易日 → 只用 next。
 */
const dayOf = (s: SignalsResp): string => s.terminal?.day ?? s.triggered_history?.find((x) => x.day)?.day ?? s.events?.find((e) => e.day)?.day ?? '';
function union<T>(a: T[] | undefined, b: T[] | undefined, key: (x: T) => string): T[] {
  const m = new Map<string, T>();
  for (const x of a ?? []) m.set(key(x), x);
  for (const x of b ?? []) m.set(key(x), x);
  return [...m.values()];
}
export function mergeSignals(prev: SignalsResp, next: SignalsResp): SignalsResp {
  const dp = dayOf(prev), dn = dayOf(next);
  if (dp && dn && dp !== dn) return next;
  if (next.replay || prev.replay) return next;
  if (!prev.events?.length && !prev.triggered_history?.length) return next;
  const events = union<SignalEvent>(prev.events, next.events, (e) => `${e.detector}|${e.signal}|${e.ts}`).sort((a, b) => a.ts - b.ts);
  const th = union<TriggerRow>(prev.triggered_history, next.triggered_history, (x) => `${x.ts}|${x.signal}|${(x as { uid?: string }).uid ?? ''}`)
    .sort((a, b) => a.ts - b.ts);
  // 之前有、这次没带的行：不再活跃（但保留）
  const inNext = new Set((next.triggered_history ?? []).map((x) => `${x.ts}|${x.signal}|${(x as { uid?: string }).uid ?? ''}`));
  const merged = th.map((x) => (inNext.has(`${x.ts}|${x.signal}|${(x as { uid?: string }).uid ?? ''}`) ? x : { ...x, active: false }));
  return { ...next, events, ...(merged.length ? { triggered_history: merged } : {}) };
}
