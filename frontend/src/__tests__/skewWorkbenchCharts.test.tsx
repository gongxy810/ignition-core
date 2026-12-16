// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { MicroView, RndView, Slice } from '../vol/model';

vi.mock('../panel/panelStore', () => ({ usePanel: () => ({ signals: null, levels: null, em: null, flow: null }) }));
vi.mock('../panel/workbench', async (orig) => ({ ...(await orig<typeof import('../panel/workbench')>()), usePoll: () => [] }));
import { RndOverlay, TiltCard, smileColor } from '../vol/Workbench';
import { cleanMicro } from '../vol/wk';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

describe('工作台图表', () => {
  let root: Root; let host: HTMLDivElement;
  beforeEach(() => { host = document.body.appendChild(document.createElement('div')); root = createRoot(host); });
  afterEach(() => { act(() => root.unmount()); host.remove(); });

  it('Tilt 上下双轨：Call / Put 各一条连续路径，Put 在 0 轴下方，清洗后没有方波', () => {
    const micro = {
      ticker: 'SPX', status: 'ok', day: 'x', season: null,
      points: Array.from({ length: 80 }, (_, i) => { const chain = i % 8 >= 5; const f = { tilt_call: chain ? 0.25 : 0.05 + 0.0007 * i, tilt_put: chain ? -0.4 : -0.2 - 0.0005 * i, flex: 5, liq_otm_call: chain ? 1 : null, liq_otm_put: chain ? 1 : null };
        return { time: 1_000_000 + (571 + i) * 60 - 1_000_000 % 86400 + 0, front: f, '30d': f }; }),
    } as unknown as MicroView;
    act(() => root.render(<TiltCard ticker="SPX" surf={null} micro={cleanMicro(micro)} slices={[]} cur={null} tenor="front" replay={{}} cursor={960} setCursor={() => undefined} />));
    const svg = host.querySelector('[data-testid="tilt-dual"]')!;
    expect(svg).not.toBeNull();
    const call = svg.querySelector('[data-testid="tilt-call"]')!.getAttribute('d')!; const put = svg.querySelector('[data-testid="tilt-put"]')!.getAttribute('d')!;
    expect(call.startsWith('M')).toBe(true); expect((call.match(/M/g) ?? []).length).toBe(1); // 一笔画成，不被 null 打断
    const ys = (d: string) => [...d.matchAll(/[ML][\d.]+,([\d.]+)/g)].map((m) => Number(m[1]));
    const yc = ys(call); const yp = ys(put);
    expect(Math.max(...yc)).toBeLessThan(Math.min(...yp)); // 上轨整体在下轨之上
    const step = (a: number[]) => Math.max(...a.slice(1).map((y, i) => Math.abs(y - a[i])));
    expect(step(yc)).toBeLessThan(12); expect(step(yp)).toBeLessThan(12); // 相邻点无 0.05↔0.25 那样的垂直跳变（整链帧已剔除）
  });

  it('RND 单图叠加：PDF 直方图 + IV 微笑 + Spot 虚线 + ATM IV 虚线，无独立 CDF 子图', () => {
    const K = Array.from({ length: 400 }, (_, i) => 6800 + i * 0.5); // 6800..6999.5
    const pdf = K.map((k) => Math.exp(-0.5 * ((k - 6900) / 15) ** 2) / (15 * Math.sqrt(2 * Math.PI)));
    let acc = 0; const cdf = pdf.map((p) => (acc += p * 0.5)); const tot = acc;
    const v = { status: 'ok', spot: 6895, F: 6896, K_grid: K, rnd_pdf: pdf, rnd_cdf: cdf.map((c) => c / tot) } as unknown as RndView;
    const slice = { F: 6896, expiry: 'e', essvi: { theta: 0.00004, rho: -0.5, psi: 0.006, success: true }, skew: { atm_iv: 0.14 }, quotes: [{ strike: 6850 }, { strike: 6950 }], points: 2 } as unknown as Slice;
    act(() => root.render(<RndOverlay v={v} slice={slice} walls={{ pw: 6880, cw: 6920 }} badges={<span data-testid="b">P</span>} />));
    const ov = host.querySelector('[data-testid="rnd-overlay"]')!;
    expect(ov.querySelectorAll('rect').length).toBeGreaterThan(12);          // PDF 直方图
    expect(ov.querySelectorAll('circle').length).toBeGreaterThan(10);        // IV 微笑点
    expect(ov.querySelector('[data-testid="rnd-atm"]')!.textContent).toContain('ATM IV 14.0%');
    expect(ov.textContent).toContain('Spot 6895');
    expect(ov.textContent).not.toContain('累积概率');
    expect(host.querySelector('[data-testid="b"]')).not.toBeNull();
    // 钟形曲线占满视野：最高的柱接近视野中部，而不是贴边的一根针
    const widths = [...ov.querySelectorAll('rect')].map((r) => Number(r.getAttribute('width')));
    expect(Math.max(...widths)).toBeLessThan(40);
  });

  it('smileColor：左红紫 → 右青绿', () => {
    const rgb = (c: string) => c.match(/\d+/g)!.map(Number);
    expect(rgb(smileColor(0))[0]).toBeGreaterThan(rgb(smileColor(0))[1]);
    expect(rgb(smileColor(1))[1]).toBeGreaterThan(rgb(smileColor(1))[0]);
  });
});
