import React from 'react';

/**
 * 水平价格标尺（埋伏结构标尺第 4 层）。坐标按价格线性映射（左低右高），因此：
 * - 做多：SL → 入场 → TP1 → TP2（SL–入场红段，入场–TP2 绿段）；
 * - 做空：TP2 → TP1 → 入场 → SL（TP2–入场绿段，入场–SL 红段）。
 * 现价为琥珀色圆点（8px，带微光），按实际价格落位。标签上方：入场 / 现价 / TP2；下方：SL / TP1；
 * 同一排相距过近时标签水平推开（lx），圆点仍在真实价位，标签与圆点间画细引线（19.jpg）。
 */
export interface RulerTick { label: string; price: number; color: string }
export interface RulerInput { direction: 'LONG' | 'SHORT'; spot: number | null; entry: number; sl: number | null; tp1: number | null; tp2: number | null;
  /** 可选结构刻度（盘前计划：FLIP 蓝 / MAG 紫），只画短竖线 + 单字母，不参与标签避让 */
  ticks?: RulerTick[] }
export type RulerKey = 'SL' | 'ENTRY' | 'TP1' | 'TP2' | 'SPOT';
export interface RulerPoint { key: RulerKey; label: string; price: number; x: number; lx: number; row: 'top' | 'bottom'; color: string }
export interface RulerLayout { points: RulerPoint[]; segments: Array<{ from: number; to: number; color: string }>; ticks: Array<RulerTick & { x: number }> }

export const RULER_COLORS = { SL: '#F43F5E', ENTRY: '#38BDF8', TP1: '#10B981', TP2: '#10B981', SPOT: '#F59E0B' } as const;
const LABEL: Record<RulerKey, string> = { SL: 'SL', ENTRY: '入场', TP1: 'TP1', TP2: 'TP2', SPOT: '现价' };
const ROW: Record<RulerKey, 'top' | 'bottom'> = { SL: 'bottom', TP1: 'bottom', ENTRY: 'top', SPOT: 'top', TP2: 'top' };

/** 价格 → x（0–100，%），两端各留 pad% 边距。minGap：同排标签中心最小间距（%），不足则水平推开（先右推、越界再左推）。 */
export function rulerLayout(c: RulerInput, pad = 6, minGap = 20): RulerLayout {
  const raw: Array<[RulerKey, number | null]> = [['SL', c.sl], ['ENTRY', c.entry], ['TP1', c.tp1], ['TP2', c.tp2], ['SPOT', c.spot]];
  const have = raw.filter((r): r is [RulerKey, number] => typeof r[1] === 'number' && Number.isFinite(r[1]));
  const tk = (c.ticks ?? []).filter((t) => Number.isFinite(t.price));
  const ps = [...have.map((r) => r[1]), ...tk.map((t) => t.price)];
  const lo = Math.min(...ps), hi = Math.max(...ps);
  const span = hi - lo || Math.abs(hi) * 0.001 || 1;
  const X = (p: number) => pad + ((p - lo) / span) * (100 - 2 * pad);
  const points: RulerPoint[] = have.map(([k, p]) => ({ key: k, label: LABEL[k], price: p, x: X(p), lx: X(p), row: ROW[k], color: RULER_COLORS[k] }));
  const LO = 9, HI = 91;  // 标签中心可用范围（标签约 16–18% 宽，避免出界）
  for (const row of ['top', 'bottom'] as const) {
    const rs = points.filter((p) => p.row === row).sort((a, b) => a.x - b.x);
    rs.forEach((p) => { p.lx = Math.min(HI, Math.max(LO, p.lx)); });
    for (let i = 1; i < rs.length; i++) rs[i].lx = Math.max(rs[i].lx, rs[i - 1].lx + minGap);
    if (rs.length && rs[rs.length - 1].lx > HI) {
      rs[rs.length - 1].lx = HI;
      for (let i = rs.length - 2; i >= 0; i--) rs[i].lx = Math.min(rs[i].lx, rs[i + 1].lx - minGap);
    }
  }
  const order: RulerKey[] = c.direction === 'LONG' ? ['SL', 'ENTRY', 'TP1', 'TP2', 'SPOT'] : ['TP2', 'TP1', 'ENTRY', 'SL', 'SPOT'];
  points.sort((a, b) => order.indexOf(a.key) - order.indexOf(b.key));
  const at = (k: RulerKey) => points.find((p) => p.key === k)?.x;
  const segments: RulerLayout['segments'] = [];
  const e = at('ENTRY'), s = at('SL'), far = at('TP2') ?? at('TP1');
  if (e !== undefined && s !== undefined) segments.push({ from: Math.min(e, s), to: Math.max(e, s), color: RULER_COLORS.SL });
  if (e !== undefined && far !== undefined) segments.push({ from: Math.min(e, far), to: Math.max(e, far), color: RULER_COLORS.TP1 });
  return { points, segments, ticks: tk.map((t) => ({ ...t, x: X(t.price) })) };
}

const H = 46, MID = 23;
const fmt = (p: number) => `$${Math.abs(p) >= 1000 ? p.toFixed(1) : p.toFixed(2)}`;

export const PriceRuler: React.FC<{ input: RulerInput }> = ({ input }) => {
  const { points, segments, ticks } = rulerLayout(input);
  return (
    <div className="ruler" data-testid="price-ruler">
      <svg width="100%" height={H} aria-hidden>
        <defs><filter id="spotGlow" x="-2" y="-2" width="5" height="5"><feGaussianBlur stdDeviation="2" /></filter></defs>
        <line x1="2%" x2="98%" y1={MID} y2={MID} stroke="rgba(148,163,184,0.22)" strokeWidth={3} strokeLinecap="round" />
        {segments.map((g, i) => (
          <line key={i} x1={`${g.from}%`} x2={`${g.to}%`} y1={MID} y2={MID} stroke={g.color} strokeWidth={3}
            strokeDasharray={g.color === RULER_COLORS.SL ? '4 3' : undefined} />
        ))}
        {ticks.map((t) => (
          <g key={`t${t.label}`} data-testid={`ruler-tick-${t.label}`}>
            <line x1={`${t.x}%`} x2={`${t.x}%`} y1={MID - 7} y2={MID + 7} stroke={t.color} strokeWidth={1.6} />
            <text x={`${t.x}%`} y={MID + 16} fill={t.color} fontSize={8} textAnchor="middle" fontFamily="var(--mono)">{t.label[0]}</text>
          </g>
        ))}
        {points.filter((p) => Math.abs(p.lx - p.x) > 0.5).map((p) => (
          <line key={`l${p.key}`} x1={`${p.x}%`} y1={MID} x2={`${p.lx}%`} y2={p.row === 'top' ? 12 : H - 12} stroke={p.color} strokeWidth={0.8} opacity={0.6} />
        ))}
        {points.filter((p) => p.key !== 'SPOT').map((p) => <circle key={p.key} cx={`${p.x}%`} cy={MID} r={4} fill={p.color} />)}
        {points.filter((p) => p.key === 'SPOT').map((p) => (
          <g key="spot">
            <circle cx={`${p.x}%`} cy={MID} r={6} fill={p.color} opacity={0.55} filter="url(#spotGlow)" />
            <circle cx={`${p.x}%`} cy={MID} r={4} fill={p.color} />
          </g>
        ))}
      </svg>
      {points.map((p) => (
        <span key={p.key} className={`rl rl-${p.row}`} style={{ left: `${p.lx}%`, color: p.color }}>{p.label} {fmt(p.price)}</span>
      ))}
    </div>
  );
};
