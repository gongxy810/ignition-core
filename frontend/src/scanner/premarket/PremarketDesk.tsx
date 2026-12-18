import React from 'react';
import { api } from '../../services/api';
import { pollMsg, usePollState } from '../../panel/workbench';
import type { PmItem } from './types';
import { fmt, REGIME_CN } from './model';

/** 盘前结构台：4 个 KPI / 贴墙列表 / 1DTE 波动 Top 10 / 35 只结构矩阵（迷你标尺）。点任一标的 → 跳埋伏页并打开详情。 */
const MiniRuler: React.FC<{ it: PmItem }> = ({ it }) => {
  const n = it.nodes, s = it.live_price ?? it.spot;
  if (!n || s == null) return <div className="pm-mini dim">{it.error ?? '—'}</div>;
  const pts = [n.PUT, n.CALL, n.FLIP, n.MAG, s].filter((v): v is number => typeof v === 'number');
  const lo = Math.min(...pts), hi = Math.max(...pts), span = hi - lo || 1;
  const X = (v: number) => 4 + ((v - lo) / span) * 92;
  const mk = (v: number | null, cls: string, t: string) => (v == null ? null : <i className={`pm-mk ${cls}`} style={{ left: `${X(v)}%` }} title={`${t} ${fmt(v)}`} />);
  return (
    <div className="pm-mini">
      {mk(n.PUT, 'k-pw', 'PW')}{mk(n.CALL, 'k-cw', 'CW')}{mk(n.FLIP, 'k-flip', 'FLIP')}{mk(n.MAG, 'k-mag', it.flags?.mag_label ?? 'MAG')}
      <i className="pm-mk k-spot" style={{ left: `${X(s)}%` }} title={`现价 ${fmt(s)}`} />
    </div>
  );
};

export const PremarketDesk: React.FC<{ onOpen: (s: string) => void }> = ({ onOpen }) => {
  const q = usePollState(() => api.premarket(), [], 15_000);
  const r = q.v?.result;
  if (!r) {
    return <div className="ab-page"><div className="pnl-empty ab-empty">{q.v ? '今日盘前扫描尚未运行（交易日 09:12 ET 自动开跑）' : pollMsg(q.state, q.err)}</div></div>;
  }
  const s = r.summary;
  const by = Object.fromEntries(r.items.map((i) => [i.symbol, i]));
  const maxMove = Math.max(...s.move_top.map((m) => m.move_pct), 1e-9);
  return (
    <div className="ab-page pm-desk" data-testid="premarket-desk">
      <div className="pm-kpis">
        <div className="pm-kpi"><span>成功 / 总数</span><b>{s.ok} / {s.total}</b><em>{s.fallback.length ? `回退 ${s.fallback.length}` : '无回退'}{s.failed.length ? ` · 失败 ${s.failed.join(',')}` : ''}</em></div>
        <div className="pm-kpi"><span>Regime 正 / 混 / 负</span><b>{s.regime.POSITIVE} / {s.regime.MIXED} / {s.regime.NEGATIVE}</b><em>{r.date}</em></div>
        <div className="pm-kpi"><span>雷达 🚀 / 🔻</span><b><em className="up">{s.rocket.length}</em> / <em className="down">{s.drop.length}</em></b><em>{[...s.rocket, ...s.drop].slice(0, 6).join(' ') || '—'}</em></div>
        <div className="pm-kpi"><span>贴墙标的</span><b>{s.near_walls.length}</b><em>区内 {s.near_walls.filter((w) => w.in_zone).length}</em></div>
      </div>
      <div className="pm-two">
        <section className="pm-panel">
          <h4>Wall 贴近</h4>
          {s.near_walls.length ? s.near_walls.map((w) => (
            <button key={w.symbol} type="button" className="pm-row" onClick={() => onOpen(w.symbol)}>
              <b>{w.symbol}</b><span className={w.wall === 'CW' ? 'up' : 'down'}>{w.wall}</span>
              <span className="mono">{fmt(w.dist, 2)} 步</span>{w.in_zone && <span className="pm-radar is-warn">区域内</span>}
            </button>)) : <div className="dim">无</div>}
        </section>
        <section className="pm-panel">
          <h4>1DTE 波动 Top 10</h4>
          {s.move_top.map((m) => (
            <button key={m.symbol} type="button" className="pm-bar" onClick={() => onOpen(m.symbol)}>
              <b>{m.symbol}</b><i style={{ width: `${(m.move_pct / maxMove) * 100}%` }} className={`t-${m.tier.toLowerCase()}`} />
              <span className="mono">{(m.move_pct * 100).toFixed(1)}%</span>
            </button>))}
        </section>
      </div>
      <section className="pm-matrix">
        {r.items.map((it) => (
          <button key={it.symbol} type="button" className={`pm-cell ${it.card ? (it.card.direction === 'LONG' ? 'is-long' : 'is-short') : 'is-none'}`}
            onClick={() => onOpen(it.symbol)} data-testid={`pm-cell-${it.symbol}`}>
            <div className="pm-cell-h">
              <b>{it.symbol}</b>
              <span className="dim">{REGIME_CN[it.regime?.label ?? ''] ?? '—'}</span>
              {it.card?.radar.rocket && <span>🚀</span>}{it.card?.radar.drop && <span>🔻</span>}
              <span className="spacer" />
              <span className="mono">{fmt(by[it.symbol]?.live_price ?? it.spot)}</span>
            </div>
            <MiniRuler it={it} />
          </button>
        ))}
      </section>
    </div>
  );
};
