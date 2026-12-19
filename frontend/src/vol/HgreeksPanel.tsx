import React from 'react';
import { api } from '../services/api';
import { usePollState } from '../panel/workbench';
import { callSplitBadge, charmDual, fmtCharm, speedCliffText, threeFactorView, zommaFlipText } from './hgModel';
import { statusBadges } from './wk';

const INDEX = new Set(['SPX']);

/** 高阶 Greeks 诊断块（模块 5.3 / 右侧诊断栏）：Charm 双口径 · Speed Cliff · Zomma Flip · 个股 Call 逼空 / 压制 + 基线 / 采样徽章。只读，实时专用。 */
export const HgreeksPanel: React.FC<{ ticker: string; live?: boolean }> = ({ ticker, live = true }) => {
  const h = usePollState(() => (live ? api.hgreeks(ticker) : Promise.reject(new Error('replay'))), [ticker, live], 15_000);
  const p = usePollState(() => (live && !INDEX.has(ticker) ? api.pulse(ticker) : Promise.resolve(null)), [ticker, live], 15_000);
  const d = h.v?.status === 'ok' ? h.v : null;
  const ch = charmDual(d);
  const tf = threeFactorView(d);
  const cs = callSplitBadge(p.v);
  const badges = statusBadges(d);
  return (
    <section className="wk-sec wk-hg" data-testid="hgreeks-panel">
      <div className="wk-ev-h">高阶 Greeks · 仅观察</div>
      {!live ? <div className="pnl-empty">回放日不提供（实时快照专用）</div> : !d ? <div className="pnl-empty">{h.state === 'loading' ? '读取中…' : '暂无期权链快照'}</div> : (
        <>
          <div className="wk-badges" data-testid="hg-badges">
            {badges.map((b) => <span key={b.key} className="wk-pill is-warn" data-testid={`badge-${b.key}`} title={b.title}>{b.text}</span>)}
            {cs && <span className={`wk-pill is-${cs.tone}`} data-testid="call-split" title={cs.title}>{cs.text}</span>}
          </div>
          <div className={`wk-hg-charm ${ch.diverge ? 'is-diverge' : ''}`} data-testid="hg-charm" title={ch.text}>
            <b>Charm 5m</b>
            <span><i className="dim">街口径 OI</i> <span className="mono">{fmtCharm(ch.street)}</span></span>
            <span><i className="dim">客户多头 0DTE</i> <span className="mono">{fmtCharm(ch.customer)}</span></span>
            {ch.diverge && <em data-testid="hg-diverge">⚠ 口径分歧</em>}
          </div>
          <div className="wk-hg-row" data-testid="hg-3f" title={tf.title}>
            <i className="dim">三因子 5m{tf.missing.length > 0 && <em data-testid="hg-3f-missing"> ⚠ 缺数据</em>}</i>
            <span className="mono">Γ <span data-testid="hg-3f-gamma">{tf.gamma}</span> · V <span data-testid="hg-3f-vanna">{tf.vanna}</span> · Σ <span data-testid="hg-3f-total">{tf.total}</span></span>
          </div>
          <div className="wk-hg-row" data-testid="hg-speed"><i className="dim">Speed Cliff</i><span className="mono">{speedCliffText(d)}</span></div>
          <div className="wk-hg-row" data-testid="hg-zomma"><i className="dim">Zomma Flip 漂移</i><span className="mono">{zommaFlipText(d)}</span></div>
        </>)}
    </section>
  );
};
