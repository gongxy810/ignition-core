/**
 * Flow Pulse / Liq-Flex 主图标记的纯函数模型（无 DOM、无网络）。
 * 后端：GET /api/pulse（markers / wing_events / turns）与 GET /api/microstructure（signals / source_guard）。
 * 所有时间戳均为真实 epoch（pulse 为 ts_ms，microstructure 为秒），与 K 线 UTC ms 直接对齐。
 */

export type Tone = 'up' | 'down' | 'neutral';
export interface MicroTag { timeMs: number; text: string; tone: Tone; title: string; count?: number; /** 折叠组内最早一次的时刻（timeMs 为最新一次）。 */ firstMs?: number }

// ---------------- 响应类型（只声明用到的字段） ----------------
export interface PulseMarker {
  ts_ms: number; state: 'TREND_IGNITION' | 'REVERSAL_CONFIRMED'; direction: 'up' | 'down' | null;
  lead_score?: number; tier?: 'STANDARD' | 'REV_MICRO_CONFIRMED' | 'CAUTION_CONFLICT' | null; icon?: string; fast_pivot?: boolean;
  margin?: number; spot?: number; gates?: number[];
}
export interface WingEvent { ts_ms: number; kind: 'C_UP_UP' | 'C_DOWN_OTM' | 'P_DOWN_NEG_GEX' | 'P_PANIC' }
export interface TurnEvent { ts_ms: number; kind: 'P_TIDE_TURN_UP' | 'CALL_CLOSE_SHORT'; peak_usd?: number; net_3m_usd?: number }
export interface PulseGates { g1: number; g2: number; g3: number; g4: number }
export interface PulseNow {
  state?: string; reason?: string | null; direction?: 'up' | 'down' | null; resonance_tier?: string; resonance_icon?: string;
  lead_side?: 'C' | 'P'; lead_score?: number; margin?: number; scores?: { C: number; P: number }; gates?: { C: PulseGates; P: PulseGates };
  trigger?: { path: 'ignition' | 'reversal'; score_gap: number; margin_gap: number; blockers: string[] }; ts_ms?: number;
}
export interface PulseResp {
  ticker: string; markers?: PulseMarker[]; wing_events?: WingEvent[]; turns?: TurnEvent[];
  pulse?: PulseNow;
  /** building = 首次补算中（progress 0–1）；no_session = 非交易日 / 未来；旧后端没有 status / day。 */
  status?: string; day?: string; replay?: boolean; progress?: number; stage?: string; error?: string | null; step_s?: number;
  call_split?: { state: string | null; iv_unavailable?: boolean } | null;
}
export interface MicroSignal { name: string; label?: string; direction: 'BULL' | 'BEAR' | 'WATCH'; ts: number; size_backed?: boolean; low_freq_sampling?: boolean }
export interface MicroResp {
  ticker: string; status?: string; signals?: MicroSignal[]; low_freq_sampling?: boolean;
  source_guard?: { size_backed?: boolean; reason?: string | null };
}

export const FOLD_MS = 15 * 60_000;

// ---------------- Flow Pulse ----------------
export function pulseMarkerTag(m: PulseMarker): MicroTag {
  const tone: Tone = m.direction === 'up' ? 'up' : m.direction === 'down' ? 'down' : 'neutral';
  const dir = m.direction === 'up' ? '偏多' : m.direction === 'down' ? '偏空' : '';
  if (m.tier === 'CAUTION_CONFLICT') {
    return { timeMs: m.ts_ms, text: '⚠', tone, title: `Flow Pulse · 微结构与订单流冲突，已降级（${dir}）` };
  }
  if (m.state === 'REVERSAL_CONFIRMED') {
    return m.tier === 'REV_MICRO_CONFIRMED'
      ? { timeMs: m.ts_ms, text: '★↻反转', tone, title: `Flow Pulse · 反转确认 + Liq/Flex 微结构共振（${dir}）` }
      : { timeMs: m.ts_ms, text: '↺反转', tone, title: `Flow Pulse · 反转确认${m.fast_pivot ? '（快速拐点）' : ''}（${dir}）` };
  }
  return { timeMs: m.ts_ms, text: '⚡点火', tone, title: `Flow Pulse · 趋势点火（${dir}）${m.lead_score != null ? ` · 得分 ${Math.round(m.lead_score)}` : ''}` };
}

export function wingTag(e: WingEvent): MicroTag {
  if (e.kind === 'P_DOWN_NEG_GEX') return { timeMs: e.ts_ms, text: 'P▼▼负Γ', tone: 'down', title: 'OTM 翼部：负 Gamma 下虚值 Put 主动买放量' };
  if (e.kind === 'P_PANIC') return { timeMs: e.ts_ms, text: 'P恐慌', tone: 'neutral', title: 'OTM 翼部：远虚值 Put 主动买放量（恐慌预警）' };
  return e.kind === 'C_UP_UP'
    ? { timeMs: e.ts_ms, text: 'C▲▲', tone: 'up', title: 'OTM 翼部：Call 主动买放量，上行确认' }
    : { timeMs: e.ts_ms, text: 'C▼OTM', tone: 'up', title: 'OTM 翼部：下跌中中虚值 Call 逢低吸筹' };
}

export function turnTag(e: TurnEvent): MicroTag {
  return e.kind === 'P_TIDE_TURN_UP'
    ? { timeMs: e.ts_ms, text: '▲P潮拐头', tone: 'up', title: 'Put 净主动流 3 分钟由正转负（买盘退潮，偏多）' }
    : { timeMs: e.ts_ms, text: '◇Call平仓空', tone: 'neutral', title: 'Call 净主动流 3 分钟由正转负（买方转平仓 / 卖出，观察）' };
}

/** b 并入 a：位置与说明取较新的一次，次数相加，起点取较早的一次。 */
function mergeTag(a: MicroTag, b: MicroTag): void {
  const first = Math.min(a.firstMs ?? a.timeMs, b.firstMs ?? b.timeMs);
  a.count = (a.count ?? 1) + (b.count ?? 1);
  if (b.timeMs >= a.timeMs) { a.timeMs = b.timeMs; a.title = b.title; }
  a.firstMs = first;
}

/** 同文本（= 同类同向）标记：与组内上一次相隔不足 windowMs 就并入同一组，整组只留最新一个并记次数与起点。 */
export function foldSameDirection(tags: MicroTag[], windowMs = FOLD_MS): MicroTag[] {
  const out: MicroTag[] = [];
  const last = new Map<string, MicroTag>();
  for (const t of [...tags].sort((a, b) => a.timeMs - b.timeMs)) {
    const k = `${t.text}|${t.tone}`;
    const prev = last.get(k);
    if (prev && t.timeMs - prev.timeMs < windowMs) { mergeTag(prev, t); continue; }
    const c = { ...t };
    last.set(k, c); out.push(c);
  }
  return out.sort((a, b) => a.timeMs - b.timeMs);
}

/** 包含时刻 t 的 K 线下标（time[i] ≤ t < time[i+1]；末根之后落到末根）；早于首根返回 -1。 */
export function barIndexAt(times: ArrayLike<number>, t: number): number {
  let lo = 0, hi = times.length;
  while (lo < hi) { const mid = (lo + hi) >> 1; if (times[mid] <= t) lo = mid + 1; else hi = mid; }
  return lo - 1;
}

/** 翼部、净流拐点等次级信号（点火 / 反转 / ⚠ 之外）。 */
export const isMinor = (t: MicroTag): boolean => !/点火|反转|⚠/.test(t.text);

/** 标记落到所在 K 线；大周期下同一根 K 线内的同类同向标记再合并成一个。点火 / 反转排在前（离 K 线最近）。 */
export function placeTags(tags: readonly MicroTag[], times: ArrayLike<number>): Array<{ bar: number; tag: MicroTag }> {
  const at = new Map<string, { bar: number; tag: MicroTag }>();
  for (const t of tags) {
    const bar = barIndexAt(times, t.timeMs);
    if (bar < 0) continue;
    const k = `${bar}|${t.text}|${t.tone}`, e = at.get(k);
    if (e) mergeTag(e.tag, t); else at.set(k, { bar, tag: { ...t } });
  }
  return [...at.values()].sort((a, b) => Number(isMinor(a.tag)) - Number(isMinor(b.tag)) || a.tag.timeMs - b.tag.timeMs);
}

/** 高置信度：★ 微结构共振，或点火 ≥ 70 分 / 反转 ≥ 55 分（反转的评分普遍更低）；⚠ 冲突降级一律不算。仅用于显示过滤。 */
export const isStrong = (m: PulseMarker): boolean => m.tier !== 'CAUTION_CONFLICT'
  && (m.tier === 'REV_MICRO_CONFIRMED' || (m.lead_score ?? 0) >= (m.state === 'REVERSAL_CONFIRMED' ? 55 : 70));

/** extra = 另含 OTM 翼部与净流拐点；strong = 只留高置信度点火 / 反转（翼部与拐点没有评分，一并隐藏）。先过滤再折叠。 */
export function buildPulseTags(r: PulseResp | null | undefined, extra = true, opt: { foldMs?: number; strong?: boolean } = {}): MicroTag[] {
  if (!r) return [];
  const more = extra && !opt.strong;
  const raw = [
    ...(r.markers ?? []).filter((m) => !opt.strong || isStrong(m)).map(pulseMarkerTag),
    ...(more ? r.wing_events ?? [] : []).filter((e) => e.kind === 'C_UP_UP' || e.kind === 'C_DOWN_OTM').map(wingTag),   // Put 侧预警只进历史列表，主图不加噪
    ...(more ? r.turns ?? [] : []).map(turnTag),
  ];
  return foldSameDirection(raw, opt.foldMs);
}

/** 隐藏文字时只画图标：⚡ ↺ ★ ⚠ ▲ ◇ C▲ C▼。 */
export const tagIcon = (text: string): string => (/^[CP]/.test(text) ? text.slice(0, 2) : [...text][0] ?? '');

const STATE_TEXT: Record<string, string> = {
  WARMING: '热身中', NEUTRAL: '中性', TREND_WATCH: '点火观察', REVERSAL_WATCH: '反转观察', TREND_IGNITION: '⚡点火', REVERSAL_CONFIRMED: '↺反转',
};
const BLOCKER_TEXT: Record<string, string> = {
  gates_lt_3: '同向门不足 3 个', call_chase: '已涨太多，禁追多', put_breakdown: '正 Gamma 浅跌，禁追空', move_short: '顺势位移不够',
  fast_not_aligned: '60 秒快流不同向', not_inflecting: '5 分钟净流未拐头', bounce_short: '反弹幅度不够', band_saturated: '10 分钟宽带已饱和（反转偏晚）',
};
export interface PulseChip { state: string; icon: string; tone: Tone; gates: number[] | null; score: number | null; gap: string; title: string }

const HM = new Intl.DateTimeFormat('en-GB', { timeZone: 'America/New_York', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
const HMS = new Intl.DateTimeFormat('en-GB', { timeZone: 'America/New_York', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' });
export const etHm = (ms: number, sec = false) => (sec ? HMS : HM).format(ms);

/** 补算进度文案：排队 / 读取成交 / 读取 GEX / 评估。 */
export const buildingText = (r: PulseResp | null | undefined): string =>
  `${r?.stage === 'queued' ? '排队中' : r?.stage === 'read' ? '读取成交' : r?.stage === 'gex' ? '读取 GEX' : '补算中'} ${Math.round((r?.progress ?? 0) * 100)}%`;

/** 顶栏状态芯片：当前状态、领先侧四门得分、共振图标、离触发差多少。 */
export function pulseChip(r: PulseResp | null | undefined): PulseChip | null {
  if (!r) return null;
  const base: PulseChip = { state: '', icon: '', tone: 'neutral', gates: null, score: null, gap: '', title: '' };
  if (r.status === 'building') return { ...base, state: buildingText(r), title: '首次打开需从 09:30 起补算，通常不到一分钟；刚重启时会慢一些' };
  if (r.status === 'no_data') return { ...base, state: '无成交数据', title: '该交易日没有落库的逐笔期权流' };
  if (r.status === 'error' || r.status === 'unavailable') return { ...base, state: '计算失败', title: `后端计算失败，稍后自动重试${r.error ? `\n${r.error}` : ''}` };
  const p = r.pulse;
  if (!p?.state) return null;
  if (p.reason === 'tape_gap') return { ...base, state: '断流热身', title: '逐笔期权流中断 ≥3 分钟；恢复后需重新热身 8 分钟，期间不出信号' };
  const side = p.lead_side;
  const g = side && p.gates ? p.gates[side] : null;
  const tr = p.trigger;
  const fired = p.state === 'TREND_IGNITION' || p.state === 'REVERSAL_CONFIRMED';
  const need = [tr && tr.score_gap > 0 ? `${tr.score_gap} 分` : '', tr && tr.margin_gap > 0 ? `分差 ${tr.margin_gap}` : ''].filter(Boolean).join(' · ');
  const blockers = (tr?.blockers ?? []).map((b) => BLOCKER_TEXT[b] ?? b);
  const lines = [
    r.error ? `⚠ 最近一次更新失败，显示的是之前的结果：${r.error}` : '',
    side ? `领先侧 ${side === 'C' ? 'Call（偏多）' : 'Put（偏空）'}；Call ${p.scores?.C ?? '—'} / Put ${p.scores?.P ?? '—'}` : '',
    g ? `G1 快流 ${g.g1}/30 · G2 五分钟净流 ${g.g2}/25 · G3 十分钟宽带 ${g.g3}/25 · G4 扫单与结构 ${g.g4}/20` : '',
    !fired && tr ? `离${tr.path === 'reversal' ? '反转' : '点火'}：${need ? `差 ${need}` : '分数已够'}${blockers.length ? `；${blockers.join('、')}` : ''}` : '',
    p.ts_ms ? `评估时刻 ${etHm(p.ts_ms, true)} ET` : '',
  ];
  return {
    state: STATE_TEXT[p.state] ?? p.state, icon: fired ? p.resonance_icon ?? '' : '',
    tone: !side || p.state === 'NEUTRAL' || p.state === 'WARMING' ? 'neutral' : side === 'C' ? 'up' : 'down',
    gates: g ? [g.g1, g.g2, g.g3, g.g4] : null, score: p.lead_score ?? null,
    gap: fired || !tr ? '' : need ? `差 ${need}` : blockers.length ? '分数已够' : '',
    title: lines.filter(Boolean).join('\n'),
  };
}

export interface PulseRow { timeMs: number; hm: string; text: string; tone: Tone; detail: string; title: string }
/** 脉冲历史列表（新 → 旧）：点火 / 反转；all = 另含翼部与净流拐点；strong = 只留高置信度。不折叠。 */
export function pulseHistory(r: PulseResp | null | undefined, all: boolean, strong = false): PulseRow[] {
  if (!r) return [];
  const major = (r.markers ?? []).filter((m) => !strong || isStrong(m)).map((m) => ({ t: pulseMarkerTag(m), detail: `${m.direction === 'up' ? '多' : '空'} ${Math.round(m.lead_score ?? 0)} 分${m.gates ? ` · ${m.gates.join('/')}` : ''}` }));
  const minor = all && !strong ? [...(r.wing_events ?? []).map(wingTag), ...(r.turns ?? []).map(turnTag)].map((t) => ({ t, detail: '' })) : [];
  return [...major, ...minor].sort((a, b) => b.t.timeMs - a.t.timeMs)
    .map(({ t, detail }) => ({ timeMs: t.timeMs, hm: etHm(t.timeMs), text: t.text, tone: t.tone, detail, title: t.title }));
}

// ---------------- Liq / Flex ----------------
export const LIQ_LABELS: Record<string, { text: string; title: string }> = {
  late_rich_calls_top: { text: '◆Call贵', title: 'Liq/Flex · 尾段 Call 偏贵（见顶风险）' },
  late_put_flex_overtake_bear: { text: '◆Put翼反超', title: 'Liq/Flex · Put 翼 Flex 反超 Call（偏空）' },
  vol_crush_turn_confirm: { text: '◆波动率回落', title: 'Liq/Flex · 波动率回落确认' },
  late_put_exhaustion_bull: { text: '★Put空竭', title: 'Liq/Flex · 尾段 Put 空竭（偏多）' },
  rich_puts_floor_accum_bull: { text: '◆Put托底', title: 'Liq/Flex · Put 偏贵后托底吸筹（偏多）' },
  spot_up_vol_up_resid: { text: '◆价波同涨', title: 'Liq/Flex · 价格与波动率同涨残差（偏空）' },
  call_liq_repel: { text: '◆Call撤单', title: 'Liq/Flex · Call 流动性撤离（偏空）' },
  put_liq_repel: { text: '◆Put撤单', title: 'Liq/Flex · Put 流动性撤离（偏多，需 L1 挂单量）' },
  put_liq_vacuum_watch: { text: '◇Put真空', title: 'Liq/Flex · Put 流动性真空（观察，不作多头支撑）' },
  mm_skew_reprice_bear: { text: '◆Call重定价', title: 'Liq/Flex · 做市商 Call 侧重定价（偏空）' },
  mm_skew_reprice_bull: { text: '◆Put重定价', title: 'Liq/Flex · 做市商 Put 侧重定价（偏多）' },
  txn_call_exhaustion: { text: 'C▼Calls竭', title: 'Liq/Flex · OTM Call 主动买尖峰后 60s 未重定价且 IV 回落（偏空）' },
  txn_put_exhaustion: { text: 'P▲Puts竭', title: 'Liq/Flex · OTM Put 主动买尖峰后 60s 未重定价且 IV 回落（偏多）' },
};
/** 需要 L1 挂单量才成立的多头支撑类信号；链快照缺 L1（size_backed=false）时前端也不画。 */
export const NEEDS_L1 = new Set(['put_liq_repel']);

export function buildLiqTags(r: MicroResp | null | undefined): MicroTag[] {
  if (!r?.signals?.length) return [];
  const backed = r.source_guard?.size_backed !== false;
  const raw: MicroTag[] = [];
  for (const s of r.signals) {
    const meta = LIQ_LABELS[s.name];
    if (!meta) continue;
    if (NEEDS_L1.has(s.name) && (!backed || s.size_backed === false)) continue;
    const tone: Tone = s.direction === 'BULL' ? 'up' : s.direction === 'BEAR' ? 'down' : 'neutral';
    raw.push({ timeMs: s.ts * 1000, text: meta.text, tone, title: meta.title + (s.low_freq_sampling ? '（低频采样）' : '') });
  }
  return foldSameDirection(raw);
}

/** 悬停说明；折叠过的附次数与起止时间。 */
export const tagTip = (t: MicroTag): string[] => [t.title, t.count && t.count > 1
  ? `同向折叠 ${t.count} 次 · ${etHm(t.firstMs ?? t.timeMs)}–${etHm(t.timeMs)} ET` : `${etHm(t.timeMs)} ET`];

export const tagLabel = (t: MicroTag) => (t.count && t.count > 1 ? `${t.text}×${t.count}` : t.text);
