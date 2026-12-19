import { createContext, useContext, useEffect, useRef, useState } from 'react';
import { liveSocket } from '../services/ws';
import type { ExposuresResp, FeedRow, LadderResp, LevelsResp, SignalEvent, SurfaceResp } from './types';

/**
 * 工作台新增面板（STRIKE LADDER / IV SKEW / GEX BY STRIKE / 信号雷达 / FEED · PLAYBOOK）的纯函数与轮询钩子。
 * 规则：缺数据一律「—」或「无数据源」，不造值；后端口径原样透传到 title 提示。
 */

/**
 * WebSocket 实时驱动：订阅 topic（如 `flow:SPY`），每收到一条推送返回值 +1（节流 throttleMs）。
 * 夜航社 flow 推送到达后端 → 后端每秒 publish flow:{T} → 这里触发 FEED / STRIKE LADDER 立即重取，不必等轮询。
 */
/**
 * 面板是否处于可见视图（主图页被切走时为 false）：轮询与 WS 订阅暂停，切回时立即补拉一次。默认 true（其他页面不受影响）。
 */
export const PanelActive = createContext(true);

/** deps 浅比较变化计数（区分「依赖变了 → 清空重拉」与「只是重新激活 → 保留旧值补拉」）。 */
function useDepsVersion(deps: unknown[]): number {
  const ref = useRef<{ deps: unknown[]; v: number }>({ deps, v: 0 });
  const prev = ref.current.deps;
  if (prev.length !== deps.length || prev.some((d, i) => !Object.is(d, deps[i]))) ref.current = { deps, v: ref.current.v + 1 };
  return ref.current.v;
}

export function useLiveKick(topic: string | null, throttleMs = 2000): number {
  const [n, setN] = useState(0);
  const active = useContext(PanelActive);
  useEffect(() => {
    if (!topic || !active) return undefined;
    const [type, ticker] = topic.split(':');
    let last = 0;
    let timer = 0;
    const off = liveSocket.subscribe([topic]);
    const offItem = liveSocket.onItem((it) => {
      if (it.type !== type || it.ticker !== ticker) return;
      const now = Date.now();
      if (now - last >= throttleMs) { last = now; setN((x) => x + 1); return; }
      if (!timer) timer = window.setTimeout(() => { timer = 0; last = Date.now(); setN((x) => x + 1); }, throttleMs - (now - last));
    });
    return () => { off(); offItem(); window.clearTimeout(timer); };
  }, [topic, throttleMs, active]);
  return n;
}

export type PollState = 'loading' | 'ok' | 'error' | 'timeout';
/** 单次请求超时保护（毫秒）：超过即显示「请求超时」，请求本身晚到仍会更新数据。 */
export const POLL_TIMEOUT_MS = 3000;

export function withTimeout<T>(p: Promise<T>, ms = POLL_TIMEOUT_MS): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const id = setTimeout(() => reject(new Error('timeout')), ms);
    p.then((v) => { clearTimeout(id); resolve(v); }, (e) => { clearTimeout(id); reject(e); });
  });
}

/** 面板空态文案：绝不一直停在「加载中…」。 */
export function pollMsg(state: PollState, err: string | null): string {
  if (state === 'timeout') return '请求超时（>3 s），后台自动重试中';
  if (state === 'error') return `接口错误${err ? `：${err}` : ''}，自动重试中`;
  return '加载中…';
}

/**
 * 定时拉取：挂载与 deps 变化时立即拉一次；kick 变化（WS 推送）时也立即重拉但不清空旧值。
 * 3 s 未返回 → state=timeout；失败 → state=error 且保留上次成功的数据。
 */
export function usePollState<T>(fn: () => Promise<T>, deps: unknown[], ms: number, kick = 0): { v: T | null; state: PollState; err: string | null; reload: () => void } {
  const [st, setSt] = useState<{ v: T | null; state: PollState; err: string | null }>({ v: null, state: 'loading', err: null });
  const ref = useRef(fn);
  ref.current = fn;
  const gen = useRef(0);
  const run = useRef<() => void>(() => undefined);
  const active = useContext(PanelActive);
  const ver = useDepsVersion(deps);
  const shownVer = useRef(-1);
  useEffect(() => {
    if (!active) { run.current = () => undefined; return undefined; }   // 隐藏：不轮询，保留上次数据
    const g = ++gen.current;
    if (shownVer.current !== ver) { shownVer.current = ver; setSt({ v: null, state: 'loading', err: null }); }
    const load = () => {
      const tm = window.setTimeout(() => { if (gen.current === g) setSt((s) => (s.state === 'ok' ? s : { ...s, state: 'timeout' })); }, POLL_TIMEOUT_MS);
      ref.current().then(
        (r) => { window.clearTimeout(tm); if (gen.current === g) setSt({ v: r, state: 'ok', err: null }); },
        (e: unknown) => { window.clearTimeout(tm); if (gen.current === g) setSt((s) => ({ v: s.v, state: s.v === null ? 'error' : s.state, err: e instanceof Error ? e.message : String(e) })); },
      );
    };
    run.current = load;
    load();
    const id = window.setInterval(load, ms);
    return () => { gen.current++; window.clearInterval(id); };
  }, [ver, active]);
  useEffect(() => { if (kick) run.current(); }, [kick]);
  return { ...st, reload: () => run.current() };
}

/** 兼容旧调用：只取数据。 */
export function usePoll<T>(fn: () => Promise<T>, deps: unknown[], ms: number, kick = 0): T | null {
  return usePollState(fn, deps, ms, kick).v;
}

/** 紧凑美元：$1.20M / $319.1K / $940。 */
export function fmtUsdK(v: unknown, signed = false): string {
  if (typeof v !== 'number' || !Number.isFinite(v)) return '—';
  const sign = v < 0 ? '-' : signed && v > 0 ? '+' : '';
  const a = Math.abs(v);
  if (a >= 1e9) return `${sign}$${(a / 1e9).toFixed(2)}B`;
  if (a >= 1e6) return `${sign}$${(a / 1e6).toFixed(2)}M`;
  if (a >= 1e3) return `${sign}$${(a / 1e3).toFixed(1)}K`;
  return `${sign}$${a.toFixed(0)}`;
}

export function fmtInt(v: unknown): string {
  return typeof v === 'number' && Number.isFinite(v) ? Math.round(v).toLocaleString('en-US') : '—';
}

export function fmtPct(v: unknown, digits = 2, signed = false): string {
  if (typeof v !== 'number' || !Number.isFinite(v)) return '—';
  return `${signed && v > 0 ? '+' : ''}${v.toFixed(digits)}%`;
}

// ------------------------------------------------------------------ STRIKE LADDER

export interface LadderView {
  rows: Array<{ strike: number; cl: string; cr: string; pl: string; pr: string; cw: number; pw: number; atm: boolean; big: number }>;
  /** 现价分隔线插在 rows[splitAt] 之前（行按行权价降序）；-1 = 不画 */
  splitAt: number;
}

/** 阶梯行：Call 条从右向左、Put 条从左向右，宽度按全表最大值归一（0–1）。OI 模式用 OI 代替权利金/张数。 */
export function ladderView(r: LadderResp | null): LadderView {
  if (!r || r.status !== 'ok' || !r.rows.length) return { rows: [], splitAt: -1 };
  const oi = r.mode === 'oi';
  const cv = (x: LadderResp['rows'][number]) => (oi ? x.call_oi : x.call_prem) ?? 0;
  const pv = (x: LadderResp['rows'][number]) => (oi ? x.put_oi : x.put_prem) ?? 0;
  const max = Math.max(1e-9, ...r.rows.map((x) => Math.max(cv(x), pv(x))));
  const rows = r.rows.map((x) => ({
    strike: x.strike,
    cl: oi ? fmtInt(x.call_oi) : fmtUsdK(x.call_prem), cr: oi ? 'OI' : `${fmtInt(x.call_vol)} VOL`,
    pl: oi ? fmtInt(x.put_oi) : fmtUsdK(x.put_prem), pr: oi ? 'OI' : `${fmtInt(x.put_vol)} VOL`,
    cw: cv(x) / max, pw: pv(x) / max, atm: r.atm === x.strike, big: (x.call_big ?? 0) + (x.put_big ?? 0),
  }));
  const spot = r.spot;
  const splitAt = typeof spot === 'number' ? rows.findIndex((x) => x.strike <= spot) : -1;
  return { rows, splitAt };
}

// ------------------------------------------------------------------ IV SKEW

export interface SkewView { expiry: string | null; atm: number | null; rr25: number | null; bf25: number | null; coverage: number | null }

/** module3-5 §3.2：取最近一条 ok 切片的 eSSVI 九点网格读数；COVERAGE 规格未定义 → null（界面「—」）。 */
export function skewView(s: SurfaceResp | null): SkewView | null {
  if (!s || s.status !== 'ok') return null;
  const sl = (s.slices ?? []).find((x) => x.status === 'ok' && x.skew);
  if (!sl?.skew) return null;
  const n = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) ? v : null);
  return { expiry: sl.expiry, atm: n(sl.skew.atm_iv), rr25: n(sl.skew.rr25), bf25: n(sl.skew.bf25), coverage: null };
}

// ------------------------------------------------------------------ GEX BY STRIKE

export interface GexRow { strike: number; call: number | null; put: number | null; net: number | null; cw: number; pw: number }

/**
 * 行权价对称表。Moomoo 链（module1 五种敞口）后端只给净 GEX（gex_usd_1pct）时：净值 > 0 放 Call 列、< 0 放 Put 列，
 * 并在 basis 里注明；SPX 用 dealer-gex 节点 net_gex_usd（供应商口径）同样处理。不拆分出不存在的 Call/Put 分量。
 */
export function gexRows(exp: ExposuresResp | null, lv: LevelsResp | null, spot: number | null, n = 12): { rows: GexRow[]; splitAt: number; basis: string } {
  let pairs: Array<[number, number]> = [];
  let basis = '';
  const bs = exp?.by_strike;
  if (bs?.strike?.length && bs.gex_usd_1pct) {
    pairs = bs.strike.map((k, i) => [k, bs.gex_usd_1pct![i] ?? 0] as [number, number]);
    basis = bs.basis ?? 'module1 净 GEX（$ / 1%）';
  } else if (lv?.nodes?.length) {
    pairs = lv.nodes.filter((x) => typeof x.net_gex_usd === 'number').map((x) => [x.strike, x.net_gex_usd as number]);
    basis = 'dealer-gex 节点 net_gex_usd（供应商口径）';
  }
  if (!pairs.length) return { rows: [], splitAt: -1, basis };
  pairs.sort((a, b) => b[0] - a[0]);
  if (spot !== null) {
    const below = pairs.filter((p) => p[0] <= spot).slice(0, n / 2);
    const above = pairs.filter((p) => p[0] > spot).slice(-n / 2);
    pairs = [...above, ...below];
  } else {
    pairs = [...pairs].sort((a, b) => Math.abs(b[1]) - Math.abs(a[1])).slice(0, n).sort((a, b) => b[0] - a[0]);
  }
  const max = Math.max(1e-9, ...pairs.map((p) => Math.abs(p[1])));
  const rows = pairs.map(([k, g]) => ({ strike: k, net: g, call: g > 0 ? g : null, put: g < 0 ? g : null, cw: g > 0 ? g / max : 0, pw: g < 0 ? -g / max : 0 }));
  return { rows, splitAt: spot === null ? -1 : rows.findIndex((r) => r.strike <= spot), basis };
}

// ------------------------------------------------------------------ FEED 过滤

export type FeedFilter = 'all' | 'call' | 'put' | 'big';
export function filterFeed(rows: FeedRow[], f: FeedFilter): FeedRow[] {
  if (f === 'call') return rows.filter((r) => r.right === 'C');
  if (f === 'put') return rows.filter((r) => r.right === 'P');
  if (f === 'big') return rows.filter((r) => r.prem > 50_000);
  return rows;
}

export function sideLabel(r: FeedRow): { text: string; tone: 'up' | 'down' | 'mute' } {
  if (r.side === null) return { text: '—', tone: 'mute' };
  if (r.side === 0) return { text: '中性', tone: 'mute' };
  const buy = r.side > 0;
  return { text: `${buy ? '买' : '卖'}${r.right === 'C' ? 'C' : 'P'}`, tone: buy === (r.right === 'C') ? 'up' : 'down' };
}

/** 美东时间 HH:MM:SS（事件 ts 为 UTC 秒）。 */
export function etClock(tsSec: number): string {
  return new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', hourCycle: 'h23', hour: '2-digit', minute: '2-digit', second: '2-digit' })
    .format(new Date(tsSec * 1000));
}

/** 事件按时间倒序（新的在上）。 */
export function latestFirst(ev: SignalEvent[] | undefined, max = 60): SignalEvent[] {
  return [...(ev ?? [])].sort((a, b) => b.ts - a.ts).slice(0, max);
}
