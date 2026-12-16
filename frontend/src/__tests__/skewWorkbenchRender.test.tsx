// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../services/api';
import { liveSocket } from '../services/ws';

const PANEL = {
  signals: { status: 'ok', detectors: { '5.1': { status: 'ok' }, '5.3': { status: 'insufficient_sample' } },
    triggered_history: [{ ts: Date.UTC(2026, 11, 15, 18, 46) / 1000, signal: 'BEARISH_GAMMA_AIR_POCKET', direction: 'down', module: '5.1', time_et: '13:46:00', price: 6900, payload: { replay_preview: true } }],
    timeline: [] },
  levels: { status: 'ok', totals: { gex_usd_1pct: -1e9 }, labels: {} },
  em: null,
  flow: { status: 'ok', series: [] },
};
vi.mock('../panel/panelStore', () => ({ usePanel: () => PANEL }));
vi.mock('../panel/workbench', async (orig) => ({ ...(await orig<typeof import('../panel/workbench')>()), usePoll: () => [] }));

import { VolView } from '../vol/VolView';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

describe('0DTE SKEW 工作台渲染', () => {
  let root: Root; let host: HTMLDivElement;
  const q = (s: string) => host.querySelector(`[data-testid="${s}"]`) as HTMLElement | null;
  const tick = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  const mount = async () => { act(() => root.render(<VolView ticker="SPX" />)); await tick(10); };
  beforeEach(() => {
    vi.useFakeTimers(); localStorage.clear();
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null);
    vi.spyOn(liveSocket, 'subscribe').mockImplementation(() => () => undefined);
    vi.spyOn(liveSocket, 'onItem').mockImplementation(() => () => undefined);
    vi.spyOn(api, 'volSurface').mockResolvedValue({ ticker: 'SPX', status: 'no_data', detail: '曲面未就绪' } as never);
    vi.spyOn(api, 'volCone').mockResolvedValue({ ticker: 'SPX', status: 'no_data' } as never);
    vi.spyOn(api, 'volMicro').mockResolvedValue({ ticker: 'SPX', status: 'no_data', detail: '没有样本' } as never);
    vi.spyOn(api, 'rnd').mockResolvedValue({ status: 'no_data', detail: '无分布' } as never);
    vi.spyOn(api, 'klines').mockResolvedValue({ bars: [] } as never);
    host = document.body.appendChild(document.createElement('div')); root = createRoot(host);
  });
  afterEach(() => { act(() => root.unmount()); host.remove(); vi.restoreAllMocks(); vi.useRealTimers(); });

  const pick = async (label: string) => { const b = [...host.querySelectorAll('[data-testid="wk-presets"] button')].find((x) => x.textContent === label) as HTMLButtonElement; act(() => b.click()); await tick(10); };

  it('默认五宫格：5 张图，无右侧诊断栏，底部回放条禁用（实时）', async () => {
    await mount();
    expect(q('wk-five')).not.toBeNull();
    for (const id of ['wk-surface', 'wk-tilt', 'wk-flux', 'wk-liq', 'wk-rnd']) expect(q(id), id).not.toBeNull();
    expect(q('wk-diag')).toBeNull();
    expect(q('wk-play')!.textContent).toContain('LIVE');
    expect((q('wk-play')!.querySelector('input[type=range]') as HTMLInputElement).disabled).toBe(true);
    expect(q('rnd-badges')!.textContent).toContain('P(<PW) —'); // 无墙位 / 无分布 → 降级占位
  });

  it('3D+Tilt+Flux：评估条 + 诊断栏 + EVENTS 倒序，预览行带 [回放测试]', async () => {
    await mount(); await pick('3D + Tilt + Flux');
    expect(q('wk-tilt3')).not.toBeNull();
    expect(q('tri-skew')).not.toBeNull(); expect(q('tri-flux')).not.toBeNull(); expect(q('tri-liq')).not.toBeNull();
    expect(q('diag-main')!.className).toContain('is-bear'); // 触发在 30 分钟外 → 回落到负 Gamma 体制
    expect(q('wk-events')!.textContent).toContain('[回放测试]');
    expect(q('wk-liq')).toBeNull(); expect(q('wk-rnd')).toBeNull();
  });

  it('3D 聚焦：Tilt 与 Flux 上下堆叠；选择会记住，经典四宫仍可用', async () => {
    await mount(); await pick('3D 聚焦');
    expect(q('wk-focus')!.querySelector('.wk-stack')!.querySelectorAll('.wk-card').length).toBe(2);
    expect(localStorage.getItem('ignition-vol-preset')).toBe('focus');
    await pick('经典四宫');
    expect(q('wk-focus')).toBeNull(); expect(q('vol-view')!.querySelector('.vl-grid')).not.toBeNull();
    expect((q('vol-view')!.querySelector('.vl-grid') as HTMLElement).style.display).not.toBe('none');
  });
});
