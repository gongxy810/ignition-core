import { registerNativeIndicator, registerRendererLayer } from '@luxalgo/vela/plugin';
import type { NativeIndicatorContext, RendererLayerArgs } from '@luxalgo/vela/plugin';
import type { CandleBar } from '../chart/types';
import { barsStore, marketKey } from '../chart/marketStore';
import { isGapBar } from '../chart/barGaps';

/**
 * 主图 EMA 云：5 线 EMA 9 / 13 / 24 / 48 / 200（用户 12/11 指定周期、颜色、线宽）。
 * 原生指标 ignition_ema：数值进图例 / 数据窗口，线、云带（默认 13–48，可切 9–24）和交叉点由同名渲染层画。
 * 输入键用 ln{k}*（v2）：旧工作区里存的 ema1..3（13/48/200）不会串到新线上。
 * 已删除：云带「震荡变灰」（0.15 / 0.04 ATR 阈值，无文档定义，docs-only-cleanup）。
 */

const ET_FMT = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', hourCycle: 'h23', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit' });
/** 现在的美东墙上时间当 UTC 秒（K 线 time 的约定）。未收盘的 K 线不画交叉点。 */
function fakeEtNow(): number {
  const m: Record<string, number> = {};
  for (const p of ET_FMT.formatToParts(new Date())) if (p.type !== 'literal') m[p.type] = Number(p.value);
  return Math.floor(Date.UTC(m.year, m.month - 1, m.day, m.hour % 24, m.minute, m.second) / 1000);
}

type VelaCoords = RendererLayerArgs['coords'];
type Inputs = Record<string, number | string | boolean>;

export const EMA_TYPE = 'ignition_ema';

const SOURCES = ['close', 'open', 'high', 'low', 'hl2', 'hlc3', 'ohlc4', 'vwap'] as const;
export const EMA_DEFAULTS = [
  { period: 9, color: '#FACC15', width: 1.2 },
  { period: 13, color: '#F97316', width: 1.4 },
  { period: 24, color: '#3B82F6', width: 1.4 },
  { period: 48, color: '#A855F7', width: 1.6 },
  { period: 200, color: '#EF4444', width: 1.8 },
] as const;
/** 云带配色：多头（快 > 慢）/ 空头（快 < 慢）。 */
export const CLOUD_FILL = { bull: 'rgba(16, 185, 129, 0.12)', bear: 'rgba(239, 68, 68, 0.14)' } as const;
/** 云带线对（EMA_DEFAULTS 下标）：13–48 默认，9–24 可选。 */
export const CLOUD_PAIRS: Record<string, [number, number]> = { '13-48': [1, 3], '9-24': [0, 2] };

function sourceOf(b: CandleBar, src: string): number | null {
  switch (src) {
    case 'open': return b.open;
    case 'high': return b.high;
    case 'low': return b.low;
    case 'hl2': return (b.high + b.low) / 2;
    case 'hlc3': return (b.high + b.low + b.close) / 3;
    case 'ohlc4': return (b.open + b.high + b.low + b.close) / 4;
    case 'vwap': return b.vwap ?? b.close;
    default: return b.close;
  }
}

/** 出处：标准 EMA（α = 2 / (N + 1)），周期 9 / 13 / 24 / 48 / 200 由用户指定（12/11）。残缺 K 线（ohlc_valid = false）记空、不推进。 */
export function computeEma(bars: CandleBar[], period: number, source = 'close'): Array<number | null> {
  const alpha = 2 / (1 + Math.max(1, Math.round(period)));
  let prev: number | null = null;
  return bars.map((b): number | null => {
    if (b.ohlc_valid === false) return null;
    const v = sourceOf(b, source);
    if (v === null || !Number.isFinite(v)) return prev;
    prev = prev === null ? v : prev + alpha * (v - prev);
    return prev;
  });
}

export interface EmaPayload {
  timesMs: Array<number | null>;
  bars: CandleBar[];
  lines: Array<{ values: Array<number | null>; color: string; width: number; visible: boolean }>;
  cloud: boolean;
  /** 云带线对（lines 下标），默认 [1, 3] = 13 / 48 */
  pair?: [number, number];
  cross: boolean;
}

const timeIndexCache = new WeakMap<EmaPayload, Map<number, number>>();
function timeIndex(p: EmaPayload): Map<number, number> {
  let m = timeIndexCache.get(p);
  if (!m) {
    m = new Map();
    p.timesMs.forEach((t, i) => { if (t !== null) m!.set(t, i); });
    timeIndexCache.set(p, m);
  }
  return m;
}

/** 可见 K 线 → (x, displayBars 下标)。残缺桶 Vela 不画：把缺的下标补回来，线在那里断开。 */
function visiblePoints(velaBars: ReadonlyArray<{ time: number }>, coords: Pick<VelaCoords, 'visibleLogicalRange' | 'logicalToX' | 'width'>, payload: EmaPayload) {
  const idx = timeIndex(payload);
  const vr = coords.visibleLogicalRange();
  const from = Math.max(0, Math.floor(vr.from) - 2);
  const to = Math.min(velaBars.length - 1, Math.ceil(vr.to) + 3);
  const out: Array<{ x: number; i: number }> = [];
  let gap = false;
  for (let k = from; k <= to; k++) {
    const raw = idx.get(velaBars[k].time);
    if (raw === undefined) { if (isGapBar(velaBars[k] as { time: number; close: number })) gap = true; continue; }
    const x = coords.logicalToX(k);
    const prev = out[out.length - 1];
    // K 线缺口（stabilize-1207 §3）：插一个断点（i = -1，没有值），线不跨缺口
    if (prev && gap) out.push({ x: prev.x, i: -1 });
    else if (prev) for (let r = prev.i + 1; r < raw; r++) out.push({ x: prev.x, i: r });
    gap = false;
    out.push({ x, i: raw });
  }
  return out.filter((p) => p.x >= -40 && p.x <= coords.width + 40);
}

export function renderEmaLayer(ctx: CanvasRenderingContext2D, args: Pick<RendererLayerArgs, 'bars' | 'coords' | 'scale' | 'bounds'>, payload: EmaPayload | undefined): void {
  if (!payload) return;
  const { coords, scale, bounds } = args;
  const pts = visiblePoints(args.bars, coords, payload);
  if (pts.length <= 1) return;
  const y = (p: number) => coords.priceToY(p, scale, bounds);
  const [a, b] = payload.pair ?? [0, 1];
  const l1 = payload.lines[a], l2 = payload.lines[b];
  ctx.save();
  ctx.beginPath(); ctx.rect(0, 0, coords.width, bounds.top + bounds.height); ctx.clip();
  const nowSec = fakeEtNow();
  for (let j = 1; j < pts.length; j++) {
    const { i, x } = pts[j];
    const x0 = pts[j - 1].x;
    const f = l1.values[i], f0 = l1.values[i - 1], s = l2.values[i], s0 = l2.values[i - 1];
    if (i < 1 || pts[j - 1].i !== i - 1 || f == null || f0 == null || s == null || s0 == null) continue;
    if (payload.cloud && l1.visible && l2.visible) {
      ctx.fillStyle = f === s ? 'rgba(148, 163, 184, 0.08)' : f > s ? CLOUD_FILL.bull : CLOUD_FILL.bear;
      ctx.beginPath(); ctx.moveTo(x0, y(f0)); ctx.lineTo(x, y(f)); ctx.lineTo(x, y(s)); ctx.lineTo(x0, y(s0)); ctx.closePath(); ctx.fill();
    }
    const bar = payload.bars[i];
    if (!payload.cross || ((bar as { _endChartTs?: number })._endChartTs ?? bar.time + 60) > nowSec) continue;
    const before = f0 - s0, after = f - s;
    if (!((before <= 0 && after > 0) || (before >= 0 && after < 0))) continue;
    const t = before / (before - after);
    ctx.fillStyle = after > 0 ? '#22C55E' : '#F43F5E';
    ctx.beginPath(); ctx.arc(x0 + t * (x - x0), y(f0 + t * (f - f0)), 3, 0, 2 * Math.PI); ctx.fill();
  }
  for (const line of payload.lines) {
    if (!line.visible) continue;
    ctx.strokeStyle = line.color; ctx.lineWidth = line.width; ctx.beginPath();
    let pen = false;
    for (const p of pts) {
      const v = line.values[p.i];
      if (v == null || !Number.isFinite(v)) { pen = false; continue; }
      if (pen) ctx.lineTo(p.x, y(v)); else { ctx.moveTo(p.x, y(v)); pen = true; }
    }
    ctx.stroke();
  }
  ctx.restore();
}

function inputsSchema() {
  const rows = [];
  for (const [n, d] of EMA_DEFAULTS.entries()) {
    const k = n + 1, g = `EMA ${d.period}`;
    rows.push(
      { key: `ln${k}Period`, title: '周期', type: 'int' as const, defval: d.period, min: 1, max: 1000, group: g, inline: `e${k}a` },
      { key: `ln${k}Source`, title: '数据源', type: 'string' as const, defval: 'close', options: [...SOURCES], group: g, inline: `e${k}a` },
      { key: `ln${k}Visible`, title: '显示', type: 'bool' as const, defval: true, group: g, inline: `e${k}b` },
      { key: `ln${k}Color`, title: '颜色', type: 'color' as const, defval: d.color, group: g, inline: `e${k}b` },
      { key: `ln${k}Width`, title: '线宽', type: 'float' as const, defval: d.width, min: 0.5, max: 4, group: g, inline: `e${k}b` },
    );
  }
  rows.push(
    { key: 'showCloud', title: '云带', type: 'bool' as const, defval: true, group: '叠加' },
    { key: 'cloudPair', title: '云带线对', type: 'string' as const, defval: '13-48', options: Object.keys(CLOUD_PAIRS), group: '叠加' },
    { key: 'showCross', title: '云带交叉点', type: 'bool' as const, defval: true, group: '叠加' },
  );
  return rows;
}

const SCHEMA_DEFAULTS: Inputs = {};
/** 输入缺项（旧工作区）一律回落到默认值。 */
function inp(inputs: Inputs, key: string): number | string | boolean {
  if (!Object.keys(SCHEMA_DEFAULTS).length) for (const r of inputsSchema()) SCHEMA_DEFAULTS[r.key] = r.defval;
  return inputs[key] ?? SCHEMA_DEFAULTS[key];
}

/** 计算 5 条 EMA 线（导出给测试）。 */
export function buildEmaLines(bars: CandleBar[], inputs: Inputs = {}) {
  return EMA_DEFAULTS.map((_, n) => {
    const k = n + 1;
    const period = Number(inp(inputs, `ln${k}Period`));
    return {
      period, values: computeEma(bars, period, String(inp(inputs, `ln${k}Source`))),
      color: String(inp(inputs, `ln${k}Color`)), width: Number(inp(inputs, `ln${k}Width`)), visible: inp(inputs, `ln${k}Visible`) !== false,
    };
  });
}

function emaIndicator() {
  let ctx: NativeIndicatorContext | null = null;
  let inputs: Inputs = {};
  let off: (() => void) | null = null;
  let running = false;
  const key = () => (ctx ? marketKey(ctx.symbol, ctx.timeframe, ctx.session) : '');
  const compute = () => {
    if (!ctx || !running) return;
    const m = barsStore.get(key());
    if (!m || !m.displayBars.length) { ctx.pushData(undefined); ctx.emit({}); return; }
    const lines = buildEmaLines(m.displayBars, inputs);
    const pair = CLOUD_PAIRS[String(inp(inputs, 'cloudPair'))] ?? CLOUD_PAIRS['13-48'];
    const payload: EmaPayload = { timesMs: m.timesMs, bars: m.displayBars, lines, pair, cloud: inp(inputs, 'showCloud') !== false, cross: inp(inputs, 'showCross') !== false };
    ctx.pushData(payload);
    const idx = timeIndex(payload);
    const vbars = ctx.bars();
    ctx.emit({
      title: `EMA ${lines.map((l) => l.period).join('/')}`,
      series: lines.map((l, n) => ({
        id: `ema${n + 1}`, title: `EMA ${l.period}`, paneId: '', kind: 'line' as const,
        display: { pane: false, priceScale: false, legend: l.visible, dataWindow: true },
        style: { color: l.color, width: l.width, lineStyle: 'solid' as const },
        points: vbars.map((b) => { const i = idx.get(b.time); return { time: b.time, value: i === undefined ? null : l.values[i] ?? null }; }),
      })),
    });
  };
  const watch = () => { off?.(); off = barsStore.subscribe(key(), compute); };
  return {
    start(c: NativeIndicatorContext, inp: Inputs) { ctx = c; inputs = inp; running = true; watch(); compute(); },
    onBars() { compute(); },
    onViewport() {},
    setInputs(inp: Inputs) { inputs = inp; compute(); },
    suspend() { running = false; ctx?.pushData(undefined); },
    resume() { running = true; compute(); },
    stop() { off?.(); off = null; running = false; ctx?.pushData(undefined); ctx = null; },
  };
}

/** 和 Vela 内置层一样：按 dpr 设变换、清空整个画布，再用 CSS 像素画。 */
export function canvasLayer(draw: (ctx: CanvasRenderingContext2D, args: RendererLayerArgs) => void) {
  return () => {
    let canvas: HTMLCanvasElement | null = null;
    let ctx: CanvasRenderingContext2D | null = null;
    return {
      mount(c: HTMLCanvasElement) { canvas = c; ctx = c.getContext('2d'); },
      render(args: RendererLayerArgs) {
        if (!canvas || !ctx) return;
        const dpr = args.coords.dpr;
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, canvas.width / dpr, canvas.height / dpr);
        draw(ctx, args);
      },
      destroy() { canvas = null; ctx = null; },
    };
  };
}

let registered = false;
/** 建图之前调用一次（插件约定：先注册，再建图）。 */
export function registerEmaIndicator(): void {
  if (registered) return;
  registered = true;
  registerRendererLayer({ id: EMA_TYPE, placement: 'above-data', create: canvasLayer((ctx, a) => renderEmaLayer(ctx, a, a.data as EmaPayload | undefined)) });
  const schema = inputsSchema();
  registerNativeIndicator({
    type: EMA_TYPE,
    title: 'EMA 云 9/13/24/48/200（Ignition）',
    shortTitle: 'EMA 9/13/24/48/200',
    paneHint: 'price',
    overlay: true,
    inputsSchema: () => schema,
    defaultInputs: () => Object.fromEntries(schema.map((r) => [r.key, r.defval])),
    create: emaIndicator,
  });
}
