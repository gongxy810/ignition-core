import type { CandleBar } from './types';

/**
 * Vela 原生指标（EMA 13/48/200、Liquidity Paradigm）读取的共享数据。
 *
 * K 线只由 React 侧（VelaChart）从 chart/marketData 算好后写进来；原生指标按自己所在图表的
 * 市场（标的 / 周期 / 时段）取用，所以按市场分键存放。
 */

export type VelaSession = 'regular' | 'extended';

export interface MarketBars {
  /** 图表 K 线（1 分钟原样，其余周期由 1 分钟聚合）；time 为开盘时刻（美东挂钟秒）。 */
  displayBars: CandleBar[];
  /** 与 displayBars 一一对应：Vela 的 bar.time（开盘时刻 epoch 毫秒）；残缺桶为 null。 */
  timesMs: Array<number | null>;
}

type Fn = () => void;

/** 标的写法统一：去掉 provider 前缀、转大写。 */
export const tickerOf = (symbol: string) => symbol.replace(/^[^:]*:/, '').toUpperCase();

/**
 * Vela 周期统一写法：分钟数（'1'…'240'）、'1D'、'1W'。只用于 Vela 的周期字符串
 * （Vela 里大写 M 是月，所以这里不接受我们自己的 '1m' 写法）。
 */
export function normVelaTf(tf: string): string {
  const t = tf.trim().toUpperCase();
  if (t === 'D' || t === '1D') return '1D';
  if (t === 'W' || t === '1W') return '1W';
  let m = /^(\d+)H$/.exec(t);
  if (m) return String(Number(m[1]) * 60);
  m = /^(\d+)$/.exec(t);
  if (m) return String(Number(m[1]));
  return t;
}

/** 我们的数据能提供的周期（Vela 写法）。1 分钟原样，其余由 1 分钟聚合（chart/marketData）。 */
export const VELA_TIMEFRAMES = ['1', '2', '3', '5', '15', '30', '60', '120', '240', '1D', '1W'];

export const marketKey = (ticker: string, tf: string, session: string | undefined) =>
  `${tickerOf(ticker)}|${normVelaTf(tf)}|${session === 'regular' ? 'regular' : 'extended'}`;

export class Store<T> {
  private map = new Map<string, T>();
  private subs = new Map<string, Set<Fn>>();
  get(k: string): T | undefined { return this.map.get(k); }
  set(k: string, v: T) {
    if (this.map.get(k) === v) return;
    this.map.set(k, v);
    this.subs.get(k)?.forEach((fn) => fn());
  }
  subscribe(k: string, fn: Fn): Fn {
    const s = this.subs.get(k) ?? new Set<Fn>();
    s.add(fn);
    this.subs.set(k, s);
    return () => { s.delete(fn); };
  }
}

export const barsStore = new Store<MarketBars>();
