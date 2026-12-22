import type { ApiBar, CandleBar } from './types';
import { aggregateCoarse, etWallSecToUtcMs } from './ignitionProvider';
import { normVelaTf, type VelaSession } from './marketStore';
import { api } from '../services/api';
import { gapHealer } from './gapHeal';

/**
 * 1m K 线模型（无公式，纯数据搬运）：每个标的 = 最近若干交易日的 /api/klines 历史 + /ws `bar:{T}` 实时 upsert。
 *
 * - 后端 time 为分钟**末**标注；这里统一换成开盘时刻：time = label − 60，_start = time，_end = label。
 * - volume：数字才保留，其余一律 null（绝不当 0；SPX 恒为 null）。
 * - 周期：'1' 原样；其余（2/3/5/15/…/1D/1W）由 1m 聚合（aggregateCoarse，09:30 为锚）。
 * - 时段：regular 只留 09:30–16:00 的 K 线；extended 全部。
 */

export const HISTORY_DAYS = 10;   // 日线 / 4h 需要更长的 1m 历史；Key Levels 的前一交易日也依赖
const LIVE_PROTECT_S = 120;
const RTH_OPEN = 9 * 3600 + 30 * 60;
const RTH_CLOSE = 16 * 3600;

export function normalizeApiBar(b: ApiBar, hasVolume: boolean): CandleBar | null {
  const nums = [b.open, b.high, b.low, b.close];
  if (!Number.isFinite(b.time) || nums.some((x) => typeof x !== 'number' || !Number.isFinite(x))) return null;
  const end = Math.trunc(b.time);
  const start = end - 60;
  const volume = hasVolume && typeof b.volume === 'number' && Number.isFinite(b.volume) ? b.volume : null;
  return { time: start, open: b.open, high: b.high, low: b.low, close: b.close, volume, vwap: b.vwap ?? null,
    ohlc_valid: true, _startChartTs: start, _endChartTs: end };
}

/** 按 time 升序合并 / 覆盖（同一分钟以新的为准）。返回新数组。 */
export function upsertBars(bars: CandleBar[], incoming: CandleBar[]): CandleBar[] {
  if (!incoming.length) return bars;
  const last = bars[bars.length - 1];
  // 快路径：只更新最后一根 / 追加新的一根（实时推送的常态）
  if (incoming.length === 1 && last) {
    const b = incoming[0];
    if (b.time === last.time) return [...bars.slice(0, -1), b];
    if (b.time > last.time) return [...bars, b];
  }
  const m = new Map<number, CandleBar>();
  for (const b of bars) m.set(b.time, b);
  for (const b of incoming) m.set(b.time, b);
  return [...m.values()].sort((a, b) => a.time - b.time);
}

const sodOf = (t: number) => ((t % 86400) + 86400) % 86400;

export function filterSession(bars: CandleBar[], session: VelaSession): CandleBar[] {
  if (session === 'extended') return bars;
  return bars.filter((b) => { const s = sodOf(b.time); return s >= RTH_OPEN && s < RTH_CLOSE; });
}

export function displayBarsFor(bars1m: CandleBar[], velaTf: string, session: VelaSession): CandleBar[] {
  const base = filterSession(bars1m, session);
  const tf = normVelaTf(velaTf);
  return tf === '1' ? base : aggregateCoarse(base, tf);
}

function sameBar(a: CandleBar, b: CandleBar): boolean {
  return a.time === b.time && a.open === b.open && a.close === b.close &&
    a.high === b.high && a.low === b.low && a.volume === b.volume && a.vwap === b.vwap;
}

type Fn = () => void;

/** 单个标的的 1m 序列。load() 拉最近 HISTORY_DAYS 个交易日；applyLive() 接实时推送。 */
export class TickerSeries {
  bars: CandleBar[] = [];
  status: 'idle' | 'loading' | 'ready' | 'empty' | 'error' = 'idle';
  error = '';
  version = 0;
  private liveTime = -Infinity;
  private eventMs = -Infinity;
  private diagnosticAt = -Infinity;
  private subs = new Set<Fn>();
  private loading: Promise<void> | null = null;

  constructor(public ticker: string, public hasVolume: boolean) {}

  onChange(fn: Fn): Fn { this.subs.add(fn); return () => { this.subs.delete(fn); }; }
  private emit() { this.version++; this.subs.forEach((f) => f()); }

  load(signal?: AbortSignal): Promise<void> {
    if (this.loading) return this.loading;
    this.status = 'loading';
    this.loading = (async () => {
      try {
        const days = (await api.klineDays(this.ticker, signal)).slice(-HISTORY_DAYS);
        const chunks = await Promise.all(days.map((d) => api.klines(this.ticker, d, signal)));
        const hist: CandleBar[] = [];
        for (const c of chunks) for (const b of c.bars) { const n = normalizeApiBar(b, this.hasVolume); if (n) hist.push(n); }
        // 加载期间已到的实时 K 线以实时为准
        this.bars = upsertBars(hist.sort((a, b) => a.time - b.time), this.bars);
        this.status = this.bars.length ? 'ready' : 'empty';
        this.healGaps();
      } catch (e) {
        if ((e as Error).name === 'AbortError') { this.loading = null; this.status = 'idle'; return; }
        this.status = 'error';
        this.error = e instanceof Error ? e.message : String(e);
      }
      this.emit();
    })();
    return this.loading;
  }

  /** 断线重连后补拉最近一个交易日（断线期间漏收的分钟 + 后端已补齐的缺口），按时间 upsert，实时值不被旧值覆盖。 */
  async resync(signal?: AbortSignal): Promise<number> {
    if (this.status !== 'ready' && this.status !== 'empty') return 0;
    try {
      const before = this.bars;
      const days = await api.klineDays(this.ticker, signal);
      const day = days[days.length - 1];
      if (!day) return 0;
      const r = await api.klines(this.ticker, day, signal);
      return this.mergeHistory(r.bars, before, true);
    } catch { return 0; }
  }

  /** 后端刚补齐某日 K 线（WS `klines:{T}`）：重取该日并整日覆盖（历史定稿优先于图上的半根 / 缺口）。 */
  async reloadDay(day: string): Promise<void> {
    if (this.loading) await this.loading;
    try {
      const before = this.bars;
      const r = await api.klines(this.ticker, day);
      this.mergeHistory(r.bars, before);
    } catch { /* 下次补齐 / 重连再取 */ }
  }

  private mergeHistory(raw: ApiBar[], before: CandleBar[], missingOnly = false): number {
    const old = new Map(before.map(b => [b.time, b]));
    const current = new Map(this.bars.map(b => [b.time, b]));
    const fresh: CandleBar[] = [];
    for (const row of raw) {
      const b = normalizeApiBar(row, this.hasVolume);
      if (!b) continue;
      const existing = current.get(b.time);
      // Preserve live tail and any replacement received during the HTTP request.
      // 最近两分钟（liveTime 起算）内图上已有的 bar 一律以实时为准：REST 快照 / 补齐结果可能落后于内存（入库队列、
      // 补缺只读已落库数据），不得倒灌覆盖刚收到的实时 bar。
      const recentLive = Number.isFinite(this.liveTime) && b.time >= this.liveTime - LIVE_PROTECT_S &&
        etWallSecToUtcMs(this.liveTime + 60) > Date.now() - 5 * 60_000; // 仅当实时流确在进行（历史日回放不受影响）
      if (existing && (missingOnly || recentLive || (b.time === this.liveTime && etWallSecToUtcMs(b.time + 60) > Date.now()) || existing !== old.get(b.time) || sameBar(existing, b))) continue;
      fresh.push(b);
    }
    if (!fresh.length) return 0;
    this.bars = upsertBars(this.bars, fresh);
    this.status = 'ready';
    this.emit();
    return fresh.length;
  }

  /** 最近一日常规时段内相邻 K 线间隔 > 2 分钟（重启 / 断线留下的缺口）→ 重取该日一次（每个缺口最多 2 次）。 */
  private healGaps(): void {
    const last = this.bars[this.bars.length - 1];
    if (!last || this.status === 'loading') return;
    const day = Math.floor(last.time / 86400);
    const times: number[] = [];
    for (let i = this.bars.length - 1; i >= 0 && Math.floor(this.bars[i].time / 86400) === day; i--) times.push(this.bars[i].time);
    times.reverse();
    if (gapHealer.shouldHeal(`kline:${this.ticker}`, times)) void this.reloadDay(new Date(day * 86_400_000).toISOString().slice(0, 10));
  }

  applyLive(raw: ApiBar): void {
    const b = normalizeApiBar(raw, this.hasVolume);
    if (!b) return;
    if (b.time < this.liveTime) return;
    const previousEventMs = b.time > this.liveTime ? -Infinity : this.eventMs;
    if ((raw.event_ms ?? -Infinity) < previousEventMs) return;
    const last = this.bars[this.bars.length - 1];
    if (last?.time === b.time) {
      const shrink = b.low > last.low || b.high < last.high;
      const spike = (last.low - b.low) / Math.max(last.open, last.close) > .0015;
      if ((shrink || spike) && Date.now() - this.diagnosticAt >= 5000) {
        this.diagnosticAt = Date.now();
        console.warn('bar_transition', { ticker: this.ticker, source: raw.src, msg_type: raw.msg_type,
          bar_time: raw.time, prev_ohlc: last, new_ohlc: b, volume: raw.volume,
          recv_ts_ms: raw.recv_ts_ms ?? Date.now(), event_ts_ms: raw.event_ts_ms, stage: 'ws' });
      }
    }
    if (raw.msg_type && raw.authoritative !== true) return;
    if (last && last.time === b.time && raw.authoritative === false && (b.low > last.low || b.high < last.high)) return;
    this.liveTime = b.time;
    this.eventMs = raw.event_ms ?? -Infinity;
    if (last && sameBar(last, b)) return;
    this.bars = upsertBars(this.bars, [b]);
    this.healGaps();
    // 历史还没到：先并入、不通知。否则图表会按这一根建视窗，历史到达后仍停在一两根的放大状态
    if (this.status === 'loading') return;
    this.status = 'ready';
    this.emit();
  }
}

export class MarketData {
  private series = new Map<string, TickerSeries>();
  get(ticker: string, hasVolume: boolean): TickerSeries {
    let s = this.series.get(ticker);
    if (!s) { s = new TickerSeries(ticker, hasVolume); this.series.set(ticker, s); }
    s.hasVolume = hasVolume;
    return s;
  }
  peek(ticker: string): TickerSeries | undefined { return this.series.get(ticker); }
}

export const marketData = new MarketData();
