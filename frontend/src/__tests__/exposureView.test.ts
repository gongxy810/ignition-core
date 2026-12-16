import { describe, expect, it } from 'vitest';
import { applyView, asExposures, emptyText, hintText, histDots, toggleHist, modelNote, parseView, viewQuery } from '../panel/exposureView';
import { gexRows } from '../panel/workbench';
import type { ModelExposuresResp } from '../panel/types';

const R: ModelExposuresResp = {
  ticker: 'SPY', status: 'ok', model: 'orderflow', basis: null, spot: 700,
  by_strike: { strike: [690, 700, 710], values: [-50, 100, 20] }, totals: { gex_usd_1pct: 70 },
  history: { '10m': { as_of: '2026-12-10T10:50:00-05:00', values: [-25, -100, null], total: -125 }, '30m': null, '60m': { as_of: 'x', values: [0, 300, 10], total: 310 } },
  calibration: { init: 'naive', contracts_calibrated: 0, coverage: 0.85 }, degradations: ['x'],
};

describe('敞口口径切换', () => {
  it('默认值 / 坏的本地存储 → 原有口径', () => {
    expect(parseView(null).model).toBe('default');
    expect(parseView('{bad').model).toBe('default');
    expect(parseView('{"model":"zzz","metric":"nope","hist":["60m","9m"]}')).toEqual({ model: 'default', metric: 'gex_usd_1pct', zeroDte: false, hist: ['60m'] });
  });
  it('查询参数', () => {
    expect(viewQuery({ model: 'naive:synthetic_oi', metric: 'vex_usd', zeroDte: true, hist: [] })).toEqual({ model: 'naive', basis: 'synthetic_oi', scope: '0dte', metric: 'vex_usd' });
    expect(viewQuery({ model: 'orderflow', metric: 'dex_usd', zeroDte: false, hist: [] })).toEqual({ model: 'orderflow', scope: 'all', metric: 'dex_usd' });
  });
  it('复用原有对称表', () => {
    const g = gexRows(asExposures(R), null, 700, 30);
    expect(g.rows.map((r) => [r.strike, r.net])).toEqual([[710, 20], [700, 100], [690, -50]]);
    expect(asExposures({ ...R, by_strike: null })).toBeNull();
  });
  it('历史点：符号决定左右、超出封顶、无快照不画', () => {
    expect(histDots(R, 700, 100, ['10m', '30m', '60m'])).toEqual([{ h: '10m', side: 'p', w: 1, v: -100 }, { h: '60m', side: 'c', w: 1, v: 300 }]);
    expect(histDots(R, 710, 100, ['10m'])).toEqual([]);
    expect(histDots(R, 690, 100, ['10m', '60m'])).toEqual([{ h: '10m', side: 'p', w: 0.25, v: -25 }]);
  });
  it('说明写明初值与覆盖率', () => {
    expect(modelNote(R)).toContain('没有上一交易日收盘估计');
    expect(modelNote(R)).toContain('85%');
    expect(emptyText({ ...R, status: 'no_0dte' })).toContain('当日到期');
  });
});

describe('控件始终有反应', () => {
  const d = parseView(null);
  it('默认口径下点任何控件 → 立即切到本机口径并带上所选项', () => {
    expect(applyView(d, { metric: 'vex_usd' })).toMatchObject({ model: 'naive:oi', metric: 'vex_usd', zeroDte: false });
    expect(applyView(d, { zeroDte: true })).toMatchObject({ model: 'naive:oi', zeroDte: true });
    expect(toggleHist(d, '30m')).toMatchObject({ model: 'naive:oi', hist: ['30m'] });
    expect(applyView(applyView(d, { zeroDte: true }), { model: 'default' }).model).toBe('default');
  });
  it('历史按钮开关', () => {
    const v = applyView(d, { model: 'orderflow' });
    expect(toggleHist(v, '30m').hist).toEqual(['10m', '60m']);
    expect(toggleHist(toggleHist(v, '10m'), '10m').hist).toEqual(['10m', '30m', '60m']);
  });
  it('轻提示：加载 / 失败 / 没有快照 / 部分缺 / 重建中 / 正常', () => {
    const v = applyView(d, { model: 'orderflow' });
    const none = { ...R, frames: 0, history: { '10m': null, '30m': null, '60m': null } };
    expect(hintText(d, null, 'ok')).toBe('');
    expect(hintText(v, null, 'loading')).toContain('加载中');
    expect(hintText(v, null, 'error', 'HTTP 500')).toContain('HTTP 500');
    expect(hintText(v, none, 'ok')).toContain('暂无历史快照');
    expect(hintText(v, { ...R, frames: 12 }, 'ok')).toBe('暂无 30 分钟前快照');
    expect(hintText({ ...v, hist: ['10m'] }, { ...R, frames: 12 }, 'ok')).toBe('');
    expect(hintText({ ...v, hist: [] }, { ...R, rebuilding: '2026-12-11' }, 'ok')).toContain('12-11');
  });
});
