// @vitest-environment jsdom
import React from 'react';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { HIRO_DEFAULTS, hiroOpts, loadHiroOpts, onHiroChange, setHiro } from '../indicators/hiro';
import { HiroBar } from '../panel/HiroBar';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
let root: Root;
let host: HTMLDivElement;
const mount = () => act(() => root.render(<HiroBar flow={null} />));
const sel = () => host.querySelector('[data-testid=hiro-style]') as HTMLSelectElement;
const pick = (v: string) => act(() => { sel().value = v; sel().dispatchEvent(new Event('change', { bubbles: true })); });

beforeEach(() => { setHiro({ ...HIRO_DEFAULTS }); host = document.body.appendChild(document.createElement('div')); root = createRoot(host); });
afterEach(() => { act(() => root.unmount()); host.remove(); setHiro({ ...HIRO_DEFAULTS }); });

describe('HIRO 形态下拉', () => {
  it('三个选项、默认 Line，原按钮已移除', () => {
    mount();
    expect([...sel().options].map((x) => [x.value, x.text])).toEqual([['line', 'Line'], ['candle', 'Candle'], ['ohlc', 'OHLC']]);
    expect(sel().value).toBe('line');
    expect([...host.querySelectorAll('button')].map((b) => b.textContent)).toEqual(['Total', 'Put/Call', 'All Trades', 'Next Expiry']);
  });
  it('选择后立即生效、通知主图重绘并持久化，其他口径不变', () => {
    mount();
    let n = 0;
    const off = onHiroChange(() => { n += 1; });
    for (const v of ['candle', 'ohlc', 'line']) {
      pick(v);
      expect(sel().value).toBe(v);
      expect(hiroOpts).toEqual({ ...HIRO_DEFAULTS, style: v });
      expect(loadHiroOpts().style).toBe(v);
    }
    off();
    expect(n).toBe(3);
  });
  it('重新打开时恢复上次形态；Put/Call 下 Candle / OHLC 不可选（同原按钮）', () => {
    setHiro({ style: 'ohlc' });
    mount();
    expect(sel().value).toBe('ohlc');
    const pc = [...host.querySelectorAll('button')].find((b) => b.textContent === 'Put/Call')!;
    act(() => pc.click());
    expect([...sel().options].map((x) => x.disabled)).toEqual([false, true, true]);
    expect(hiroOpts.style).toBe('ohlc');
  });
});
