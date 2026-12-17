import React, { useEffect, useState } from 'react';
import { api } from '../services/api';
import { liveSocket } from '../services/ws';
import { withTimeout } from '../panel/workbench';
import { niceTicks } from '../flow/model';
import { useSize } from './charts';
import { COL, num, pct, type RndView } from './model';
import { wallProbItems } from './wk';

interface Props { ticker: string; expiry?: string; replay: Record<string, string>; onView?: (v: RndView | null) => void; compact?: boolean; grid?: { low: string; high: string }; render?: (v: RndView) => React.ReactNode }

export const RndPanel: React.FC<Props> = ({ ticker, expiry, replay, onView, compact, grid, render }) => {
  const [left, setLeft] = useState('-0.10');
  const [right, setRight] = useState('0.10');
  const [view, setView] = useState<RndView | null>(null);
  const [error, setError] = useState('');
  useEffect(() => {
    let dead = false; let timer = 0; let last = '';
    setView(null); setError('');
    const accept = (v: RndView) => {
      if (dead || (v.at && last && v.at < last)) return;
      if (v.at) last = v.at;
      setView(v); setError('');
    };
    const load = async () => {
      let delay = replay.day ? 30000 : 5000;
      try {
        const result = await withTimeout(api.rnd(ticker, { ...replay, ...(expiry ? { expiry } : {}), ...(grid ?? {}), left, right }));
        if (result.status !== 'ok') delay = 2000;
        accept(result);
      } catch { if (!dead) setError('分布接口读取失败，正在重试'); }
      if (!dead) timer = window.setTimeout(load, delay);
    };
    void load();
    // 自定义阈值只使用带参数的 HTTP 结果，不让默认阈值的推送覆盖。
    const push = !replay.day && !grid && left === '-0.10' && right === '0.10'; // 聚焦网格只走带参数的 HTTP，推送用的是默认宽网格
    const off = push ? liveSocket.subscribe([`rnd:${ticker}${expiry ? `:${expiry}` : ''}`]) : null;
    const offItem = push ? liveSocket.onItem(it => {
      if (it.type !== 'rnd' || it.ticker !== ticker) return;
      const v = it.distribution as RndView;
      if (!expiry || expiry === v.expiry) accept(v);
    }) : null;
    return () => { dead = true; window.clearTimeout(timer); off?.(); offItem?.(); };
  }, [ticker, expiry, replay.day, replay.at, left, right, grid?.low, grid?.high]);
  const v = view?.status === 'ok' ? view : null;
  useEffect(() => { onView?.(v); }, [v]); // eslint-disable-line react-hooks/exhaustive-deps
  return <section className={`vl-rnd${compact ? ' is-compact' : ''}`} data-testid="rnd-panel">
    <header><strong>风险中性分布</strong><span className="mono">{v?.expiry ?? expiry}</span>
      <label>左尾 <select aria-label="左尾" value={left} onChange={e => setLeft(e.target.value)}><option value="-0.05">−5%</option><option value="-0.10">−10%</option><option value="-0.20">−20%</option></select></label>
      <label>右尾 <select aria-label="右尾" value={right} onChange={e => setRight(e.target.value)}><option value="0.05">+5%</option><option value="0.10">+10%</option><option value="0.20">+20%</option></select></label>
      {v && <span className={v.degraded_mode ? 'tone-warn' : 'dim'}>{v.mode === 'malz' ? 'Malz 样条降级 · 平坦外推与自适应差分' : 'eSSVI 解析 · Durrleman'}{v.model_forward ? ' · 回放降级，使用模型远期' : ''}</span>}
      {error && <span className="tone-warn">{error}</span>}
    </header>
    {v ? (render ? render(v) : <Distribution v={v} />) : <div className="pnl-empty">{error || view?.detail || '正在读取到期分布…'}</div>}
    <footer>风险中性概率包含保险溢价，不是历史发生频率或实际交易胜率。矩按所选网格内归一化密度计算。</footer>
  </section>;
};

export const Distribution: React.FC<{ v: RndView }> = ({ v }) => {
  const [ref, W, H] = useSize();
  const [hover, setHover] = useState<number | null>(null);
  const [full, setFull] = useState(false);
  const { K_grid: K, rnd_pdf: pdf, rnd_cdf: cdf, tails: t, moments: m } = v;
  const probability = (v: number | null) => v != null && v >= 0 && v < 0.00001 ? '<0.001%' : pct(v, 3);
  const cards = [['均值 μ', num(m.mean)], ['标准差 σ', num(m.sigma)], ['偏度', num(m.skew, 3, true)], ['超额峰度', num(m.ex_kurt, 3, true)],
    ['跌幅 ≥ 10%', probability(t.p_left_10)],
    t.left === -0.10 ? ['均值 − 远期', num(m.mean - v.F, 3, true)] : [`左尾 ${pct(t.left, 0)}`, probability(t.p_left)],
    [`右尾 ${pct(t.right, 0, true)}`, probability(t.p_right)]];
  const wallCards = wallProbItems(v.wall_prob).map((w) => [w.label, w.value == null ? '—' : probability(w.value), w.title] as const);
  const lo = full ? K[0] : Math.max(K[0], Math.min(t.left_k, v.F, m.mean - 4*m.sigma) - .01*v.spot);
  const hi = full ? K[K.length-1] : Math.min(K[K.length-1], Math.max(t.right_k, v.F, m.mean + 4*m.sigma) + .01*v.spot);
  const L = 68; const width = W - L - 28; const h = (H - 76) / 2;
  const x = (k: number) => L + width * (k - lo) / (hi - lo);
  const max = Math.max(...pdf, ...v.benchmark) * 1.05;
  const ix = K.map((_, i) => i).filter(i => K[i] >= lo && K[i] <= hi);
  const markers: Array<[number, string, string]> = [[v.spot, '现货', '#E2E8F0'], [v.F, v.model_forward ? '模型远期' : '隐含远期', '#38BDF8'], [t.left_k, '左尾', '#FBBF24'], [t.right_k, '右尾', '#FBBF24']];
  const j = hover === null ? null : ix.reduce((a,b) => Math.abs(x(K[a])-hover) < Math.abs(x(K[b])-hover) ? a : b, ix[0]);
  function plot(isPdf: boolean) {
    const top = isPdf ? 20 : 50+h;
    const cap = isPdf ? max : 1;
    const y = (p: number) => top + h*(1-p/cap);
    const line = (values: number[]) => ix.map((i,z) => `${z ? 'L' : 'M'}${x(K[i]).toFixed(2)},${y(values[i]).toFixed(2)}`).join('');
    const path = line(isPdf ? pdf : cdf);
    return <g>
      <text x={L} y={top-6} className="rnd-title">{isPdf ? '概率密度 PDF' : '累积概率 CDF'}</text>
      {niceTicks([0,cap], 4).map(a => <g key={a}><line className="grid" x1={L} x2={L+width} y1={y(a)} y2={y(a)}/><text x={L-8} y={y(a)+3} textAnchor="end">{isPdf ? a.toPrecision(3) : pct(a,0)}</text></g>)}
      {isPdf && ix.length > 1 && <><path d={`${path}V${y(0)}H${x(K[ix[0]])}Z`} fill={COL.atm} opacity={.25}/><path d={line(v.benchmark)} fill="none" stroke="#CBD5E1" strokeDasharray="6 4" strokeWidth={1.5}/></>}
      <path data-testid={isPdf ? 'rnd-pdf' : 'rnd-cdf'} d={path} fill="none" stroke={COL.atm} strokeWidth={2}/>
      {markers.filter(([k]) => k>=lo && k<=hi).map(([k,label,color],i) => <line key={label} x1={x(k)} x2={x(k)} y1={top} y2={top+h} stroke={color} strokeDasharray={i===0 ? '2 3' : '7 4'} opacity={.8}><title>{label} {num(k)}</title></line>)}
      {j != null && <line className="cross" x1={x(K[j])} x2={x(K[j])} y1={top} y2={top+h}/>}
    </g>;
  }
  return <>
    <div className="rnd-cards">{cards.map(([k,val]) => <div key={k}><span>{k}</span><strong className="mono">{val}</strong></div>)}
      {wallCards.map(([k,val,title]) => <div key={k} data-testid="rnd-wall-card" title={title}><span>{k}</span><strong className="mono">{val}</strong></div>)}</div>
    <div className="rnd-key">{markers.map(([k,label,color]) => <span key={label}><i style={{borderColor:color}}/>{label} {num(k)}</span>)}<span>┄ 同方差对数正态</span><span className="spacer"/>
      <button className="chip sm" onClick={() => setFull(!full)}>{full ? '聚焦主体' : '完整网格'}</button></div>
    <div ref={ref} className="rnd-plots"><svg width={W} height={H} onPointerLeave={() => setHover(null)} onPointerMove={e => setHover(e.clientX-e.currentTarget.getBoundingClientRect().left)}>
      {plot(true)}{plot(false)}
      {niceTicks([lo,hi],Math.max(3,Math.floor(width/90))).map(k => <text key={k} x={x(k)} y={H-9} textAnchor="middle">{num(k,2)}</text>)}
    </svg>{j != null && <div className="vl-tip mono" style={{top:30,left:Math.max(4,Math.min(W-220,x(K[j])+10))}}>
      结算价 {num(K[j])} · 密度 {num(pdf[j],6)}<br/>低于 {probability(cdf[j])} · 高于 {probability(1-cdf[j])}</div>}</div>
  </>;
};
