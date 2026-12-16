import React, { useEffect, useMemo, useRef, useState } from 'react';
import type { TickerInfo } from '../chart/types';
import type { QuoteItem } from './types';
import { fmtPrice } from './format';
import { fmtPct } from './workbench';

/**
 * TradingView 风格标的搜索（替代原顶部 TICKERS 横向列表）：
 * - 主图：点图表左上角的标的名（Vela 自带符号搜索）或直接敲字母；其余视图点顶栏标的名，或 Ctrl+K / “/”。
 * - 输入代码 / 关键词即时过滤，↑↓ 选择，回车切换，Esc 关闭；输入为空时展示全部常用标的快捷列表。
 */
export function searchTickers(list: TickerInfo[], q: string): TickerInfo[] {
  const s = q.trim().toUpperCase();
  if (!s) return list;
  const score = (t: TickerInfo) => {
    const k = t.ticker.toUpperCase();
    if (k === s) return 0;
    if (k.startsWith(s)) return 1;
    if (k.includes(s)) return 2;
    return (t.moomoo_code ?? '').toUpperCase().includes(s) ? 3 : 9;
  };
  return list.filter((t) => score(t) < 9).sort((a, b) => score(a) - score(b) || a.ticker.localeCompare(b.ticker));
}

/** 全局快捷键：Ctrl/⌘+K 或 “/”（不在输入框内时）打开。 */
export function isPickerShortcut(e: Pick<KeyboardEvent, 'key' | 'ctrlKey' | 'metaKey' | 'altKey' | 'target'>): boolean {
  const el = e.target as HTMLElement | null;
  const editing = !!el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName));
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') return true;
  return e.key === '/' && !e.ctrlKey && !e.metaKey && !e.altKey && !editing;
}

interface Props { tickers: TickerInfo[]; current: string; quotes: QuoteItem[]; onPick: (t: string) => void; onClose: () => void }

export const TickerPicker: React.FC<Props> = ({ tickers, current, quotes, onPick, onClose }) => {
  const [q, setQ] = useState('');
  const [idx, setIdx] = useState(0);
  const input = useRef<HTMLInputElement>(null);
  useEffect(() => { input.current?.focus(); }, []);
  const rows = useMemo(() => searchTickers(tickers, q), [tickers, q]);
  const pick = (t: string) => { onPick(t); onClose(); };
  const onKey = (e: React.KeyboardEvent) => {
    if (e.key === 'Escape') { e.preventDefault(); onClose(); }
    else if (e.key === 'ArrowDown') { e.preventDefault(); setIdx((i) => Math.min(i + 1, rows.length - 1)); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setIdx((i) => Math.max(i - 1, 0)); }
    else if (e.key === 'Enter') {
      e.preventDefault();
      const hit = rows[idx] ?? rows[0];
      if (hit) pick(hit.ticker);
      else if (/^[A-Za-z.\-^]{1,10}$/.test(q.trim())) pick(q.trim().toUpperCase());   // 列表外代码：交给后端 / 主图校验
    }
  };
  return (
    <div className="tkp-mask" data-testid="ticker-picker" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div className="tkp" role="dialog" aria-label="搜索标的" onKeyDown={onKey}>
        <input ref={input} className="tkp-in mono" data-testid="ticker-search" value={q} placeholder="输入代码 / 关键词，回车切换（Esc 关闭）"
          onChange={(e) => { setQ(e.target.value); setIdx(0); }} spellCheck={false} autoComplete="off" />
        <div className="tkp-list">
          {!q && <div className="tkp-h dim">常用标的</div>}
          {rows.map((t, i) => {
            const quote = quotes.find((x) => x.ticker === t.ticker);
            const ch = quote?.change_pct ?? null;
            return (
              <button key={t.ticker} type="button" data-testid={`ticker-${t.ticker}`}
                className={`tkp-row ${i === idx ? 'is-sel' : ''} ${t.ticker === current ? 'is-cur' : ''} ${t.live ? '' : 'is-offline'}`}
                onMouseEnter={() => setIdx(i)} onClick={() => pick(t.ticker)}
                title={t.live ? `${t.ticker} 实时` : `${t.ticker} 无实时数据源（可看回放 / 历史）`}>
                <b>{t.ticker}</b>
                <span className="dim">{t.live ? '实时' : '仅历史'}</span>
                <span className="mono">{fmtPrice(quote?.last)}</span>
                <span className={`mono ${ch === null ? 'dim' : ch >= 0 ? 'up' : 'down'}`}>{fmtPct(ch, 2, true)}</span>
              </button>);
          })}
          {!rows.length && <div className="tkp-h dim">无匹配；回车将尝试 “{q.trim().toUpperCase()}”</div>}
        </div>
      </div>
    </div>
  );
};
