/** /api/scanner/ambush（backend/app/scanner/ambush.py 口径）。缺数据为 null，前端显示「—」或隐藏标签。 */
export interface AmbushCardData {
  symbol: string;
  spot: number | null;
  change_pct: number | null;
  direction: 'LONG' | 'SHORT' | null;
  entry: number | null; sl: number | null; tp1: number | null; tp2: number | null;
  rr: number | null;
  status: string | null;
  status_code: 'ok' | 'no_structure' | 'error' | 'pending';
  grade: 'A+' | 'A' | 'B' | null;
  scenario_primary_pct: number | null;
  scenario_secondary_pct: number | null;
  tags: {
    gex_regime?: string | null;
    ifvg?: { side: 'bull' | 'bear'; top: number; bottom: number; time: number } | null;
    dark_pool?: number | null;
    greeks_grade?: string | null;
    option_contract?: string | null;
  };
  levels?: Record<string, number | null>;
  gex_source?: string | null;
  gex_asof?: string | null;
  detail?: string;
  in_tickers?: boolean;
  /** 后台尚未扫描到（骨架或沿用上一轮卡片） */
  pending?: boolean;
}

export interface AmbushResp {
  status: string;
  computed_at?: string;
  live?: boolean;
  cards: AmbushCardData[];
  gex_quota?: { used: number; cap: number; interval_s: number };
  dark_pool?: string;
  partial?: boolean;
  from_snapshot?: boolean;
  snapshot_at?: string | null;
  detail?: string;
}
