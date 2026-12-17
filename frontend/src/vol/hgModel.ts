/** /api/hgreeks 与 /api/pulse 的前端类型 + 纯函数（Charm 双口径、Speed Cliff、Zomma Flip、个股 Call 逼空分裂）。 */
import { fmtUsdK } from '../panel/workbench';
import type { PulseResp } from '../flow/microModel';

export type Convention = 'street_oi' | 'customer_long_0dte';
export interface ConvBlock {
  net_gex_1pct: number; vanna_shares_per_vol_pt: number; charm_shares_per_day: number;
  gamma_demand_usd: number; vanna_demand_usd: number; charm_demand_usd: number; total_3factor_demand_usd: number;
}
export interface HgreeksResp {
  ticker: string; status: string; expiry?: string; spot?: number; safety?: string;
  baseline?: { baseline_mode: string | null; days?: number; need?: number; status?: string } | null;
  low_freq_sampling?: boolean;
  three_factor?: { status: string; conventions?: Partial<Record<Convention, ConvBlock>> };
  speed_cliff?: { status: string; speed_cliff_strike?: number; speed_usd_per_pt?: number };
  zomma_flip?: { status: string; zero_gamma_f0?: number | null; zero_gamma_f1?: number | null; zomma_flip_shift_per_vol_pt?: number | null };
  rnd?: { status: string; walls_source?: string | null };
}

export interface CharmView { street: number | null; customer: number | null; diverge: boolean; text: string }
/** Charm 双口径：两套 5 分钟对冲需求符号相反 → diverge=true（高亮分歧）。 */
export function charmDual(h: HgreeksResp | null | undefined): CharmView {
  const c = h?.three_factor?.conventions;
  const s = c?.street_oi?.charm_demand_usd; const u = c?.customer_long_0dte?.charm_demand_usd;
  const fin = (x: unknown): x is number => typeof x === 'number' && Number.isFinite(x);
  const street = fin(s) ? s : null; const customer = fin(u) ? u : null;
  const diverge = street != null && customer != null && street * customer < 0;
  const text = street == null || customer == null ? '—' : diverge ? '两口径方向相反：Charm 方向取决于持仓假设，降低置信' : '两口径同向';
  return { street, customer, diverge, text };
}
export const fmtCharm = (v: number | null) => (v == null ? '—' : fmtUsdK(v, true));

export const speedCliffText = (h: HgreeksResp | null | undefined): string => {
  const s = h?.speed_cliff;
  return s?.status === 'ok' && typeof s.speed_cliff_strike === 'number' ? `${s.speed_cliff_strike.toFixed(0)}（Speed ${fmtUsdK(s.speed_usd_per_pt ?? null, true)}/pt）` : '—';
};
export const zommaFlipText = (h: HgreeksResp | null | undefined): string => {
  const z = h?.zomma_flip;
  const d = z?.zomma_flip_shift_per_vol_pt;
  return z?.status === 'ok' && typeof d === 'number' ? `${d >= 0 ? '+' : ''}${d.toFixed(1)} pt / 1 vol pt` : '—';
};

export interface CallSplitBadge { text: string; tone: 'up' | 'down' | 'neutral'; title: string }
/** 个股 CALL_SQUEEZE / SUPPRESS 状态徽章；指数 / 无状态返回 null。IV 无历史时在提示里说明降级。 */
export function callSplitBadge(r: PulseResp | null | undefined): CallSplitBadge | null {
  const cs = r?.call_split;
  if (!cs?.state) return null;
  const iv = cs.iv_unavailable ? '（ATM IV 历史不可用，已降级：不含 IV 上行判据）' : '';
  return cs.state === 'CALL_SQUEEZE_BULL'
    ? { text: 'CALL_SQUEEZE', tone: 'up', title: `个股 Call 偏贵 → 主动买 + 价波共振 / 破墙，逼空倾向${iv}` }
    : { text: 'CALL_SUPPRESS', tone: 'down', title: `个股 Call 偏贵但无价波共振 / 破墙，墙位压制倾向${iv}` };
}
