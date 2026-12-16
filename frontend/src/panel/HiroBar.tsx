import React, { useState } from 'react';
import { fmtHiro, HIRO_STYLES, hiroColors, hiroOpts, setHiro, type HiroOpts, type HiroStyle } from '../indicators/hiro';
import type { FlowResp } from './types';

/**
 * HIRO 控制条（参照 SpotGamma HIRO）：Total | Put/Call、Next Expiry、All Trades、HIRO 形态下拉 Line / Candle / OHLC。
 * 状态存 localStorage（indicators/hiro.ts），改动后 /api/flow 按新口径重拉、主图重绘。
 */
const Switch: React.FC<{ on: boolean; label: string; title: string; onClick: () => void; testId: string }> = ({ on, label, title, onClick, testId }) => (
  <button type="button" className={`hiro-sw ${on ? 'is-on' : ''}`} title={title} onClick={onClick} data-testid={testId} aria-pressed={on}>
    <i /><span>{label}</span>
  </button>
);

export const HiroBar: React.FC<{ flow: FlowResp | null }> = ({ flow }) => {
  const [o, setO] = useState<HiroOpts>(() => ({ ...hiroOpts }));
  const set = (p: Partial<HiroOpts>) => setO(setHiro(p));
  const v = flow?.status === 'ok' ? flow.hiro_view : undefined;
  const L = flow?.status === 'ok' ? flow.hiro_lines ?? {} : {};
  type Item = [string, string, number | null | undefined];
  // 与主图一致：Put/Call 最多 4 项，Total 最多 2 项（按开关独立显示）
  const items: Item[] = o.mode === 'put_call'
    ? [...(o.allTrades ? [['C', hiroColors.callsAll, L.calls_all?.last_usd], ['P', hiroColors.putsAll, L.puts_all?.last_usd]] as Item[] : []),
       ...(o.nextExpiry ? [['C·NE', hiroColors.callsNext, L.calls_next_expiry?.last_usd], ['P·NE', hiroColors.putsNext, L.puts_next_expiry?.last_usd]] as Item[] : [])]
    : [...(o.allTrades ? [['All', hiroColors.total, L.total_all?.last_usd ?? v?.last_usd]] as Item[] : []),
       ...(o.nextExpiry ? [['NE', hiroColors.totalNext, L.total_next_expiry?.last_usd]] as Item[] : [])];
  return (
    <div className="hiro-bar" data-testid="hiro-bar">
      <b className="hiro-tt">HIRO</b>
      <div className="seg hiro-seg">
        <button type="button" className={`chip sm ${o.mode === 'total' ? 'is-active' : ''}`} onClick={() => set({ mode: 'total' })}>Total</button>
        <button type="button" className={`chip sm ${o.mode === 'put_call' ? 'is-active' : ''}`} onClick={() => set({ mode: 'put_call' })}>Put/Call</button>
      </div>
      <Switch on={o.allTrades} label="All Trades" testId="hiro-all" onClick={() => set({ allTrades: !o.allTrades })}
        title="显示全到期日（All）HIRO 线；可与 Next Expiry 同开" />
      <Switch on={o.nextExpiry} label="Next Expiry" testId="hiro-next" onClick={() => set({ nextExpiry: !o.nextExpiry })}
        title={v?.next_expiry_basis ?? '显示最近到期日（0DTE）HIRO 线；可与 All Trades 同开'} />
      <select className="hiro-style" data-testid="hiro-style" aria-label="HIRO 形态" value={o.style}
        onChange={(e) => set({ style: e.target.value as HiroStyle })}
        title={o.mode === 'put_call' ? 'Put/Call 模式下 Call / Put 两条线以折线显示' : 'HIRO 形态（与价格 K 线独立）'}>
        {HIRO_STYLES.map(([k, label]) => <option key={k} value={k} disabled={o.mode === 'put_call' && k !== 'line'}>{label}</option>)}
      </select>
      <span className="hiro-read mono" title="当前累计 HIRO（真实美元，Σ d·Q·100·Δ·S）；颜色同主图线">
        {items.length ? items.map(([k, col, val]) => <b key={k || 'T'} style={{ color: col }}>{k ? `${k} ` : ''}{fmtHiro(val)} </b>) : '—'}
      </span>
    </div>
  );
};
