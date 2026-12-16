import { describe, expect, it } from 'vitest';
import { emRows, REGIME } from '../panel/EmCard';
import { mergeSignals } from '../panel/terminal';
import { normalize, SIDE_DEFAULT } from '../panel/sideLayout';
import type { EmHorizon, SignalsResp, TriggerRow } from '../panel/types';

const row = (ts: number, extra: Partial<TriggerRow> = {}): TriggerRow => ({ day: '2026-12-15', ts, signal: 'BULLISH_0DTE_GAMMA_SQUEEZE', uid: '', ...extra });

describe('规格 4.2 卡片', () => {
  const h: EmHorizon = {
    status: 'ok', expiry: '2026-12-15', em_1sd: 5.2, em_straddle: 4.1,
    rails: { upper_1sd: 695.1, lower_1sd: 684.9, upper_2sd: 700.2, lower_2sd: 679.8 },
    discrete: { x085: 4.0, straddle_strangle: 4.3 },
    gamma_theta: { K0: 690, gtbr: 1.35, status: 'ok', regime: 'gamma_scalp', lower_gt: 688.9, upper_gt: 691.1 },
    confluence: [{ wall: 'CW', strike: 695, rail: 'upper_1sd', rail_value: 695.1 }],
  };
  it('展示 EM、轨道、GTBR 体制与墙-锥共振', () => {
    const rows = emRows(h);
    const by = Object.fromEntries(rows.map((r) => [r.label, r]));
    expect(by['EM 1σ'].value).toBe('±5.20');
    expect(by['±1SD 轨道'].value).toBe('684.90 ~ 695.10');
    expect(by.GTBR.value).toContain(REGIME.gamma_scalp);
    expect(by.GTBR.tone).toBe('up');
    expect(by['墙-锥共振'].value).toContain('CW');
  });
  it('缺 30m GK 时 GTBR 显示缺失，不猜；切片不可用时不出行', () => {
    const r = emRows({ ...h, gamma_theta: { K0: 690, gtbr: null, status: 'unavailable', regime: null } });
    expect(r.find((x) => x.label === 'GTBR')!.value).toContain('缺 30m GK');
    expect(emRows({ status: 'unavailable' })).toEqual([]);
    expect(emRows(undefined)).toEqual([]);
  });
});

describe('信号只增不减', () => {
  const base = (th: TriggerRow[], extra: Partial<SignalsResp> = {}): SignalsResp => ({ status: 'ok', events: [], triggered_history: th, ...extra });
  it('较旧的 REST 快照不能让时间线缩水；缺席的行变为不活跃但保留', () => {
    const ws = base([row(100, { active: true }), row(200, { active: true })]);
    const rest = base([row(100, { active: false })]);               // 轮询返回的是更早的快照
    const m = mergeSignals(ws, rest);
    expect(m.triggered_history!.map((x) => x.ts)).toEqual([100, 200]);
    expect(m.triggered_history!.find((x) => x.ts === 200)!.active).toBe(false);
  });
  it('next 的行优先（active 以最新为准）；换日只用 next', () => {
    const m = mergeSignals(base([row(100, { active: false })]), base([row(100, { active: true }), row(300)]));
    expect(m.triggered_history!.find((x) => x.ts === 100)!.active).toBe(true);
    expect(m.triggered_history).toHaveLength(2);
    const nd = mergeSignals(base([row(100)]), base([row(900, { day: '2026-12-16' })]));
    expect(nd.triggered_history!.map((x) => x.ts)).toEqual([900]);
  });
  it('events 同样取并集', () => {
    const ev = (ts: number) => ({ day: '2026-12-15', ts, detector: '5.1_gamma_squeeze', signal: 'S' });
    const m = mergeSignals(base([], { events: [ev(1), ev(2)] }), base([], { events: [ev(2)] }));
    expect(m.events.map((e) => e.ts)).toEqual([1, 2]);
  });
});

describe('侧栏布局迁移', () => {
  it('旧布局缺 4.2 面板：补到信号脉冲前，不重置自定义布局', () => {
    const old = { widths: [300, 260], cols: [[{ id: 'radar', size: 60, collapsed: false }], [{ id: 'ladder', size: 50, collapsed: false },
      { id: 'skew', size: 50, collapsed: false }, { id: 'gex', size: 50, collapsed: false }]] };
    const n = normalize(old);
    expect(n.widths).toEqual([300, 260]);
    expect(n.cols[0].map((s) => s.id)).toEqual(['em', 'radar']);
    expect(normalize(SIDE_DEFAULT).cols.flat().map((s) => s.id).sort()).toEqual(['em', 'gex', 'ladder', 'radar', 'skew']);
  });
});
