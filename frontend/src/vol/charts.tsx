import React, { useEffect, useMemo, useRef, useState } from 'react';
import { fmtPrice } from '../panel/format';
import { FULL, OPEN_MIN, extent, indexAt, linePath, niceTicks, xOf, yOf } from '../flow/model';
import {
  COL, CONE_DAYS, axisX, column, conePos, deltaTickX, fmtDelta, ivAt, num, pct, putSign, smileCurve,
  type Axis, type ConeView, type Factor, type MicroView, type Season, type Slice, type Tenor,
} from './model';

/** 波动率页的三种 SVG 图：单期限微笑、波动率锥、日内微观因子。 */
export const PL = 46;
const PR = 12; const PT = 30; const PB = 20;
const EV = '#FBBF24'; const FAN = '#93B4D8';

export function useSize(): [React.RefObject<HTMLDivElement>, number, number] {
  const ref = useRef<HTMLDivElement>(null);
  const [s, setS] = useState<[number, number]>([560, 300]);
  useEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver === 'undefined') return undefined;
    const ro = new ResizeObserver(() => setS([Math.max(220, el.clientWidth), Math.max(120, el.clientHeight)]));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, s[0], s[1]];
}
const localX = (e: React.PointerEvent) => e.clientX - e.currentTarget.getBoundingClientRect().left - PL;

const Key: React.FC<{ color: string; kind?: 'dot' | 'line' | 'dash' | 'ring' | 'fill'; children: React.ReactNode }> = ({ color, kind = 'line', children }) => (
  <span className="vl-key"><i className={`is-${kind}`} style={{ color }} />{children}</span>
);

// ---------------------------------------------------------------- 单期限微笑
export const SmileChart: React.FC<{ s: Slice; axis: Axis; norm: boolean }> = ({ s, axis, norm }) => {
  const [ref, W, H] = useSize();
  const [hx, setHx] = useState<number | null>(null);
  const w = W - PL - PR; const h = H - PT - PB;
  const d = useMemo(() => {
    const u = norm ? 1 / s.skew.atm_iv : 1;
    const span = 4 * Math.sqrt(s.essvi.theta);
    const inD = (x: number) => axis !== 'delta' || (x >= 0.02 && x <= 0.98);
    const line = smileCurve(s).map(([k, v]) => [axisX(k, s, axis), v * u] as const).filter((p) => inD(p[0]));
    const dots = s.quotes.map((q) => { const k = Math.log(q.strike / s.F); return { q, k, x: axisX(k, s, axis) }; }).filter((o) => Math.abs(o.k) <= span && inD(o.x));
    const observations = (s.degraded_mode ? s.observations ?? [] : []).map(o => ({ ...o, x: axisX(Math.log(o.strike / s.F), s, axis) })).filter(o => inD(o.x));
    const xs = line.map((p) => p[0]);
    // Y 轴由曲线与虚值一侧报价决定：深度实值的宽价差不参与缩放（仍画出，超界裁掉）
    const ys = [...observations.map(o => o.iv * u), ...line.map((p) => p[1]), ...dots.flatMap((o) => (o.k < 0 ? [o.q.pb, o.q.pa] : [o.q.cb, o.q.ca])).filter((v): v is number => v !== null).map((v) => v * u)].sort((a, b) => a - b);
    const lo = ys[Math.floor(ys.length * 0.01)]; const hi = ys[Math.ceil((ys.length - 1) * 0.99)];
    const pad = (hi - lo) * 0.08 || 0.01;
    return { u, line, dots, observations, x0: axis === 'delta' ? 0.02 : Math.min(...xs), x1: axis === 'delta' ? 0.98 : Math.max(...xs), e: [Math.max(0, lo - pad), hi + pad] as [number, number] };
  }, [s, axis, norm]);
  if (!d.line.length || !(d.x1 > d.x0)) return <div className="vl-plot" ref={ref}><div className="pnl-empty">当前坐标范围内没有有效样本</div></div>;
  const X = (x: number) => ((x - d.x0) / (d.x1 - d.x0 || 1)) * w;
  const Y = (v: number) => yOf(v, d.e, h);
  const fx = (x: number) => (axis === 'K' ? fmtPrice(x, Number.isInteger(x) ? 0 : 1) : axis === 'k' ? num(x, 3, true) : fmtDelta(x));
  const ticks = axis === 'delta' ? s.skew.grid.map((g) => deltaTickX(g.delta)) : niceTicks([d.x0, d.x1], Math.max(3, Math.floor(w / 80)));
  const near = hx === null || !d.dots.length ? null : d.dots.reduce((a, b) => (Math.abs(X(b.x) - hx) < Math.abs(X(a.x) - hx) ? b : a));
  const dot = (v: number | null, x: number, side: 'call' | 'put', ask: boolean) => v !== null && (
    <circle className={`q-${side}`} cx={X(x)} cy={Y(v * d.u)} r={2.4} fill={ask ? COL[side] : 'none'} stroke={COL[side]} strokeWidth={1.2} />);
  const atm = X(axisX(0, s, axis));
  return (
    <div className="vl-plot" ref={ref} data-testid="smile" data-axis={axis}>
      <svg width={W} height={H} onPointerMove={(e) => setHx(localX(e))} onPointerLeave={() => setHx(null)}>
        <defs><clipPath id="vl-smile"><rect x="0" y="0" width={w} height={h} /></clipPath></defs>
        <g transform={`translate(${PL},${PT})`}>
          {niceTicks(d.e).map((v) => <g key={v}><line className="grid" x1={0} x2={w} y1={Y(v)} y2={Y(v)} /><text x={-6} y={Y(v) + 3} textAnchor="end">{norm ? `${v.toFixed(2)}×` : pct(v)}</text></g>)}
          {ticks.map((x) => <text key={x} x={X(x)} y={h + 14} textAnchor="middle">{fx(x)}</text>)}
          <line className="zero" x1={atm} x2={atm} y1={0} y2={h} />
          <g clipPath="url(#vl-smile)">
            {d.observations.map(o => <circle key={o.strike} data-testid="historical-iv" cx={X(o.x)} cy={Y(o.iv*d.u)} r={3.5} fill="#FBBF24"><title>{fmtPrice(o.strike)} · IV {pct(o.iv,2)}</title></circle>)}
            {d.dots.map((o) => <g key={o.q.strike}>{dot(o.q.cb, o.x, 'call', false)}{dot(o.q.ca, o.x, 'call', true)}{dot(o.q.pb, o.x, 'put', false)}{dot(o.q.pa, o.x, 'put', true)}</g>)}
            <path data-testid="essvi" d={d.line.map((p, i) => `${i ? 'L' : 'M'}${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`).join('')} fill="none" stroke={COL.fit} strokeWidth={2} />
            {axis === 'delta' && s.skew.grid.map((g) => g.iv !== null && <circle key={g.delta} data-testid="grid9" cx={X(deltaTickX(g.delta))} cy={Y(g.iv * d.u)} r={4.5} fill="#080B10" stroke={COL.fit} strokeWidth={1.6} />)}
            {near && <line className="cross" x1={X(near.x)} x2={X(near.x)} y1={0} y2={h} />}
          </g>
        </g>
      </svg>
      <div className="vl-legend">{s.degraded_mode ? <Key color="#FBBF24" kind="dot">历史 IV 观测 · 非同步盘口</Key> : <><Key color={COL.call} kind="ring">Call 买价</Key><Key color={COL.call} kind="dot">Call 卖价</Key><Key color={COL.put} kind="ring">Put 买价</Key><Key color={COL.put} kind="dot">Put 卖价</Key></>}<Key color={COL.fit}>eSSVI</Key></div>
      {near && (
        <div className="vl-tip mono" style={{ left: Math.min(W - 220, X(near.x) + PL + 10), top: PT + 4 }}>
          <b>K {fmtPrice(near.q.strike)} · k {num(near.k, 3, true)} · {fmtDelta(axisX(near.k, s, 'delta'))}</b>
          <div>Call {pct(near.q.cb)} / {pct(near.q.ca)}</div><div>Put {pct(near.q.pb)} / {pct(near.q.pa)}</div><div>eSSVI {pct(ivAt(near.k, s))}</div>
        </div>)}
    </div>
  );
};

// ---------------------------------------------------------------- 波动率锥
export const ConeChart: React.FC<{ v: ConeView }> = ({ v }) => {
  const [ref, W, H] = useSize();
  const [hi, setHi] = useState<number | null>(null);
  const w = W - PL - PR; const h = H - PT - PB;
  const X = (i: number) => ((i + 0.5) / 6) * w;
  const rows = CONE_DAYS.map((n, i) => ({ n, i, win: v.windows?.[`${n}d`] ?? null, atm: v.atm?.[`${n}d`] ?? null }));
  type Row = typeof rows[number];
  const ev = v.event?.status === 'ok' ? (v.event.by_expiry ?? []).flatMap((p) => { const pos = conePos(p.dte); return pos === null ? [] : [{ ...p, pos }]; }) : [];
  const all = [...rows.flatMap((r) => [r.win?.cone?.min, r.win?.cone?.max, r.win?.yz, r.atm]), ...ev.flatMap((p) => [p.iv, p.base_iv])].filter((x): x is number => typeof x === 'number');
  if (!all.length) return <div className="vl-plot" ref={ref}><div className="pnl-empty vl-empty">日线样本不足，无法绘制</div></div>;
  const pad = (Math.max(...all) - Math.min(...all)) * 0.08 || 0.01;
  const e: [number, number] = [Math.max(0, Math.min(...all) - pad), Math.max(...all) + pad];
  const Y = (x: number) => yOf(x, e, h);
  const path = (f: (r: Row) => number | null | undefined) => {
    let pen = false;
    return rows.map((r) => {
      const y = f(r);
      if (y == null) { pen = false; return ''; }
      const c = `${pen ? 'L' : 'M'}${X(r.i).toFixed(1)},${Y(y).toFixed(1)}`;
      pen = true;
      return c;
    }).join('');
  };
  const band = (lo: 'min' | 'p25', up: 'max' | 'p75') => {
    const c = rows.flatMap((r) => (r.win?.cone ? [{ x: X(r.i), a: Y(r.win.cone[up]), b: Y(r.win.cone[lo]) }] : []));
    return c.length < 2 ? '' : `M${c.map((p) => `${p.x},${p.a}`).join('L')}L${[...c].reverse().map((p) => `${p.x},${p.b}`).join('L')}Z`;
  };
  const cur = hi === null ? null : rows[hi];
  return (
    <div className="vl-plot" ref={ref} data-testid="cone">
      <svg width={W} height={H} onPointerMove={(m) => setHi(Math.max(0, Math.min(5, Math.floor((localX(m) / w) * 6))))} onPointerLeave={() => setHi(null)}>
        <g transform={`translate(${PL},${PT})`}>
          {niceTicks(e).map((x) => <g key={x}><line className="grid" x1={0} x2={w} y1={Y(x)} y2={Y(x)} /><text x={-6} y={Y(x) + 3} textAnchor="end">{pct(x, 0)}</text></g>)}
          {rows.map((r) => <text key={r.n} x={X(r.i)} y={h + 14} textAnchor="middle">{r.n}D</text>)}
          <path data-testid="fan-outer" d={band('min', 'max')} fill={FAN} opacity={0.16} />
          <path data-testid="fan-inner" d={band('p25', 'p75')} fill={FAN} opacity={0.26} />
          <path d={path((r) => r.win?.cone?.median)} fill="none" stroke={FAN} strokeWidth={1} opacity={0.8} />
          <path data-testid="rv" d={path((r) => r.win?.yz)} fill="none" stroke={COL.rv} strokeWidth={2} strokeDasharray="6 4" />
          <path data-testid="atm" d={path((r) => r.atm)} fill="none" stroke={COL.atm} strokeWidth={2} />
          {rows.map((r) => r.atm !== null && <circle key={r.n} cx={X(r.i)} cy={Y(r.atm)} r={3} fill={COL.atm} />)}
          {ev.map((p) => (
            <g key={p.expiry}>
              {p.base_iv !== null && <line x1={X(p.pos)} x2={X(p.pos)} y1={Y(p.iv)} y2={Y(p.base_iv)} stroke={EV} opacity={0.5} />}
              <circle data-testid="ev-raw" cx={X(p.pos)} cy={Y(p.iv)} r={4} fill={EV}><title>{`${p.expiry} 原始 ATM IV ${pct(p.iv)}`}</title></circle>
              {p.base_iv !== null && <circle data-testid="ev-base" cx={X(p.pos)} cy={Y(p.base_iv)} r={4} fill="#080B10" stroke={EV} strokeWidth={1.6}><title>{`${p.expiry} Base IV ${pct(p.base_iv)}`}</title></circle>}
            </g>))}
          {cur && <line className="cross" x1={X(cur.i)} x2={X(cur.i)} y1={0} y2={h} />}
        </g>
      </svg>
      <div className="vl-legend"><Key color={FAN} kind="fill">{v.sample_status === 'insufficient_sample' ? '可用历史' : '一年'} YZ 区间（浅 Min–Max，深 P25–P75）</Key><Key color={COL.rv} kind="dash">当前 RV</Key><Key color={COL.atm}>ATM IV</Key>
        {ev.length > 0 && <><Key color={EV} kind="dot">含事件</Key><Key color={EV} kind="ring">Base IV</Key></>}</div>
      {cur && (
        <div className="vl-tip mono" style={{ left: Math.min(W - 210, X(cur.i) + PL + 10), top: PT + 4 }}>
          <b>{cur.n} 个交易日</b>
          <div>ATM IV {pct(cur.atm)}</div><div>YZ {pct(cur.win?.yz)} · GK {pct(cur.win?.gk)}</div>
          {cur.win?.cone && <><div>P25–P75 {pct(cur.win.cone.p25)}–{pct(cur.win.cone.p75)}</div><div>Min–Max {pct(cur.win.cone.min)}–{pct(cur.win.cone.max)}</div></>}
          <div className="dim">样本 {cur.win?.samples ?? 0}/252 日</div>
        </div>)}
    </div>
  );
};

// ---------------------------------------------------------------- 日内微观因子
interface PaneDef { id: string; title: string; hint: string; empty: string; lines: Array<{ f: Factor; label: string; color: string }>; fmt: (v: number | null | undefined) => string }
const sides = (a: Factor, b: Factor) => [{ f: a, label: 'Call', color: COL.call }, { f: b, label: 'Put', color: COL.put }];
const signed = (v: number | null | undefined) => pct(v, 1, true);
const plain = (v: number | null | undefined) => num(v, 2);
export const PANES: Record<'tilt' | 'rich' | 'flex' | 'shear' | 'liq', PaneDef> = {
  tilt: { id: 'tilt', title: 'Tilt', hint: '±15Δ 隐波相对平值的偏离', empty: '没有样本', fmt: signed, lines: sides('tilt_call', 'tilt_put') },
  rich: { id: 'rich', title: 'Richness', hint: '近 30 秒成交曲线与报价曲面的 Tilt 之差；成交不足时留空', empty: '缺少独立报价或近 30 秒成交不足', fmt: signed, lines: sides('richness_call', 'richness_put') },
  flex: { id: 'flex', title: 'Flex', hint: '两翼相对平值的弯曲度', empty: '没有样本', fmt: plain, lines: [{ f: 'flex', label: 'Flex', color: COL.fit }] },
  shear: { id: 'shear', title: 'Shear', hint: '最近到期日相邻行权价隐波的最大折角，占平值的百分比', empty: '没有样本', fmt: plain, lines: [{ f: 'shear', label: 'Shear', color: COL.fit }] },
  liq: {
    id: 'liq', title: 'Liquidity', hint: '相对价差 ÷ √挂单量，越低流动性越好', empty: '无双边挂单量，无法计算流动性', fmt: plain,
    lines: [{ f: 'liq_otm_call', label: '虚值 Call', color: COL.call }, { f: 'liq_otm_put', label: '虚值 Put', color: COL.put },
      { f: 'liq_itm_call', label: '实值 Call', color: COL.itmCall }, { f: 'liq_itm_put', label: '实值 Put', color: COL.itmPut }],
  },
};

interface MicroProps { def: PaneDef; v: MicroView; tenor: Tenor; invert: boolean; w: number; h: number; cross: number | null; tools?: React.ReactNode }
export const MicroPane: React.FC<MicroProps> = ({ def, v, tenor, invert, w, h, cross, tools }) => {
  const [pick, setPick] = useState(0);
  const focus = Math.min(pick, def.lines.length - 1);
  const f = def.lines[focus]; const sg = putSign(f.f, invert);
  const sea: Season | null = v.season?.[tenor]?.[f.f] ?? null;
  const time = v.points.map((p) => p.time);
  const cols = def.lines.map((l) => column(v.points, tenor, l.f, putSign(l.f, invert)));
  const bk = (sea?.buckets ?? []).flatMap((b) => (b.mean === null ? [] : [{ ...b, m: b.mean * sg }]));
  let e = extent(cols, time, FULL, false);
  if (bk.length) {
    const lo = Math.min(...bk.map((b) => b.m - 2 * (b.sd ?? 0))); const hi = Math.max(...bk.map((b) => b.m + 2 * (b.sd ?? 0)));
    e = e ? [Math.min(e[0], lo), Math.max(e[1], hi)] : hi > lo ? [lo, hi] : [lo - 1, hi + 1];
  }
  const gw = w - PL; const X = (m: number) => xOf(m, FULL, gw); const Y = (y: number) => yOf(y, e!, h);
  const i = indexAt(time, cross);
  const at = cross === null ? null : bk.find((b) => b.bucket === Math.min(12, Math.floor((Math.max(cross, 571) - 571) / 30)));
  const multi = def.lines.length > 1;
  return (
    <div className="vl-mp" style={{ height: h }} data-testid={`micro-${def.id}`}>
      <svg width={w} height={h}>
        <g transform={`translate(${PL},0)`}>
          {e && niceTicks(e, 3).map((y) => <g key={y}><line className={y === 0 ? 'zero' : 'grid'} x1={0} x2={gw} y1={Y(y)} y2={Y(y)} /><text x={-6} y={Math.max(9, Math.min(h - 3, Y(y) + 3))} textAnchor="end">{def.fmt(y)}</text></g>)}
          {e && bk.map((b) => {
            const x = X(OPEN_MIN + b.bucket * 30); const bw = X(OPEN_MIN + b.bucket * 30 + 30) - x;
            return (
              <g key={b.bucket} data-testid="season">
                {b.sd !== null && [2, 1].map((n) => <rect key={n} x={x} width={bw} y={Y(b.m + n * b.sd!)} height={Math.max(0, Y(b.m - n * b.sd!) - Y(b.m + n * b.sd!))} fill={f.color} opacity={0.1} />)}
                <line x1={x} x2={x + bw} y1={Y(b.m)} y2={Y(b.m)} stroke={f.color} strokeDasharray="3 3" opacity={0.7} />
              </g>);
          })}
          {e && def.lines.map((l, j) => <path key={l.f} data-testid={`mline-${l.f}`} d={linePath(time, cols[j], FULL, gw, e!, h)} fill="none" stroke={l.color} strokeWidth={j === focus ? 2 : 1.2} />)}
          {e && cols.map((col, j) => {
            const last = col.length - 1; const value = col[last];
            if (value == null) return null;
            const minute = Math.floor(time[last] % 86400 / 60);
            return <circle key={j} cx={X(minute)} cy={Y(value)} r={3} fill={def.lines[j].color}/>;
          })}
          {cross !== null && <line className="cross" x1={X(cross)} x2={X(cross)} y1={0} y2={h} />}
        </g>
      </svg>
      <div className="fl-head vl-mh"><b title={def.hint}>{def.title}</b>
        {def.lines.map((l, j) => (
          <button key={l.f} type="button" className={`vl-lk ${multi && j === focus ? 'is-on' : ''}`} title={multi ? '点击查看这条线的历史均值与区间' : undefined} onClick={() => setPick(j)}>
            <Key color={l.color}>{multi ? `${l.label} ` : ''}<b className="mono">{def.fmt(i >= 0 ? cols[j][i] : null)}</b></Key>
          </button>))}
        {at && <span className="dim mono">历史 {def.fmt(at.m)}{at.sd !== null ? ` ± ${def.fmt(at.sd).replace('+', '')}` : ''}（{at.n} 日）</span>}
        {tools}
      </div>
      {!e && <div className="pnl-empty vl-empty">{def.empty}</div>}
    </div>
  );
};
