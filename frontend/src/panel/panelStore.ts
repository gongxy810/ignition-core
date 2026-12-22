import { useEffect, useSyncExternalStore } from 'react';
import { api } from '../services/api';
import { liveSocket } from '../services/ws';
import { hiroQuery, onHiroChange } from '../indicators/hiro';
import { chartVisible, onChartVisible } from '../chart/visibility';
import { GAP_SEC, gapHealer } from '../chart/gapHeal';
import { loadTerminal, retainPanel, saveTerminal } from './terminal';
import type { EmResp, ExposuresResp, FeedHealthResp, FlowPoint, FlowResp, HiroViewPoint, LevelsResp, MocResp, SignalsResp, StructureResp } from './types';

/**
 * 主面板数据（阶段 2 接口）：每个标的 levels / exposures / em / signals / flow，全局 feed-health / moc。
 * - REST 轮询本机后端（只读缓存接口，便宜）；/ws `levels:{T}` `em:{T}` `signals:{T}` 推送到达时立即覆盖。
 * - 请求失败只把该项标成 null（界面「—」），不抛、不白屏。
 * - 主图叠加层（价位线 / 事件徽章 / 流向柱）也从这里取数：onChange 订阅。
 */
export interface TickerPanel {
  levels: LevelsResp | null;
  exposures: ExposuresResp | null;
  em: EmResp | null;
  signals: SignalsResp | null;
  flow: FlowResp | null;
  /** 规格 1.2 结构点位（可选叠加，默认不画） */
  structure?: StructureResp | null;
}
export interface GlobalPanel { feed: FeedHealthResp | null; moc: MocResp | null; backendOk: boolean }

const EMPTY: TickerPanel = { levels: null, exposures: null, em: null, signals: null, flow: null };

type Fn = () => void;

class PanelStore {
  private data = new Map<string, TickerPanel>();
  global: GlobalPanel = { feed: null, moc: null, backendOk: true };
  version = 0;
  private subs = new Set<Fn>();

  private saveTimers = new Map<string, number>();

  get(t: string): TickerPanel {
    let d = this.data.get(t);
    if (!d) {  // 首次访问：先用本机保存的最近交易日终态（有内容才有），之后被后端结果覆盖
      const seed = loadTerminal(t);
      if (!Object.keys(seed).length) return EMPTY;
      d = { ...EMPTY, ...seed };
      this.data.set(t, d);
    }
    return d;
  }
  onChange(fn: Fn): Fn { this.subs.add(fn); return () => { this.subs.delete(fn); }; }
  private emit() { this.version++; this.subs.forEach((f) => { try { f(); } catch (e) { console.warn('panel listener', e); } }); }

  /** 失败 / 无内容的刷新不覆盖已有内容（最近交易日终态保留，直到新数据到达）。 */
  patch(t: string, p: Partial<TickerPanel>) {
    const prev = this.get(t);
    this.data.set(t, { ...prev, ...retainPanel(prev, p) });
    this.scheduleSave(t);
    this.emit();
  }
  private scheduleSave(t: string) {
    if (typeof window === 'undefined' || this.saveTimers.has(t)) return;
    this.saveTimers.set(t, window.setTimeout(() => { this.saveTimers.delete(t); saveTerminal(t, this.get(t)); }, 3000));
  }
  /** 只通知订阅者重算（叠加开关变化时用）。 */
  touch() { this.emit(); }
  patchGlobal(p: Partial<GlobalPanel>) { this.global = { ...this.global, ...p }; this.emit(); }
}

export const panelStore = new PanelStore();
(window as unknown as { __panelStore?: PanelStore }).__panelStore = panelStore; // 调试 / 验收脚本用（同 __velaWs）

const safe = async <T,>(p: Promise<T>): Promise<T | null> => { try { return await p; } catch { return null; } };

// /ws 推送 → 覆盖缓存
liveSocket.onItem((it) => {
  const t = typeof it.ticker === 'string' ? it.ticker : null;
  if (!t) return;
  // levels 推送（chain_service）不带 labels（labels 由 REST /api/levels 派生）→ 收到即重取 REST
  if (it.type === 'levels') void safe(api.levels(t)).then((levels) => { if (levels) panelStore.patch(t, { levels }); });
  else if (it.type === 'em' && it.em) panelStore.patch(t, { em: it.em as EmResp });
  else if (it.type === 'signals' && it.signals) panelStore.patch(t, { signals: it.signals as SignalsResp });
});

const POLL_TICKER_MS = 20_000;
const POLL_FLOW_MS = 10_000;
const POLL_GLOBAL_MS = 15_000;

interface FlowTail {
  published_at?: number;
  hiro?: FlowResp['hiro'];
  tide?: FlowResp['tide'];
  tail: FlowPoint[];
  hiro_tail: Record<string, HiroViewPoint[]>;
}

function mergeTail<T extends { time: number }>(base: T[], tail: T[]): T[] {
  if (!tail.length) return base;
  const start = tail[0].time;
  const i = base.findIndex(p => p.time >= start);
  return [...(i < 0 ? base : base.slice(0, i)), ...tail];
}

const lastOf = <T,>(items: T[] | undefined): T | undefined => items?.[items.length - 1];

export function mergeLiveFlow(base: FlowResp | null, msg: FlowTail): FlowResp | null {
  const view = base?.hiro_view;
  const previous = lastOf(base?.series);
  const last = lastOf(msg.tail);
  if (base?.status !== 'ok' || base.replay || !view || !previous || !last
      || Math.floor(previous.time / 86400) !== Math.floor(last.time / 86400)
      || last.time < previous.time) return null;
  if (msg.published_at !== undefined && base.published_at !== undefined && msg.published_at <= base.published_at) return base;
  const key = `${view.all_trades ? 'all' : 'single'}:${view.next_expiry ? 'next' : 'any'}`;
  const tail = msg.hiro_tail[key] ?? [];
  const picked = view.mode === 'total' ? tail.map(({ time, o, h, l, c }) => ({ time, o, h, l, c })) : tail;
  const rows = mergeTail<HiroViewPoint>(view.series, picked);
  const end = lastOf(rows);
  const lines = { ...base.hiro_lines };
  for (const expiry of ['all', 'next_expiry']) {
    const raw = msg.hiro_tail[expiry === 'all' ? 'single:any' : 'single:next'] ?? [];
    for (const part of ['calls', 'puts', 'total']) {
      const id = `${part}_${expiry}`;
      const points = raw.map(p => ({ time: p.time, c: (part === 'total' ? p.c : part === 'calls' ? p.call?.c : p.put?.c) ?? null }));
      const series = mergeTail(lines[id]?.series ?? [], points);
      lines[id] = { series, last_usd: lastOf(series)?.c ?? null };
    }
  }
  return { ...base, published_at: msg.published_at ?? base.published_at, hiro: msg.hiro ?? base.hiro, tide: msg.tide ?? base.tide,
    series: mergeTail(base.series ?? [], msg.tail), hiro_lines: lines,
    hiro_view: { ...view, series: rows, last_usd: end?.c ?? null, call_usd: end?.call?.c ?? null, put_usd: end?.put?.c ?? null } };
}

const subscribe = (cb: () => void) => panelStore.onChange(cb);

/** 只订阅一个标的：其他标的 / 全局数据更新时快照引用不变，组件不重渲染（patch 才换新对象）。 */
export function usePanelOf(ticker: string): TickerPanel {
  return useSyncExternalStore(subscribe, () => panelStore.get(ticker));
}

/** 当前标的的面板数据：挂载即拉一次，之后定时刷新 + WS 订阅。 */
export function usePanel(ticker: string): TickerPanel {
  const data = usePanelOf(ticker);
  useEffect(() => {
    let alive = true;
    const loadSlow = async () => {
      const [levels, exposures, em, signals, structure] = await Promise.all([
        safe(api.levels(ticker)), safe(api.exposures(ticker)), safe(api.em(ticker)), safe(api.signals(ticker)), safe(api.structure(ticker))]);
      if (alive) panelStore.patch(ticker, { levels, exposures, em, signals, ...(structure ? { structure } : {}) });
    };
    let flowRequest = 0;
    let latest: FlowTail | null = null;
    let loading = false;
    const loadFlow = async () => {
      const id = ++flowRequest;
      loading = true;
      const flow = await safe(api.flow(ticker, hiroQuery()));
      if (!alive || flowRequest !== id) return;
      loading = false;
      const current = panelStore.get(ticker).flow;
      if (current?.published_at !== undefined && flow?.published_at !== undefined
        && flow.published_at < current.published_at && flow.hiro_view?.mode === current.hiro_view?.mode
        && flow.hiro_view?.next_expiry === current.hiro_view?.next_expiry
        && flow.hiro_view?.all_trades === current.hiro_view?.all_trades) return;
      const merged = latest ? mergeLiveFlow(flow, latest) ?? flow : flow;
      panelStore.patch(ticker, { flow: merged });
      // 补拉后仍有 > 2 分钟断档（后端回补可能还没完成）：同一缺口 60 s 后再补一次，最多 2 次
      if (merged?.status === 'ok' && !merged.replay
        && gapHealer.shouldHeal(`hiro:${ticker}`, (merged.series ?? []).map(p => p.time))) {
        window.setTimeout(() => { if (alive) void loadFlow(); }, 60_000);
      }
    };
    const offItem = liveSocket.onItem(it => {
      if (!chartVisible() || it.ticker !== ticker || it.type !== 'flow' || !Array.isArray(it.tail) || !it.hiro_tail) return;
      latest = it as unknown as FlowTail;
      const prev = panelStore.get(ticker).flow;
      // 新推送与本地最后一点之间隔了 > 2 分钟（WS / 后端重启期间漏收）：不拼接，整段重拉历史
      const prevEnd = lastOf(prev?.series)?.time, tailStart = latest.tail[0]?.time;
      if (prevEnd !== undefined && tailStart !== undefined && tailStart - prevEnd > GAP_SEC && !loading
        && gapHealer.shouldHeal(`hiro-tail:${ticker}`, [prevEnd, tailStart])) {
        void loadFlow();
        return;
      }
      const flow = mergeLiveFlow(prev, latest);
      if (flow) { if (flow !== prev) panelStore.patch(ticker, { flow }); }
      else if (!loading) void loadFlow();
    });
    let offFlow = chartVisible() ? liveSocket.subscribe([`flow:${ticker}`]) : null;
    const offVis = onChartVisible(visible => {
      if (visible) { offFlow ??= liveSocket.subscribe([`flow:${ticker}`]); void loadFlow(); }
      else { offFlow?.(); offFlow = null; latest = null; }
    });
    const offStatus = liveSocket.onStatus(status => {
      if (status === 'open' && chartVisible() && !loading) void loadFlow();
    });
    const offHiro = onHiroChange(() => { void loadFlow(); });
    void loadSlow(); void loadFlow();
    const a = window.setInterval(loadSlow, POLL_TICKER_MS);
    const b = window.setInterval(loadFlow, POLL_FLOW_MS);
    const off = liveSocket.subscribe([`levels:${ticker}`, `em:${ticker}`, `signals:${ticker}`]);
    return () => { alive = false; window.clearInterval(a); window.clearInterval(b); off(); offHiro(); offItem(); offVis(); offStatus(); offFlow?.(); };
  }, [ticker]);
  return data;
}

/** 全局：feed-health / moc。 */
export function useGlobalPanel(): GlobalPanel {
  const g = useSyncExternalStore(subscribe, () => panelStore.global);
  useEffect(() => {
    let alive = true;
    const load = async () => {
      const [feed, moc] = await Promise.all([safe(api.feedHealth()), safe(api.moc())]);
      if (alive) panelStore.patchGlobal({ feed, moc, backendOk: feed !== null });
    };
    void load();
    const id = window.setInterval(load, POLL_GLOBAL_MS);
    return () => { alive = false; window.clearInterval(id); };
  }, []);
  return g;
}
