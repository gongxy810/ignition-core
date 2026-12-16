import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { ApiBar } from '../chart/types';
import { api } from '../services/api';
import { liveSocket } from '../services/ws';
import { DASH, fmtPrice, levelItems } from '../panel/format';
import type { LevelsResp } from '../panel/types';
import { withTimeout } from '../panel/workbench';
import {
  CLOSE_MIN, COLORS, FULL, OPEN_MIN, WINDOWS, clampRange, extent, findGaps, fmtVal, gaugeNote, gaugeScale, hhmm, indexAt, linePath, mergePoint, minuteAt, minuteOf,
  niceTicks, rolling, rthBars, timeTicks, upsertBar, xOf, yOf, zoom,
  type FlowPanelResp, type FlowPointMsg, type FlowSeries, type Gauge, type Range, type SeriesKey, type Unit, type Win,
} from './model';

/**
 * 规格 2.3 §4 三层垂直同步面板：1 分钟 K 线与墙体线 / HIRO（含量程表） / Market Tide。
 * 三层共用一个时间区间与光标；滚轮缩放、拖动平移、双击复位。快照取 /api/flow/panel，实时采样点每秒一次（WS flowpanel:{T}）。
 */
const POLL_MS = 60_000;
const RETRY_MS = 3_000;
const RETRY_MAX_MS = 30_000;
export const FLOW_TIMEOUT_MS = 12_000; // 后端毫秒级；留足余量，避免 3 s 误判后重试风暴
const PAD_R = 66;
const AXIS_H = 18;
const OUT = '当前时间范围内没有数据';

function useSize(): [React.RefObject<HTMLDivElement>, number, number] {
  const ref = useRef<HTMLDivElement>(null);
  const [s, setS] = useState<[number, number]>([900, 600]);
  useEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver === 'undefined') return undefined;
    const ro = new ResizeObserver(() => setS([Math.max(200, el.clientWidth), Math.max(200, el.clientHeight)]));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, s[0], s[1]];
}

interface PaneProps { id: string; w: number; h: number; r: Range; cross: number | null; e: [number, number] | null; fmt: (v: number) => string; head: React.ReactNode; empty?: string | null; children?: React.ReactNode }
/** 一层子面板：自己的 Y 轴，共用 X 轴。 */
const Pane: React.FC<PaneProps> = ({ id, w, h, r, cross, e, fmt, head, empty, children }) => (
  <div className="fl-pane" style={{ height: h }} data-testid={`pane-${id}`} data-from={Math.round(r.a)} data-to={Math.round(r.b)}>
    <svg width={w + PAD_R} height={h}>
      <defs><clipPath id={`fl-${id}`}><rect x="0" y="0" width={w} height={h} /></clipPath>
        <pattern id="flow-gap-hatch" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
          <rect width="8" height="8" fill="rgba(148,163,184,0.07)" /><line x1="0" y1="0" x2="0" y2="8" stroke="rgba(148,163,184,0.25)" strokeWidth="2" />
        </pattern></defs>
      {timeTicks(r).map((m) => <line key={m} className="grid" x1={xOf(m, r, w)} x2={xOf(m, r, w)} y1={0} y2={h} />)}
      {e && niceTicks(e).map((v) => (
        <g key={v}><line className={v === 0 ? 'zero' : 'grid'} x1={0} x2={w} y1={yOf(v, e, h)} y2={yOf(v, e, h)} />
          <text x={w + 6} y={yOf(v, e, h) + 3}>{fmt(v)}</text></g>))}
      <g clipPath={`url(#fl-${id})`}>{children}</g>
      {cross !== null && <line className="cross" data-testid="cross" x1={xOf(cross, r, w)} x2={xOf(cross, r, w)} y1={0} y2={h} />}
    </svg>
    <div className="fl-head">{head}</div>
    {empty && <div className="pnl-empty fl-empty">{empty}</div>}
  </div>
);

export const SignalGauge: React.FC<{ g: Gauge | null; unit: Unit; h: number }> = ({ g, unit, h }) => {
  const H = Math.max(40, h - 84);
  const f = g ? gaugeScale(g) : null;
  const y = (v: number) => 8 + (1 - (f ? f(v) : 0.5)) * (H - 16);
  const cur = g?.current ?? null;
  return (
    <div className="fl-gauge" data-testid="gauge" title={g ? `当日值在最近历史区间中的位置\n30 日百分位 ${g.pct_30d ?? DASH}${g.pct_30d === null ? '' : '%'} · 5 日百分位 ${g.pct_5d ?? DASH}${g.pct_5d === null ? '' : '%'}` : undefined}>
      <b>HIRO 量程</b>
      <svg width="72" height={H}>
        {g && <rect className="g30" data-testid="g30" x="28" width="16" rx="8" y={8} height={H - 16} opacity={g.range_30d ? 1 : 0.35} />}
        {f && g?.range_30d && <rect className="g30-range" x="28" width="16" rx="8" y={y(g.range_30d[1])} height={Math.max(2, y(g.range_30d[0]) - y(g.range_30d[1]))} />}
        {f && g?.range_5d && <rect data-testid="g5" x="31" width="10" rx="5" y={y(g.range_5d[1])} height={Math.max(2, y(g.range_5d[0]) - y(g.range_5d[1]))} fill="url(#fl-g5)" />}
        {cur !== null && <circle data-testid="g-ring" cx="36" cy={y(cur)} r="7" fill="none" stroke={COLORS.total} strokeWidth="3" />}
        <defs><linearGradient id="fl-g5" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stopColor="#81C995" /><stop offset="0.5" stopColor="#FCC934" /><stop offset="1" stopColor="#D93025" /></linearGradient></defs>
      </svg>
      <span className="mono">{fmtVal(cur, unit)}</span>
      <span className="dim">{g ? (g.pct_30d !== null ? `${g.pct_30d}% · ${gaugeNote(g)}` : gaugeNote(g)) : DASH}</span>
      {g?.beyond && <span className="tone-warn">超出历史区间</span>}
    </div>
  );
};

const Candles: React.FC<{ bars: ApiBar[]; r: Range; w: number; h: number; e: [number, number] }> = ({ bars, r, w, h, e }) => {
  const bw = Math.max(1, (w / (r.b - r.a)) * 0.7);
  const wick = { up: '', down: '' }; const body = { up: '', down: '' };
  for (const b of bars) {
    const m = minuteOf(b.time);
    if (m < r.a - 1 || m > r.b + 1) continue;
    const k = b.close >= b.open ? 'up' : 'down'; const x = xOf(m, r, w);
    const t = yOf(Math.max(b.open, b.close), e, h); const l = Math.max(t + 1, yOf(Math.min(b.open, b.close), e, h));
    wick[k] += `M${x.toFixed(1)},${yOf(b.high, e, h).toFixed(1)}V${yOf(b.low, e, h).toFixed(1)}`;
    body[k] += `M${(x - bw / 2).toFixed(1)},${t.toFixed(1)}h${bw.toFixed(1)}V${l.toFixed(1)}h${(-bw).toFixed(1)}Z`;
  }
  return <g data-testid="candles">{(['up', 'down'] as const).map((k) => <g key={k} className={`cd-${k}`}><path d={wick[k]} fill="none" /><path d={body[k]} /></g>)}</g>;
};

export const FlowView: React.FC<{ ticker: string; tickers: string[]; levels: LevelsResp | null }> = ({ ticker, tickers, levels }) => {
  const [scope, setScope] = useState<'ticker' | 'SP500' | 'ALL'>('ticker');
  const [unit, setUnit] = useState<Unit>('usd');
  const [win, setWin] = useState<Win>(0);
  const [otm, setOtm] = useState(false);
  const [resp, setResp] = useState<FlowPanelResp | null>(null);
  const [ser, setSer] = useState<FlowSeries | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [bars, setBars] = useState<ApiBar[]>([]);
  const [range, setRange] = useState<Range>(FULL);
  const [cross, setCross] = useState<number | null>(null);
  const [box, W, H] = useSize();
  const key = scope === 'ticker' ? ticker : scope;
  const pxTicker = scope === 'ticker' ? ticker : tickers.includes('SPX') ? 'SPX' : ticker; // 篮子：价格参考 SPX
  const day = resp?.day ?? null;

  useEffect(() => {
    let dead = false; let retry = 0; let cur: string | null = null; let gen = 0;
    let inflight = false; let fails = 0;
    let late: FlowPointMsg[] = [];
    setResp(null); setSer(null); setErr(null);
    const load = () => {
      if (inflight) return; // 在途去重：不叠加请求
      inflight = true;
      const g = ++gen;
      late = [];
      const again = () => { window.clearTimeout(retry); retry = window.setTimeout(load, Math.min(RETRY_MAX_MS, RETRY_MS * 2 ** Math.min(Math.max(fails - 1, 0), 4))); };
      void withTimeout(api.flowPanel(key, { otm_only: String(otm) }), FLOW_TIMEOUT_MS).then((v) => {
        inflight = false;
        if (dead || g !== gen) return;
        fails = 0;
        cur = v.day;
        setResp(v); setErr(null);
        setSer(v.series ? late.reduce((s, p) => mergePoint(s, p, otm), v.series) : null);
        if (v.status !== 'ok') again();
      }, (e: unknown) => {
        inflight = false;
        if (dead || g !== gen) return;
        fails += 1; // 保留上次成功的数据（resp / ser 不清空），仅提示
        setErr(e instanceof Error && e.message === 'timeout' ? `请求超时（>${FLOW_TIMEOUT_MS / 1000} s），自动重试中` : '接口错误，自动重试中');
        again();
      });
    };
    load();
    const off = liveSocket.subscribe([`flowpanel:${key}`]);
    const offItem = liveSocket.onItem((it) => {
      if (it.type !== 'flowpanel' || it.ticker !== key) return;
      const p = it.point as FlowPointMsg;
      if (it.day !== cur) { if (cur !== null && String(it.day) > cur) load(); return; } // 换日：重取
      late.push(p);
      setSer((s) => (s ? mergePoint(s, p, otm) : s));
    });
    const poll = window.setInterval(load, POLL_MS);
    return () => { dead = true; off(); offItem(); window.clearInterval(poll); window.clearTimeout(retry); };
  }, [key, otm]);

  useEffect(() => { setRange(FULL); }, [day]); // 换日（含回放 → 实盘）复位缩放

  useEffect(() => {
    let dead = false;
    setBars([]);
    if (!day) return undefined;
    api.klines(pxTicker, day).then((k) => { if (!dead) setBars(rthBars(k.bars)); }, () => undefined);
    const off = liveSocket.subscribe([`bar:${pxTicker}`]);
    const offItem = liveSocket.onItem((it) => {
      if (it.type !== 'bar' || it.ticker !== pxTicker) return;
      const b = (it as { bar: ApiBar }).bar;
      if (new Date(b.time * 1000).toISOString().slice(0, 10) !== day || !rthBars([b]).length) return;
      setBars((x) => upsertBar(x, b));
    });
    return () => { dead = true; off(); offItem(); };
  }, [pxTicker, day]);

  const view = useMemo(() => {
    if (!ser) return null;
    const c = (k: SeriesKey) => rolling(ser.time, ser[k], win);
    return { time: ser.time, total: c(`total_${unit}`), call: c(`call_${unit}`), put: c(`put_${unit}`), dte0: c(`dte0_${unit}`), ncp: c('ncp'), npp: c('npp'), net: c('net'), dw: c('dw') };
  }, [ser, win, unit]);
  const sharesOk = !ser || ser.total_sh !== null;

  const w = Math.max(100, W - PAD_R - 92);
  const hs = [0.4, 0.32, 0.28].map((k) => Math.max(60, Math.floor((H - AXIS_H) * k)));
  const i = view ? indexAt(view.time, cross) : -1;
  const at = (c: Array<number | null> | null | undefined) => (i >= 0 ? c?.[i] ?? null : null);
  const eH = view ? extent([view.total, view.call, view.put], view.time, range) : null;
  const eT = view ? extent([view.ncp, view.npp], view.time, range) : null;
  const eP = extent([bars.map((b) => b.high), bars.map((b) => b.low)], bars.map((b) => b.time), range, false);
  const walls = scope === 'ticker' ? levelItems(levels, null).filter((l) => ['CW', 'PW', 'FLIP'].includes(l.key) && l.value !== null) : [];
  const bar = bars[indexAt(bars.map((b) => b.time), cross)];

  const drag = useRef<{ x: number; r: Range } | null>(null);
  const left = (e: { clientX: number; currentTarget: Element }) => e.clientX - e.currentTarget.getBoundingClientRect().left;
  const onMove = (e: React.PointerEvent) => {
    const x = left(e);
    if (drag.current) { const d = ((drag.current.x - x) / w) * (drag.current.r.b - drag.current.r.a); setRange(clampRange({ a: drag.current.r.a + d, b: drag.current.r.b + d })); return; }
    setCross(x >= 0 && x <= w ? Math.max(OPEN_MIN, Math.min(CLOSE_MIN, minuteAt(x, range, w))) : null);
  };
  const onWheel = useCallback((e: WheelEvent) => {
    e.preventDefault();
    const x = e.clientX - (e.currentTarget as Element).getBoundingClientRect().left;
    setRange((r) => zoom(r, r.a + (Math.max(0, Math.min(w, x)) / w) * (r.b - r.a), e.deltaY > 0 ? 1.2 : 1 / 1.2));
  }, [w]);
  useEffect(() => { // React 的 onWheel 是被动监听，无法阻止页面滚动
    const el = box.current;
    el?.addEventListener('wheel', onWheel, { passive: false });
    return () => el?.removeEventListener('wheel', onWheel);
  }, [box, onWheel]);

  const msg = (resp === null ? err : null) ?? (resp === null ? '加载中…' : resp.status !== 'ok' ? resp.detail ?? '无数据源' : null);
  const noShares = resp?.partial ? '分项股数后台补算中' : '跨标的股数不可相加，仅美元口径';
  const gaps = useMemo(() => (view ? findGaps(view.time) : []), [view]);
  const line = (k: string, c: Array<number | null> | null, e: [number, number], h: number, color: string, width = 1.4) =>
    <g key={k}>
      <path data-testid={`line-${k}`} d={linePath(view!.time, c, range, w, e, h)} fill="none" stroke={color} strokeWidth={width} />
      {gaps.length > 0 && <path data-testid={`gapline-${k}`} d={linePath(view!.time, c, range, w, e, h, true)} fill="none" stroke={color} strokeWidth={1} strokeDasharray="2 4" opacity={0.55} />}
    </g>;
  /** 断流带：灰色斜纹底 + 起止时间；与「真实 0 净流」（实线水平）区分 */
  const gapBands = (h: number) => gaps.map((g) => {
    const x1 = xOf(Math.max(g.a, range.a), range, w); const x2 = xOf(Math.min(g.b, range.b), range, w);
    if (x2 <= x1) return null;
    return (
      <g key={`gap-${g.a}`} data-testid="flow-gap" pointerEvents="none">
        <title>{`无成交 / 断流 ${hhmm(g.a)}–${hhmm(g.b)}（${g.b - g.a} 分钟）：该段数据缺失，非净流为 0`}</title>
        <rect x={x1} y={0} width={x2 - x1} height={h} fill="url(#flow-gap-hatch)" />
        {x2 - x1 > 70 && <text x={(x1 + x2) / 2} y={14} textAnchor="middle" fontSize="10" fill="#94A3B8">断流 {hhmm(g.a)}–{hhmm(g.b)}</text>}
      </g>);
  });
  const read = (l: string, v: number | null, u: Unit, color?: string) => <b key={l} style={{ color }}>{l} {fmtVal(v, u)}</b>;

  return (
    <div className="fl" data-testid="flow-view">
      <div className="ab-bar">
        <div className="seg">
          {([['ticker', ticker], ['SP500', 'S&P 500 篮子'], ['ALL', '全部已订阅标的']] as const).map(([k, l]) =>
            <button key={k} type="button" className={`chip sm ${scope === k ? 'is-active' : ''}`} onClick={() => setScope(k)}>{l}</button>)}
        </div>
        <div className="seg">{WINDOWS.map(([k, l]) => <button key={k} type="button" className={`chip sm ${win === k ? 'is-active' : ''}`} onClick={() => setWin(k)}>{l}</button>)}</div>
        <button type="button" className={`chip sm ${otm ? 'is-active' : ''}`} aria-pressed={otm} onClick={() => setOtm(!otm)} title="Market Tide 只统计 |Δ| < 0.50 的合约">OTM Only</button>
        {resp?.replay?.day && <span className="p-replay">回放 {resp.replay.day.slice(5)}</span>}
        {resp?.status === 'ok' && resp.missing.length > 0 && <span className="tone-warn">缺 {resp.missing.slice(0, 4).join('、')}{resp.missing.length > 4 ? ` 等 ${resp.missing.length} 只` : ''}</span>}
        <span className="spacer" />
        <span className="dim ts-note" title="做市商先在内部风险池里跨行权价、跨品种轧差，只对剩余净敞口下单。HIRO 小幅波动多为内部消化的噪音；短窗口斜率明显超出历史水平时才可能构成价格推力。">内部轧差不可见</span>
        {!!resp?.degradations?.length && <span className="dim ts-note" title={resp.degradations.join('\n')}>降级说明</span>}
      </div>
      <div className="fl-body" ref={box} onPointerMove={onMove} onPointerLeave={() => { if (!drag.current) setCross(null); }} onDoubleClick={() => setRange(FULL)}
        onPointerDown={(e) => { if ((e.target as Element).closest('button')) return; drag.current = { x: left(e), r: range }; (e.currentTarget as HTMLElement).setPointerCapture?.(e.pointerId); }}
        onPointerUp={() => { drag.current = null; }}>
        <Pane id="price" w={w} h={hs[0]} r={range} cross={cross} e={eP} fmt={(v) => fmtPrice(v)} empty={day && !bars.length ? '该日没有 1 分钟 K 线' : day && !eP ? OUT : null}
          head={<><b>{pxTicker} 1m</b>{bar && <span className="mono">O {fmtPrice(bar.open)} H {fmtPrice(bar.high)} L {fmtPrice(bar.low)} C {fmtPrice(bar.close)}</span>}
            {walls.map((l) => <span key={l.key} className="mono" style={{ color: l.color }} title={l.hint}>{l.key} {fmtPrice(l.value)}{eP && l.value! > eP[1] ? ' ↑' : eP && l.value! < eP[0] ? ' ↓' : ''}</span>)}</>}>
          {eP && <Candles bars={bars} r={range} w={w} h={hs[0]} e={eP} />}
          {eP && walls.filter((l) => l.value! >= eP[0] && l.value! <= eP[1]).map((l) => <line key={l.key} data-testid={`wall-${l.key}`} x1={0} x2={w} y1={yOf(l.value!, eP, hs[0])} y2={yOf(l.value!, eP, hs[0])} stroke={l.color} strokeDasharray="5 4" />)}
        </Pane>
        <div className="fl-mid">
          <Pane id="hiro" w={w} h={hs[1]} r={range} cross={cross} e={eH} fmt={(v) => fmtVal(v, unit).replace(' 股', '')} empty={msg ?? (eH ? null : unit === 'sh' && !sharesOk ? noShares : OUT)}
            head={<><b>HIRO</b>
              <span className="seg"><button type="button" className={`chip sm ${unit === 'sh' ? 'is-active' : ''}`} disabled={!sharesOk} title={sharesOk ? '对冲股数' : noShares} onClick={() => setUnit('sh')}>Shares</button>
                <button type="button" className={`chip sm ${unit === 'usd' ? 'is-active' : ''}`} onClick={() => setUnit('usd')}>$M</button></span>
              <span className="mono fl-read">{read('Total', at(view?.total), unit, COLORS.total)}{read('Call', at(view?.call), unit, COLORS.call)}{read('Put', at(view?.put), unit, COLORS.put)}
                <span className="dim">0DTE {fmtVal(at(view?.dte0), unit)}</span></span></>}>
            {view && eH && <>{gapBands(hs[1])}{line('call', view.call, eH, hs[1], COLORS.call)}{line('put', view.put, eH, hs[1], COLORS.put)}{line('total', view.total, eH, hs[1], COLORS.total, 2)}</>}
          </Pane>
          <SignalGauge g={resp?.gauge ? (() => { // 量程比较的是日内累计值，与滚动窗口无关
            const g = unit === 'usd' ? resp.gauge.usd : resp.gauge.shares;
            const j = ser ? indexAt(ser.time, null) : -1;
            return { ...g, current: (j >= 0 ? ser?.[`total_${unit}`]?.[j] : null) ?? g.current };
          })() : null} unit={unit} h={hs[1]} />
        </div>
        <Pane id="tide" w={w} h={hs[2]} r={range} cross={cross} e={eT} fmt={(v) => fmtVal(v, 'usd')} empty={msg ?? (eT ? null : OUT)}
          head={<><b>Market Tide</b><span className="mono fl-read">{read('NCP', at(view?.ncp), 'usd', COLORS.ncp)}{read('NPP', at(view?.npp), 'usd', COLORS.npp)}
            <span className="dim">净额 {fmtVal(at(view?.net), 'usd')} · Δ 加权 {fmtVal(at(view?.dw), 'usd')}</span></span></>}>
          {view && eT && <>{gapBands(hs[2])}{line('ncp', view.ncp, eT, hs[2], COLORS.ncp, 1.6)}{line('npp', view.npp, eT, hs[2], COLORS.npp, 1.6)}</>}
        </Pane>
        <svg className="fl-axis" width={w + PAD_R} height={AXIS_H} data-testid="axis">
          {timeTicks(range).map((m) => <text key={m} x={Math.max(14, Math.min(w - 14, xOf(m, range, w)))} y={12} textAnchor="middle">{hhmm(m)}</text>)}
          {cross !== null && <text className="cur" x={Math.max(14, Math.min(w - 14, xOf(cross, range, w)))} y={12} textAnchor="middle">{hhmm(cross)}</text>}
        </svg>
      </div>
    </div>
  );
};
