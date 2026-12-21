/**
 * 与新后端（backend/app/main.py）对齐的前端类型。旧项目的大快照类型（SymbolSnapshot 等）已不再使用。
 *
 * K 线时间约定（backend/app/storage/klines.py）：`time` 为「美东挂钟时间当作 UTC」的秒数，标注在分钟**末**
 * （09:31 = 09:30:00–09:30:59 那根）。volume：上游没给就是 null，绝不当 0；SPX 恒为 null。
 */

/** /api/klines 与 /ws `bar:{T}` 推送里的一根 1m K 线。 */
export interface ApiBar {
  authoritative?: boolean;
  msg_type?: string;
  recv_ts_ms?: number;
  event_ts_ms?: number | null;
  event_ms?: number;
  time: number;
  ts_utc?: number;
  time_str?: string | null;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number | null;
  vwap?: number | null;
  price_source?: string | null;
  src?: string;
}

/** 图表内部用的 K 线：time 已换成开盘时刻（美东挂钟秒）；_start/_end 是该根覆盖的区间。 */
export interface CandleBar {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number | null;
  vwap?: number | null;
  ohlc_valid?: boolean;
  _startChartTs?: number;
  _endChartTs?: number;
}

export interface Capability { source: string | null; status: string; detail?: string }

/** /api/tickers 的一项。live=false 的标的前端置灰（不报错、不白屏）。 */
export interface TickerInfo {
  ticker: string;
  moomoo_code: string | null;
  has_volume: boolean;
  live: boolean;
  capabilities: Record<string, Capability>;
}

export interface KlinesResponse {
  ticker: string;
  day: string | null;
  bars: ApiBar[];
  status: 'ok' | 'unavailable';
  has_volume?: boolean;
}
