import React, { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { STRUCT_DEFS, setStruct, structOpts, structText, type StructOpts } from '../indicators/structure';
import { DASH, fmtPrice } from './format';
import { panelStore } from './panelStore';
import type { StructureResp } from './types';

/** 价位胶囊右侧的「结构」按钮：看规格 1.2 各点位数值，并逐项开关主图叠加（默认全关，存 localStorage）。 */
export const StructureMenu: React.FC<{ data: StructureResp | null }> = ({ data }) => {
  const [open, setOpen] = useState(false);
  const [o, setO] = useState<StructOpts>(() => ({ ...structOpts }));
  const [pos, setPos] = useState({ left: 0, top: 0 });
  const btn = useRef<HTMLButtonElement>(null);
  const pop = useRef<HTMLDivElement>(null);
  const toggle = () => {
    const r = btn.current?.getBoundingClientRect();
    if (r) setPos({ left: Math.max(4, Math.min(r.right - 290, window.innerWidth - 294)), top: r.bottom + 4 });
    setOpen(!open);
  };
  useEffect(() => {
    if (!open) return;
    const h = (e: MouseEvent) => {
      const t = e.target as Node;
      if (!btn.current?.contains(t) && !pop.current?.contains(t)) setOpen(false);
    };
    const k = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false); };
    document.addEventListener('mousedown', h);
    document.addEventListener('keydown', k);
    return () => { document.removeEventListener('mousedown', h); document.removeEventListener('keydown', k); };
  }, [open]);

  const on = Object.values(o).filter(Boolean).length;
  const used = (data?.blind_spots?.assets ?? []).filter((a) => a.used).map((a) => a.asset);
  const bl = data?.blind_spots?.levels ?? [];
  const kappa = data?.status === 'ok' ? data.volatility_trigger?.kappa : undefined;
  return (
    <>
      <button type="button" ref={btn} className={`cap cap-btn ${on ? 'is-on' : ''}`} style={{ ['--c' as string]: '#FA903E' }}
        data-testid="structure-btn" aria-expanded={open} onClick={toggle} title="结构点位：VT / VFlip / 0DTE 墙 / Max Pain / Blind Spots">
        <b>结构</b><span className="mono">{on || '▾'}</span>
      </button>
      {open && createPortal(
        <div className="prov-pop st-pop" data-testid="structure-pop" ref={pop} style={pos}>
          {STRUCT_DEFS.map((d) => {
            const txt = structText(d.key, data, fmtPrice);
            return (
              <label key={d.key} className={`st-row ${txt ? '' : 'is-empty'}`} style={{ ['--c' as string]: d.color }} title={d.hint}>
                <input type="checkbox" checked={o[d.key]} data-testid={`st-${d.key}`}
                  onChange={(e) => { setO(setStruct(d.key, e.target.checked)); panelStore.touch(); }} />
                <b>{d.label}</b><span className="mono">{txt ?? DASH}</span>
              </label>
            );
          })}
          {bl.length > 0 && <div className="st-note mono">{bl.map((b) => `${b.label} ${fmtPrice(b.price)}`).join(' · ')}</div>}
          <div className="st-note">
            {data?.as_of ? `${data.live ? '实时' : '最近交易日'} ${data.as_of.slice(5, 16).replace('T', ' ')} ET` : '等待期权链'}
            {kappa ? ` · 波动率弹性 ${kappa.value.toFixed(2)}${kappa.source === 'default' ? '（默认值，样本不足 20 日）' : '（20 日回归）'}` : ''}
            {used.length ? ` · 关联资产 ${used.join(' ')}` : ''}
          </div>
        </div>,
        document.body,
      )}
    </>
  );
};
