// @vitest-environment jsdom
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { beforeEach, describe, expect, it } from 'vitest';
import { STRUCT_KEY, loadStructOpts, setStruct, structBands, structLines, structOpts, structText, type StructKey } from '../indicators/structure';
import { StructureMenu } from '../panel/StructureMenu';
import type { StructureResp } from '../panel/types';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
const S: StructureResp = {
  status: 'ok', as_of: '2026-12-11T16:00:00-05:00', zero_gamma: { value: 701, status: 'ok' }, vflip: 690,
  volatility_trigger: { value: 703.5, status: 'ok', kappa: { value: 1.2, source: 'default' } }, vt_discrete: { value: 695, status: 'ok' },
  call_wall: 710, put_wall: 690, abs_gamma: 700, call_wall_0dte: 706, put_wall_0dte: null, gex_levels: { levels: [] },
  max_pain: { nearest: { expiry: '2026-12-11', value: 702 }, main: null }, walls_0dte_series: [[100, 705, null], [160, 706, null]],
  blind_spots: { status: 'ok', levels: [{ rank: 1, label: 'BL 1', price: 700, density: 2 }], assets: [{ asset: 'QQQ', used: true }, { asset: 'TLT', used: false }] },
};
const KEYS: StructKey[] = ['VT', 'VFLIP', 'W0', 'MP', 'BL'];
const all = (v: boolean) => Object.fromEntries(KEYS.map((k) => [k, v])) as Record<StructKey, boolean>;
beforeEach(() => { KEYS.forEach((k) => setStruct(k, false)); localStorage.clear(); });

describe('结构点位叠加', () => {
  it('默认全关：不画任何线 / 带', () => {
    expect(loadStructOpts()).toEqual(all(false));
    expect(structLines(S, structOpts)).toEqual([]);
    expect(structBands(S, structOpts)).toEqual([]);
    localStorage.setItem(STRUCT_KEY, 'null');
    expect(loadStructOpts()).toEqual(all(false));
  });
  it('只画有值的项；0DTE 墙带阶梯点；BL 为 ±0.05% 带', () => {
    expect(structLines(S, all(true)).map((l) => [l.key, l.price])).toEqual([['VT', 703.5], ['VFlip', 690], ['CW0', 706], ['MaxPain', 702]]);
    expect(structLines(S, all(true)).find((l) => l.key === 'CW0')!.steps).toEqual([[100000, 705], [160000, 706]]);
    const [b] = structBands(S, all(true));
    expect([b.lo, b.hi]).toEqual([700 * 0.9995, 700 * 1.0005]);
  });
  it('无数据 / 未就绪 / 旧后端缺字段都不报错', () => {
    for (const s of [null, undefined, { status: 'pending' } as StructureResp, { status: 'ok' } as StructureResp]) {
      expect(structLines(s, all(true))).toEqual([]);
      expect(structBands(s, all(true))).toEqual([]);
      KEYS.forEach((k) => expect(structText(k, s, String)).toBeNull());
    }
  });
  it('菜单：显示数值、缺值「—」、勾选即持久化', () => {
    const host = document.body.appendChild(document.createElement('div'));
    const root = createRoot(host);
    act(() => root.render(<StructureMenu data={{ ...S, call_wall_0dte: null }} />));
    act(() => (host.querySelector('[data-testid=structure-btn]') as HTMLButtonElement).click());
    const rows = [...document.querySelectorAll('.st-row')].map((r) => r.querySelector('.mono')!.textContent);
    expect(rows).toEqual(['703.50', '690.00', '—', '702.00 · 12-11', '1 个']);
    act(() => (document.querySelector('[data-testid=st-BL]') as HTMLInputElement).click());
    expect(structOpts.BL).toBe(true);
    expect(loadStructOpts().BL).toBe(true);
    act(() => root.unmount());
    host.remove();
  });
});
