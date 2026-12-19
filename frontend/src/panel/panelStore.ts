import { useEffect, useSyncExternalStore } from 'react';
import { api } from '../services/api';
import { liveSocket } from '../services/ws';
import { hiroQuery, onHiroChange } from '../indicators/hiro';
import { loadTerminal, retainPanel, saveTerminal } from './terminal';
import type { EmResp, ExposuresResp, FeedHealthResp, FlowResp, LevelsResp, MocResp, SignalsResp, StructureResp } from './types';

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
    const loadFlow = async () => { const flow = await safe(api.flow(ticker, hiroQuery())); if (alive) panelStore.patch(ticker, { flow }); };
    const offHiro = onHiroChange(() => { void loadFlow(); });
    void loadSlow(); void loadFlow();
    const a = window.setInterval(loadSlow, POLL_TICKER_MS);
    const b = window.setInterval(loadFlow, POLL_FLOW_MS);
    const off = liveSocket.subscribe([`levels:${ticker}`, `em:${ticker}`, `signals:${ticker}`]);
    return () => { alive = false; window.clearInterval(a); window.clearInterval(b); off(); offHiro(); };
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
