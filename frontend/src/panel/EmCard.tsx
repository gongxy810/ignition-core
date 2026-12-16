import React, { useEffect, useRef } from 'react';
import { fmtPrice } from './format';
import type { EmHorizon, EmResp } from './types';

/**
 * 规格 4.2：Expected Move 与 Gamma-Theta 轨道（docs/specs/module3-5-surface-signals.md §3）。
 * 后端 /api/em 已输出全部量；此卡只读展示：EM、±1/±2SD 偏度修正轨道、跨式离散估算、GTBR 体制、墙-锥共振。
 */
export interface EmRow { label: string; value: string; tone?: 'up' | 'down' | 'hit' | 'dim'; title?: string }

const n = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v);
const px = (v: unknown) => (n(v) ? fmtPrice(v) : '—');
export const REGIME: Record<string, string> = { gamma_scalp: 'Gamma 剥头皮占优', theta_harvest: '收 Theta 占优', neutral: '中性' };
const RAIL_NAME: Record<string, string> = { upper_1sd: '+1SD', lower_1sd: '−1SD' };

/** 纯函数：一个期限 → 展示行（缺值显示「—」，不猜）。 */
export function emRows(h: EmHorizon | undefined): EmRow[] {
  if (!h || h.status !== 'ok') return [];
  const r = h.rails, g = h.gamma_theta, d = h.discrete;
  const rows: EmRow[] = [
    { label: 'EM 1σ', value: n(h.em_1sd) ? `±${h.em_1sd.toFixed(2)}` : '—', title: 'S·σATM·√τ（图 403）' },
    { label: '跨式 EM', value: n(h.em_straddle) ? `±${h.em_straddle.toFixed(2)}` : '—', title: 'Black-76 ATM 跨式（图 410）' },
    { label: '±1SD 轨道', value: `${px(r?.lower_1sd)} ~ ${px(r?.upper_1sd)}`, title: '偏度修正：F·exp(±σ25Δ√τ)（图 384）' },
    { label: '±2SD 轨道', value: `${px(r?.lower_2sd)} ~ ${px(r?.upper_2sd)}`, title: '[工程口径] F·exp(±2σ25Δ√τ)' },
  ];
  if (d && (n(d.x085) || n(d.straddle_strangle)))
    rows.push({ label: '盘口估算', value: `${n(d.x085) ? d.x085.toFixed(2) : '—'} / ${n(d.straddle_strangle) ? d.straddle_strangle.toFixed(2) : '—'}`,
      title: '0.85×跨式 / 0.5×跨式+0.5×宽跨（图 402/413）', tone: 'dim' });
  if (g) {
    const ok = g.status === 'ok' && n(g.gtbr);
    rows.push({ label: 'GTBR', value: ok ? `${g.gtbr!.toFixed(2)} · ${REGIME[g.regime ?? ''] ?? ''}` : '— 缺 30m GK',
      tone: !ok ? 'dim' : g.regime === 'gamma_scalp' ? 'up' : g.regime === 'theta_harvest' ? 'down' : undefined,
      title: 'GTBR>1 利好 Gamma Scalping，<1 利好收 Theta（图 376–379）' });
    rows.push({ label: 'GT 盈亏平衡', value: `${px(g.lower_gt)} ~ ${px(g.upper_gt)}`, title: `ΔS_GT=√(2|Θ|Δt/Γ)，K0=${g.K0 ?? '—'}` });
  }
  for (const c of h.confluence ?? [])
    rows.push({ label: '墙-锥共振', value: `${c.wall} ${px(c.strike)} ≈ ${RAIL_NAME[c.rail] ?? c.rail} ${px(c.rail_value)}`, tone: 'hit',
      title: '墙落在 ±1SD 轨道 ±0.10% 内' });
  return rows;
}

const Block: React.FC<{ name: string; h: EmHorizon | undefined }> = ({ name, h }) => {
  const rows = emRows(h);
  return (
    <div className="em-blk" data-testid={`em-${name}`}>
      <div className="em-h mono dim">{name === 'today' ? '当日收盘' : '本周五'}{h?.expiry ? ` · ${h.expiry.slice(5)}` : ''}</div>
      {!rows.length ? <div className="pnl-empty">{h?.status === 'unavailable' ? '该到期日切片不可用' : '等待数据'}</div> :
        rows.map((r) => (
          <div key={r.label} className="em-row" title={r.title}>
            <span className="dim">{r.label}</span><span className={`mono ${r.tone ?? ''}`}>{r.value}</span>
          </div>))}
    </div>
  );
};

export const EmCard: React.FC<{ em: EmResp | null }> = ({ em }) => {
  const msg = !em ? '等待数据' : em.status === 'no_source' ? '该标的没有期权链（no_source），无 4.2 输出' : em.status !== 'ok' ? '曲面未就绪（unavailable）' : '';
  const body = useRef<HTMLDivElement>(null);
  // 数据刷新 / 重新挂载时回到顶部，首行（当日收盘）不会被滚到标题栏下面
  useEffect(() => { body.current?.scrollTo?.({ top: 0 }); }, [em?.computed_at, msg]);
  return (
    <section className="pnl em-card" data-testid="em-card">
      <header className="pnl-h"><b>预期波幅 · Gamma-Theta</b><span className="dim mono">规格 4.2</span></header>
      <div className="pnl-body em-body" ref={body}>
        {msg ? <div className="pnl-empty">{msg}</div> : (<>
          <Block name="today" h={em?.horizons?.today_close} />
          <Block name="friday" h={em?.horizons?.week_friday} />
        </>)}
      </div>
    </section>
  );
};
