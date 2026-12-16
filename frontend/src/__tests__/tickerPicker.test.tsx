// @vitest-environment jsdom
import React from 'react';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { TickerPicker, isPickerShortcut, searchTickers } from '../panel/TickerPicker';
import { HeaderBar } from '../panel/Header';
import type { TickerInfo } from '../chart/types';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
let root: Root;
let host: HTMLDivElement;
beforeEach(() => { host = document.body.appendChild(document.createElement('div')); root = createRoot(host); });
afterEach(() => { act(() => root.unmount()); host.remove(); });
const show = (el: React.ReactElement) => act(() => root.render(el));
const q = (id: string) => host.querySelector(`[data-testid="${id}"]`) as HTMLElement;
const type = (el: HTMLElement, v: string) => act(() => {
  const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
  set.call(el, v); el.dispatchEvent(new Event('input', { bubbles: true }));
});
const key = (el: HTMLElement, k: string) => act(() => { el.dispatchEvent(new KeyboardEvent('keydown', { key: k, bubbles: true })); });
const click = (el: HTMLElement) => act(() => { el.dispatchEvent(new MouseEvent('click', { bubbles: true })); });

const T = (ticker: string, live = true): TickerInfo => ({ ticker, moomoo_code: null, has_volume: true, live, capabilities: {} });
const LIST = [T('SPX'), T('SPY'), T('QQQ'), T('NVDA'), T('NDX', false)];

describe('TradingView 风格标的搜索', () => {
  it('代码前缀优先、模糊包含其次；空串给全部常用标的', () => {
    expect(searchTickers(LIST, '').map((t) => t.ticker)).toEqual(['SPX', 'SPY', 'QQQ', 'NVDA', 'NDX']);
    expect(searchTickers(LIST, 'sp').map((t) => t.ticker)).toEqual(['SPX', 'SPY']);
    expect(searchTickers(LIST, 'qqq')[0].ticker).toBe('QQQ');
    expect(searchTickers(LIST, 'D').map((t) => t.ticker)).toEqual(['NDX', 'NVDA']);   // 包含匹配
    expect(searchTickers(LIST, 'zzz')).toEqual([]);
  });
  it('输入 + 回车切换标的并关闭；方向键选择', () => {
    const onPick = vi.fn(), onClose = vi.fn();
    show(<TickerPicker tickers={LIST} current="SPX" quotes={[]} onPick={onPick} onClose={onClose} />);
    const input = q('ticker-search');
    type(input, 'sp');
    key(input, 'ArrowDown');
    key(input, 'Enter');
    expect(onPick).toHaveBeenCalledWith('SPY');
    expect(onClose).toHaveBeenCalled();
  });
  it('点击快捷列表项直接切换；Esc 关闭', () => {
    const onPick = vi.fn(), onClose = vi.fn();
    show(<TickerPicker tickers={LIST} current="SPX" quotes={[]} onPick={onPick} onClose={onClose} />);
    click(q('ticker-NVDA'));
    expect(onPick).toHaveBeenCalledWith('NVDA');
    key(q('ticker-search'), 'Escape');
    expect(onClose).toHaveBeenCalledTimes(2);
  });
  it('快捷键：Ctrl+K / “/” 打开；输入框内的 “/” 不触发', () => {
    const body = document.body;
    expect(isPickerShortcut({ key: 'k', ctrlKey: true, metaKey: false, altKey: false, target: body })).toBe(true);
    expect(isPickerShortcut({ key: '/', ctrlKey: false, metaKey: false, altKey: false, target: body })).toBe(true);
    expect(isPickerShortcut({ key: '/', ctrlKey: false, metaKey: false, altKey: false, target: document.createElement('input') })).toBe(false);
  });
});

describe('顶栏：无 TICKERS 横条；MOC 点击开关', () => {
  const base = { view: 'chart' as const, onView: () => undefined, layout: 'standard' as const, onLayout: () => undefined, ticker: 'SPY',
    quote: undefined, signalsToday: 0, live: true, replayDay: null, moc: null, onPickTicker: () => undefined };
  it('MOC 标签是开关按钮；标的名可点开搜索', () => {
    const toggle = vi.fn(), pick = vi.fn();
    show(<HeaderBar {...base} mocOpen={false} onToggleMoc={toggle} onPickTicker={pick} />);
    expect(q('ticker-tabs')).toBeNull();
    expect(q('moc-toggle').textContent).toContain('无数据源');
    click(q('moc-toggle'));
    expect(toggle).toHaveBeenCalled();
    click(q('ticker-open'));
    expect(pick).toHaveBeenCalled();
  });
});
