import React, { useState } from 'react';
import type { PmItem } from './types';
import { chartTicker, copyText, fmt, REGIME_CN, saveSync, TIER_CN } from './model';
import { api } from '../../services/api';

/** 详情抽屉：6 类机会 / 潜在低点观察区 / 开盘分支 / 复制单只 TV 配置 / 同步到主图画线。 */
export const PremarketDrawer: React.FC<{ it: PmItem; onClose: () => void; onChart: (t: string) => void; onAmbush?: (s: string) => void }> = ({ it, onClose, onChart, onAmbush }) => {
  const [msg, setMsg] = useState<string | null>(null);
  const c = it.card, n = it.nodes;
  const flash = (m: string) => { setMsg(m); window.setTimeout(() => setMsg(null), 1800); };
  const copyTv = async () => {
    try {
      const t = await api.premarketTv(it.symbol);
      flash((await copyText(t)) ? '已复制 TV 配置' : '复制失败');
    } catch { flash('获取 TV 配置失败'); }
  };
  const sync = () => { saveSync(it); onChart(chartTicker(it.symbol)); };
  return (
    <div className="pm-drawer-mask" onClick={onClose} data-testid="pm-drawer">
      <aside className="pm-drawer" onClick={(e) => e.stopPropagation()}>
        <header className="pm-dh">
          <b className="mono">{it.symbol}</b>
          <span className="dim">{it.expiry} · {it.trading_days ?? '—'} 个交易日 · 参考 {fmt(it.spot)}（{it.quote_source}）</span>
          <span className="spacer" />
          <button type="button" className="chip sm" onClick={onClose}>关闭</button>
        </header>
        {!c || !n ? <div className="pnl-empty">{it.error ?? '无结构数据'}</div> : <>
          <section className="pm-ds" data-testid="pm-core">
            <h4>核心参数</h4>
            <div className="pm-kv">
              <span>参考价</span><b className="mono">{fmt(it.spot)}（{it.quote_source}）{it.live_price != null ? ` · 实时 ${fmt(it.live_price)}` : ''}</b>
              <span>交易区间</span><b className="mono">下墙 {fmt(n.PUT)} – 上墙 {fmt(n.CALL)}</b>
              <span>上墙延伸</span><b className="mono">{n.RES != null ? `RES ${fmt(n.RES)}` : '—'}</b>
              <span>🛟 低点观察</span><b className="mono">{it.watch_low ? `${fmt(it.watch_low.from)} – ${fmt(it.watch_low.to)}（${it.watch_low.basis}）` : '—'}</b>
              <span>1DTE 区间</span><b className="mono">{it.vol?.move_abs != null && it.spot != null ? `${fmt(it.spot - it.vol.move_abs)} – ${fmt(it.spot + it.vol.move_abs)}（±${fmt((it.vol.move_pct ?? 0) * 100, 1)}%）` : '—'}</b>
            </div>
          </section>
          <section className="pm-ds">
            <div className="pm-kv">
              <span>Regime</span><b>{REGIME_CN[it.regime?.label ?? ''] ?? '—'}（{fmt(it.regime?.pos_ratio, 2)}）</b>
              <span>波动</span><b>{TIER_CN[it.vol?.tier ?? ''] ?? '—'} ±{fmt(it.vol?.move_abs)}（IV {fmt((it.vol?.atm_iv ?? NaN) * 100, 0)}%）</b>
              <span>节点</span><b className="mono">CW {fmt(n.CALL)} · PW {fmt(n.PUT)} · FLIP {fmt(n.FLIP)} · {it.flags?.mag_label ?? 'MAG'} {fmt(n.MAG)}</b>
              <span>RES / SUP</span><b className="mono">{fmt(n.RES)} / {fmt(n.SUP)} · ACC {n.ACC.map((a) => fmt(a)).join(', ') || '—'}</b>
              <span>Risk</span><b className="mono">on ≥ {fmt(c.risk_on)} · off ≤ {fmt(c.risk_off)}</b>
              <span>主计划</span><b>{c.trigger_text ?? '—'}</b>
            </div>
          </section>
          <section className="pm-ds">
            <h4>🎯 6 类交易机会</h4>
            <table className="pm-legs">
              <thead><tr><th>类型</th><th>入场</th><th>止损</th><th>TP1 / TP2</th><th>R:R</th><th>触发</th></tr></thead>
              <tbody>
                {(it.opportunities ?? []).map((o) => (
                  <tr key={o.kind} className={`${o.side === 'CALL' ? 'is-call' : 'is-put'} ${o.visible ? '' : 'is-hidden'}`}>
                    <td>{o.label}</td><td className="mono">{fmt(o.entry)}</td><td className="mono">{fmt(o.sl)}</td>
                    <td className="mono">{fmt(o.tp1)} / {fmt(o.tp2)}</td><td className="mono">{fmt(o.rr_t1, 1)} / {fmt(o.rr_t2, 1)}</td>
                    <td>{o.visible ? o.trigger : 'PW 倒挂，隐藏'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </section>
          <section className="pm-ds">
            <h4>潜在低点观察区</h4>
            <div className="mono">{it.watch_low ? `${fmt(it.watch_low.from)} – ${fmt(it.watch_low.to)}（${it.watch_low.basis}）` : '—'}</div>
          </section>
          <section className="pm-ds">
            <h4>🧭 开盘分支</h4>
            <ul className="pm-br">{(it.branches ?? []).map((b, i) => <li key={i}>{b}</li>)}</ul>
          </section>
          {it.contract_label && <section className="pm-ds">
            <h4>推荐合约</h4>
            <button type="button" className="ab-contract pm-copy" onClick={() => void copyText(it.contract_label!).then((ok) => flash(ok ? '已复制合约' : '复制失败'))}>{it.contract_label}</button>
            {it.contract && !it.contract.liquidity_checked && <span className="dim"> 盘前无报价，价差 ≤ 15% 未校验</span>}
          </section>}
          <footer className="pm-df">
            <button type="button" className="chip sm" onClick={() => void copyTv()}>📋 复制单标的 TV 配置</button>
            <button type="button" className="chip sm" onClick={sync} title={`写入本地并切到主图 ${chartTicker(it.symbol)}（「关键价位」指标叠加画线）`}>📊 同步到主图画线</button>
            {onAmbush && <button type="button" className="chip sm" onClick={() => onAmbush(it.symbol)}>🎯 去埋伏标尺查看</button>}
            {msg && <span className="dim">{msg}</span>}
          </footer>
        </>}
      </aside>
    </div>
  );
};
