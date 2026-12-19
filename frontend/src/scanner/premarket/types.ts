/** /api/premarket/latest（backend/premarket_gex 口径）。价位缺失为 null。 */
export type Dir = 'LONG' | 'SHORT';
export type QuoteSrc = 'PRE' | 'LIVE' | 'CLOSE' | 'FALLBACK' | 'MISSING';

export interface RadarHit { score: number; reasons: string[] }
export interface PmCard {
  direction: Dir; is_range_dominant: boolean;
  entry: number | null; sl: number | null; tp1: number | null; tp2: number | null;
  rr_t1: number | null; rr_t2: number | null;
  grade: 'A+' | 'A' | 'B' | 'C' | null;
  trigger_text: string | null; narrow_magnet: boolean;
  radar: { rocket: RadarHit | null; drop: RadarHit | null };
  bias: { bull: number; range: number; bear: number };
  up_trig: number | null; down_trig: number | null; risk_on: number | null; risk_off: number | null;
  /** 现价上方 / 下方最近行权价网格位（多空触发） */
  grid_up?: number | null; grid_dn?: number | null;
}
export interface PmLeg {
  kind: string; label: string; side: 'CALL' | 'PUT';
  entry: number | null; sl: number | null; tp1: number | null; tp2: number | null;
  rr_t1: number | null; rr_t2: number | null; trigger: string; visible: boolean;
}
export interface PmContract {
  code: string; expiry: string; strike: number; type: 'CALL' | 'PUT';
  mid_price: number | null; iv: number | null; delta: number; spread_pct: number | null; liquidity_checked: boolean;
}
export interface PmNodes { CALL: number | null; PUT: number | null; FLIP: number | null; MAG: number | null; RES: number | null; SUP: number | null; ACC: number[] }
export interface PmItem {
  symbol: string; kind: 'index' | 'etf' | 'stock'; date: string;
  expiry?: string; dte?: number; trading_days?: number;
  spot?: number | null; prev_close?: number | null; quote_source?: QuoteSrc;
  step?: number; nodes?: PmNodes;
  flags?: { pw_inverted: boolean; no_reliable_flip: boolean; above_cw: boolean; mag_label: 'MAG' | 'NODE' };
  regime?: { pos_ratio: number | null; label: 'POSITIVE' | 'MIXED' | 'NEGATIVE' | null };
  vol?: { atm_iv: number | null; move_pct: number | null; move_abs: number | null; tier: 'EXTREME' | 'HIGH' | 'MEDIUM' | 'LOW' | null };
  walls?: { near_cw: boolean; near_pw: boolean; in_zone_cw: boolean; in_zone_pw: boolean };
  distances?: { d_up: number | null; d_dn: number | null; d_flip: number | null; d_mag: number | null };
  card?: PmCard; opportunities?: PmLeg[]; contract?: PmContract | null; contract_label?: string | null;
  watch_low?: { from: number; to: number; basis: string } | null; branches?: string[];
  error?: string;
  /** 叠加的实时字段 */
  live_price?: number | null; status?: string | null; risk_state?: 'ON' | 'OFF' | 'MID';
}
export interface PmSummary {
  total: number; ok: number; failed: string[]; fallback: string[];
  regime: { POSITIVE: number; MIXED: number; NEGATIVE: number };
  rocket: string[]; drop: string[];
  near_walls: Array<{ symbol: string; wall: 'CW' | 'PW'; in_zone: boolean; dist: number | null }>;
  move_top: Array<{ symbol: string; move_pct: number; tier: string }>;
  top_long: string[]; top_short: string[]; top_magnet: string[];
}
export interface PmResult {
  date: string; generated_at: string; mode?: string; elapsed_s?: number;
  items: PmItem[]; summary: PmSummary; spx_basis?: { basis: number; day: string } | null; tv_errors?: string[];
}
export interface PmResp {
  state: { running: boolean; stage: string | null; last_error: string | null; last_run_at: string | null };
  live_at: string | null;
  result: PmResult | null;
}
