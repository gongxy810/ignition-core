import React, { useEffect, useMemo, useRef, useState } from 'react';
import { api } from '../services/api';
import { CLOSE_MIN, FULL, OPEN_MIN, extent, hhmm, indexAt, minuteOf, niceTicks, rthBars, xOf, yOf } from '../flow/model';
import { fmtPrice, levelItems, signalBadge } from '../panel/format';
import { usePanel } from '../panel/panelStore';
import { DET_STATUS, detName, triggerTimeline } from '../panel/SidePanels';
import { EmCard } from '../panel/EmCard';
import { usePoll } from '../panel/workbench';
import type { ApiBar } from '../chart/types';
import { MicroPane, PANES, PL, useSize } from './charts';
import { RndPanel } from './RndPanel';
import { HgreeksPanel } from './HgreeksPanel';
import { Surface3D, type CamPreset } from './Surface3D';
import { column, num, pct, smileCurve, type MicroView, type RndView, type Slice, type SurfaceView, type Tenor } from './model';
import { resolveBasis, cancelBands, cleanMicro, diagnose, fluxImpulses, rndBadges, rndGrid, rndWindow, triCards, type Preset } from './wk';

/**
 * 0DTE SKEW WORKSTATION：三种布局预设共用的面板。数据全部取自已有接口（volsurf / volmicro / flow / signals / levels / em / rnd），
 * 没有对应字段的指标降级为「—」占位并写明原因，不调用任何新的付费接口。
 */
interface Shared {
  ticker: string; surf: SurfaceView | null; micro: MicroView | null; slices: Slice[]; cur: Slice | null; tenor: Tenor;
  replay: Record<string, string>; cursor: number; setCursor: (m: number) => void;
}

/** 现价（分钟收盘）→ 右侧独立 Y 轴的白色细线，叠在子图上，不拦截鼠标。 */
function useSpot(ticker: string, day?: string): ApiBar[] {
  return usePoll(() => api.klines(ticker, day).then((r) => rthBars(r.bars ?? [])), [ticker, day], 60_000) ?? [];
}
/** 右侧留白：Spot 价格轴 / 价位标签所占宽度。所有带 Spot 的图共用，保证时间轴逐像素对齐。 */
export const RP = 44;
/** 现价（分钟收盘）的 Y 轴范围；extras 为需要一并纳入视野的价位（如 CW / PW / Flip，距现价 >2% 的忽略）。 */
export function spotExtent(bars: ApiBar[], extras: number[] = []): [number, number] | null {
  if (bars.length < 2) return null;
  const last = bars[bars.length - 1].close;
  const v = [...bars.map((b) => b.close), ...extras.filter((x) => Math.abs(x / last - 1) < 0.02)];
  const lo = Math.min(...v); const hi = Math.max(...v); const pad = (hi - lo) * 0.06 || 1;
  return [lo - pad, hi + pad];
}
const SpotOverlay: React.FC<{ bars: ApiBar[]; w: number; h: number; rp?: number; extras?: number[]; label?: boolean }> = ({ bars, w, h, rp = RP, extras, label = true }) => {
  const e = spotExtent(bars, extras);
  if (!e) return null;
  const gw = w - PL - rp;
  const d = bars.map((b, i) => `${i ? 'L' : 'M'}${(PL + xOf(minuteOf(b.time), FULL, gw)).toFixed(1)},${yOf(b.close, e, h).toFixed(1)}`).join('');
  const last = bars[bars.length - 1].close;
  return (
    <svg className="wk-ov" width={w} height={h} aria-hidden>
      <path d={d} className="wk-spot" fill="none" />
      {label && <text x={w - 4} y={Math.max(10, Math.min(h - 3, yOf(last, e, h) + 3))} textAnchor="end" className="wk-ax is-spot">{fmtPrice(last)}</text>}
    </svg>
  );
};

export const WkCard: React.FC<{ title: string; ticker: string; sum?: React.ReactNode; tools?: React.ReactNode; className?: string; children: React.ReactNode; id?: string }> =
  ({ title, ticker, sum, tools, className = '', children, id }) => (
    <section className={`wk-card ${className}`} data-testid={id}>
      <header className="wk-h"><b className="mono">{ticker}</b><span className="wk-t">{title}</span><span className="wk-sum mono">{sum}</span><span className="spacer" />{tools}</header>
      <div className="wk-b">{children}</div>
    </section>
  );

// ------------------------------------------------------------------ 3D
const VIEWS: ReadonlyArray<readonly [CamPreset['name'], string]> = [['front', 'Front'], ['top', 'Top'], ['side', 'Side'], ['reset', 'Reset']];
export const SurfaceCard: React.FC<Shared & { big?: boolean }> = ({ ticker, surf, slices, cur }) => {
  const [box, w, h] = useSize();
  const [cam, setCam] = useState<CamPreset | null>(null);
  const q = cur?.skew;
  const quad = q?.rr25 == null ? '—' : q.rr25 >= 0 ? 'Quad 1/3 · Call 偏贵' : 'Quad 2/3 · Put 偏贵';
  return (
    <WkCard id="wk-surface" ticker={ticker} title="3D 波动率曲面" className="is-3d"
      sum={<>{surf?.at?.slice(11, 16) ?? ''} ET · spot {fmtPrice(surf?.spot)} · ATM {pct(q?.atm_iv)}</>}
      tools={<span className="wk-pill" title="25Δ 风险逆转的符号象限">{quad}</span>}>
      <div className="wk-plot" ref={box}>
        {slices.length ? <Surface3D slices={slices} w={w} h={h} selected={cur?.expiry ?? null} preset={cam} />
          : <div className="pnl-empty wk-empty">{surf?.detail ?? '曲面未就绪'}</div>}
        <div className="wk-views">{VIEWS.map(([k, l]) => <button key={k} type="button" className="wk-btn" onClick={() => setCam({ name: k, n: Date.now() })}>{l}</button>)}</div>
      </div>
    </WkCard>
  );
};

// ------------------------------------------------------------------ Tilt / Flux / Liq
function usePointer(wpx: number, rp = RP): [number | null, React.HTMLAttributes<HTMLDivElement>] {
  const [c, setC] = useState<number | null>(null);
  return [c, {
    onPointerLeave: () => setC(null),
    onPointerMove: (e) => { const x = e.clientX - e.currentTarget.getBoundingClientRect().left - PL; setC(x < 0 ? null : Math.max(OPEN_MIN, Math.min(CLOSE_MIN, Math.round(OPEN_MIN + (x / (wpx - PL - rp)) * (CLOSE_MIN - OPEN_MIN))))); },
  }];
}
const TimeAxis: React.FC<{ w: number; cross: number | null; rp?: number }> = ({ w, cross, rp = RP }) => {
  const gw = w - PL - rp;
  return (
    <svg className="wk-axis" width={w} height={16}>
      {Array.from({ length: 7 }, (_, i) => OPEN_MIN + i * 60).map((m) => <text key={m} x={PL + Math.max(12, xOf(m, FULL, gw))} y={11} textAnchor="middle" className="wk-ax">{hhmm(m)}</text>)}
      {cross !== null && <text x={Math.min(w - 14, PL + Math.max(12, xOf(cross, FULL, gw)))} y={11} textAnchor="middle" className="wk-ax is-cur">{hhmm(cross)}</text>}
    </svg>
  );
};

const CALL_C = '#10b981'; const PUT_C = '#a855f7';
const bucketsOf = (m: MicroView | null, t: Tenor, f: 'tilt_call' | 'tilt_put') => (m?.season?.[t]?.[f]?.buckets ?? []).flatMap((b) => (b.mean == null ? [] : [{ bucket: b.bucket, m: b.mean, sd: b.sd ?? 0 }]));
const minOf = (t: number) => Math.floor((t % 86400) / 60);
const span = (vals: number[]): [number, number] => {
  if (!vals.length) return [-1, 1];
  const lo = Math.min(...vals); const hi = Math.max(...vals); const pad = (hi - lo) * 0.12 || 0.01;
  return [lo - pad, hi + pad];
};

/** Tilt 上下双轨：上半区 Call（绿），下半区 Put（紫），各自带历史均值 / ±1σ / ±2σ 通道；白色 Spot 现价线贯穿中间。 */
export const TiltCard: React.FC<Shared> = ({ ticker, micro, tenor, replay }) => {
  const [box, w, h] = useSize();
  const [cross, ptr] = usePointer(w);
  const spot = useSpot(ticker, replay.day);
  const ok = micro?.status === 'ok';
  const hh = Math.max(80, h - 16); const gw = Math.max(40, w - PL - RP); const mid = hh / 2;
  const time = ok ? micro!.points.map((p) => p.time) : [];
  const callCol = ok ? column(micro!.points, tenor, 'tilt_call') : []; const putCol = ok ? column(micro!.points, tenor, 'tilt_put') : [];
  const bc = bucketsOf(micro, tenor, 'tilt_call'); const bp = bucketsOf(micro, tenor, 'tilt_put');
  const ec = span([...callCol, ...bc.flatMap((b) => [b.m - 2 * b.sd, b.m + 2 * b.sd])].filter((x): x is number => x != null));
  const ep = span([...putCol, ...bp.flatMap((b) => [b.m - 2 * b.sd, b.m + 2 * b.sd])].filter((x): x is number => x != null));
  const X = (m: number) => PL + xOf(m, FULL, gw);
  const Yc = (v: number) => yOf(v, ec, mid - 4) + 2; const Yp = (v: number) => mid + 2 + yOf(v, ep, mid - 4);
  const path = (col: Array<number | null>, Y: (v: number) => number) => pts2path(col.map((v, i) => (v == null ? null : [X(minOf(time[i])), Y(v)] as [number, number])));
  const lastOf = (c: Array<number | null>) => [...c].reverse().find((v) => v != null) ?? null;
  const extreme = (col: Array<number | null>, Y: (v: number) => number, max: boolean) => {
    let bi = -1; col.forEach((v, i) => { if (v != null && (bi < 0 || (max ? v > col[bi]! : v < col[bi]!))) bi = i; });
    return bi < 0 ? null : { x: X(minOf(time[bi])), y: Y(col[bi]!), v: col[bi]! };
  };
  const hi = extreme(callCol, Yc, true); const lo = extreme(putCol, Yp, false);
  const i = indexAt(time, cross);
  const bands = (bk: ReturnType<typeof bucketsOf>, Y: (v: number) => number, color: string) => bk.map((b) => {
    const x = X(OPEN_MIN + b.bucket * 30); const bw = X(OPEN_MIN + b.bucket * 30 + 30) - x;
    return (
      <g key={b.bucket} data-testid="tilt-band">
        {[2, 1].map((n) => <rect key={n} x={x} width={bw} y={Y(b.m + n * b.sd)} height={Math.max(0, Y(b.m - n * b.sd) - Y(b.m + n * b.sd))} fill={color} opacity={n === 1 ? 0.14 : 0.07} />)}
        <line x1={x} x2={x + bw} y1={Y(b.m)} y2={Y(b.m)} stroke={color} strokeDasharray="3 3" opacity={0.65} />
      </g>);
  });
  const bubble = (p: { x: number; y: number; v: number } | null, color: string, above: boolean) => p && (
    <g>
      <rect x={Math.min(p.x - 22, PL + gw - 44)} y={above ? p.y - 17 : p.y + 4} width={44} height={13} rx={3} fill="#0a0f18" stroke={color} />
      <text x={Math.min(p.x, PL + gw - 22)} y={above ? p.y - 7 : p.y + 14} textAnchor="middle" className="wk-ax" fill={color}>{pct(p.v, 1, true)}</text>
    </g>);
  return (
    <WkCard id="wk-tilt" ticker={ticker} title="偏斜 / 斜率 Tilt"
      sum={<>call {pct(lastOf(callCol), 1, true)} · put {pct(lastOf(putCol), 1, true)}</>}>
      <div className="wk-plot" ref={box} {...ptr}>
        {ok ? <>
          <svg width={w} height={hh} className="wk-svg" data-testid="tilt-dual">
            {niceTicks(ec, 3).map((v) => <g key={`c${v}`}><line className="wk-grid" x1={PL} x2={PL + gw} y1={Yc(v)} y2={Yc(v)} /><text x={PL - 6} y={Math.max(9, Yc(v) + 3)} textAnchor="end" className="wk-ax">{pct(v, 0, true)}</text></g>)}
            {niceTicks(ep, 3).map((v) => <g key={`p${v}`}><line className="wk-grid" x1={PL} x2={PL + gw} y1={Yp(v)} y2={Yp(v)} /><text x={PL - 6} y={Math.min(hh - 3, Yp(v) + 3)} textAnchor="end" className="wk-ax">{pct(v, 0, true)}</text></g>)}
            <line className="wk-zero" x1={PL} x2={PL + gw} y1={mid} y2={mid} />
            {bands(bc, Yc, CALL_C)}{bands(bp, Yp, PUT_C)}
            <path data-testid="tilt-call" d={path(callCol, Yc)} fill="none" stroke={CALL_C} strokeWidth={1.6} />
            <path data-testid="tilt-put" d={path(putCol, Yp)} fill="none" stroke={PUT_C} strokeWidth={1.6} />
            <text x={PL + 4} y={12} className="wk-ax" fill={CALL_C}>Call Tilt</text><text x={PL + 4} y={mid + 14} className="wk-ax" fill={PUT_C}>Put Tilt</text>
            {bubble(hi, CALL_C, true)}{bubble(lo, PUT_C, false)}
            {cross !== null && <line className="wk-cross" x1={X(cross)} x2={X(cross)} y1={0} y2={hh} />}
            {cross !== null && i >= 0 && <text x={Math.min(X(cross) + 6, PL + gw - 110)} y={24} className="wk-ax is-cur">{`${hhmm(cross)} C ${pct(callCol[i], 1, true)} P ${pct(putCol[i], 1, true)}`}</text>}
          </svg>
          <SpotOverlay bars={spot} w={w} h={hh} /><TimeAxis w={w} cross={cross} />
        </> : <div className="pnl-empty wk-empty">{micro?.detail ?? '没有微观样本'}</div>}
      </div>
    </WkCard>
  );
};

export const FluxCard: React.FC<Shared & { levels: Array<{ key: string; value: number | null }> }> = ({ ticker, replay, levels }) => {
  const panel = usePanel(ticker);
  const [box, w, h] = useSize();
  const RPF = 92; // 右侧价位标签栏：标签 84px + 边距，防止贴边裁切
  const [cross, ptr] = usePointer(w, RPF);
  const spot = useSpot(ticker, replay.day);
  const series = panel.flow?.series ?? [];
  const time = series.map((p) => p.time);
  const col = series.map((p) => (typeof p.hiro_usd === 'number' ? p.hiro_usd : null));
  const { bars, impulses } = useMemo(() => fluxImpulses(series), [series]);
  const hh = Math.max(60, h - 16); const gw = Math.max(40, w - PL - RPF); const osc = hh * 0.18; const ph = hh - osc - 6;
  const e = extent([col], time, FULL, true);
  const Y = (v: number) => yOf(v, e ?? [-1, 1], ph);
  const X = (t: number) => PL + xOf(minuteOf(t), FULL, gw);
  const area = (pos: boolean) => {
    const pts = series.flatMap((p) => (typeof p.hiro_usd === 'number' ? [{ x: X(p.time), v: p.hiro_usd }] : []));
    if (pts.length < 2 || !e) return '';
    const z = Y(0);
    return `M${pts[0].x},${z}${pts.map((p) => `L${p.x},${pos ? Y(Math.max(p.v, 0)) : Y(Math.min(p.v, 0))}`).join('')}L${pts[pts.length - 1].x},${z}Z`;
  };
  const line = pts2path(series.map((p) => (typeof p.hiro_usd === 'number' ? [X(p.time), Y(p.hiro_usd)] as [number, number] : null)));
  const dmax = Math.max(1, ...bars.map((b) => Math.abs(b.d)));
  const osc2 = pts2path(bars.map((b) => [X(b.time), hh - 3 - (osc - 6) * (0.5 + 0.5 * (b.d / dmax))] as [number, number]));
  const lastV = col.filter((v): v is number => v != null).pop() ?? null;
  const lv = (k: string) => levels.find((l) => l.key === k)?.value ?? null;
  const lastSpot = spot.length ? spot[spot.length - 1].close : null;
  const extras = [lv('CW'), lv('PW'), lv('FLIP')].filter((x): x is number => x != null);
  const se = spotExtent(spot, extras);
  // 价位标签按价格落在 Spot 轴上，互相不压：从上到下排序后保证至少 14px 间距
  const tags = (() => {
    if (!se) return [];
    const raw = [{ k: 'CW', label: 'CW', color: '#a855f7', v: lv('CW'), dash: true }, { k: 'FLIP', label: 'FLIP', color: '#f59e0b', v: lv('FLIP'), dash: true },
      { k: 'PW', label: 'PW', color: '#10b981', v: lv('PW'), dash: true }, { k: 'SPOT', label: 'SPOT', color: '#e2e8f0', v: lastSpot, dash: false }]
      .flatMap((t) => (t.v == null ? [] : [{ ...t, v: t.v, y: Math.max(8, Math.min(ph - 8, yOf(t.v, se, ph))) }])).sort((a, b) => a.y - b.y);
    const out = raw.map((t) => ({ ...t, ty: t.y }));
    for (let i = 1; i < out.length; i++) if (out[i].ty - out[i - 1].ty < 14) out[i].ty = out[i - 1].ty + 14;
    return out;
  })();
  return (
    <WkCard id="wk-flux" ticker={ticker} title="重定价脉冲 · 净流冲击 Flux"
      sum={<>HIRO {lastV == null ? '—' : `${lastV >= 0 ? '+' : '−'}$${(Math.abs(lastV) / 1e6).toFixed(0)}M`}{impulses.length ? ` · 脉冲 ${impulses.length}` : ''}</>}>
      <div className="wk-plot" ref={box} {...ptr}>
        {e ? <>
          <svg width={w} height={hh} className="wk-svg">
            {niceTicks(e, 4).map((v) => <g key={v}><line className={v === 0 ? 'wk-zero' : 'wk-grid'} x1={PL} x2={PL + gw} y1={Y(v)} y2={Y(v)} /><text x={PL - 6} y={Y(v) + 3} textAnchor="end" className="wk-ax">{`${v < 0 ? '−' : ''}${(Math.abs(v) / 1e6).toFixed(0)}M`}</text></g>)}
            <path d={area(true)} className="wk-up-fill" /><path d={area(false)} className="wk-down-fill" />
            <path d={line} className="wk-up-line" fill="none" />
            {impulses.map((b) => <line key={b.time} x1={X(b.time)} x2={X(b.time)} y1={Y(0)} y2={Y(0) - (Y(0) - Y(e[1])) * Math.min(1, Math.abs(b.d) / dmax) * Math.sign(b.d)}
              className={b.d >= 0 ? 'wk-imp-up' : 'wk-imp-down'} />)}
            {impulses.slice(-3).map((b) => <g key={`m${b.time}`}><path d={`M${X(b.time) - 4},${Y(0) + 12} l4,-8 l4,8z`} className="wk-warn" /><text x={X(b.time) + 8} y={Y(0) + 12} className="wk-ax is-warn">{b.d >= 0 ? '多头脉冲' : '空头脉冲'}</text></g>)}
            <path d={osc2} className="wk-osc" fill="none" />
            {tags.filter((t) => t.dash).map((t) => <line key={`l${t.k}`} x1={PL} x2={PL + gw} y1={t.y} y2={t.y} stroke={t.color} strokeDasharray="5 4" opacity={0.55} />)}
            {tags.map((t) => (
              <g key={t.k} data-testid={`flux-tag-${t.k}`}>
                <rect x={PL + gw + 4} y={t.ty - 7} width={RPF - 8} height={14} rx={2} fill="#0a0f18" stroke={t.color} />
                <text x={PL + gw + 8} y={t.ty + 3} className="wk-ax" fill={t.color}>{`${t.label} ${fmtPrice(t.v, 0)}`}</text>
              </g>))}
            {cross !== null && <line className="wk-cross" x1={PL + xOf(cross, FULL, gw)} x2={PL + xOf(cross, FULL, gw)} y1={0} y2={hh} />}
          </svg>
          <SpotOverlay bars={spot} w={w} h={ph} rp={RPF} extras={extras} label={false} /><TimeAxis w={w} cross={cross} rp={RPF} />
        </> : <div className="pnl-empty wk-empty">{panel.flow?.status === 'ok' ? '没有 HIRO 序列' : '流向数据等待中'}</div>}
      </div>
    </WkCard>
  );
};
function pts2path(pts: Array<[number, number] | null>): string {
  let pen = false;
  return pts.map((p) => { if (!p) { pen = false; return ''; } const c = `${pen ? 'L' : 'M'}${p[0].toFixed(1)},${p[1].toFixed(1)}`; pen = true; return c; }).join('');
}

/** 0d Liq：买盘（绿）/ 卖盘（红）两条连续曲线；稀疏采样的缺口 ≤15 分钟直连，更长才断开（见 wk.cleanMicro）。5.1 撤单潮画琥珀竖带。 */
export const LiqCard: React.FC<Shared> = ({ ticker, micro, tenor, replay }) => {
  const panel = usePanel(ticker);
  const [box, w, h] = useSize();
  const [cross, ptr] = usePointer(w);
  const spot = useSpot(ticker, replay.day);
  const bands = useMemo(() => cancelBands(panel.signals?.triggered_history), [panel.signals?.triggered_history]);
  const ok = micro?.status === 'ok';
  const last = ok ? [...micro!.points].reverse().map((p) => p[tenor]).find((f) => f?.liq_otm_call != null) : null;
  const hh = Math.max(60, h - 16); const gw = Math.max(40, w - PL - RP);
  return (
    <WkCard id="wk-liq" ticker={ticker} title="盘口深度与撤单 0d Liq"
      sum={<>C {num(last?.liq_otm_call, 1)} / P {num(last?.liq_otm_put, 1)}{bands.length ? ` · 撤单潮 ${bands.length}` : ''}</>}>
      <div className="wk-plot" ref={box} {...ptr}>
        {ok ? <>
          <MicroPane def={PANES.liq} v={micro!} tenor={tenor} invert w={w - RP} h={hh} cross={cross} />
          {bands.map((b, i) => {
            const x0 = PL + Math.max(0, xOf(b.a, FULL, gw)); const x1 = PL + Math.min(gw, xOf(b.b, FULL, gw));
            return x1 > x0 ? <div key={i} className="wk-band" style={{ left: x0, width: x1 - x0, height: hh }} data-testid="cancel-band"><span>{b.label}</span></div> : null;
          })}
          <SpotOverlay bars={spot} w={w} h={hh} /><TimeAxis w={w} cross={cross} />
        </> : <div className="pnl-empty wk-empty">{micro?.detail ?? '无双边挂单量，无法计算流动性'}</div>}
      </div>
    </WkCard>
  );
};

// ------------------------------------------------------------------ RND
const SMILE_STOPS: Array<[number, number[]]> = [[0, [244, 63, 94]], [0.4, [168, 85, 247]], [0.72, [16, 185, 129]], [1, [34, 211, 238]]];
/** 行权价由左到右：红紫 → 紫 → 绿 → 青。 */
export function smileColor(t: number): string {
  const u = Math.max(0, Math.min(1, t)); let i = 1;
  while (i < SMILE_STOPS.length - 1 && u > SMILE_STOPS[i][0]) i++;
  const [t0, a] = SMILE_STOPS[i - 1]; const [t1, b] = SMILE_STOPS[i]; const f = (u - t0) / (t1 - t0 || 1);
  return `rgb(${a.map((x, k) => Math.round(x + (b[k] - x) * f)).join(',')})`;
}
const lerpAt = (K: number[], a: number[], x: number) => {
  if (x <= K[0]) return a[0]; if (x >= K[K.length - 1]) return a[a.length - 1];
  let lo = 0; let hi = K.length - 1; while (hi - lo > 1) { const m = (lo + hi) >> 1; if (K[m] <= x) lo = m; else hi = m; }
  return a[lo] + ((a[hi] - a[lo]) * (x - K[lo])) / (K[hi] - K[lo] || 1);
};

/** 单图叠加：底部钢蓝 PDF 直方图 + 前景 IV 微笑（红紫→绿青）+ 白色 Spot 虚线 + 琥珀 ATM IV 水平虚线。视野取 CDF 0.5%–99.5%。 */
export const RndOverlay: React.FC<{ v: RndView; slice: Slice | null; walls: { pw: number | null; cw: number | null }; badges: React.ReactNode }> = ({ v, slice, walls, badges }) => {
  const [box, W, H] = useSize();
  const L = 12; const R = 48; const T = 34; const B = 20;
  const gw = W - L - R; const gh = H - T - B;
  const [lo, hi] = rndWindow(v);
  const X = (k: number) => L + ((k - lo) / (hi - lo || 1)) * gw;
  const nb = Math.max(12, Math.min(64, Math.floor(gw / 7)));
  const bins = Array.from({ length: nb }, (_, i) => { const a = lo + ((hi - lo) * i) / nb; const b = lo + ((hi - lo) * (i + 1)) / nb; return { a, b, p: lerpAt(v.K_grid, v.rnd_pdf, (a + b) / 2) }; });
  const pmax = Math.max(...bins.map((b) => b.p), 1e-12);
  const pdfH = gh * 0.42;
  const smile = slice ? smileCurve(slice).map(([k, iv]) => ({ K: slice.F * Math.exp(k), iv })).filter((p) => p.K >= lo && p.K <= hi) : [];
  const ivs = smile.map((p) => p.iv);
  const ivLo = ivs.length ? Math.min(...ivs) : 0; const ivHi = ivs.length ? Math.max(...ivs) : 1; const r = ivHi - ivLo || 0.01;
  const ext: [number, number] = [ivLo - r * 0.95, ivHi + r * 0.15]; // 曲线落在上 55%，让出底部给 PDF
  const Yv = (x: number) => T + yOf(x, ext, gh);
  const step = Math.max(1, Math.floor(smile.length / 70)); const dots = smile.filter((_, i) => i % step === 0);
  const atm = slice?.skew.atm_iv ?? null;
  const vline = (k: number | null, color: string, label: string, dash = '4 4') => k != null && k >= lo && k <= hi && (
    <g key={label}><line x1={X(k)} x2={X(k)} y1={T} y2={T + gh} stroke={color} strokeDasharray={dash} opacity={0.85} /><text x={X(k) + 3} y={T + 10} className="wk-ax" fill={color}>{label}</text></g>);
  return (
    <div className="wk-plot wk-rnd-plot" ref={box} data-testid="rnd-overlay">
      <div className="wk-badges is-float">{badges}</div>
      <svg width={W} height={H} className="wk-svg">
        {bins.map((b, i) => { const hgt = (b.p / pmax) * pdfH; return <rect key={i} x={X(b.a) + 0.5} width={Math.max(1, X(b.b) - X(b.a) - 1)} y={T + gh - hgt} height={hgt} fill="rgba(70,130,180,.42)" stroke="rgba(110,160,210,.5)" />; })}
        {ivs.length > 0 && niceTicks(ext, 4).filter((x) => x >= ivLo - r * 0.2).map((x) => <g key={x}><line className="wk-grid" x1={L} x2={L + gw} y1={Yv(x)} y2={Yv(x)} /><text x={L + gw + 6} y={Yv(x) + 3} className="wk-ax">{pct(x, 0)}</text></g>)}
        {dots.slice(1).map((p, i) => <line key={`s${i}`} x1={X(dots[i].K)} y1={Yv(dots[i].iv)} x2={X(p.K)} y2={Yv(p.iv)} stroke={smileColor((p.K - lo) / (hi - lo))} strokeWidth={1.2} opacity={0.8} />)}
        {dots.map((p, i) => <circle key={`d${i}`} cx={X(p.K)} cy={Yv(p.iv)} r={2} fill={smileColor((p.K - lo) / (hi - lo))} />)}
        {atm != null && ivs.length > 0 && <g data-testid="rnd-atm"><line x1={L} x2={L + gw} y1={Yv(atm)} y2={Yv(atm)} stroke="#f59e0b" strokeDasharray="5 4" /><text x={L + gw - 2} y={Yv(atm) - 4} textAnchor="end" className="wk-ax is-warn">{`ATM IV ${pct(atm, 1)}`}</text></g>}
        {vline(walls.pw, '#10b981', 'PW', '2 3')}{vline(walls.cw, '#a855f7', 'CW', '2 3')}
        {vline(v.spot, '#e2e8f0', `Spot ${fmtPrice(v.spot)}`, '5 4')}
        {niceTicks([lo, hi], Math.max(3, Math.floor(gw / 80))).map((k) => <text key={k} x={X(k)} y={H - 6} textAnchor="middle" className="wk-ax">{fmtPrice(k, 0)}</text>)}
      </svg>
    </div>
  );
};

export const RndCard: React.FC<Shared> = ({ ticker, cur, replay }) => {
  const panel = usePanel(ticker);
  const [v, setV] = useState<RndView | null>(null);
  const theta = cur?.essvi.theta;
  const grid = useMemo(() => rndGrid(theta), [theta]);
  const items = levelItems(panel.levels, panel.em);
  const pick = (k: string) => items.find((i) => i.key === k)?.value ?? null;
  const pw = pick('PW'); const cw = pick('CW');
  const basis = resolveBasis(v?.wall_prob, pw, cw, pick('IM-'), pick('IM+'), v?.spot ?? null);
  const b = rndBadges(v, basis.lo, basis.hi);
  const p = (x: number | null) => (x == null ? '—' : `${(x * 100).toFixed(0)}%`);
  const why = basis.title;
  const badges = (
    <span className="wk-badges" data-testid="rnd-badges" title={why}>
      <span className="wk-pill is-down">{basis.names[0]} {p(b.below)}</span>
      <span className="wk-pill">{basis.names[1]} {p(b.inside)}</span>
      <span className="wk-pill is-up">{basis.names[2]} {p(b.above)}</span>
    </span>);
  return (
    <WkCard id="wk-rnd" ticker={ticker} title="微笑曲线与押注分布 0d RND" sum={v ? <>ATM {pct(cur?.skew.atm_iv)} · σ {num(v.moments.sigma, 1)}</> : null}>
      <RndPanel ticker={ticker} expiry={cur?.expiry} replay={replay} onView={setV} compact grid={grid}
        render={(rv) => <RndOverlay v={rv} slice={cur} walls={v?.wall_prob ? (basis.kind === 'wall' ? { pw: basis.lo, cw: basis.hi } : { pw: null, cw: null }) : { pw, cw }} badges={badges} />} />
      {!v && <div className="wk-badges is-float">{badges}</div>}
    </WkCard>
  );
};

// ------------------------------------------------------------------ 评估条 + 诊断栏
export const TriBar: React.FC<Shared> = ({ ticker, micro, tenor }) => {
  const panel = usePanel(ticker);
  const last = micro?.status === 'ok' ? micro.points[micro.points.length - 1]?.[tenor] : null;
  const flow = panel.flow;
  const cancels = cancelBands(panel.signals?.triggered_history).length;
  const cards = triCards({ tiltCall: last?.tilt_call ?? null, tiltPut: last?.tilt_put ?? null, hiro15: flow?.hiro?.windows_usd?.['15m'] ?? null,
    liqCall: last?.liq_otm_call ?? null, liqPut: last?.liq_otm_put ?? null, cancels });
  return (
    <div className="wk-tri" data-testid="wk-tri">
      {cards.map((c) => (
        <div key={c.id} className={`wk-tri-c is-${c.light}`} data-testid={`tri-${c.id}`}>
          <span className="wk-lamp" /><b>{c.title}</b><span className="mono wk-val">{c.value}</span><span className="wk-txt">{c.text}</span>
        </div>))}
    </div>
  );
};

export const DiagColumn: React.FC<Shared> = ({ ticker, replay }) => {
  const panel = usePanel(ticker);
  const [open, setOpen] = useState(false);
  const nowSec = Math.floor(Date.now() / 1000);
  const diag = diagnose(panel.signals, panel.levels, nowSec);
  const items = levelItems(panel.levels, panel.em);
  const pick = (k: string) => items.find((i) => i.key === k)?.value ?? null;
  const dets = Object.entries(panel.signals?.detectors ?? {});
  const tl = triggerTimeline(panel.signals, 40);
  return (
    <aside className="wk-diag" data-testid="wk-diag">
      <section className={`wk-main is-${diag.tone}`} data-testid="diag-main">
        <div className="wk-main-t">{diag.tone === 'bull' ? '多头共振' : diag.tone === 'bear' ? '空头 / 负 Gamma' : '中性观察'} · {diag.title}</div>
        <p>{diag.text}</p>
        <div className="wk-energy" title="近 1 小时触发数与 Gamma 体制合成的能量（仅示意强弱）"><i style={{ width: `${diag.energy}%` }} /></div>
      </section>
      <section className="wk-sec">
        <div className="wk-dets">{dets.length ? dets.map(([k, d]) => (
          <span key={k} className={`wk-pill ${d.held ? 'is-warn' : d.status === 'ok' ? 'is-up' : ''}`} title={d.detail}>{detName(k)} · {d.held ? '触发保持' : d.status === 'ok' && d.degraded?.length ? '降级' : DET_STATUS[d.status ?? ''] ?? '—'}</span>))
          : <span className="dim">模块 5 暂无状态</span>}</div>
        <div className="wk-lv mono">{(['CW', 'PW', 'FLIP'] as const).map((k) => <span key={k}><i className="dim">{k === 'FLIP' ? 'Flip' : k}</i> {pick(k) == null ? '—' : fmtPrice(pick(k), 0)}</span>)}</div>
        <button type="button" className="wk-btn" aria-expanded={open} onClick={() => setOpen(!open)}>{open ? '收起阈值' : '阈值 / 显示开关'}</button>
        {open && <div className="wk-th dim">当前阈值由后端 .env 控制：SIG51_CANCEL_Z_MIN / SIG53_CHEX_PCT / TOD_MIN_SAMPLES；前端只读展示，不能在此修改。</div>}
      </section>
      <EmCard em={panel.em} />
      <HgreeksPanel ticker={ticker} live={!replay?.day} />
      <section className="wk-ev" data-testid="wk-events">
        <div className="wk-ev-h">EVENTS · {tl.length}</div>
        {!tl.length ? <div className="pnl-empty">今日暂无触发</div> : tl.map((e, i) => {
          const b = signalBadge(e.signal, e.payload);
          return (
            <div key={`${e.ts}-${e.signal}-${i}`} className={`wk-evr is-${b.tone}`} title={b.title}>
              <i />
              <span className="mono dim">{e.time_et?.slice(0, 5) ?? '—'} ET</span>
              <span className="mono">{e.module ?? ''}</span>
              <span>{b.text}{(e.payload as { replay_preview?: boolean } | undefined)?.replay_preview ? ' [回放测试]' : ''}</span>
              <span className="mono dim">{typeof e.price === 'number' ? fmtPrice(e.price) : ''}</span>
            </div>);
        })}
      </section>
    </aside>
  );
};

// ------------------------------------------------------------------ 底部回放条
const SPEEDS = [1, 2, 5, 10] as const;
export const PlayBar: React.FC<{ live: boolean; day: string | null; cursor: number; setCursor: (m: number) => void }> = ({ live, day, cursor, setCursor }) => {
  const [play, setPlay] = useState(false);
  const [speed, setSpeed] = useState<(typeof SPEEDS)[number]>(1);
  const cur = useRef(cursor); cur.current = cursor;
  useEffect(() => {
    if (!play || live) return undefined;
    const id = window.setInterval(() => {
      const n = cur.current + 1;
      if (n >= CLOSE_MIN) { setPlay(false); setCursor(CLOSE_MIN); } else setCursor(n);
    }, 1000 / speed);
    return () => window.clearInterval(id);
  }, [play, speed, live, setCursor]);
  return (
    <footer className="wk-play" data-testid="wk-play">
      <button type="button" className="wk-btn" disabled={live} onClick={() => setCursor(Math.max(OPEN_MIN, cursor - 1))}>◂ Step</button>
      <button type="button" className={`wk-btn ${play ? 'is-on' : ''}`} disabled={live} aria-pressed={play} onClick={() => setPlay(!play)}>{play ? '❚❚ Pause' : '▶ Play'}</button>
      <button type="button" className="wk-btn" disabled={live} onClick={() => setCursor(Math.min(CLOSE_MIN, cursor + 1))}>Step ▸</button>
      <span className="mono wk-clock">{live ? 'LIVE' : `${hhmm(cursor)} ET`}</span>
      <input type="range" aria-label="回放进度" min={OPEN_MIN} max={CLOSE_MIN} value={cursor} disabled={live} onChange={(e) => setCursor(Number(e.target.value))} />
      <select aria-label="倍速" className="wk-sel mono" value={speed} disabled={live} onChange={(e) => setSpeed(Number(e.target.value) as (typeof SPEEDS)[number])}>{SPEEDS.map((s) => <option key={s} value={s}>{s}×</option>)}</select>
      <span className="mono dim">{live ? '实时（回放日期不可选）' : day ?? ''}</span>
    </footer>
  );
};

// ------------------------------------------------------------------ 组装
export const Workbench: React.FC<Shared & { preset: Exclude<Preset, 'classic'>; live: boolean; day: string | null }> = (raw) => {
  const cleaned = useMemo(() => cleanMicro(raw.micro), [raw.micro]);
  const p = { ...raw, micro: cleaned };
  const panel = usePanel(p.ticker);
  const levels = levelItems(panel.levels, panel.em).map((i) => ({ key: i.key, value: i.value }));
  return (
    <div className={`wk wk-${p.preset}`} data-testid={`wk-${p.preset}`}>
      {p.preset === 'tilt3' && <TriBar {...p} />}
      <div className="wk-grid-area">
        <SurfaceCard {...p} />
        {p.preset === 'focus' ? <div className="wk-stack"><TiltCard {...p} /><FluxCard {...p} levels={levels} /></div> : <><TiltCard {...p} /><FluxCard {...p} levels={levels} /></>}
        {p.preset === 'five' && <><LiqCard {...p} /><RndCard {...p} /></>}
        {p.preset !== 'five' && <DiagColumn {...p} />}
      </div>
      {p.preset === 'five' && <div className="wk-hg-strip" data-testid="wk-hg-strip"><HgreeksPanel ticker={p.ticker} live={!p.replay?.day} /></div>}
      <PlayBar live={p.live} day={p.day} cursor={p.cursor} setCursor={p.setCursor} />
    </div>
  );
};
