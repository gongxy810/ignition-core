import type { BarRange, DataProvider, OHLCV, SymbolDescriptor, SymbolInfo } from '@luxalgo/vela';
import type { CandleBar, TickerInfo } from './types';
import { VELA_TIMEFRAMES, marketKey, normVelaTf, tickerOf, type VelaSession } from './marketStore';
import { gapBar, missingSlots } from './barGaps';

/**
 * Ignition 的 Vela 数据源。
 *
 * K 线不由这里另外请求：VelaChart 从 chart/marketData（本机后端 /api/klines + /ws `bar:{T}`）算好后
 * publish 进来，这里只做格式转换和推送。因此不会新增任何夜航社或 MooMoo 请求。
 *
 * 图表要哪个标的 / 周期 / 时段（顶栏选品种、选周期、设置里切 RTH/ETH），都通过 getBars 的参数告诉这里；
 * onDemand 把它转告 React 侧，React 再按需算好 publish 回来。
 *
 * 成交量：SymbolInfo.volume 取后端 /api/tickers 的 has_volume；无成交量的标的（SPX）K 线不带 volume 字段。
 */

const DESCRIPTIONS: Record<string, string> = {
  SPX: 'S&P 500 指数（夜航社 index-price，无成交量）',
  SPY: 'SPDR S&P 500 ETF（MooMoo OpenD）',
  QQQ: 'Invesco QQQ（MooMoo OpenD）',
};

/** /api/tickers 返回后由 App 写入；Vela 的品种列表、symbol facts 都从这里取。 */
export const tickerMeta = new Map<string, TickerInfo>();

export function setTickerMeta(list: TickerInfo[]): void {
  tickerMeta.clear();
  for (const t of list) tickerMeta.set(t.ticker, t);
}

export const hasVolume = (ticker: string): boolean => tickerMeta.get(tickerOf(ticker))?.has_volume ?? tickerOf(ticker) !== 'SPX';

function symbolDescriptors(): SymbolDescriptor[] {
  return [...tickerMeta.values()].map((t) => ({
    ticker: t.ticker,
    description: DESCRIPTIONS[t.ticker] ?? (t.moomoo_code ? `${t.ticker}（MooMoo OpenD）` : t.ticker),
    type: t.moomoo_code ? 'fund' : 'index',
  }));
}

/** 我们的周期 → Vela 周期（数字 = 分钟）。 */
export const TF_TO_VELA: Record<string, string> = { '1m': '1', '2m': '2', '3m': '3', '5m': '5' };

const etFmt = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York', hourCycle: 'h23',
  year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit',
});
/** 某个真实时刻美东相对 UTC 的偏移（毫秒，夏令时 -4h，冬令时 -5h）。 */
function etOffsetMs(utcMs: number): number {
  const p: Record<string, number> = {};
  for (const part of etFmt.formatToParts(new Date(utcMs))) if (part.type !== 'literal') p[part.type] = Number(part.value);
  return Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second) - Math.floor(utcMs / 1000) * 1000;
}

/** 后端的 K 线时间是「美东挂钟时间当作 UTC」的秒数；换成真实的 epoch 毫秒。 */
const utcCache = new Map<number, number>();
export function etWallSecToUtcMs(wallSec: number): number {
  const cached = utcCache.get(wallSec);
  if (cached !== undefined) return cached;
  const wall = wallSec * 1000;
  let utc = wall - etOffsetMs(wall + 5 * 3600_000);
  utc = wall - etOffsetMs(utc);
  if (utcCache.size >= 32768) utcCache.clear();
  utcCache.set(wallSec, utc);
  return utc;
}

type ChartBar = CandleBar & { _startChartTs?: number; _endChartTs?: number };

/** 一根看板 K 线在 Vela 里的 time：开盘时刻的 epoch 毫秒（buildDisplayBars 已对齐收盘标注）。 */
export function velaTimeOf(b: CandleBar): number {
  return etWallSecToUtcMs((b as ChartBar)._startChartTs ?? b.time);
}

/**
 * 看板 K 线 → Vela 的 OHLCV。stabilize-1207 §3：同一美东日 09:30–16:00 内相邻 K 线之间缺的周期补「缺口占位」
 * （OHLC = NaN，Vela 不画），缺口在图上占真实的时间宽度，两边的 K 线不再挨在一起；叠加层把占位画成灰条并在那里断线。
 */
export function toVelaBars(bars: CandleBar[]): OHLCV[] {
  const out: OHLCV[] = [];
  let prev: ChartBar | null = null;
  for (const b of bars as ChartBar[]) {
    if (b.ohlc_valid === false) continue; // 旧版画成空白占位的残缺聚合桶，这里同样不画（算作缺口）
    if (prev) {
      const ps = prev._startChartTs ?? prev.time, pe = prev._endChartTs ?? ps + 60;
      for (const w of missingSlots(pe, b._startChartTs ?? b.time, pe - ps)) out.push(gapBar(etWallSecToUtcMs(w)));
    }
    prev = b;
    const bar: OHLCV = { time: velaTimeOf(b), open: b.open, high: b.high, low: b.low, close: b.close };
    if (typeof b.volume === 'number' && Number.isFinite(b.volume)) bar.volume = b.volume; // null 不写：绝不当 0
    out.push(bar);
  }
  return out;
}

/**
 * 2 分钟及以上的周期：把 1 分钟看板 K 线按美东挂钟聚合（纯聚合，无公式）。time 为美东挂钟秒。
 * - 日内周期按时段分段、段内以段首为锚，桶不跨 09:30 / 16:00 边界：盘前 04:00–09:30、常规 09:30–16:00、盘后 16:00 起。
 *   例：1h = 09:30–10:30 … 15:30–16:00（最后一根 30 分钟）；4h = 09:30–13:30、13:30–16:00；盘前 4h = 04:00–08:00、08:00–09:30。
 * - 日线 / 周线只用常规时段（09:30–16:00）的 1 分钟 K 线，按美东交易日 / 周一起算的周归并；盘前、盘后 K 线不进入日线 OHLC。
 * 只取 OHLC 和成交量；流向字段不聚合（这些周期上不画流向）。
 */
export const SESSION_PRE = 4 * 3600, SESSION_OPEN = 9 * 3600 + 30 * 60, SESSION_CLOSE = 16 * 3600;
export function aggregateCoarse(bars1m: CandleBar[], velaTf: string): CandleBar[] {
  const tf = normVelaTf(velaTf);
  const DAY = 86400;
  const daily = tf === '1D' || tf === '1W';
  const bucketOf = (start: number): [number, number] | null => {
    const dayStart = Math.floor(start / DAY) * DAY, sod = start - dayStart;
    if (daily) {
      if (sod < SESSION_OPEN || sod >= SESSION_CLOSE) return null;       // 日线 / 周线只取常规时段
      if (tf === '1D') return [dayStart, dayStart + DAY];
      const day = Math.floor(start / DAY);
      const monday = (day - ((day + 3) % 7)) * DAY;                       // 1970-01-01 是周四
      return [monday, monday + 7 * DAY];
    }
    const n = Number(tf) * 60;
    const [a, z] = sod < SESSION_OPEN ? [SESSION_PRE, SESSION_OPEN] : sod < SESSION_CLOSE ? [SESSION_OPEN, SESSION_CLOSE] : [SESSION_CLOSE, DAY];
    const s = a + Math.floor((sod - a) / n) * n;
    return [dayStart + s, dayStart + Math.min(s + n, z)];
  };
  const out: CandleBar[] = [];
  let cur: ChartBar | null = null;
  for (const raw of bars1m as ChartBar[]) {
    if (raw.ohlc_valid === false) continue;
    const bk = bucketOf(raw._startChartTs ?? raw.time);
    if (!bk) continue;
    const [bs, be] = bk;
    if (!cur || cur._startChartTs !== bs) {
      cur = { ...raw, time: bs, open: raw.open, high: raw.high, low: raw.low, close: raw.close, volume: raw.volume, ohlc_valid: true, _startChartTs: bs, _endChartTs: be } as ChartBar;
      out.push(cur);
    } else {
      cur.high = Math.max(cur.high, raw.high);
      cur.low = Math.min(cur.low, raw.low);
      cur.close = raw.close;
      cur.volume = cur.volume == null && raw.volume == null ? null : (cur.volume ?? 0) + (raw.volume ?? 0);
    }
  }
  return out;
}

export interface MarketDemand { ticker: string; tf: string; session: VelaSession }

type Listener = (bar: OHLCV) => void;
// Object.is：缺口占位的 NaN 与自身相等，不会被当成变化
const same = (a: OHLCV, b: OHLCV) =>
  a.time === b.time && Object.is(a.open, b.open) && Object.is(a.high, b.high) && Object.is(a.low, b.low) && Object.is(a.close, b.close) && a.volume === b.volume;
const sessionOf = (s: unknown): VelaSession => (s === 'regular' ? 'regular' : 'extended');

export class IgnitionProvider implements DataProvider {
  private series = new Map<string, OHLCV[]>();
  private waiters = new Map<string, Array<() => void>>();
  private listeners = new Map<string, Set<Listener>>();
  /** 图表要了一个还没有数据的市场（或切到了别的市场）：React 侧据此切标的 / 周期 / 时段。 */
  onDemand: ((d: MarketDemand) => void) | null = null;

  /**
   * 推入一个标的/周期/时段的完整 K 线。返回 'tail' 表示只是末尾变化，已通过 subscribe 推给图表；
   * 'init' 是首批数据；'reset' 表示序列有结构变化（历史回补、过滤口径变了），调用方需要让图表重新取数。
   */
  publish(ticker: string, velaTf: string, session: VelaSession, bars: OHLCV[]): 'init' | 'tail' | 'reset' | 'same' {
    const k = marketKey(ticker, velaTf, session);
    const prev = this.series.get(k);
    this.series.set(k, bars);
    const wait = this.waiters.get(k);
    if (wait) { this.waiters.delete(k); wait.forEach((w) => w()); }
    if (!prev || !prev.length) return 'init';
    // 末尾最多变动/新增 2 根，其余逐根相同 → 走增量推送
    const keep = Math.max(0, prev.length - 2);
    if (bars.length < prev.length || bars.length > prev.length + 2) return 'reset';
    for (let i = 0; i < keep; i++) if (!same(prev[i], bars[i])) return 'reset';
    let changed = false;
    const subs = this.listeners.get(k);
    for (let i = Math.max(0, keep); i < bars.length; i++) {
      if (prev[i] && same(prev[i], bars[i])) continue;
      changed = true;
      subs?.forEach((fn) => fn(bars[i]));
    }
    return changed ? 'tail' : 'same';
  }

  async getBars(ticker: string, timeframe: string, range: BarRange): Promise<OHLCV[]> {
    const session = sessionOf((range as BarRange & { session?: string }).session);
    const k = marketKey(ticker, timeframe, session);
    this.onDemand?.({ ticker: tickerOf(ticker), tf: normVelaTf(timeframe), session });
    if (!this.series.has(k)) {
      // 首次加载：等 React 侧算好第一批（最多 15 秒），不在这里另发请求
      await new Promise<void>((resolve) => {
        const list = this.waiters.get(k) ?? [];
        list.push(resolve);
        this.waiters.set(k, list);
        window.setTimeout(resolve, 15000);
      });
    }
    const all = this.series.get(k) ?? [];
    const to = range.to ?? Number.POSITIVE_INFINITY;
    const from = range.from ?? Number.NEGATIVE_INFINITY;
    let win = all.filter((b) => b.time >= from && b.time <= to);
    if (range.limit && win.length > range.limit) win = win.slice(win.length - range.limit);
    return win;
  }

  subscribe(ticker: string, timeframe: string, onBar: Listener, opts?: { session?: string }) {
    const k = marketKey(ticker, timeframe, sessionOf(opts?.session));
    const set = this.listeners.get(k) ?? new Set<Listener>();
    set.add(onBar);
    this.listeners.set(k, set);
    // getBars 返回到 subscribe 注册之间推来的末尾 K 线会丢；注册时补发最后 3 根（同一时间的 K 线会被替换，重复无害）
    const cur = this.series.get(k);
    if (cur?.length) queueMicrotask(() => cur.slice(-3).forEach((b) => { if (set.has(onBar)) onBar(b); }));
    return () => { set.delete(onBar); };
  }

  async listSymbols(): Promise<SymbolDescriptor[]> {
    return symbolDescriptors();
  }

  async getSymbolInfo(ticker: string): Promise<SymbolInfo | undefined> {
    const t = tickerOf(ticker);
    const d = symbolDescriptors().find((s) => s.ticker === t);
    if (!d) return undefined;
    return {
      ticker: t,
      description: d.description,
      type: d.type,
      currency: 'USD',
      timezone: 'America/New_York',
      session: '0930-1600',
      session_extended: '0400-2000',
      mintick: 0.01,
      timeframes: { finest: '1', default: '1', list: VELA_TIMEFRAMES },
      volume: hasVolume(t), // 后端 has_volume；SPX 现金指数没有成交量
      price_source: t === 'SPX' ? '夜航社 index-price（1m 由逐笔合成）/ 本地历史' : 'MooMoo OpenD',
    };
  }
}
