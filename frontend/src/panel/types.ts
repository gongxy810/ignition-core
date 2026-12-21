/**
 * 阶段 2 接口的前端类型（只声明面板用到的字段；其余字段原样透传，不在界面暴露）。
 * 后端：backend/app/main.py。
 */
/** 休市 / 盘前回放上一个完整交易日时，后端在结果里附带的标记。 */
export interface ReplayMeta { day: string | null; status?: string; asof?: string | null; note?: string; mode?: 'premarket_standby' | 'replay' }

export interface LevelLabel { value: number | null; def?: string; fallback?: boolean }

export interface LevelsResp {
  ticker?: string;
  status: string; // ok | no_source | pending | …
  spot?: number | null;
  source?: string;
  labels?: Record<string, LevelLabel>;
  totals?: { gex_usd_1pct?: number | null; [k: string]: number | null | undefined };
  nodes?: Array<{ strike: number; net_gex_usd?: number | null; node_type?: string | null }>;
  computed_at?: string;
  replay?: ReplayMeta;
}

/** /api/structure-levels（规格 1.2）。值缺失一律 null。 */
export interface RootLevel { value: number | null; status: string; roots?: number[]; kappa?: { value: number; source: string; days?: number } }
export interface BlindSpot { rank: number; label: string; price: number; density: number;
  sources?: Array<{ asset: string; level: string; asset_price: number; contribution: number }> }
export interface StructureResp {
  ticker?: string; status: string; model?: string; spot?: number | null; as_of?: string; live?: boolean; replay?: ReplayMeta;
  zero_gamma: RootLevel | null; vflip: number | null; volatility_trigger: RootLevel | null;
  vt_discrete: { value: number | null; status: string } | null;
  call_wall: number | null; put_wall: number | null; abs_gamma: number | null;
  call_wall_0dte: number | null; put_wall_0dte: number | null; zero_dte_status?: string | null;
  max_pain: { nearest: { expiry: string; value: number } | null; main: { expiry: string; value: number } | null } | null;
  gex_levels: { levels: Array<{ rank: number; strike: number; score: number }> } | null;
  blind_spots: { status: string; levels: BlindSpot[]; assets?: Array<{ asset: string; used: boolean; reason?: string }> } | null;
  walls_0dte_series?: Array<[number, number | null, number | null]>;
}

export interface EmRails {
  upper_1sd?: number | null; lower_1sd?: number | null; upper_2sd?: number | null; lower_2sd?: number | null;
  upper_straddle?: number | null; lower_straddle?: number | null;
}
export interface EmGammaTheta {
  K0?: number; gtbr?: number | null; status?: string; regime?: 'gamma_scalp' | 'theta_harvest' | 'neutral' | null;
  delta_s_gt?: number; upper_gt?: number; lower_gt?: number; sigma_gk_30m?: number | null;
}
export interface EmHorizon {
  status?: string; expiry?: string; tau?: number; sigma_atm?: number; forward?: number;
  em_1sd?: number | null; em_straddle?: number | null; em_straddle_approx?: number | null;
  rails?: EmRails | null;
  discrete?: { x085?: number | null; straddle_strangle?: number | null };
  gamma_theta?: EmGammaTheta | null;
  confluence?: Array<{ wall: string; strike: number; rail: string; rail_value: number }>;
}
export interface EmResp {
  ticker?: string;
  status: string;
  detail?: string;
  spot?: number | null;
  computed_at?: string;
  horizons?: { today_close?: EmHorizon; week_friday?: EmHorizon };
}

export interface SignalEvent {
  day: string; ts: number; detector: string; signal: string;
  payload?: { direction?: string; entry_ref?: number; wall?: number; basis?: string; z?: number; peak?: number; [k: string]: unknown };
}

/** 后端 analytics 当日已触发信号历史（SQLite 持久化，刷新 / 重启可恢复）。 */
export interface TriggerRow {
  ticker?: string; day?: string; ts: number; time_et?: string; module?: string; detector?: string; signal: string;
  direction?: string | null; key_label?: string | null; key_value?: number | null; price?: number | null;
  payload?: { direction?: string; basis?: string; [k: string]: unknown };
  /** 最近 5 s 仍在命中；last_ts / hits 为合并窗口内的最后命中时间与次数 */
  uid?: string; active?: boolean; last_ts?: number; hits?: number; age_s?: number;
}
export interface DetectorState {
  status?: string; detail?: string;
  /** 缺辅助字段：检测器仍在运行，仅该子项降级（不是「无数据」） */
  degraded?: string[];
  /** 触发后保持展示（后端每秒重算后 signal 回 null 时仍保留 60–180 s） */
  held?: TriggerRow & { age_s?: number; hold_s?: number };
  /** 临时基线（样本 2–19 天）：samples / need */
  baseline?: { provisional?: boolean; samples?: number | null; need?: number };
}

export interface SignalsResp {
  ticker?: string; status: string; detectors?: Record<string, DetectorState>; events: SignalEvent[];
  triggered_history?: TriggerRow[];
  replay?: ReplayMeta;
  /** 非盘中：最近交易日最后一次完整评估（后端 analytics 终态） */
  terminal?: { day: string; asof?: string | null; live_status?: string } | null;
}

export interface FlowResp {
  ticker?: string;
  published_at?: number;
  status: string; // ok | waiting | unavailable
  hiro?: { total_usd?: number; call_usd?: number; put_usd?: number; hiro_0dte_usd?: number; windows_usd?: Record<string, number | null> };
  tide?: { net?: number; ncp?: number; npp?: number };
  series?: FlowPoint[];
  replay?: ReplayMeta;
  hiro_view?: HiroView;
  /** SpotGamma 式多线：calls_all / puts_all / calls_next_expiry / puts_next_expiry / total_all / total_next_expiry */
  hiro_lines?: Record<string, { series: Array<{ time: number; c: number | null }>; last_usd: number | null }>;
}

/** 一根累计 HIRO 分钟 K（美元）。 */
export interface HiroBar { o: number; h: number; l: number; c: number }
export interface HiroViewPoint extends HiroBar { time: number; call?: HiroBar; put?: HiroBar }
export interface HiroView {
  mode: 'total' | 'put_call'; next_expiry: boolean; all_trades: boolean; unit: string;
  series: HiroViewPoint[]; last_usd: number | null; call_usd: number | null; put_usd: number | null;
  next_expiry_basis?: string; all_trades_basis?: string;
}

/** /api/flow series 的一点：累计值，分钟末美东挂钟秒。 */
export interface FlowPoint {
  time: number; hiro_usd?: number; hiro_0dte_usd?: number; ncp?: number; npp?: number; ncp_otm?: number; npp_otm?: number;
}

export interface ExposuresResp {
  ticker?: string; status?: string;
  by_strike?: { strike?: number[]; gex_usd_1pct?: Array<number | null>; basis?: string } | null;
  replay?: ReplayMeta;
}

/** /api/exposures?model=…：本机计算的敞口（规格 1.1）+ 10/30/60 分钟快照。 */
export interface ModelExposuresResp {
  ticker?: string; status: string; model: string; basis?: string | null; scope?: string; metric?: string;
  as_of?: string; spot?: number | null; live?: boolean;
  by_strike: { strike: number[]; values: number[] } | null;
  totals: Record<string, number> | null;
  history?: Record<string, { as_of: string; values: Array<number | null>; total: number } | null>;
  calibration?: { init: 'eod' | 'naive'; contracts_calibrated: number; coverage?: number | null } | null;
  degradations?: string[];
  replay?: ReplayMeta | null;
  /** 已有快照帧数；正在重建的交易日；当前帧是否由逐笔重建 */
  frames?: number; rebuilding?: string | null; rebuilt?: boolean;
}

/** 后端数据活性看门狗（services/feed_watchdog.py） */
export interface WatchdogResp {
  state: 'ok' | 'idle' | 'recovering';
  message?: string | null;
  channels?: Record<string, { label: string; status: string; age_s: number | null; limit_s: number; fired: number }>;
  fired?: number;
}

export interface FeedHealthResp {
  watchdog?: WatchdogResp | null;
  orderflow?: { write?: { rows_pending?: number; rows_lost?: number } } | null;
  moomoo?: { enabled?: boolean; status?: string; detail?: string } | null;
  dealer_gex?: { units?: number; cap?: number };
  analytics?: { runs?: number };
}

export interface MocResp {
  status: string; // no_source | ok
  label?: string;
  side?: 'buy' | 'sell' | null;
  imbalance_usd?: number | null;
  imbalance_shares?: number | null;
  groups?: Array<{ name: string; side?: string | null; imbalance_usd?: number | null; members?: Array<{ ticker: string; imbalance_usd?: number | null }> }>;
  summary?: { text?: string } | string | null;
}

// ------------------------------------------------------------------ 工作台面板（12/11）

export interface LadderRow {
  strike: number;
  call_prem?: number; call_vol?: number; put_prem?: number; put_vol?: number; call_big?: number; put_big?: number;
  call_oi?: number; put_oi?: number;
}
export interface LadderResp {
  ticker?: string; mode: 'realtime' | 'day' | 'oi'; status: string; detail?: string; spot?: number | null; atm?: number | null;
  window?: string; basis?: string; rows: LadderRow[];
  totals?: { call_prem?: number; call_vol?: number; put_prem?: number; put_vol?: number; call_oi?: number; put_oi?: number } | null;
  replay?: ReplayMeta | null;
}

export interface FeedRow {
  ts: number; time: string; uid: string; expiry: string; strike: number; right: 'C' | 'P'; price: number; size: number; prem: number;
  bid: number | null; ask: number | null; spot: number | null; side: 1 | -1 | 0 | null; exec_tag?: string; multi_leg?: boolean;
  big?: boolean; delta: number | null; iv: number | null;
}
export interface FeedResp { ticker?: string; status: string; detail?: string; rows: FeedRow[]; basis?: string; replay?: ReplayMeta | null }

export interface SkewBlock { atm_iv?: number | null; rr25?: number | null; bf25?: number | null; iv_25c?: number | null; iv_25p?: number | null }
export interface SurfaceSlice { expiry: string; status?: string; skew?: SkewBlock; points?: unknown[] }
export interface OtmRow { right: 'C' | 'P'; strike: number; dist: number; iv: number; vs_atm: number }
export interface SurfaceResp {
  ticker?: string; status: string; detail?: string; spot?: number | null; chain_spot?: number | null;
  slices?: SurfaceSlice[]; coverage?: number | null;
  nearest?: { expiry?: string; coverage?: number | null; [k: string]: unknown } | null;
  otm?: { status: string; expiry?: string; atm_iv?: number | null; atm_basis?: string; rows: OtmRow[] } | null;
  replay?: ReplayMeta | null;
  /** 前端：本标的无链时改用的参考标的（SPX → SPY） */
  refTicker?: string;
}

export interface QuoteItem { ticker: string; last: number | null; prev_close: number | null; change_pct: number | null; source: string | null }
