import { registerNativeIndicator, registerRendererLayer } from '@luxalgo/vela/plugin';
import type { NativeIndicator, NativeIndicatorContext, RendererLayerArgs } from '@luxalgo/vela/plugin';
import { etWallSecToUtcMs } from '../chart/ignitionProvider';
import { tickerOf } from '../chart/marketStore';
import { mergePoint, type FlowPanelResp, type FlowPointMsg, type FlowSeries } from '../flow/model';
import { api } from '../services/api';
import { liveSocket } from '../services/ws';
import { chartVisible, onChartVisible } from '../chart/visibility';
import { canvasLayer } from './ema';
import { alignToBars, computeTideSpread, sanitizeTideOpts, type TideDir, type TideOpts } from './marketTideSpread';
import { flowSpan } from './overlays';
import { timeToLogical } from './logical';

/**
 * 主图 Market Tide 叠加（NCP 绿 / NPP 红，同一 0 轴）+ 红绿线极端张口标记。
 * - 指标实例存在才拉数：start() 打开数据源（/api/flow/panel 快照 + WS flowpanel:{T} 采样点 + 10 s 兜底轮询），stop() 全部释放 → 关闭时零额外开销。
 * - 两条线画在画布层里，按「可见段 + 0 轴」自行归一（= 独立隐藏坐标轴），不进入 K 线价轴 / HIRO 轴的自动缩放。
 * - 与 K 线周期、回放日按时间戳对齐：线用分钟点连续绘制；图例值取每根 K 线收盘前的最新分钟点（见 alignToBars）。
 */
export const TIDE_TYPE = 'ignition_markettide';
export const TIDE_COLORS = { ncp: '#10b981', npp: '#ef4444', net: '#94a3b8' } as const;
export const TIDE_BAND = { bull: 'rgba(16, 185, 129, 0.08)', bear: 'rgba(239, 68, 68, 0.08)' } as const;
const MONO = '"JetBrains Mono", "Fira Code", ui-monospace, monospace';

// ---------------- 设置（localStorage + 订阅） ----------------
export const TIDE_KEY = 'ignition-tide-v1';
function loadOpts(): TideOpts {
  try { return sanitizeTideOpts(JSON.parse(localStorage.getItem(TIDE_KEY) ?? '{}') as Partial<TideOpts>); } catch { return sanitizeTideOpts(null); }
}
export const tideOpts: TideOpts = loadOpts();
const subs = new Set<() => void>();
export function setTideOpts(patch: Partial<TideOpts>): TideOpts {
  Object.assign(tideOpts, sanitizeTideOpts({ ...tideOpts, ...patch }));
  try { localStorage.setItem(TIDE_KEY, JSON.stringify(tideOpts)); } catch { /* ignore */ }
  subs.forEach((f) => f());
  return { ...tideOpts };
}
export const onTideChange = (f: () => void): (() => void) => { subs.add(f); return () => { subs.delete(f); }; };

// ---------------- 数据源（只在指标存在时打开） ----------------
export interface TideData { series: FlowSeries; day: string | null }
export interface TideSource { get(): TideData | null; close(): void }
const POLL_MS = 10_000;

export function openTideSource(ticker: string, onChange: () => void): TideSource {
  let dead = false; let inflight = false; let cur: string | null = null;
  let data: TideData | null = null;
  let late: FlowPointMsg[] = [];
  let stale = false;
  const load = () => {
    if (!chartVisible()) { stale = true; return; }   // 主图被切走：不轮询，切回补拉
    if (inflight) return;
    inflight = true; late = [];
    void api.flowPanel(ticker, { otm_only: 'false' }).then((v: FlowPanelResp) => {
      inflight = false;
      if (dead) return;
      cur = v.day;
      data = v.status === 'ok' && v.series ? { series: late.reduce((s, p) => mergePoint(s, p, false), v.series), day: v.day } : null;
      onChange();
    }, () => { inflight = false; });   // 失败保留上次数据，下次轮询重试
  };
  load();
  let off: (() => void) | null = chartVisible() ? liveSocket.subscribe([`flowpanel:${ticker}`]) : null;
  const offVis = onChartVisible((v) => {     // 隐藏期间退订 WS；切回重新订阅并补拉
    if (v) { off ??= liveSocket.subscribe([`flowpanel:${ticker}`]); stale = false; load(); }   // 退订期间漏掉的推送点由整段重拉补齐
    else { off?.(); off = null; }
  });
  const offItem = liveSocket.onItem((it) => {
    if (!chartVisible() || it.type !== 'flowpanel' || it.ticker !== ticker) return;
    if (it.day !== cur || !data) { if (cur === null || String(it.day) >= cur) load(); return; }
    const p = it.point as FlowPointMsg;
    if (inflight) late.push(p);
    if (data) { data = { ...data, series: mergePoint(data.series, p, false) }; onChange(); }
  });
  const offStatus = liveSocket.onStatus(status => { if (status === 'open') load(); });
  const poll = window.setInterval(load, POLL_MS);
  return { get: () => data, close() { dead = true; off?.(); offVis(); offItem(); offStatus(); window.clearInterval(poll); } };
}

// ---------------- 载荷与绘制 ----------------
interface TideMarkP { t: number; dir: TideDir; text: string }
interface TidePayload {
  ncp: Array<[number, number]>; npp: Array<[number, number]>;
  runs: Array<{ from: number; to: number; dir: TideDir }>; marks: TideMarkP[]; bands: boolean;
}

const toMs = (wallSecEnd: number) => etWallSecToUtcMs(wallSecEnd - 60);  // 分钟末标注 → 该分钟开盘时刻（同 HIRO 线）

export function buildTidePayload(data: TideData, ticker: string, o: TideOpts): { payload: TidePayload; times: number[]; ncp: Array<number | null>; npp: Array<number | null> } {
  const s = data.series;
  const r = computeTideSpread(s.time, s.ncp, s.npp, ticker, o);
  const times = s.time.map(toMs);
  const ncp = (s.ncp ?? []) as Array<number | null>;
  const npp = (s.npp ?? []) as Array<number | null>;
  const pair = (v: Array<number | null>) => v.flatMap((y, i) => (typeof y === 'number' ? [[times[i], y] as [number, number]] : []));
  return {
    times, ncp, npp,
    payload: {
      ncp: pair(ncp), npp: pair(npp), bands: o.bands,
      runs: r.runs.map((x) => ({ from: toMs(x.from), to: etWallSecToUtcMs(x.to), dir: x.dir })),
      marks: r.marks.map((m) => ({ t: toMs(m.t), dir: m.dir, text: m.text })),
    },
  };
}

function renderTide(g: CanvasRenderingContext2D, a: RendererLayerArgs, d: TidePayload | undefined) {
  const bars = a.bars;
  if (!d || bars.length < 2 || d.ncp.length < 2) return;
  const times = bars.map((b) => b.time);
  const tfMs = times[times.length - 1] - times[times.length - 2] || 60_000;
  const w = a.coords.width;
  const top = a.bounds.top + a.bounds.height * 0.12;
  const h = a.bounds.height * 0.76;
  const X = (t: number) => a.coords.logicalToX(timeToLogical(times, t, tfMs));
  const inView = (x: number) => Number.isFinite(x) && x >= -2 && x <= w + 2;
  // 两条线共享同一归一区间（含 0 轴）
  let lo = Infinity; let hi = -Infinity; let dlo = 0; let dhi = 0; let t0 = Infinity;
  for (const line of [d.ncp, d.npp]) {
    for (const [t, v] of line) {
      if (inView(X(t))) { lo = Math.min(lo, v); hi = Math.max(hi, v); }
      dlo = Math.min(dlo, v); dhi = Math.max(dhi, v); t0 = Math.min(t0, t);
    }
  }
  if (!(hi >= lo)) return;
  [lo, hi] = flowSpan([lo, hi], [dlo, dhi], inView(X(t0)));
  const rng = hi - lo || 1;
  const Y = (v: number) => top + h - ((v - lo) / rng) * h;
  g.save();
  g.beginPath(); g.rect(0, a.bounds.top, w, a.bounds.height); g.clip();
  // 1) 极值区间背景竖带（低透明度，画在最底）
  if (d.bands) {
    for (const r of d.runs) {
      const x1 = X(r.from); const x2 = Math.max(X(r.to), x1 + 2);
      if (!Number.isFinite(x1) || !Number.isFinite(x2) || x2 < 0 || x1 > w) continue;
      g.fillStyle = TIDE_BAND[r.dir];
      g.fillRect(x1, a.bounds.top, x2 - x1, a.bounds.height);
    }
  }
  // 2) 共用 0 轴参考虚线
  if (lo <= 0 && hi >= 0) {
    const y0 = Math.round(Y(0)) + 0.5;
    g.strokeStyle = 'rgba(148, 163, 184, 0.35)'; g.lineWidth = 1; g.setLineDash([2, 4]);
    g.beginPath(); g.moveTo(0, y0); g.lineTo(w, y0); g.stroke();
    g.setLineDash([]);
    g.font = `600 9.5px ${MONO}`; g.textBaseline = 'middle';
    g.fillStyle = 'rgba(148, 163, 184, 0.7)'; g.fillText('TIDE 0', 4, y0 + 8);
  }
  // 3) NCP 绿 / NPP 红（1.5 px 实线）
  const stroke = (pts: Array<[number, number]>, color: string) => {
    g.strokeStyle = color; g.lineWidth = 1.5; g.setLineDash([]);
    g.beginPath();
    let started = false;
    for (const [t, v] of pts) {
      const x = X(t);
      if (!inView(x)) continue;
      if (started) g.lineTo(x, Y(v)); else { g.moveTo(x, Y(v)); started = true; }
    }
    g.stroke();
  };
  stroke(d.ncp, TIDE_COLORS.ncp);
  stroke(d.npp, TIDE_COLORS.npp);
  // 4) 关键点位标记（样式同主图信号徽章：深底圆角 + 彩色描边；看多在 K 线下方、看空在上方）
  g.font = `600 9.5px ${MONO}`; g.textBaseline = 'middle';
  const used: Array<{ x: number; y: number; w: number }> = [];
  for (const m of d.marks) {
    const li = timeToLogical(times, m.t, tfMs);
    if (!Number.isFinite(li)) continue;
    const b = bars[Math.max(0, Math.min(bars.length - 1, Math.round(li)))];
    if (!Number.isFinite(b.high) || !Number.isFinite(b.low)) continue;
    const x = a.coords.logicalToX(li);
    if (x < -40 || x > w + 40) continue;
    const bear = m.dir === 'bear';
    const tw = Math.ceil(g.measureText(m.text).width) + 8; const bh = 14;
    let y = bear ? a.coords.priceToY(b.high, a.scale, a.bounds) - 8 - bh : a.coords.priceToY(b.low, a.scale, a.bounds) + 8;
    while (used.some((u) => Math.abs(u.x - x) < (u.w + tw) / 2 && Math.abs(u.y - y) < bh)) y += bear ? -(bh + 2) : bh + 2;
    used.push({ x, y, w: tw });
    const c = bear ? TIDE_COLORS.npp : TIDE_COLORS.ncp;
    g.fillStyle = 'rgba(16,21,32,0.88)'; g.strokeStyle = `${c}B3`; g.lineWidth = 1;
    g.beginPath(); g.roundRect(Math.round(x - tw / 2) + 0.5, Math.round(y) + 0.5, tw, bh, 3); g.fill(); g.stroke();
    g.fillStyle = c; g.fillText(m.text, Math.round(x - tw / 2) + 4, y + bh / 2 + 0.5);
  }
  g.restore();
}

// ---------------- 原生指标 ----------------
const LEGEND: Array<{ key: 'ncp' | 'npp' | 'net'; title: string }> = [
  { key: 'ncp', title: 'NCP' }, { key: 'npp', title: 'NPP' }, { key: 'net', title: '净额' },
];

function createTide(): NativeIndicator {
  let ctx: NativeIndicatorContext | null = null;
  let running = false; let raf = 0;
  let src: TideSource | null = null; let srcTk = '';
  let offOpts: (() => void) | null = null;
  const compute = () => {
    if (!ctx || !running || !chartVisible()) return;
    const tk = tickerOf(ctx.symbol);
    if (tk !== srcTk || !src) { src?.close(); srcTk = tk; src = openTideSource(tk, schedule); }
    const data = src.get();
    if (!data || data.series.time.length < 2) {
      ctx.pushData(undefined);
      ctx.emit({ title: 'Market Tide · 等待数据', series: [] });
      return;
    }
    const { payload, times, ncp, npp } = buildTidePayload(data, tk, tideOpts);
    ctx.pushData(payload);
    const bars = ctx.bars();
    const bt = bars.map((b) => b.time);
    const tf = bt.length > 1 ? bt[bt.length - 1] - bt[bt.length - 2] : 60_000;
    const vals = {
      ncp: alignToBars(times, ncp, bt, tf),
      npp: alignToBars(times, npp, bt, tf),
      net: [] as Array<number | null>,
    };
    vals.net = vals.ncp.map((v, i) => (typeof v === 'number' && typeof vals.npp[i] === 'number' ? v - (vals.npp[i] as number) : null));
    ctx.emit({
      title: 'Market Tide · NCP(绿) / NPP(红) / 净额',
      series: LEGEND.map((l, i) => ({
        id: `tide${i}`, title: l.title, paneId: '', kind: 'line' as const,
        display: { pane: false, priceScale: false, legend: true, dataWindow: false },
        style: { color: TIDE_COLORS[l.key], width: 1.5, lineStyle: 'solid' as const },
        points: bars.map((b, j) => ({ time: b.time, value: vals[l.key][j] })),
      })),
    });
  };
  let dirty = false;
  function schedule() {
    if (!chartVisible()) { dirty = true; return; }
    if (!raf) raf = requestAnimationFrame(() => { raf = 0; compute(); });
  }
  const offVisT = onChartVisible((v) => { if (v && dirty) { dirty = false; schedule(); } });
  const teardown = () => {
    running = false; ctx?.pushData(undefined);
    src?.close(); src = null; srcTk = '';
    offOpts?.(); offOpts = null;
    if (raf) { cancelAnimationFrame(raf); raf = 0; }
  };
  return {
    start(c) { ctx = c; running = true; offOpts = onTideChange(schedule); compute(); },
    onBars: schedule,
    onViewport: () => {},
    setInputs: () => compute(),
    suspend() { running = false; ctx?.pushData(undefined); src?.close(); src = null; srcTk = ''; },
    resume() { running = true; compute(); },
    stop() { teardown(); offVisT(); ctx = null; },
  };
}

let registered = false;
export function registerTideIndicator(): void {
  if (registered) return;
  registered = true;
  registerRendererLayer({ id: TIDE_TYPE, placement: 'above-data', create: canvasLayer((g, a) => renderTide(g, a, a.data as TidePayload | undefined)) });
  registerNativeIndicator({
    type: TIDE_TYPE, title: 'Market Tide（Ignition）', shortTitle: 'Tide', paneHint: 'price', overlay: true,
    inputsSchema: () => [], defaultInputs: () => ({}), create: createTide,
  });
}
