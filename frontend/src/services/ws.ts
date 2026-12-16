import type { ApiBar } from '../chart/types';

/**
 * /ws 客户端（协议见 backend/app/main.py）：
 *   发 {"op":"subscribe","topics":["bar:SPY"]} / {"op":"unsubscribe",...}
 *   收 {"type":"subscribed"} 与 {"type":"batch","items":[{type:"bar",ticker,bar}, {type:"quote",...}, ...]}
 * 断线指数退避重连（0.5 s → 10 s），重连后自动重新订阅。消息解析失败只丢这一条，不抛到 React。
 */
export type WsStatus = 'connecting' | 'open' | 'closed';

export interface BarMsg { type: 'bar'; ticker: string; bar: ApiBar }
export interface QuoteMsg { type: 'quote'; ticker: string; quote: Record<string, unknown> }
export type WsItem = BarMsg | QuoteMsg | { type: string; ticker?: string; [k: string]: unknown };

type ItemFn = (item: WsItem) => void;
type StatusFn = (s: WsStatus) => void;

export function wsUrl(path = '/ws'): string {
  const override = import.meta.env.VITE_WS_BASE as string | undefined;
  if (override) return `${override}${path}`;
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${proto}//${location.host}${path}`;
}

export class LiveSocket {
  private ws: WebSocket | null = null;
  private topics = new Map<string, number>(); // 引用计数：多个组件订阅同一主题
  private items = new Set<ItemFn>();
  private statusFns = new Set<StatusFn>();
  private retry = 0;
  private timer: number | null = null;
  private closed = false;
  status: WsStatus = 'closed';

  constructor(private url = wsUrl()) {}

  start(): void {
    this.closed = false;
    this.connect();
  }

  stop(): void {
    this.closed = true;
    if (this.timer !== null) window.clearTimeout(this.timer);
    this.ws?.close();
    this.ws = null;
  }

  onItem(fn: ItemFn): () => void { this.items.add(fn); return () => { this.items.delete(fn); }; }
  onStatus(fn: StatusFn): () => void { this.statusFns.add(fn); fn(this.status); return () => { this.statusFns.delete(fn); }; }

  subscribe(topics: string[]): () => void {
    const fresh = topics.filter((t) => { const n = this.topics.get(t) ?? 0; this.topics.set(t, n + 1); return n === 0; });
    if (fresh.length) this.send({ op: 'subscribe', topics: fresh });
    return () => {
      const gone = topics.filter((t) => { const n = (this.topics.get(t) ?? 1) - 1; if (n <= 0) { this.topics.delete(t); return true; } this.topics.set(t, n); return false; });
      if (gone.length) this.send({ op: 'unsubscribe', topics: gone });
    };
  }

  private setStatus(s: WsStatus) { this.status = s; this.statusFns.forEach((f) => f(s)); }

  private send(msg: unknown) {
    if (this.ws?.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify(msg));
  }

  private connect() {
    if (this.closed) return;
    this.setStatus('connecting');
    let ws: WebSocket;
    try { ws = new WebSocket(this.url); } catch { this.schedule(); return; }
    this.ws = ws;
    ws.onopen = () => {
      this.retry = 0;
      this.setStatus('open');
      if (this.topics.size) this.send({ op: 'subscribe', topics: [...this.topics.keys()] });
    };
    ws.onmessage = (ev) => {
      let msg: { type?: string; items?: WsItem[] };
      try { msg = JSON.parse(String(ev.data)); } catch { return; }
      if (msg.type !== 'batch' || !Array.isArray(msg.items)) return;
      for (const it of msg.items) this.items.forEach((f) => { try { f(it); } catch (e) { console.warn('ws item handler', e); } });
    };
    ws.onclose = () => { if (this.ws === ws) { this.ws = null; this.setStatus('closed'); this.schedule(); } };
    ws.onerror = () => { /* onclose 会接着触发 */ };
  }

  private schedule() {
    if (this.closed) return;
    const delay = Math.min(10_000, 500 * 2 ** this.retry++);
    this.timer = window.setTimeout(() => this.connect(), delay);
  }
}

/** 全应用共享一条连接。 */
export const liveSocket = new LiveSocket();
