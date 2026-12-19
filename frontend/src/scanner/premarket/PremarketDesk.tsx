import React, { useMemo, useState } from 'react';
import { api } from '../../services/api';
import { pollMsg, usePollState } from '../../panel/workbench';
import { PremarketDrawer } from './PremarketDrawer';
import type { PmItem, PmResult } from './types';
import { copyText, fmt, INDEXES } from './model';

/**
 * 盘前结构台：按 GEX 样本「盘前作战卡」阅读顺序排布 4 个模块：
 * 1 元数据与操作栏 → 2 核心作战区（市场级计划 + 雷达 ｜ Top 9 + 贴墙 + 波动分层）→ 3 全量 35 标的关键位速览 → 4 单标的作战卡抽屉。
 */
type GridFilter = 'all' | 'rocket' | 'drop' | 'pos' | 'mixed' | 'neg' | 'wall';
const REGIME_BADGE: Record<string, string> = { POSITIVE: '🟢 正GEX', MIXED: '🟡 混合', NEGATIVE: '🔴 负GEX' };
const TIERS: Array<[string, string]> = [['EXTREME', '🚀 极高波动'], ['HIGH', '🔥 高波动'], ['MEDIUM', '⚡ 中波动'], ['LOW', '🛡️ 低波动']];

const ok = (i: PmItem | undefined): i is PmItem & Required<Pick<PmItem, 'card' | 'nodes' | 'spot' | 'step'>> =>
  !!i && !!i.card && !!i.nodes && i.spot != null && i.step != null;
const step = (i: PmItem) => i.step ?? 0;
const upPath = (i: PmItem) => (i.card?.grid_up != null ? [i.card.grid_up, i.card.grid_up + step(i)] as const : null);
const dnPath = (i: PmItem) => (i.card?.grid_dn != null ? [i.card.grid_dn, i.card.grid_dn - step(i)] as const : null);
const nearWall = (i: PmItem) => !!(i.walls?.near_cw || i.walls?.near_pw);

const BiasBar: React.FC<{ b: { bull: number; range: number; bear: number } }> = ({ b }) => (
  <span className="pmd-bias" title={`多 ${b.bull}% / 区间 ${b.range}% / 空 ${b.bear}%`}>
    <span className="pmd-bias-bar"><i className="b-bull" style={{ width: `${b.bull}%` }} /><i className="b-rng" style={{ width: `${b.range}%` }} /><i className="b-bear" style={{ width: `${b.bear}%` }} /></span>
    <span className="mono">多{b.bull}% / 区{b.range}% / 空{b.bear}%</span>
  </span>
);

const Sym: React.FC<{ s: string; onOpen: (s: string) => void }> = ({ s, onOpen }) => (
  <button type="button" className="pmd-sym" onClick={() => onOpen(s)}>{s}</button>
);

// ---------------- 模块一 ----------------
const MetaBar: React.FC<{ r: PmResult; onRerun: () => void; running: boolean; msg: string | null; onCopy: () => void }> = ({ r, onRerun, running, msg, onCopy }) => {
  const s = r.summary;
  const okItems = r.items.filter(ok);
  const avg = (k: 'bull' | 'range' | 'bear') => (okItems.length ? Math.round(okItems.reduce((a, i) => a + i.card.bias[k], 0) / okItems.length) : 0);
  const pct = s.ok ? ((s.regime.POSITIVE / s.ok) * 100).toFixed(1) : '0';
  return (
    <div className="pmd-meta" data-testid="pmd-meta">
      <span>📅 交易日 <b>{r.date}</b></span>
      <span>🎯 成功 <b>{s.ok}/{s.total}</b>{s.fallback.length ? <em className="warn"> · 回退 {s.fallback.length}</em> : null}</span>
      <span>🟢 正GEX <b>{s.regime.POSITIVE}</b> ({pct}%) · 🟡 混合 <b>{s.regime.MIXED}</b> · 🔴 负GEX <b>{s.regime.NEGATIVE}</b></span>
      <span>🧭 条件偏向均值：多 <b>{avg('bull')}%</b> · 区间 <b>{avg('range')}%</b> · 空 <b>{avg('bear')}%</b></span>
      <span className="spacer" />
      {msg && <span className="dim">{msg}</span>}
      <button type="button" className="chip sm" disabled={running} onClick={onRerun}>{running ? '扫描中…' : '🔄 重新扫描'}</button>
      <button type="button" className="chip sm" onClick={onCopy}>📋 复制全量 TV 配置</button>
      <a className="chip sm" href={api.premarketReportUrl()} target="_blank" rel="noreferrer">📄 查看 MD</a>
      <a className="chip sm" href={api.premarketReportUrl(true)}>⬇ 下载 MD</a>
    </div>
  );
};

// ---------------- 模块二 · 左 ----------------
const MarketPlan: React.FC<{ by: Record<string, PmItem>; onOpen: (s: string) => void }> = ({ by, onOpen }) => {
  const idx = INDEXES.map((s) => by[s]).filter(ok);
  const lineFor = (k: 'risk_on' | 'risk_off', verb: string) => idx.map((i, n) => (
    <React.Fragment key={i.symbol}>{n ? '；' : ''}<Sym s={i.symbol} onOpen={onOpen} /> {verb} <b className="mono">{fmt(i.card[k])}</b>
      {i.risk_state && <i className={`pm-light ${i.risk_state === 'ON' ? 'is-on' : i.risk_state === 'OFF' ? 'is-off' : ''}`} />}</React.Fragment>));
  const mags = idx.filter((i) => i.nodes.MAG != null).map((i) => `${i.symbol} ${fmt(i.nodes.MAG)}`).join('；');
  return (
    <section className="pmd-panel" data-testid="pmd-market">
      <h3>🎯 市场级交易计划</h3>
      <div className="pmd-switch is-on"><span className="pmd-k">📈 Risk-on</span><span>{lineFor('risk_on', '接受')}<em className="dim">（≥2 指数成立观察多头目标）</em></span></div>
      <div className="pmd-switch is-off"><span className="pmd-k">📉 Risk-off</span><span>{lineFor('risk_off', '失守')}<em className="dim">（≥2 指数成立观察空头目标）</em></span></div>
      <div className="pmd-switch is-mid"><span className="pmd-k">🧲 信号分化</span><span>围绕磁吸位等待或均值回归处理{mags ? `：${mags}` : ''}</span></div>
    </section>
  );
};

const Radar: React.FC<{ r: PmResult; by: Record<string, PmItem>; onOpen: (s: string) => void }> = ({ r, by, onOpen }) => {
  const row = (s: string, side: 'rocket' | 'drop') => {
    const i = by[s];
    if (!ok(i)) return null;
    const hit = i.card.radar[side];
    const up = upPath(i), dn = dnPath(i);
    const text = side === 'rocket'
      ? `触发：回踩守住 ${fmt(dn?.[0])} 或站上 ${fmt(up?.[0])} 看 ${fmt(up?.[1])}`
      : `防守：失守 ${fmt(dn?.[0])} 警惕泄压至 ${fmt(dn?.[1])}`;
    return (
      <div key={s} className={`pmd-radar ${side === 'rocket' ? 'is-up' : 'is-down'}`}>
        <div className="pmd-radar-h"><Sym s={s} onOpen={onOpen} /><span className="mono">参考 {fmt(i.spot)}</span>
          {hit && <b className="mono">{hit.score}</b>}
          {(hit?.reasons ?? []).map((x) => <span key={x} className="pmd-tag">{x.replace(/\+/g, ' + ')}</span>)}</div>
        <div className="pmd-radar-t">{text}</div>
      </div>
    );
  };
  return (
    <section className="pmd-panel" data-testid="pmd-radar">
      <h3>🚀 飞升潜质 <em className="dim">（{r.summary.rocket.length}）</em></h3>
      {r.summary.rocket.length ? r.summary.rocket.map((s) => row(s, 'rocket')) : <div className="dim">无</div>}
      <h3>🔻 下坠预警 <em className="dim">（{r.summary.drop.length}）</em></h3>
      {r.summary.drop.length ? r.summary.drop.map((s) => row(s, 'drop')) : <div className="dim">无</div>}
    </section>
  );
};

// ---------------- 模块二 · 右 ----------------
const Top9: React.FC<{ r: PmResult; by: Record<string, PmItem>; onOpen: (s: string) => void }> = ({ r, by, onOpen }) => {
  const s = r.summary;
  const row = (sym: string, kind: 'long' | 'short' | 'mag') => {
    const i = by[sym];
    if (!ok(i)) return null;
    const up = upPath(i), dn = dnPath(i);
    const acc = up ? `接受 ${fmt(up[0])} → ${fmt(kind === 'long' && i.card.direction === 'LONG' ? i.card.tp2 : up[1])}` : '—';
    const lose = dn ? `失守 ${fmt(dn[0])} → ${fmt(kind === 'short' && i.card.direction === 'SHORT' ? i.card.tp2 : dn[1])}` : '—';
    return (
      <div key={sym} className="pmd-top-row">
        <Sym s={sym} onOpen={onOpen} />
        <BiasBar b={i.card.bias} />
        <span className="mono">{kind === 'short' ? lose : acc}</span>
        <span className="mono dim">反向：{kind === 'short' ? acc : lose}</span>
        {kind === 'mag' && i.card.narrow_magnet && <span className="pmd-tag warn">⚠️ 贴近磁吸核，空间狭窄</span>}
      </div>
    );
  };
  const grp = (title: string, list: string[], kind: 'long' | 'short' | 'mag') => (
    <div className="pmd-grp"><h4>{title} ({list.length})</h4>{list.length ? list.map((x) => row(x, kind)) : <div className="dim">无</div>}</div>
  );
  return (
    <section className="pmd-panel" data-testid="pmd-top9">
      <h3>👀 推荐观察目标（Top 9）</h3>
      {grp('📈 向上不对称', s.top_long, 'long')}
      {grp('📉 向下不对称', s.top_short, 'short')}
      {grp('🧲 磁吸/均值回归', s.top_magnet, 'mag')}
    </section>
  );
};

const Walls: React.FC<{ items: PmItem[]; onOpen: (s: string) => void }> = ({ items, onOpen }) => {
  const list = (side: 'cw' | 'pw') => items.filter(ok).filter((i) => (side === 'cw' ? i.walls?.near_cw : i.walls?.near_pw)).map((i) => {
    const w = side === 'cw' ? i.nodes.CALL! : i.nodes.PUT!;
    const inZone = side === 'cw' ? i.walls?.in_zone_cw : i.walls?.in_zone_pw;
    const pos = inZone ? '区域内' : (i.spot as number) < w ? '参考在墙下方' : '参考在墙上方';
    return (
      <div key={i.symbol} className="pmd-wall"><Sym s={i.symbol} onOpen={onOpen} />
        <span className="mono">参考 {fmt(i.spot)}</span>
        <span className="mono">{side === 'cw' ? 'Call Wall' : 'Put Wall'} <b>{fmt(w)}</b></span>
        <span className={inZone ? 'warn' : 'dim'}>（{pos}）</span></div>
    );
  });
  const cw = list('cw'), pw = list('pw');
  return (
    <section className="pmd-panel" data-testid="pmd-walls">
      <h3>🧱 Wall 邻近提醒（≤1 步长）</h3>
      <div className="pmd-cols">
        <div><h4>🔴 近 Call Wall ({cw.length})</h4>{cw.length ? cw : <div className="dim">无</div>}</div>
        <div><h4>🟢 近 Put Wall ({pw.length})</h4>{pw.length ? pw : <div className="dim">无</div>}</div>
      </div>
    </section>
  );
};

const VolTiers: React.FC<{ items: PmItem[]; onOpen: (s: string) => void }> = ({ items, onOpen }) => (
  <section className="pmd-panel" data-testid="pmd-vol">
    <h3>🌊 1DTE 波动分层</h3>
    {TIERS.map(([tier, label]) => {
      const xs = items.filter((i) => i.vol?.tier === tier).sort((a, b) => (b.vol?.move_pct ?? 0) - (a.vol?.move_pct ?? 0));
      return (
        <div key={tier} className="pmd-tier"><span className="pmd-k">{label}</span>
          <span className="pmd-pills">{xs.length ? xs.map((i) => (
            <button key={i.symbol} type="button" className={`pmd-pill t-${tier.toLowerCase()}`} onClick={() => onOpen(i.symbol)}
              title={`IV ${fmt((i.vol?.atm_iv ?? 0) * 100, 1)}% · 1σ ±$${fmt(i.vol?.move_abs)}`}>
              {i.symbol} ({fmt((i.vol?.move_pct ?? 0) * 100, 1)}%)</button>)) : <em className="dim">无</em>}</span>
        </div>
      );
    })}
  </section>
);

// ---------------- 模块三 ----------------
const KeyCard: React.FC<{ i: PmItem; onOpen: (s: string) => void }> = ({ i, onOpen }) => {
  if (!ok(i)) {
    return <button type="button" className="pmd-card is-none" onClick={() => onOpen(i.symbol)} data-testid={`pm-cell-${i.symbol}`}>
      <div className="pmd-card-h"><b className="pmd-card-sym">{i.symbol}</b><span className="dim">{i.error ?? '无结构数据'}</span></div></button>;
  }
  const n = i.nodes, c = i.card, up = upPath(i), dn = dnPath(i);
  const px = i.live_price ?? i.spot;
  return (
    <button type="button" className={`pmd-card ${c.direction === 'LONG' ? 'is-long' : 'is-short'}`} onClick={() => onOpen(i.symbol)} data-testid={`pm-cell-${i.symbol}`}>
      <div className="pmd-card-h">
        <b className="pmd-card-sym">{i.symbol}</b>
        <span className="mono">💵 {fmt(px)}</span>
        <span className="spacer" />
        {i.regime?.label && <span className="pmd-tag">{REGIME_BADGE[i.regime.label]}</span>}
        {n.FLIP != null && <span className="pmd-tag">{(i.spot as number) >= n.FLIP ? 'Flip 上方' : 'Flip 下方'}</span>}
        {i.flags?.pw_inverted && <span className="pmd-tag warn">⚠️ 下墙倒挂</span>}
        {c.radar.rocket && <span className="pmd-tag up">🚀 飞升</span>}
        {c.radar.drop && <span className="pmd-tag down">🔻 下坠</span>}
      </div>
      <div className="pmd-card-lv mono">
        <span className="lv-cw">🔴 上墙 {fmt(n.CALL)}</span>
        <span className="lv-pw">🟢 下墙 {fmt(n.PUT)}</span>
        <span className="lv-flip">🔵 Flip {fmt(n.FLIP)}</span>
        <span className="lv-mag">🧲 {i.flags?.mag_label === 'NODE' ? '节点' : '磁吸'} {fmt(n.MAG)}</span>
      </div>
      <div className="pmd-card-path mono">
        <span className="up">🎯 ↑ {fmt(up?.[0])} → {fmt(up?.[1])}</span>
        <span className="down">↓ {fmt(dn?.[0])} → {fmt(dn?.[1])}</span>
        <span className="dim">1σ ±{fmt((i.vol?.move_pct ?? 0) * 100, 1)}%</span>
      </div>
    </button>
  );
};

const FILTERS: Array<[GridFilter, string]> = [['all', '全部'], ['rocket', '🚀 飞升'], ['drop', '🔻 下坠'], ['pos', '🟢 正GEX'], ['mixed', '🟡 混合'], ['neg', '🔴 负GEX'], ['wall', '🧱 贴墙']];
export function gridFilter(items: PmItem[], f: GridFilter, q: string): PmItem[] {
  const qq = q.trim().toUpperCase();
  return items.filter((i) => {
    if (qq && !i.symbol.includes(qq)) return false;
    switch (f) {
      case 'rocket': return !!i.card?.radar.rocket;
      case 'drop': return !!i.card?.radar.drop;
      case 'pos': return i.regime?.label === 'POSITIVE';
      case 'mixed': return i.regime?.label === 'MIXED';
      case 'neg': return i.regime?.label === 'NEGATIVE';
      case 'wall': return nearWall(i);
      default: return true;
    }
  });
}

const KeyGrid: React.FC<{ items: PmItem[]; onOpen: (s: string) => void }> = ({ items, onOpen }) => {
  const [f, setF] = useState<GridFilter>('all');
  const [q, setQ] = useState('');
  const shown = useMemo(() => gridFilter(items, f, q), [items, f, q]);
  const count = (k: GridFilter) => gridFilter(items, k, '').length;
  return (
    <section className="pmd-panel" data-testid="pmd-grid">
      <div className="pmd-grid-bar">
        <h3>🗺️ 全量 {items.length} 标的 · 关键位速览</h3>
        <div className="seg">{FILTERS.map(([k, l]) => (
          <button key={k} type="button" className={`chip sm ${f === k ? 'is-active' : ''}`} onClick={() => setF(k)}>{l} {count(k)}</button>))}</div>
        <input className="pmd-search" placeholder="搜索代码" value={q} onChange={(e) => setQ(e.target.value)} />
      </div>
      <div className="pmd-cards">
        {shown.map((i) => <KeyCard key={i.symbol} i={i} onOpen={onOpen} />)}
        {!shown.length && <div className="dim">无符合筛选的标的</div>}
      </div>
    </section>
  );
};

// ---------------- 页面 ----------------
export const PremarketDesk: React.FC<{ onAmbush: (s: string) => void; onChart: (t: string) => void }> = ({ onAmbush, onChart }) => {
  const q = usePollState(() => api.premarket(), [], 15_000);
  const r = q.v?.result;
  const [open, setOpen] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const by = useMemo(() => Object.fromEntries((r?.items ?? []).map((i) => [i.symbol, i])), [r]);
  const flash = (m: string) => { setMsg(m); window.setTimeout(() => setMsg(null), 2500); };
  if (!r) {
    return <div className="pmd-page"><div className="pnl-empty ab-empty">{q.v ? '今日盘前扫描尚未运行（交易日 09:12 ET 自动开跑）' : pollMsg(q.state, q.err)}</div></div>;
  }
  const rerun = async () => {
    if (!window.confirm('重新抓取 35 只标的的期权链（约 2 分钟，占用 OpenD 链额度，不推 Discord）。确定？')) return;
    flash('扫描中…');
    try { const x = await api.premarketRun(); flash(x.ok ? '已更新' : `失败：${x.error ?? ''}`); } catch (e) { flash(String(e).includes('409') ? '已有扫描在运行' : '请求失败'); }
    q.reload();
  };
  const copyAll = async () => {
    try { flash((await copyText(await api.premarketTv('ALL'))) ? '已复制全量 TV 配置' : '复制失败'); } catch { flash('还没有扫描结果'); }
  };
  const cur = open ? by[open] : undefined;
  return (
    <div className="pmd-page" data-testid="premarket-desk">
      <MetaBar r={r} running={!!q.v?.state.running} msg={msg} onRerun={() => void rerun()} onCopy={() => void copyAll()} />
      <div className="pmd-two">
        <div className="pmd-col"><MarketPlan by={by} onOpen={setOpen} /><Radar r={r} by={by} onOpen={setOpen} /></div>
        <div className="pmd-col"><Top9 r={r} by={by} onOpen={setOpen} /><Walls items={r.items} onOpen={setOpen} /><VolTiers items={r.items} onOpen={setOpen} /></div>
      </div>
      <KeyGrid items={r.items} onOpen={setOpen} />
      {cur && <PremarketDrawer it={cur} onClose={() => setOpen(null)} onChart={onChart} onAmbush={(s) => { setOpen(null); onAmbush(s); }} />}
    </div>
  );
};
