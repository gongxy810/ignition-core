import { beforeEach, describe, expect, it } from 'vitest';
import { hasContent, loadTerminal, retain, retainPanel, saveTerminal } from '../panel/terminal';
import type { TickerPanel } from '../panel/panelStore';

const sigOk = { status: 'closed', detectors: { '5.2_hiro_divergence': { status: 'ok' } }, events: [], terminal: { day: '2026-12-10' } };
const sigEmpty = { status: 'pending', detectors: {}, events: [] };
const lvOk: Record<string, unknown> = { status: 'ok', spot: 700 };
const base: TickerPanel = { levels: null, exposures: null, em: null, signals: null, flow: null };

describe('最近交易日终态保留', () => {
  beforeEach(() => { try { localStorage.clear(); } catch { /* no dom */ } });

  it('失败或无内容不覆盖已有内容；有内容即覆盖', () => {
    expect(retain('signals', sigOk, null)).toBe(sigOk);
    expect(retain('signals', sigOk, sigEmpty)).toBe(sigOk);
    const nextDay = { ...sigOk, terminal: { day: '2026-12-11' } };
    expect(retain('signals', sigOk, nextDay)).toBe(nextDay);
    expect(retain('levels', lvOk, { status: 'pending' })).toBe(lvOk);
    expect(retain('levels', null, { status: 'no_source' })).toEqual({ status: 'no_source' });
    expect(retain('flow', { status: 'ok' }, { status: 'waiting' })).toEqual({ status: 'ok' });
  });

  it('hasContent 口径', () => {
    expect(hasContent('signals', sigEmpty)).toBe(false);
    expect(hasContent('signals', { status: 'x', events: [{}] })).toBe(true);
    expect(hasContent('exposures', { status: 'ok', by_strike: { strike: [] } })).toBe(false);
  });

  it('retainPanel 只处理 patch 里的键', () => {
    const prev = { ...base, signals: sigOk as never, levels: lvOk as never };
    expect(retainPanel(prev, { signals: null })).toEqual({ signals: sigOk });
  });

  it('localStorage 往返：只存有内容的面板，不存 flow', () => {
    if (typeof localStorage === 'undefined') return;
    saveTerminal('SPY', { ...base, signals: sigOk as never, levels: { status: 'pending' } as never, flow: { status: 'ok' } as never });
    expect(loadTerminal('SPY')).toEqual({ signals: sigOk });
    expect(loadTerminal('QQQ')).toEqual({});
  });
});
