/**
 * 主面板纯函数：数值格式、价位标签、信号徽章、时段徽章。全部无副作用，便于单测。
 * 规则（总纲 二）：缺数据一律「—」，不画删除线、不暴露内部字段 ID / 信号 ID。
 */
import type { EmResp, LevelsResp, SignalEvent } from './types';

export const DASH = '—';

const fin = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v);

/** 价格：按量级给小数位（SPX 7049.15、SPY 703.50）。 */
export function fmtPrice(v: unknown, digits = 2): string {
  return fin(v) ? v.toFixed(digits) : DASH;
}

/** 美元金额 → 「-$7161.86M」「+$1.32B」样式（≥1B 用 B）。 */
export function fmtUsdM(v: unknown, signed = true): string {
  if (!fin(v)) return DASH;
  const sign = v < 0 ? '-' : signed ? '+' : '';
  const a = Math.abs(v);
  if (a >= 1e9) return `${sign}$${(a / 1e9).toFixed(2)}B`;
  return `${sign}$${(a / 1e6).toFixed(2)}M`;
}

/** 股数 → 「+249k」。 */
export function fmtShares(v: unknown): string {
  if (!fin(v)) return DASH;
  const sign = v < 0 ? '-' : '+';
  const a = Math.abs(v);
  if (a >= 1e6) return `${sign}${(a / 1e6).toFixed(2)}M`;
  if (a >= 1e3) return `${sign}${Math.round(a / 1e3)}k`;
  return `${sign}${Math.round(a)}`;
}

// ------------------------------------------------------------------ 价位

export type LevelKey = 'FLIP' | 'SPOT' | 'CL' | 'MAG' | 'CW' | 'PW' | 'SUP' | 'RES' | 'VT' | 'IM+' | 'IM-';

/** 价轴徽章颜色（17.jpg：金黄 FLIP、亮蓝 SPOT、青绿 CL、琥珀 MAG、玫红/红 CW/PW）。 */
export const LEVEL_COLOR: Record<LevelKey, string> = {
  FLIP: '#FACC15', SPOT: '#60A5FA', CL: '#2DD4BF', MAG: '#F59E0B', CW: '#F43F5E', PW: '#EF4444',
  SUP: '#10B981', RES: '#FB7185', VT: '#A78BFA', 'IM+': '#64748B', 'IM-': '#64748B',
};

export interface LevelItem {
  key: LevelKey;
  value: number | null;
  color: string;
  /** 该行权价的净 GEX（$ / 1%），有才显示金额标签 */
  gexUsd: number | null;
  /** 有说明时用于 title 提示（规格定义；不是内部字段名） */
  hint?: string;
  fallback?: boolean;
}

const LEVEL_HINT: Partial<Record<LevelKey, string>> = {
  FLIP: 'Gamma 翻转点（Zero Gamma）', SPOT: '标的现价', CL: '昨收（暂无数据源）', MAG: '磁吸位（Abs Gamma）',
  CW: 'Call Wall', PW: 'Put Wall', SUP: '支撑（GEX 节点，无则 PW）', RES: '阻力（GEX 节点，无则 CW）',
  VT: 'Volatility Trigger', 'IM+': '当日 1σ 隐含波动上沿', 'IM-': '当日 1σ 隐含波动下沿',
};

/** 行权价 → 净 GEX 美元（/api/exposures by_strike，或 SPX dealer-gex nodes）。 */
export type GexLookup = (strike: number) => number | null;

export function gexLookupFrom(byStrike: { strike?: number[]; gex_usd_1pct?: Array<number | null> } | null | undefined,
  nodes?: Array<{ strike: number; net_gex_usd?: number | null }> | null): GexLookup {
  const m = new Map<number, number>();
  if (byStrike?.strike && byStrike.gex_usd_1pct) {
    byStrike.strike.forEach((k, i) => { const g = byStrike.gex_usd_1pct![i]; if (fin(g)) m.set(k, g); });
  }
  for (const n of nodes ?? []) if (fin(n.net_gex_usd)) m.set(n.strike, n.net_gex_usd);
  return (k) => m.get(k) ?? null;
}

/** /api/levels + /api/em → 有序的价位项（缺的值为 null；调用方显示「—」，图上不画）。 */
export function levelItems(lv: LevelsResp | null | undefined, em: EmResp | null | undefined, gex: GexLookup = () => null): LevelItem[] {
  const lab = lv?.labels ?? {};
  const v = (k: string): number | null => { const x = lab[k]?.value; return fin(x) ? x : null; };
  const rails = em?.status === 'ok' ? em.horizons?.today_close?.rails : undefined;
  const spot = fin(lv?.spot) ? lv!.spot! : fin(em?.spot) ? em!.spot! : null;
  const raw: Array<[LevelKey, number | null, boolean?]> = [
    ['FLIP', v('FLIP')], ['SPOT', spot], ['CL', null], ['MAG', v('MAG')],
    ['CW', v('CW')], ['PW', v('PW')], ['SUP', v('SUP'), lab.SUP?.fallback], ['RES', v('RES'), lab.RES?.fallback],
    ['VT', v('VT')],
    ['IM+', fin(rails?.upper_1sd) ? rails!.upper_1sd! : null], ['IM-', fin(rails?.lower_1sd) ? rails!.lower_1sd! : null],
  ];
  return raw.map(([key, value, fallback]) => ({
    key, value, color: LEVEL_COLOR[key], hint: LEVEL_HINT[key], fallback: !!fallback,
    gexUsd: value !== null && key !== 'SPOT' && !key.startsWith('IM') ? gex(value) : null,
  }));
}

/** 当日 1σ 隐含波动幅度（IM，点数）。 */
export function impliedMove(em: EmResp | null | undefined): number | null {
  const x = em?.status === 'ok' ? em.horizons?.today_close?.em_1sd : undefined;
  return fin(x) ? x : null;
}

/** 净 GEX 符号 → 正γ / 负γ；无数据 null。 */
export function gammaRegime(lv: LevelsResp | null | undefined): 'pos' | 'neg' | null {
  const g = lv?.totals?.gex_usd_1pct;
  if (lv?.status !== 'ok' || !fin(g) || g === 0) return null;
  return g > 0 ? 'pos' : 'neg';
}

// ------------------------------------------------------------------ 信号徽章

export interface Badge { text: string; tone: 'up' | 'down' | 'neutral'; title: string }

/** 后端信号（docs/specs module3-5 §5.1–5.4）→ 图内紧凑徽章。未知信号给中性「信号」，不露 ID。 */
const SIGNAL_BADGE: Record<string, Badge> = {
  BULLISH_0DTE_GAMMA_SQUEEZE: { text: '▲γ挤压', tone: 'up', title: '5.1 0DTE Gamma 挤压（看多）' },
  BEARISH_GAMMA_AIR_POCKET: { text: '▼γ真空', tone: 'down', title: '5.1 Gamma 空气袋（看空）' },
  BEARISH_CALL_WALL_DIVERGENCE: { text: '▼Call墙背离', tone: 'down', title: '5.2 Call Wall 处 HIRO 背离（看空）' },
  BULLISH_PUT_WALL_DIVERGENCE: { text: '▲Put墙背离', tone: 'up', title: '5.2 Put Wall 处 HIRO 背离（看多）' },
  BULLISH_AFTERNOON_CHARM_BID: { text: '▲Charm托底', tone: 'up', title: '5.3 午后 Charm 买盘（看多）' },
  EOD_HIGH_CONVICTION_PIN: { text: '◆尾盘钉住', tone: 'neutral', title: '5.3 尾盘高确信 Pin' },
  BULLISH_VANNA_CRUSH_RALLY: { text: '▲Vanna反弹', tone: 'up', title: '5.4 Vanna 压降反弹（看多）' },
  BULLISH_WHALE_OPENING_SWEEP: { text: '▲鲸鱼扫单', tone: 'up', title: '5.4 鲸鱼开仓扫单（看多）' },
  BEARISH_WHALE_OPENING_SWEEP: { text: '▼鲸鱼扫单', tone: 'down', title: '5.4 鲸鱼开仓扫单（看空）' },
  // 流向事件：非规格信号（backend engine/flow_events），口径由 payload.basis 补进提示
  FLOW_EXTREME_UP: { text: '★流向异动▲', tone: 'up', title: '流向事件 · HIRO 单分钟异动（买方）' },
  FLOW_EXTREME_DOWN: { text: '★流向异动▼', tone: 'down', title: '流向事件 · HIRO 单分钟异动（卖方）' },
  FLOW_TURN_UP: { text: '▲流向拐头', tone: 'up', title: '流向事件 · HIRO 15m 拐头向上' },
  FLOW_TURN_DOWN: { text: '▼流向拐头', tone: 'down', title: '流向事件 · HIRO 15m 拐头向下' },
};

export function signalBadge(signal: string, payload?: { direction?: string; basis?: string } | null): Badge {
  const b = SIGNAL_BADGE[signal];
  if (b) return payload?.basis ? { ...b, title: `${b.title}（口径：${payload.basis}）` } : b;
  const tone = payload?.direction === 'up' ? 'up' : payload?.direction === 'down' ? 'down' : 'neutral';
  return { text: tone === 'up' ? '▲信号' : tone === 'down' ? '▼信号' : '◆信号', tone, title: '信号' };
}

/** 图内徽章去密：同一分钟同一信号只留一个；最多保留最近 max 个。 */
export function dedupeEvents(events: SignalEvent[], max = 40): SignalEvent[] {
  const seen = new Set<string>();
  const out: SignalEvent[] = [];
  for (const e of [...events].sort((a, b) => a.ts - b.ts)) {
    const k = `${e.signal}|${e.ts}`;
    if (seen.has(k)) continue;
    seen.add(k);
    out.push(e);
  }
  return out.slice(-max);
}

// ------------------------------------------------------------------ 时段

export interface Phase { label: string; tone: 'live' | 'warn' | 'mute' }

/** 美东挂钟分钟（0–1439）→ 时段徽章。周末 / 非交易日由调用方传 weekend=true。 */
export function sessionPhase(etMinute: number, weekend = false): Phase {
  if (weekend) return { label: '休市', tone: 'mute' };
  const m = etMinute;
  if (m < 4 * 60) return { label: '休市', tone: 'mute' };
  if (m < 9 * 60 + 30) return { label: '04:00-09:30 盘前', tone: 'mute' };
  if (m < 10 * 60) return { label: '09:30-10:00 开盘', tone: 'live' };
  if (m < 12 * 60) return { label: '10:00-12:00 早盘', tone: 'live' };
  if (m < 14 * 60) return { label: '12:00-14:00 午盘', tone: 'live' };
  if (m < 15 * 60) return { label: '14:00-15:00 午后Charm', tone: 'live' };
  if (m < 16 * 60) return { label: '15:00-16:00 尾盘Gamma/Charm', tone: 'warn' };
  if (m < 20 * 60) return { label: '16:00-20:00 盘后', tone: 'mute' };
  return { label: '休市', tone: 'mute' };
}

/** 当前美东挂钟分钟与是否周末。 */
export function etNow(d = new Date()): { minute: number; weekend: boolean; hhmm: string } {
  const parts = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', hour: '2-digit', minute: '2-digit', weekday: 'short', hourCycle: 'h23' })
    .formatToParts(d);
  const get = (t: string) => parts.find((p) => p.type === t)?.value ?? '';
  const h = Number(get('hour')), mi = Number(get('minute'));
  const wd = get('weekday');
  return { minute: h * 60 + mi, weekend: wd === 'Sat' || wd === 'Sun', hhmm: `${get('hour')}:${get('minute')}` };
}

/** /api/flow series（累计值，分钟末标注）→ 每分钟 HIRO 美元增量。 */
/** 信号所属交易日：回放 / 终态自带日期；盘中实时为 null（= 今日）。 */
export function signalDay(s: { replay?: { day: string | null } | null; terminal?: { day: string } | null } | null | undefined): string | null {
  return s?.replay?.day ?? s?.terminal?.day ?? null;
}
/** 没有信号事件时的文案：写明是哪一天；数据还没到时不说「无触发」。 */
export function noSignalText(s: { status?: string; detectors?: Record<string, unknown>; replay?: { day: string | null } | null; terminal?: { day: string } | null } | null | undefined): string {
  const day = signalDay(s);
  if (day) return `${day.slice(5)} 全天无触发`;
  return s?.status === 'ok' ? '今日暂无触发' : '信号数据加载中…';
}

/** 回放提示条：任一项带 replay 标记就显示。 */
export function replayBanner(...items: Array<{ replay?: { day: string | null; mode?: string } | null } | null | undefined>): string | null {
  const r = items.find((x) => x?.replay?.day)?.replay;
  if (!r?.day) return null;
  return r.mode === 'premarket_standby' ? '■ 盘前待开盘（上日快照）· 09:30 首笔实盘到达自动切换'
    : `■ 上交易日最后一帧 ${r.day} · 首笔实盘到达自动切换`;
}

/** 稳健 z 极值（Median/MAD，|z|≥thr）的下标：底部流向柱柱顶黄点。样本 < minN 时不标。 */
export function spikeIndexes(values: Array<number | null>, thr = 3.5, minN = 30): number[] {
  const v = values.filter((x): x is number => x !== null && Number.isFinite(x));
  if (v.length < minN) return [];
  const med = median(v);
  const mad = median(v.map((x) => Math.abs(x - med))) * 1.4826;
  if (!(mad > 0)) return [];
  const out: number[] = [];
  values.forEach((x, i) => { if (x !== null && Number.isFinite(x) && Math.abs((x - med) / mad) >= thr) out.push(i); });
  return out;
}

function median(a: number[]): number {
  const s = [...a].sort((x, y) => x - y);
  const m = s.length >> 1;
  return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
}

export function flowDeltas(series: Array<{ time: number; hiro_usd?: number; hiro_0dte_usd?: number }> | null | undefined):
  Array<{ time: number; hiro: number; hiro0: number }> {
  const out: Array<{ time: number; hiro: number; hiro0: number }> = [];
  let ph = 0, p0 = 0;
  for (const s of series ?? []) {
    const h = fin(s.hiro_usd) ? s.hiro_usd : ph;
    const z = fin(s.hiro_0dte_usd) ? s.hiro_0dte_usd : p0;
    out.push({ time: s.time, hiro: h - ph, hiro0: z - p0 });
    ph = h; p0 = z;
  }
  return out;
}
