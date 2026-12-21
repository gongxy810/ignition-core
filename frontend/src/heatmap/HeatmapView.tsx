import React, { useEffect, useMemo, useRef, useState } from 'react';
import { api } from '../services/api';
import { fmtUsdK, useLiveKick } from '../panel/workbench';
import { fmtPrice } from '../panel/format';
import { useTickerSeries } from '../chart/useTickerSeries';
import type { FlowResp } from '../panel/types';
import { AXIS_H, GUTTER, drawHiro, drawOverlay, drawStrikes, prep, railWidth, strikesWidth } from './draw';
import { createHeatRenderer, type HeatRenderer } from './glHeat';
import {
  LENSES, N_MIN, SRC_LABEL, STATUS_TEXT, cellAt, decode, heatQuery, hhmm, hiroPoints, loadHeatOpts, mergeDelta, minuteAt, priceAt, priceRange,
  saveHeatOpts, autoPriceRange, type Candle, type Box, type HeatFrame, type HeatOpts, type PressureResp,
} from './model';

/**
 * 规格 1.3 时空热力图页：左 20% 行权价柱 ｜ 右 80% 热力图 + 蜡烛（同一价格轴），正下方独立的 HIRO 紫线（共享时间轴）。
 * 热力场来自 /api/pressure-map（WS 通知拉增量，60 s 兜底）；实时蜡烛复用主图 marketData，回放使用历史切片。
 */
const HIRO_H = 110;

/** 推送为主、轮询兜底（60 s）；WS kick 后优先拉增量（since=<version>，只带当前分钟列），
 *  换标的 / 换参数 / version 断档 / 增量校验失败时退回整图。切换参数时保留上一帧直到新帧到达（仅限同一标的）。 */
function usePressure(ticker: string, o: HeatOpts, at: string | null): { r: PressureResp | null; err: string | null } {
  const [st, setSt] = useState<{ t: string; r: PressureResp | null; err: string | null }>({ t: ticker, r: null, err: null });
  const kick = useLiveKick(`pressure:${ticker}`, 300);
  const query = JSON.stringify(heatQuery(o, at));   // 只含影响后端结果的参数；覆盖层开关不触发请求
  const held = useRef<{ key: string; r: PressureResp } | null>(null);   // 最近一份可增量的整图（含已解码帧）
  useEffect(() => {
    const ac = new AbortController();
    let timer = 0;
    const key = `${ticker}|${query}`;
    if (held.current?.key !== key) held.current = null;
    const q = JSON.parse(query) as Record<string, string>;
    const load = (full = false) => {
      const prev = full ? null : held.current?.r ?? null;
      const since: Record<string, string> = prev && !q.at && prev.version !== undefined ? { since: String(prev.version) } : {};
      api.pressureMap(ticker, { ...q, ...since }, ac.signal).then((r) => {
        if (ac.signal.aborted) return;
        let next: PressureResp | null = r;
        if (r.delta) {
          next = prev ? mergeDelta(prev, r) : null;
          if (!next) { load(true); return; }                 // 增量对不上 → 整图
        } else if (r.status === 'ok' || r.status === 'no_0dte') {
          const f = decode(r);
          if (f) r._f = f;
        }
        held.current = next.status === 'ok' && next._f && next.version !== undefined && !q.at ? { key, r: next } : null;
        setSt({ t: ticker, r: next, err: null });
        timer = window.setTimeout(() => load(), next.status === 'ok' ? 60_000 : next.status === 'computing' ? 700 : 3000);
      }, (e: unknown) => {
        if (ac.signal.aborted) return;
        setSt((s) => ({ t: ticker, r: s.t === ticker ? s.r : null, err: e instanceof Error ? e.message : String(e) }));
        timer = window.setTimeout(() => load(), 5000);
      });
    };
    load();
    return () => { ac.abort(); window.clearTimeout(timer); };
  }, [ticker, query, kick]);
  return st.t === ticker ? { r: st.r, err: st.err } : { r: null, err: null };
}

function useSize<T extends HTMLElement>(): [React.RefObject<T>, { w: number; h: number }] {
  const ref = useRef<T>(null);
  const [s, set] = useState({ w: 0, h: 0 });
  useEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    const f = () => set({ w: el.clientWidth, h: el.clientHeight });
    f();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const ro = new ResizeObserver(f);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, s];
}

type Item<T> = readonly [T, string, string?];
function Seg<T extends string | number>({ items, v, on, name, disabled }: { items: ReadonlyArray<Item<T>>; v: T; on: (v: T) => void; name: string; disabled?: boolean }) {
  return (
    <div className="seg" role="group" data-testid={`hm-${name}`}>
      {items.map(([k, l, tip]) => <button key={String(k)} type="button" title={tip} disabled={disabled} aria-pressed={k === v}
        className={`chip sm ${k === v ? 'is-active' : ''}`} onClick={() => on(k)}>{l}</button>)}
    </div>);
}
const SCOPES: ReadonlyArray<Item<HeatOpts['scope']>> = [['all', 'All'], ['0dte', '0DTE Only']];
const MODES: ReadonlyArray<Item<HeatOpts['mode']>> = [
  ['discrete_strike', '离散行权价块', '只计行权价等于该价格的合约；仅 Gamma 透镜有此模式'],
  ['continuous_chain', '全链连续场', '全部合约在该价格重新估值'],
];
const MODELS: ReadonlyArray<Item<HeatOpts['model']>> = [
  ['orderflow', '动态头寸', '按逐笔成交校准的做市商头寸'], ['naive', 'Naive', 'Call 正、Put 负的持仓量口径'],
];
const GRAINS: ReadonlyArray<Item<HeatOpts['granularity']>> = [[1, '1 分钟'], [10, '10 分钟']];
const PALETTES: ReadonlyArray<Item<HeatOpts['palette']>> = [['trace', 'TRACE', '深紫 / 黑曜石 / 绯红渐变，非线性对比度压暗中低强度'], ['classic', '经典', '原红 / 黑 / 蓝 / 青色板']];
const CANDLES: ReadonlyArray<Item<HeatOpts['candle']>> = [[1, '1m K'], [5, '5m K'], [0, '隐藏 K 线']];
const BAR_CAP = { gamma: 'GEX / 1%', delta_pressure: 'DEX', charm: 'CHEX / 10 分钟' } as const;

export const HeatmapView: React.FC<{ ticker: string; flow: FlowResp | null }> = ({ ticker, flow }) => {
  const [o, setO] = useState<HeatOpts>(loadHeatOpts);
  const set = (p: Partial<HeatOpts>) => { const n = { ...o, ...p }; saveHeatOpts(n); setO(n); };
  const [drag, setDrag] = useState<string | null>(null);    // 滑块当前位置（null = 最新）
  const [at, setAt] = useState<string | null>(null);        // 停顿后才请求
  useEffect(() => { setDrag(null); setAt(null); }, [ticker]);
  useEffect(() => { const id = window.setTimeout(() => setAt(drag), 180); return () => window.clearTimeout(id); }, [drag]);

  const { r: resp, err } = usePressure(ticker, o, at);
  // 排队计算期间保留上一帧画面，状态另行提示；其余非 ok 状态清空，不留旧图冒充
  const keep = useRef<{ t: string; r: PressureResp; f: HeatFrame } | null>(null);
  const shown = useMemo(() => {
    const f = resp?._f ?? decode(resp);
    if (resp && f) keep.current = { t: ticker, r: resp, f };
    else if (keep.current?.t !== ticker || (resp && resp.status !== 'computing')) keep.current = null;
    return keep.current;
  }, [resp, ticker]);
  const snapshot = shown?.r ?? null;
  const f = shown?.f ?? null;
  const points = resp?.replay_points ?? snapshot?.replay_points ?? [];
  const [visible, setVisible] = useState(() => !document.hidden);
  useEffect(() => {
    const update = () => setVisible(!document.hidden);
    document.addEventListener('visibilitychange', update);
    return () => document.removeEventListener('visibilitychange', update);
  }, []);
  const live = !!snapshot && !!(snapshot.live || snapshot.stale) && !snapshot.replay && snapshot.at == null && drag === null && at === null;
  const series = useTickerSeries(ticker, visible && live, live, true);
  const version = series?.version ?? -1;
  const r = useMemo(() => {
    if (!snapshot) return null;
    const day = snapshot.day ? Date.parse(snapshot.day + 'T00:00:00Z') / 1000 : NaN;
    if (live && series) {
      const candles: Candle[] = series.bars.filter(b => b.ohlc_valid !== false && b.time >= day + 34200 && b.time < day + 57600)
        .map(b => [b._endChartTs ?? b.time + 60, b.open, b.high, b.low, b.close]);
      if (candles.length) {
        const spot = candles[candles.length - 1][4];
        return { ...snapshot, candles, spot, strikes: snapshot.strikes ? { ...snapshot.strikes, spot } : undefined };
      }
    }
    if (drag !== null || snapshot.replay || snapshot.at != null) {
      const selected = drag ?? snapshot.at;
      const minutes = selected ? Number(selected.slice(0, 2)) * 60 + Number(selected.slice(3, 5)) : 570 + (snapshot.now_idx ?? 0);
      const candles = (snapshot.candles ?? []).filter(c => c[0] <= day + minutes * 60);
      const spot = candles.length ? candles[candles.length - 1][4] : undefined;
      return { ...snapshot, candles, spot, strikes: snapshot.strikes && spot !== undefined ? { ...snapshot.strikes, spot } : undefined };
    }
    return snapshot;
  }, [snapshot, series, version, live, drag]);
  const [manualRange, setManualRange] = useState<[number, number] | null>(null);
  useEffect(() => setManualRange(null), [ticker, snapshot?.day]);
  const autoRange = r && f ? autoPriceRange(r, f) : f ? priceRange(f) : [0, 1];
  const range = useMemo<[number, number]>(() => manualRange ?? [autoRange[0], autoRange[1]],
    [manualRange, autoRange[0], autoRange[1]]);

  const [boxRef, size] = useSize<HTMLDivElement>();
  const leftW = strikesWidth(size.w);
  const rightW = Math.max(0, size.w - leftW);
  const hiroH = o.hiroSub ? HIRO_H : 0;                 // 默认 HIRO 叠加在主图，底部副图隐藏
  const topH = Math.max(0, size.h - hiroH);
  const plotH = Math.max(0, topH - AXIS_H);
  const heat: Box = useMemo(() => ({ x: GUTTER, y: 0, w: Math.max(0, rightW - GUTTER - railWidth(!o.hiroSub)), h: plotH }), [rightW, plotH, o.hiroSub]);
  const axisDrag = useRef<{ y: number; range: [number, number] } | null>(null);
  useEffect(() => {
    const el = boxRef.current;
    if (!el) return;
    const wheel = (e: WheelEvent) => {
      const y = e.clientY - el.getBoundingClientRect().top;
      if (!f || y < 0 || y > heat.h || heat.h <= 0) return;
      e.preventDefault();
      const anchor = priceAt(y, range, heat);
      const delta = e.deltaY * (e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? heat.h : 1);
      const factor = Math.exp(Math.max(-1, Math.min(1, delta * .001)));
      const next: [number, number] = [anchor + (range[0] - anchor) * factor, anchor + (range[1] - anchor) * factor];
      if (next.every(Number.isFinite) && next[1] - next[0] > Math.abs(f.step) * .01) setManualRange(next);
    };
    el.addEventListener('wheel', wheel, { passive: false });
    return () => el.removeEventListener('wheel', wheel);
  }, [boxRef, range, heat, f]);
  const onAxisDown = (e: React.PointerEvent<HTMLDivElement>) => {
    const rect = e.currentTarget.getBoundingClientRect();
    if (e.button !== 0 || e.clientX - rect.left > leftW + GUTTER || e.clientY - rect.top > heat.h || !f) return;
    axisDrag.current = { y: e.clientY, range };
    setTip(null);
    e.currentTarget.setPointerCapture?.(e.pointerId);
    e.preventDefault();
  };
  const onAxisMove = (e: React.PointerEvent<HTMLDivElement>) => {
    const start = axisDrag.current;
    if (!start || heat.h <= 0) return;
    const shift = (e.clientY - start.y) / heat.h * (start.range[1] - start.range[0]);
    setManualRange([start.range[0] + shift, start.range[1] + shift]);
  };
  const strikeCv = useRef<HTMLCanvasElement>(null);
  const glCv = useRef<HTMLCanvasElement>(null);
  const overCv = useRef<HTMLCanvasElement>(null);
  const hiroCv = useRef<HTMLCanvasElement>(null);
  const ren = useRef<HeatRenderer | null>(null);
  const [kind, setKind] = useState<'webgl' | '2d'>('webgl');
  useEffect(() => {
    if (!glCv.current) return undefined;
    const x = createHeatRenderer(glCv.current);
    ren.current = x;
    setKind(x.kind);
    return () => { x.dispose(); ren.current = null; };
  }, []);

  const [prevClose, setPrevClose] = useState<number | null>(null);   // Last Closing：/api/quotes 的前收价
  useEffect(() => {
    let dead = false; let timer = 0;
    setPrevClose(null);
    const go = () => api.quotes().then((qs) => {
      if (dead) return;
      const p = qs.find((q) => q.ticker === ticker)?.prev_close;
      setPrevClose(typeof p === 'number' && p > 0 ? p : null);
      timer = window.setTimeout(go, 300_000);
    }, () => { if (!dead) timer = window.setTimeout(go, 60_000); });
    go();
    return () => { dead = true; window.clearTimeout(timer); };
  }, [ticker]);
  const pts = useMemo(() => hiroPoints(flow?.series, snapshot?.day, snapshot?.replay ? (snapshot.now_idx ?? 0) : N_MIN),
    [flow, snapshot?.day, snapshot?.replay, snapshot?.now_idx]);
  const smooth = r?.mode_applied !== 'discrete_strike';
  useEffect(() => {
    const cv = glCv.current;
    if (!visible || !cv || !ren.current || heat.w <= 0 || heat.h <= 0) return;
    const dpr = window.devicePixelRatio || 1;
    const pw = Math.round(heat.w * dpr); const ph = Math.round(heat.h * dpr);
    if (cv.width !== pw) cv.width = pw;                       // 尺寸不变不重设（重设会清空画布）
    if (cv.height !== ph) cv.height = ph;
    ren.current.draw(f, smooth, N_MIN, o.palette, range);
  }, [f, smooth, heat, o.palette, range, visible]);
  useEffect(() => {
    if (!visible) return;
    const g = prep(overCv.current, rightW, topH);
    const s = prep(strikeCv.current, leftW, topH);
    if (!r || !f) return;
    const rg = range;
    if (g) drawOverlay(g, r, f, rg, heat, o, { pts, prevClose });
    if (s) drawStrikes(s, r, rg, { x: 0, y: 0, w: leftW, h: plotH }, o.palette);
  }, [r, f, o, heat, leftW, rightW, topH, plotH, pts, prevClose, range, visible]);
  useEffect(() => {
    if (!visible) return;
    const g = prep(hiroCv.current, rightW, HIRO_H);
    if (g) drawHiro(g, pts, { x: GUTTER, y: 4, w: heat.w, h: HIRO_H - 8 }, f ? f.now : null, o.palette);
  }, [pts, rightW, heat, f, o.palette, visible]);

  const [tip, setTip] = useState<{ x: number; y: number; lines: string[] } | null>(null);
  const onMove = (e: React.MouseEvent<HTMLDivElement>) => {
    if (axisDrag.current) return;
    const q = e.currentTarget.getBoundingClientRect();
    const x = e.clientX - q.left; const y = e.clientY - q.top;
    const c = f && x >= heat.x && y <= heat.h ? cellAt(f, minuteAt(x, heat), priceAt(y, range, heat)) : null;
    if (!f || !c) { setTip(null); return; }
    setTip({ x, y, lines: [`${hhmm(f.cols[c.c])} ET · ${fmtPrice(f.lo + c.r * f.step)}`,
      Number.isFinite(c.z) ? `${fmtUsdK(c.z, true)} · 强度 ${(c.v * 100).toFixed(0)}%` : '—', SRC_LABEL[c.src] ?? ''] });
  };

  const idx = drag === null ? points.length : Math.max(0, points.indexOf(drag));
  const defs = resp?.definitions ?? {};
  const msg = err && !r ? `读取失败：${err}` : !resp ? '加载中…' : resp.status === 'ok' ? null : STATUS_TEXT[resp.status] ?? '暂无数据';
  const meta = r?.quality && r.baseline ? [
    `${r.day} ${hhmm(r.now_idx ?? 0)} ET`, r.stale && '链数据已停更', resp?.rebuilding && '历史列重建中',
    `色阶基准 ${r.baseline.used ? '20 日' : `当期截面（历史 ${r.baseline.days}/${r.baseline.need} 日）`}`,
    r.quality.rebuilt > 0 && `重建或沿用列 ${r.quality.rebuilt}`, r.quality.missing > 0 && `缺失列 ${r.quality.missing}`,
    kind === '2d' && '无 WebGL，2D 绘制',
  ].filter(Boolean).join(' · ') : '';
  return (
    <div className="hm-page" data-testid="heatmap">
      <div className="hm-bar">
        <Seg name="lens" items={LENSES} v={o.lens} on={(lens) => set({ lens })} />
        <Seg name="scope" items={SCOPES} v={o.scope} on={(scope) => set({ scope })} />
        <Seg name="mode" items={MODES} disabled={o.lens !== 'gamma'} v={o.lens === 'gamma' ? o.mode : 'continuous_chain'} on={(mode) => set({ mode })} />
        <Seg name="model" items={MODELS} v={o.model} on={(model) => set({ model })} />
        <Seg name="granularity" items={GRAINS} v={o.granularity} on={(granularity) => set({ granularity })} />
        <Seg name="candle" items={CANDLES} v={o.candle} on={(candle) => set({ candle })} />
        <Seg name="palette" items={PALETTES} v={o.palette} on={(palette) => set({ palette })} />
        <button type="button" className={`chip sm toggle ${o.cstyle === 'color' ? 'is-active' : ''}`} aria-pressed={o.cstyle === 'color'} disabled={!o.candle}
          title="默认单色 K 线（阳线白色实心、阴线灰色空心）；打开后恢复红绿彩色" data-testid="hm-cstyle"
          onClick={() => set({ cstyle: o.cstyle === 'color' ? 'mono' : 'color' })}>彩色 K 线</button>
        <button type="button" className={`chip sm toggle ${o.hiroSub ? 'is-active' : ''}`} aria-pressed={o.hiroSub} data-testid="hm-hirosub"
          title="默认 HIRO 叠加在主图并带右侧独立纵轴；打开后改回底部独立副图" onClick={() => set({ hiroSub: !o.hiroSub })}>HIRO 副图</button>
        <button type="button" className={`chip sm toggle ${o.contour ? 'is-active' : ''}`} aria-pressed={o.contour} title={defs.contour}
          onClick={() => set({ contour: !o.contour })}>Speed 等高线</button>
        <button type="button" className={`chip sm toggle ${o.vanna ? 'is-active' : ''}`} aria-pressed={o.vanna} title={defs.vanna_marker}
          onClick={() => set({ vanna: !o.vanna })}>Vanna 增减</button>
      </div>
      <div className="hm-bar">
        <label className="hm-replay"><span className="dim">回放</span>
          <input type="range" data-testid="hm-slider" aria-label="10 分钟历史回放" min={0} max={points.length} step={1} value={idx} disabled={!points.length}
            onChange={(e) => { const i = Number(e.target.value); setDrag(i >= points.length ? null : points[i]); }} />
          <b className="mono">{drag ?? (r?.live ? '实时' : '最新')}</b></label>
        <button type="button" className="chip sm" disabled={drag === null} onClick={() => setDrag(null)}>回到最新</button>
        <button type="button" className="chip sm" onClick={() => setManualRange(null)}
          title="滚轮缩放价格轴，拖动左侧价格轴平移，双击图表恢复自动范围">重置视图</button>
        <span className="spacer" />
        <span className="dim mono" data-testid="hm-meta"
          title={[defs.intraday_sigma, defs.sigma_surface, defs.charm_dt, defs.baseline].filter(Boolean).join('\n')}>{meta}</span>
      </div>
      <div className="hm-body" ref={boxRef} onPointerDown={onAxisDown} onPointerMove={onAxisMove}
        onPointerUp={() => { axisDrag.current = null; }} onPointerCancel={() => { axisDrag.current = null; }}
        onLostPointerCapture={() => { axisDrag.current = null; }} onDoubleClick={() => setManualRange(null)}>
        <div className="hm-strikes" style={{ width: leftW, height: topH }} data-testid="hm-strikes">
          <canvas ref={strikeCv} /><span className="hm-cap">{BAR_CAP[o.lens]}</span></div>
        <div className="hm-map" style={{ left: leftW, width: rightW, height: topH }} onMouseMove={onMove} onMouseLeave={() => setTip(null)} data-testid="hm-map">
          <div className="hm-void" style={{ left: GUTTER, width: heat.w, height: plotH }} />
          <canvas ref={glCv} className="hm-gl" data-testid="hm-gl" style={{ left: GUTTER, width: heat.w, height: heat.h }} />
          <canvas ref={overCv} />
          {tip && <div className="hm-tip mono" style={{ left: Math.min(tip.x + 12, Math.max(0, rightW - 210)), top: Math.min(tip.y + 12, Math.max(0, topH - 64)) }}>
            {tip.lines.map((l) => <div key={l}>{l}</div>)}</div>}
          {msg && <div className={`hm-msg ${f ? 'is-corner' : ''}`} style={f ? { right: railWidth(!o.hiroSub) + 10 } : undefined} data-testid="hm-msg">{msg}</div>}
        </div>
        {o.hiroSub && <div className="hm-hiro" style={{ left: leftW, width: rightW, height: HIRO_H }} data-testid="hm-hiro">
          <canvas ref={hiroCv} /><span className="hm-cap">HIRO{pts.length ? ` ${fmtUsdK(pts[pts.length - 1][1], true)}` : ' · 无该日数据'}</span></div>}
      </div>
      <div className="hm-note" data-testid="hm-note">{resp?.limitation ?? ''}</div>
    </div>
  );
};
