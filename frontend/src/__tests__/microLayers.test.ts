import { describe, expect, it } from 'vitest';
import { barIndexAt, buildLiqTags, buildPulseTags, foldSameDirection, placeTags, pulseMarkerTag, tagLabel, tagTip, turnTag, wingTag, type MicroTag, type PulseResp, type MicroResp } from '../flow/microModel';
import { isLegacyFlowSignal } from '../indicators/overlays';
import { callSplitBadge, charmDual, speedCliffText, zommaFlipText, type HgreeksResp } from '../vol/hgModel';
import { resolveBasis, statusBadges, wallProbItems } from '../vol/wk';

const M = 60_000;

describe('Flow Pulse 标记', () => {
  it('点火 / 反转 / 共振 / 冲突降级 文案与方向', () => {
    expect(pulseMarkerTag({ ts_ms: 1, state: 'TREND_IGNITION', direction: 'up' })).toMatchObject({ text: '⚡点火', tone: 'up' });
    expect(pulseMarkerTag({ ts_ms: 1, state: 'REVERSAL_CONFIRMED', direction: 'down', tier: 'STANDARD' })).toMatchObject({ text: '↺反转', tone: 'down' });
    expect(pulseMarkerTag({ ts_ms: 1, state: 'REVERSAL_CONFIRMED', direction: 'up', tier: 'REV_MICRO_CONFIRMED' }).text).toBe('★↻反转');
    expect(pulseMarkerTag({ ts_ms: 1, state: 'TREND_IGNITION', direction: 'up', tier: 'CAUTION_CONFLICT' }).text).toBe('⚠');
  });
  it('OTM 翼部与净流拐点', () => {
    expect(wingTag({ ts_ms: 1, kind: 'C_UP_UP' }).text).toBe('C▲▲');
    expect(wingTag({ ts_ms: 1, kind: 'C_DOWN_OTM' }).text).toBe('C▼OTM');
    expect(turnTag({ ts_ms: 1, kind: 'P_TIDE_TURN_UP' })).toMatchObject({ text: '▲P潮拐头', tone: 'up' });
    expect(turnTag({ ts_ms: 1, kind: 'CALL_CLOSE_SHORT' }).text).toBe('◇Call平仓空');
  });
  it('15 分钟同向折叠：只留最新一个并记次数与起止；反向各自保留', () => {
    const t = (ms: number, text: string, tone: MicroTag['tone'] = 'up'): MicroTag => ({ timeMs: ms, text, tone, title: '' });
    const out = foldSameDirection([t(0, '⚡点火'), t(5 * M, '⚡点火'), t(14 * M, '⚡点火'), t(40 * M, '⚡点火'), t(6 * M, '⚡点火', 'down')]);
    expect(out.map((x) => [x.timeMs / M, x.tone, x.count ?? 1])).toEqual([[6, 'down', 1], [14, 'up', 3], [40, 'up', 1]]);
    expect(tagLabel(out[1])).toBe('⚡点火×3');
    expect(tagLabel(out[0])).toBe('⚡点火');
    expect(out[1].firstMs).toBe(0);
    expect(tagTip(out[1])[1]).toBe('同向折叠 3 次 · 19:00–19:14 ET');
    expect(foldSameDirection([t(0, '⚡点火'), t(20 * M, '⚡点火')], 30 * M)).toHaveLength(1);
  });
  it('仅高置信度：★ / 点火 ≥70 / 反转 ≥55，⚠ 与无评分的次级信号隐藏；先过滤再折叠', () => {
    const r: PulseResp = { ticker: 'SPX', wing_events: [{ ts_ms: 1, kind: 'C_UP_UP' }], markers: [
      { ts_ms: 1, state: 'TREND_IGNITION', direction: 'up', lead_score: 72, tier: 'STANDARD' }, { ts_ms: 5 * M, state: 'TREND_IGNITION', direction: 'up', lead_score: 66, tier: 'STANDARD' },
      { ts_ms: 2 * M, state: 'TREND_IGNITION', direction: 'up', lead_score: 90, tier: 'CAUTION_CONFLICT' }, { ts_ms: 3 * M, state: 'REVERSAL_CONFIRMED', direction: 'up', lead_score: 50, tier: 'STANDARD' },
      { ts_ms: 4 * M, state: 'REVERSAL_CONFIRMED', direction: 'up', lead_score: 42, tier: 'REV_MICRO_CONFIRMED' }] };
    expect(buildPulseTags(r, true, { strong: true }).map((x) => [x.text, x.timeMs, x.count ?? 1])).toEqual([['⚡点火', 1, 1], ['★↻反转', 4 * M, 1]]);
  });
  it.each([1, 2, 3, 5, 15, 30, 60, 240])('%i 分钟周期：每个时刻都落到包含它的那根 K 线', (tf) => {
    const open = Date.UTC(2026, 11, 15, 14, 30), times = Array.from({ length: Math.ceil(390 / tf) }, (_, i) => open + i * tf * M);
    for (const min of [0, 0.5, 1, 14.5, 15, 187.5, 389.5]) expect(barIndexAt(times, open + min * M)).toBe(Math.floor(min / tf));
    expect(barIndexAt(times, open + 1000 * M)).toBe(times.length - 1);
    expect(barIndexAt(times, open - 1)).toBe(-1);
  });
  it('大周期同一根 K 线内的同类标记再合并；点火 / 反转排在次级信号前', () => {
    const t = (min: number, text: string): MicroTag => ({ timeMs: min * M, text, tone: 'up', title: '' });
    const tags = [t(1, 'C▲▲'), t(2, '⚡点火'), t(40, '⚡点火')];
    expect(placeTags(tags, [0, 60 * M]).map((x) => [x.bar, tagLabel(x.tag)])).toEqual([[0, '⚡点火×2'], [0, 'C▲▲']]);
    expect(placeTags(tags, Array.from({ length: 60 }, (_, i) => i * M)).map((x) => x.bar)).toEqual([2, 40, 1]);
    expect(tags[1].count).toBeUndefined();
  });
  it('buildPulseTags 汇总三路来源并容忍空响应', () => {
    expect(buildPulseTags(null)).toEqual([]);
    const r: PulseResp = { ticker: 'SPY', markers: [{ ts_ms: 2 * M, state: 'TREND_IGNITION', direction: 'up' }], wing_events: [{ ts_ms: M, kind: 'C_UP_UP' }], turns: [{ ts_ms: 3 * M, kind: 'P_TIDE_TURN_UP' }] };
    expect(buildPulseTags(r).map((x) => x.text)).toEqual(['C▲▲', '⚡点火', '▲P潮拐头']);
  });
  it('旧流向标签从主图剔除', () => {
    expect(['FLOW_TURN_UP', 'FLOW_TURN_DOWN', 'FLOW_EXTREME_UP', 'FLOW_EXTREME_DOWN'].every(isLegacyFlowSignal)).toBe(true);
    expect(isLegacyFlowSignal('BULLISH_0DTE_GAMMA_SQUEEZE')).toBe(false);
  });
});

describe('Liq/Flex 标记', () => {
  const sig = (name: string, direction: 'BULL' | 'BEAR' | 'WATCH', ts: number, extra = {}) => ({ name, direction, ts, ...extra });
  it('◆Call贵 / ★Put空竭 / C▼Calls竭 / ◇Put真空', () => {
    const r: MicroResp = { ticker: 'SPY', source_guard: { size_backed: true }, signals: [
      sig('late_rich_calls_top', 'BEAR', 100), sig('late_put_exhaustion_bull', 'BULL', 4000), sig('txn_call_exhaustion', 'BEAR', 8000), sig('put_liq_vacuum_watch', 'WATCH', 12000)] };
    const tags = buildLiqTags(r);
    expect(tags.map((x) => x.text)).toEqual(['◆Call贵', '★Put空竭', 'C▼Calls竭', '◇Put真空']);
    expect(tags.map((x) => x.tone)).toEqual(['down', 'up', 'down', 'neutral']);
    expect(tags[0].timeMs).toBe(100_000);
  });
  it('缺 L1（size_backed=false）不画多头支撑 put_liq_repel，真空观察仍画', () => {
    const r: MicroResp = { ticker: 'SPY', source_guard: { size_backed: false }, signals: [sig('put_liq_repel', 'BULL', 10), sig('put_liq_vacuum_watch', 'WATCH', 20)] };
    expect(buildLiqTags(r).map((x) => x.text)).toEqual(['◇Put真空']);
    const ok: MicroResp = { ticker: 'SPY', source_guard: { size_backed: true }, signals: [sig('put_liq_repel', 'BULL', 10)] };
    expect(buildLiqTags(ok).map((x) => x.text)).toEqual(['◆Put撤单']);
    expect(buildLiqTags({ ticker: 'X', status: 'no_data', signals: [] })).toEqual([]);
  });
});

describe('0d RND 拆墙优先 / EM 兜底徽章', () => {
  const wp = (o: object) => ({ source: null, put_wall: null, call_wall: null, p_below_pw: null, p_above_cw: null, ...o }) as never;
  it('strike_profile 拆墙 → 墙内概率，悬停写明来源', () => {
    const b = resolveBasis(wp({ source: 'strike_profile', put_wall: 6950, call_wall: 7050 }), 7000, 7000, null, null, 7000);
    expect(b).toMatchObject({ kind: 'wall', lo: 6950, hi: 7050, source: 'strike_profile' });
    expect(b.title).toContain('strike_profile');
  });
  it('拆不出 → EM ±1SD 兜底；都无 → none（—）', () => {
    const em = resolveBasis(wp({ source: 'em_1sd', put_wall: 6930, call_wall: 7070 }), null, null, null, null, 7000);
    expect(em).toMatchObject({ kind: 'em', source: 'em_1sd' });
    expect(em.names[0]).toBe('P(<EM−)');
    const none = resolveBasis(wp({ source: null }), 6950, 7050, 6900, 7100, 7000);
    expect(none.kind).toBe('none');            // 后端已判定无墙：不再用本地可能坍缩的墙位
    expect(wallProbItems(wp({ source: null })).map((i) => i.value)).toEqual([null, null]);
  });
  it('旧后端无 wall_prob → 退回本地口径', () => {
    expect(resolveBasis(undefined, 6950, 7050, 6900, 7100, 7000)).toMatchObject({ kind: 'wall', source: 'levels' });
    expect(resolveBasis(null, 7000, 7000, 6900, 7100, 7000)).toMatchObject({ kind: 'em' });
  });
  it('概率卡标签随来源切换', () => {
    expect(wallProbItems(wp({ source: 'em_1sd', put_wall: 1, call_wall: 2, p_below_pw: 0.1, p_above_cw: 0.2 })).map((i) => i.label)).toEqual(['P(<EM−)', 'P(>EM+)']);
    expect(wallProbItems(wp({ source: 'strike_profile', put_wall: 1, call_wall: 2 })).map((i) => i.label)).toEqual(['P(<PW)', 'P(>CW)']);
  });
});

describe('基线 / 采样徽章与高阶 Greeks', () => {
  it('临时基线 / 低频采样独立出现，互不影响', () => {
    expect(statusBadges({ baseline: { baseline_mode: 'cold_start_1d', days: 2, need: 5 }, low_freq_sampling: false }).map((b) => b.text)).toEqual(['临时基线']);
    expect(statusBadges({ baseline: { baseline_mode: 'tod_ready' }, low_freq_sampling: true }).map((b) => b.text)).toEqual(['低频采样']);
    expect(statusBadges({ baseline: { baseline_mode: 'cold_start_1d' }, low_freq_sampling: true }).map((b) => b.key)).toEqual(['provisional', 'low_freq']);
    expect(statusBadges(null)).toEqual([]);
  });
  const conv = (charm: number) => ({ net_gex_1pct: 0, vanna_shares_per_vol_pt: 0, charm_shares_per_day: 0, gamma_demand_usd: 0, vanna_demand_usd: 0, charm_demand_usd: charm, total_3factor_demand_usd: 0 });
  it('Charm 双口径：反向 → 分歧高亮', () => {
    const h = (a: number, b: number): HgreeksResp => ({ ticker: 'SPY', status: 'ok', three_factor: { status: 'ok', conventions: { street_oi: conv(a), customer_long_0dte: conv(b) } } });
    expect(charmDual(h(1e6, -1e6)).diverge).toBe(true);
    expect(charmDual(h(1e6, 2e6)).diverge).toBe(false);
    expect(charmDual(null)).toMatchObject({ street: null, diverge: false, text: '—' });
  });
  it('Speed Cliff / Zomma Flip 文案与缺省', () => {
    const h: HgreeksResp = { ticker: 'SPY', status: 'ok', speed_cliff: { status: 'ok', speed_cliff_strike: 7000, speed_usd_per_pt: 1.5e6 }, zomma_flip: { status: 'ok', zomma_flip_shift_per_vol_pt: -3.2 } };
    expect(speedCliffText(h)).toContain('7000');
    expect(zommaFlipText(h)).toBe('-3.2 pt / 1 vol pt');
    expect(speedCliffText(null)).toBe('—'); expect(zommaFlipText({ ticker: 'X', status: 'ok', zomma_flip: { status: 'unavailable' } })).toBe('—');
  });
  it('个股 CALL_SQUEEZE / SUPPRESS 徽章；IV 缺失时提示降级', () => {
    expect(callSplitBadge({ ticker: 'AAPL', call_split: { state: 'CALL_SQUEEZE_BULL' } })).toMatchObject({ text: 'CALL_SQUEEZE', tone: 'up' });
    const s = callSplitBadge({ ticker: 'AAPL', call_split: { state: 'CALL_WALL_SUPPRESS_BEAR', iv_unavailable: true } });
    expect(s).toMatchObject({ text: 'CALL_SUPPRESS', tone: 'down' }); expect(s?.title).toContain('降级');
    expect(callSplitBadge({ ticker: 'SPX' })).toBeNull();
    expect(callSplitBadge({ ticker: 'AAPL', call_split: { state: null } })).toBeNull();
  });
});

import { microSuffix, setMicroState, getMicroState } from '../flow/microStatus';
describe('按钮状态后缀', () => {
  it('关闭不显示；加载「…」；0 信号「0」；有信号显示数量；失败「!」', () => {
    expect(microSuffix(false, { phase: 'ok', count: 3 }).text).toBe('');
    expect(microSuffix(true, { phase: 'loading', count: 0 }).text).toBe('…');
    expect(microSuffix(true, { phase: 'ok', count: 0 }).text).toBe('0');
    expect(microSuffix(true, { phase: 'ok', count: 4 }).text).toBe('4');
    expect(microSuffix(true, { phase: 'error', count: 0 }).text).toBe('!');
  });
  it('状态写入只在变化时通知', () => {
    setMicroState('pulse', { phase: 'ok', count: 2 });
    expect(getMicroState().pulse).toEqual({ phase: 'ok', count: 2 });
    const before = getMicroState();
    setMicroState('pulse', { phase: 'ok', count: 2 });
    expect(getMicroState()).toBe(before);
  });
});

import { afterEach, vi } from 'vitest';
import { createPulseIndicator, layoutTags } from '../indicators/microLayers';
import { api } from '../services/api';
describe('主图排布与切周期', () => {
  const open = Date.UTC(2026, 11, 15, 14, 30);
  const bars = (tf: number) => Array.from({ length: Math.ceil(390 / tf) }, (_, i) => ({ time: open + i * tf * M, open: 100, high: 101, low: 99, close: 100 }));
  const coords = { width: 4000, logicalToX: (i: number) => i * 8, priceToY: (p: number) => (200 - p) * 5 };
  const tag = (min: number, text: string, tone: MicroTag['tone'] = 'down'): MicroTag => ({ timeMs: open + min * M, text, tone, title: '' });
  afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

  it('同柱 / 相邻柱不压字：有水平重叠的标记上下至少隔 6px；缺口占位上的信号照样画', () => {
    const bs = bars(1); bs[10] = { ...bs[10], open: NaN, high: NaN, low: NaN, close: NaN };
    const d = { tags: [tag(10, '⚡点火'), tag(10, '↺反转'), tag(11, '◇Call平仓空'), tag(12, '⚠'), tag(10, 'C▲▲', 'up'), tag(11, '⚡点火', 'up')] };
    const out = layoutTags({ bars: bs, coords, scale: {}, bounds: {} } as never, d, (s) => s.length * 8);
    expect(out).toHaveLength(6);
    for (const a of out) for (const b of out) if (a !== b && Math.abs(a.x - b.x) < (a.w + b.w) / 2) expect(Math.abs(a.y - b.y)).toBeGreaterThanOrEqual(14 + 6 - 0.01);
    expect(out[0]).toMatchObject({ x: 80, label: '⚡点火' });
    expect(out.find((b) => b.tag.text === '◇Call平仓空')!.label).toBe('◇');        // 次级信号放不下 → 图标
  });

  it('切周期重建指标：缓存还在，不重新请求，立即把当日与历史日信号交给新图', async () => {
    vi.stubGlobal('window', globalThis);
    const pulse = vi.spyOn(api, 'pulse').mockImplementation(async (ticker, day) => ({ ticker, day: day ?? '2026-12-16', status: 'ok',
      markers: [{ ts_ms: open + (day ? 0 : 1440 * M), state: 'TREND_IGNITION', direction: 'up' }] }));
    const start = (tf: number) => {
      const pushData = vi.fn(), ind = createPulseIndicator();
      ind.start({ symbol: 'QQQ', timeframe: String(tf), bars: () => bars(tf), pushData, emit: vi.fn() } as never, {});
      return { ind, last: () => (pushData.mock.lastCall![0] as { tags: MicroTag[] }).tags.length };
    };
    const a = start(1);
    await vi.waitFor(() => expect(a.last()).toBe(1));
    a.ind.onViewport({ from: open, to: open + 390 * M });
    await vi.waitFor(() => expect(a.last()).toBe(2));
    a.ind.stop();
    const n = pulse.mock.calls.length;
    for (const tf of [2, 5, 15, 60]) { const b = start(tf); expect(b.last()).toBe(2); b.ind.stop(); }
    expect(pulse).toHaveBeenCalledTimes(n);
  });
});
