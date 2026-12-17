import { registerNativeIndicator, registerRendererLayer } from '@luxalgo/vela/plugin';
import type { InputSchema, NativeIndicatorContext, RendererLayerArgs } from '@luxalgo/vela/plugin';
import type { CandleBar } from '../chart/types';
import { barsStore, marketKey, normVelaTf, tickerOf } from '../chart/marketStore';
import { marketData } from '../chart/marketData';
import { etWallSecToUtcMs } from '../chart/ignitionProvider';
import { timeToLogical } from './logical';

/**
 * Key Levels & Zones（Pine Script v6 → 原生 TypeScript 指标 + Vela 图层）。
 *
 * 9 条关键价位（美东 America/New_York；1 分钟 K 线为数据源）：
 *   PDH / PDL / PDC  前一交易日 RTH（09:30–16:00）最高 / 最低 / 收盘
 *   PMH / PML        当日盘前（04:00–09:30，240 ≤ minuteET < 570）最高 / 最低
 *   ORH / ORL        09:30 起前 orbMinutes 分钟的最高 / 最低，窗口走完（orbReady）后才生效
 *   HOD / LOD        当日 RTH 实时极值，创新高 / 新低时跟着移动
 * 每条价位画一条线 + 一个 Zone：width = max(mintick, ATR(14) × zoneATR)，区间 [price − width, price + width]。
 * 多空角色 side：收盘 > price + width → 1（Support）；收盘 < price − width → −1（Resistance）；否则 0（Unresolved）；
 * HOD 初始（0 时）默认 −1，LOD 默认 1。区间不透明度 = (100 − 透明度)/100，默认 Pine 透明度 89 → 11%。
 * 标签按价格从高到低排，相邻价位间距 ≤ width × 0.8 的合并成一条（名字并列）。
 *
 * 注：未收到 Pine 原文，起止与排版取自任务规格：线与 Zone 从价位「成立」的时刻起（PDx、PMx = 当日第一根，ORx = ORB 窗口结束，
 * HOD/LOD = 09:30）一直画到最后一根 K 线之后 levelExtension 根。
 */

export const KEYLEVELS_TYPE = 'ignition_key_levels';

export type LineStyleName = 'Solid' | 'Dashed' | 'Dotted';
export type LevelId = 'pdh' | 'pdl' | 'pdc' | 'pmh' | 'pml' | 'orh' | 'orl' | 'hod' | 'lod';
export interface LevelDef { id: LevelId; name: string; short: string; on: boolean; color: string; style: LineStyleName }
export const LEVEL_DEFS: readonly LevelDef[] = [
  { id: 'pdh', name: 'Prior Day High', short: 'PDH', on: true, color: '#759CFF', style: 'Solid' },
  { id: 'pdl', name: 'Prior Day Low', short: 'PDL', on: true, color: '#759CFF', style: 'Solid' },
  { id: 'pdc', name: 'Prior Day Close', short: 'PDC', on: false, color: '#759CFF', style: 'Dotted' },
  { id: 'pmh', name: 'Premarket High', short: 'PMH', on: true, color: '#B292FF', style: 'Dashed' },
  { id: 'pml', name: 'Premarket Low', short: 'PML', on: true, color: '#B292FF', style: 'Dashed' },
  { id: 'orh', name: 'Opening Range High', short: 'ORH', on: true, color: '#FFB76A', style: 'Dashed' },
  { id: 'orl', name: 'Opening Range Low', short: 'ORL', on: true, color: '#FFB76A', style: 'Dashed' },
  { id: 'hod', name: 'Current Day High', short: 'HOD', on: true, color: '#F47A9A', style: 'Dotted' },
  { id: 'lod', name: 'Current Day Low', short: 'LOD', on: true, color: '#50C7A6', style: 'Dotted' },
];
export const SIDE_COLORS = { support: '#27CE91', resistance: '#F16076', unresolved: '#94A3B8' } as const;
export const KL_DEFAULTS = { orbMinutes: 15, zoneATR: 0.2, atrLen: 14, levelExtension: 12, zoneTransp: 89, showZones: true, showLabels: true, mintick: 0.01 } as const;

export type Inputs = Record<string, number | string | boolean>;
export interface KlParams {
  orbMinutes: 5 | 15; zoneATR: number; atrLen: number; levelExtension: number; zoneTransp: number; showZones: boolean; showLabels: boolean; mintick: number;
  levels: Record<LevelId, { on: boolean; color: string; style: LineStyleName }>;
  colors: { support: string; resistance: string; unresolved: string };
}

const STYLES: LineStyleName[] = ['Solid', 'Dashed', 'Dotted'];
const num = (v: unknown, d: number) => (typeof v === 'number' && Number.isFinite(v) ? v : typeof v === 'string' && v.trim() !== '' && Number.isFinite(Number(v)) ? Number(v) : d);
const hex = (v: unknown, d: string) => (typeof v === 'string' && /^#[\da-f]{6}$/i.test(v) ? v : d);

/** 输入（Vela 设置面板）→ 参数；缺项、非法值一律回落到默认。 */
export function klParams(inp: Inputs = {}): KlParams {
  const levels = {} as KlParams['levels'];
  for (const d of LEVEL_DEFS) {
    const st = inp[`${d.id}Style`];
    levels[d.id] = { on: typeof inp[`${d.id}On`] === 'boolean' ? (inp[`${d.id}On`] as boolean) : d.on, color: hex(inp[`${d.id}Color`], d.color), style: STYLES.includes(st as LineStyleName) ? (st as LineStyleName) : d.style };
  }
  const orb = num(inp.orbMinutes, KL_DEFAULTS.orbMinutes);
  return {
    orbMinutes: orb === 5 ? 5 : 15,
    zoneATR: Math.max(0, num(inp.zoneATR, KL_DEFAULTS.zoneATR)), atrLen: Math.max(1, Math.round(num(inp.atrLen, KL_DEFAULTS.atrLen))),
    levelExtension: Math.max(0, Math.round(num(inp.levelExtension, KL_DEFAULTS.levelExtension))),
    zoneTransp: Math.min(100, Math.max(0, num(inp.zoneTransp, KL_DEFAULTS.zoneTransp))),
    showZones: inp.showZones !== false, showLabels: inp.showLabels !== false, mintick: KL_DEFAULTS.mintick,
    levels, colors: { support: hex(inp.supportColor, SIDE_COLORS.support), resistance: hex(inp.resistColor, SIDE_COLORS.resistance), unresolved: hex(inp.unresolvedColor, SIDE_COLORS.unresolved) },
  };
}

// ---------------------------------------------------------------- 时段极值（美东，1 分钟 K 线）

const DAY = 86400;
export const MIN_PRE = 240, MIN_OPEN = 570, MIN_CLOSE = 960;
const minuteOf = (wallSec: number) => Math.floor((((wallSec % DAY) + DAY) % DAY) / 60);
const dayOf = (wallSec: number) => Math.floor(wallSec / DAY);

export interface SessionLevel { price: number; startSec: number }
export interface SessionLevels {
  day: number | null; orbReady: boolean;
  pdh?: SessionLevel; pdl?: SessionLevel; pdc?: SessionLevel; pmh?: SessionLevel; pml?: SessionLevel;
  orh?: SessionLevel; orl?: SessionLevel; hod?: SessionLevel; lod?: SessionLevel;
}

/**
 * bars1m：升序的 1 分钟 K 线，time = 开盘时刻（美东挂钟秒）。当前交易日 = 最后一根所在的美东日。
 * PDH/PDL/PDC 取此前最近一个有 RTH 数据的交易日。
 */
export function computeSessionLevels(bars1m: readonly CandleBar[], orbMinutes: number): SessionLevels {
  const out: SessionLevels = { day: null, orbReady: false };
  let last: CandleBar | undefined;
  for (let i = bars1m.length - 1; i >= 0; i--) if (bars1m[i].ohlc_valid !== false) { last = bars1m[i]; break; }
  if (!last) return out;
  const cur = dayOf(last.time);
  out.day = cur;
  let dayFirst = Infinity, pmFirst = Infinity, rthFirst = Infinity;
  let pmh = -Infinity, pml = Infinity, orh = -Infinity, orl = Infinity, hod = -Infinity, lod = Infinity;
  let prevDay = -Infinity;
  for (const b of bars1m) if (b.ohlc_valid !== false) { const d = dayOf(b.time); if (d < cur && d > prevDay) { const m = minuteOf(b.time); if (m >= MIN_OPEN && m < MIN_CLOSE) prevDay = d; } }
  let pdh = -Infinity, pdl = Infinity, pdc: number | undefined, pdFirst = Infinity, pdcT = -Infinity;
  const orbEnd = MIN_OPEN + orbMinutes;
  for (const b of bars1m) {
    if (b.ohlc_valid === false) continue;
    const d = dayOf(b.time), m = minuteOf(b.time);
    if (d === prevDay && m >= MIN_OPEN && m < MIN_CLOSE) {
      pdh = Math.max(pdh, b.high); pdl = Math.min(pdl, b.low); pdFirst = Math.min(pdFirst, b.time);
      if (b.time > pdcT) { pdcT = b.time; pdc = b.close; }
    }
    if (d !== cur) continue;
    dayFirst = Math.min(dayFirst, b.time);
    if (m >= MIN_PRE && m < MIN_OPEN) { pmh = Math.max(pmh, b.high); pml = Math.min(pml, b.low); pmFirst = Math.min(pmFirst, b.time); }
    if (m >= MIN_OPEN && m < orbEnd) { orh = Math.max(orh, b.high); orl = Math.min(orl, b.low); }
    if (m >= MIN_OPEN && m < MIN_CLOSE) { hod = Math.max(hod, b.high); lod = Math.min(lod, b.low); rthFirst = Math.min(rthFirst, b.time); }
  }
  const lm = minuteOf(last.time);
  out.orbReady = lm >= orbEnd && Number.isFinite(orh);       // ORB 窗口走完（最后一根已在窗口之后）才生效
  const base = dayFirst, ds = cur * DAY;
  if (Number.isFinite(pdh) && Number.isFinite(pdl)) {
    out.pdh = { price: pdh, startSec: base }; out.pdl = { price: pdl, startSec: base };
    if (pdc !== undefined) out.pdc = { price: pdc, startSec: base };
  }
  if (Number.isFinite(pmh)) { out.pmh = { price: pmh, startSec: Number.isFinite(pmFirst) ? pmFirst : base }; out.pml = { price: pml, startSec: Number.isFinite(pmFirst) ? pmFirst : base }; }
  if (out.orbReady) { out.orh = { price: orh, startSec: ds + orbEnd * 60 }; out.orl = { price: orl, startSec: ds + orbEnd * 60 }; }
  if (Number.isFinite(hod)) { const s = Number.isFinite(rthFirst) ? rthFirst : ds + MIN_OPEN * 60; out.hod = { price: hod, startSec: s }; out.lod = { price: lod, startSec: s }; }
  return out;
}

// ---------------------------------------------------------------- ATR / 区间 / 角色 / 标签

/** ta.atr：真实波幅的 RMA（Wilder）。不足 len 根时用已有 TR 的均值。返回最后一根的值；没有 K 线 → null。 */
export function atrLast(bars: readonly CandleBar[], len = 14): number | null {
  let prevClose: number | null = null, rma: number | null = null, n = 0, sum = 0;
  for (const b of bars) {
    if (b.ohlc_valid === false || ![b.high, b.low, b.close].every(Number.isFinite)) continue;
    const tr = prevClose === null ? b.high - b.low : Math.max(b.high - b.low, Math.abs(b.high - prevClose), Math.abs(b.low - prevClose));
    prevClose = b.close;
    n++;
    if (n <= len) { sum += tr; rma = sum / n; } else rma = (rma! * (len - 1) + tr) / len;
  }
  return rma;
}
export const zoneWidth = (atr: number | null, zoneATR: number, mintick: number): number => Math.max(mintick, (atr ?? 0) * zoneATR);
export type Side = 1 | 0 | -1;
export function sideOf(close: number, price: number, width: number, def: Side = 0): Side {
  const s: Side = close > price + width ? 1 : close < price - width ? -1 : 0;
  return s === 0 ? def : s;
}
export const SIDE_NAME: Record<number, string> = { 1: 'Support', '-1': 'Resistance', 0: 'Unresolved' };

export interface KlLevel {
  id: LevelId; name: string; short: string; price: number; startSec: number; color: string; style: LineStyleName;
  zlo: number; zhi: number; side: Side; zoneColor: string;
}
export interface KlLabel { text: string; price: number; color: string; ids: LevelId[] }

/** 相邻价位间距 ≤ width × 0.8 → 并入上一条标签（名字并列）；其余各自一条。输入无需排序。 */
export function layoutLabels(levels: readonly Pick<KlLevel, 'id' | 'short' | 'price' | 'color'>[], width: number): KlLabel[] {
  const sorted = [...levels].sort((a, b) => b.price - a.price);
  const out: KlLabel[] = [];
  let anchor: number | null = null;
  for (const l of sorted) {
    const cur = out[out.length - 1];
    if (cur && anchor !== null && anchor - l.price <= width * 0.8) { cur.ids.push(l.id); cur.text += `/${l.short}`; continue; }
    out.push({ text: l.short, price: l.price, color: l.color, ids: [l.id] });
    anchor = l.price;
  }
  return out;
}

export interface KlResult { day: number | null; atr: number | null; width: number; close: number | null; levels: KlLevel[]; labels: KlLabel[]; orbReady: boolean }

/** chartBars：当前周期的显示 K 线（ATR 与收盘价用它）；bars1m：1 分钟 K 线（时段极值用它）。 */
export function buildKeyLevels(bars1m: readonly CandleBar[], chartBars: readonly CandleBar[], p: KlParams): KlResult {
  const sl = computeSessionLevels(bars1m, p.orbMinutes);
  const valid = chartBars.filter((b) => b.ohlc_valid !== false);
  const close = valid.length ? valid[valid.length - 1].close : null;
  const atr = atrLast(valid, p.atrLen);
  const width = zoneWidth(atr, p.zoneATR, p.mintick);
  const levels: KlLevel[] = [];
  for (const d of LEVEL_DEFS) {
    const cfg = p.levels[d.id], v = sl[d.id];
    if (!cfg.on || !v || !Number.isFinite(v.price)) continue;
    const def: Side = d.id === 'hod' ? -1 : d.id === 'lod' ? 1 : 0;
    const side = close === null ? def : sideOf(close, v.price, width, def);
    levels.push({ id: d.id, name: d.name, short: d.short, price: v.price, startSec: v.startSec, color: cfg.color, style: cfg.style,
      zlo: v.price - width, zhi: v.price + width, side, zoneColor: side === 1 ? p.colors.support : side === -1 ? p.colors.resistance : p.colors.unresolved });
  }
  return { day: sl.day, atr, width, close, levels, labels: layoutLabels(levels, width), orbReady: sl.orbReady };
}

// ---------------------------------------------------------------- 悬停

export interface KlRect { x1: number; x2: number; y1: number; y2: number; level: KlLevel }
/** 光标落在哪个 Zone 里；重叠时取面积最小、同面积取价位更靠上的（排序稳定）。 */
export function hitZone(rects: readonly KlRect[], x: number, y: number): KlRect | null {
  let best: KlRect | null = null, bestA = Infinity;
  for (const r of rects) {
    const xl = Math.min(r.x1, r.x2), xr = Math.max(r.x1, r.x2), yt = Math.min(r.y1, r.y2), yb = Math.max(r.y1, r.y2);
    if (x < xl || x > xr || y < yt || y > yb) continue;
    const a = Math.max(1, (xr - xl) * (yb - yt));
    if (a < bestA) { best = r; bestA = a; }
  }
  return best;
}
const px = (v: number) => v.toFixed(2);
/** 悬浮文字：「Support / Resistance / Unresolved · zlo → zhi」。 */
export function hoverLines(l: KlLevel): string[] {
  return [`${l.name} ${px(l.price)}`, `${SIDE_NAME[l.side]} · ${px(l.zlo)} → ${px(l.zhi)}`];
}

// ---------------------------------------------------------------- 输入面板

export function klSchema(): InputSchema[] {
  const rows: InputSchema[] = [
    { key: 'orbMinutes', title: 'ORB minutes after 09:30 ET', type: 'string', defval: String(KL_DEFAULTS.orbMinutes), options: ['5', '15'], group: 'Opening Range' },
  ] as InputSchema[];
  for (const d of LEVEL_DEFS) {
    rows.push(
      { key: `${d.id}On`, title: d.name, type: 'bool', defval: d.on, group: 'Levels', inline: d.id },
      { key: `${d.id}Color`, title: '颜色', type: 'color', defval: d.color, group: 'Levels', inline: d.id },
      { key: `${d.id}Style`, title: '线型', type: 'string', defval: d.style, options: [...STYLES], group: 'Levels', inline: d.id },
    );
  }
  rows.push(
    { key: 'showZones', title: '显示 Zone 区间', type: 'bool', defval: true, group: 'Zones' },
    { key: 'zoneATR', title: 'Zone 半宽 = ATR × ', type: 'float', defval: KL_DEFAULTS.zoneATR, min: 0, max: 5, step: 0.01, group: 'Zones' },
    { key: 'atrLen', title: 'ATR 周期', type: 'int', defval: KL_DEFAULTS.atrLen, min: 1, max: 200, group: 'Zones' },
    { key: 'zoneTransp', title: 'Zone 透明度（0–100，Pine）', type: 'int', defval: KL_DEFAULTS.zoneTransp, min: 0, max: 100, group: 'Zones' },
    { key: 'levelExtension', title: '向右延伸 K 线数（已改为延伸到右边界，仅兼容）', type: 'int', defval: KL_DEFAULTS.levelExtension, min: 0, max: 200, group: 'Zones' },
    { key: 'showLabels', title: '显示标签', type: 'bool', defval: true, group: 'Zones' },
    { key: 'supportColor', title: 'Support 填充', type: 'color', defval: SIDE_COLORS.support, group: 'Zone 颜色', inline: 'sc' },
    { key: 'resistColor', title: 'Resistance 填充', type: 'color', defval: SIDE_COLORS.resistance, group: 'Zone 颜色', inline: 'sc' },
    { key: 'unresolvedColor', title: 'Unresolved 填充', type: 'color', defval: SIDE_COLORS.unresolved, group: 'Zone 颜色', inline: 'sc' },
  );
  return rows;
}

// ---------------------------------------------------------------- 指标（计算 + 推数据）

export interface KlPayload { result: KlResult; params: KlParams; tfMs: number }
const tfMsOf = (tf: string) => { const t = normVelaTf(tf); return (t === '1D' ? 86400 : t === '1W' ? 604800 : Number(t) * 60) * 1000; };

function keyLevelsIndicator() {
  let ctx: NativeIndicatorContext | null = null;
  let inputs: Inputs = {};
  let running = false;
  let offs: Array<() => void> = [];
  let pending = 0;
  let boundTicker = '';
  const key = () => (ctx ? marketKey(ctx.symbol, ctx.timeframe, ctx.session) : '');
  const compute = () => {
    pending = 0;
    if (!ctx || !running) return;
    const m = barsStore.get(key());
    if (!m || !m.displayBars.length) { ctx.pushData(undefined); ctx.emit({}); return; }
    const tk = tickerOf(ctx.symbol);
    const one = marketData.peek(tk)?.bars;
    const bars1m = one?.length ? one : normVelaTf(ctx.timeframe) === '1' ? m.displayBars : [];
    const params = klParams(inputs);
    ctx.pushData({ result: buildKeyLevels(bars1m, m.displayBars, params), params, tfMs: tfMsOf(ctx.timeframe) } satisfies KlPayload);
    ctx.emit({ title: 'Key Levels & Zones', series: [] });
  };
  /** 1 分钟序列每秒可能多次变化：合并到下一个 200ms 再算一次。 */
  const soon = () => { if (!pending) pending = window.setTimeout(compute, 200); };
  const bind = () => {
    offs.forEach((f) => f()); offs = [];
    if (!ctx) return;
    offs.push(barsStore.subscribe(key(), soon));
    boundTicker = tickerOf(ctx.symbol);
    const s = marketData.peek(boundTicker);
    if (s) offs.push(s.onChange(soon));
  };
  return {
    start(c: NativeIndicatorContext, inp: Inputs) { ctx = c; inputs = inp; running = true; bind(); compute(); },
    onBars() { if (ctx && tickerOf(ctx.symbol) !== boundTicker) bind(); soon(); },
    onViewport() {},
    setInputs(inp: Inputs) { inputs = inp; compute(); },
    suspend() { running = false; ctx?.pushData(undefined); },
    resume() { running = true; bind(); compute(); },
    stop() { offs.forEach((f) => f()); offs = []; window.clearTimeout(pending); pending = 0; running = false; ctx?.pushData(undefined); ctx = null; },
  };
}

// ---------------------------------------------------------------- 渲染

const DASH: Record<LineStyleName, number[]> = { Solid: [], Dashed: [6, 4], Dotted: [1.5, 3] };
const rgba = (hexColor: string, a: number) => {
  const n = parseInt(hexColor.slice(1), 16);
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${a})`;
};
const FONT = '11px "JetBrains Mono", ui-monospace, Consolas, monospace';

/** 线与外列标签的右端 = 画布最右边界内缩 KL_EDGE（始终比最新 K 线靠右，除非 K 线已贴边）。 */
export const KL_EDGE = 8, KL_LABEL_H = 15, KL_LABEL_GAP = 3, KL_LABEL_PAD_X = 5;
const KL_LABEL_BG = 'rgba(11, 13, 20, 0.85)';
export const keyLevelsRight = (width: number): number => width - KL_EDGE;

/** 标签纵向避让：按 y 从上到下排，相邻中心间距不足 h + gap 时把下一个往下推；整体越过下限时再整体上推。返回与输入同序。 */
export function spreadLabelY(ys: readonly number[], h: number, gap: number, minY = -Infinity, maxY = Infinity): number[] {
  const idx = ys.map((_, i) => i).sort((a, b) => ys[a] - ys[b] || a - b);
  const out = new Array<number>(ys.length);
  let prev = -Infinity;
  for (const i of idx) { prev = out[i] = Math.max(ys[i], minY, prev + h + gap); }
  for (let k = idx.length - 1, next = maxY; k >= 0; k--) {
    const i = idx[k];
    if (out[i] > next) out[i] = next;
    next = out[i] - h - gap;
  }
  return out;
}

/** 返回本次画出的 Zone 矩形（供悬停命中）。 */
export function renderKeyLevels(
  g: CanvasRenderingContext2D,
  a: Pick<RendererLayerArgs, 'bars' | 'coords' | 'scale' | 'bounds'> & { cursor?: { x: number; y: number } | null },
  payload: KlPayload | undefined,
): KlRect[] {
  const rects: KlRect[] = [];
  if (!payload || !a.bars.length) return rects;
  const { coords, scale, bounds } = a;
  const { result: r, params: p, tfMs } = payload;
  const times = a.bars.map((b) => b.time);
  const n = times.length;
  const W = coords.width;
  const Y = (v: number) => coords.priceToY(v, scale, bounds);
  const xEnd = keyLevelsRight(W);
  g.save();
  g.beginPath(); g.rect(0, 0, W, bounds.top + bounds.height); g.clip();
  g.font = FONT; g.textBaseline = 'bottom'; g.textAlign = 'right';
  const alpha = (100 - p.zoneTransp) / 100;
  for (const l of r.levels) {
    const t0 = etWallSecToUtcMs(l.startSec);
    const x0 = Math.max(-2, coords.logicalToX(timeToLogical(times, t0, tfMs)));
    if (!(xEnd > x0) || !Number.isFinite(x0)) continue;
    const yHi = Y(l.zhi), yLo = Y(l.zlo), y = Y(l.price);
    if (p.showZones) { g.fillStyle = rgba(l.zoneColor, alpha); g.fillRect(x0, yHi, xEnd - x0, Math.max(1, yLo - yHi)); }
    g.strokeStyle = l.color; g.lineWidth = 1; g.setLineDash(DASH[l.style]);
    g.beginPath(); g.moveTo(x0, y); g.lineTo(xEnd, y); g.stroke();
    rects.push({ x1: x0, x2: xEnd, y1: yHi, y2: yLo, level: l });
  }
  g.setLineDash([]);
  if (p.showLabels && r.labels.length) {
    // 外列标签：右对齐贴在延伸线最右端（距右边界 KL_EDGE），半透明深色圆角底衬，纵向互相避让；内列留给紧贴最新 K 线的 ICT-AIO
    g.textAlign = 'right'; g.textBaseline = 'middle';
    const boxes = r.labels.map((lb) => {
      const text = `${lb.text} ${px(lb.price)}`;
      return { lb, text, w: Math.ceil(g.measureText(text).width) + KL_LABEL_PAD_X * 2 };
    });
    const ys = spreadLabelY(boxes.map((b) => Y(b.lb.price)), KL_LABEL_H, KL_LABEL_GAP, bounds.top + KL_LABEL_H / 2, bounds.top + bounds.height - KL_LABEL_H / 2);
    boxes.forEach(({ lb, text, w }, i) => {
      const x = xEnd - w, y = ys[i] - KL_LABEL_H / 2;
      g.fillStyle = KL_LABEL_BG;
      g.beginPath();
      if (typeof g.roundRect === 'function') g.roundRect(x, y, w, KL_LABEL_H, 3); else g.rect(x, y, w, KL_LABEL_H);
      g.fill();
      g.fillStyle = lb.color;          // 深色看板：直接用线条高亮色
      g.fillText(text, xEnd - KL_LABEL_PAD_X, ys[i] + 0.5);
    });
  }
  const cur = a.cursor;
  const hit = cur ? hitZone(rects, cur.x, cur.y) : null;
  if (hit && cur) {
    const lines = hoverLines(hit.level);
    g.font = FONT; g.textAlign = 'left'; g.textBaseline = 'middle';
    const w = Math.max(...lines.map((s) => g.measureText(s).width)) + 16, h = lines.length * 16 + 8;
    const x = Math.max(2, Math.min(W - w - 2, cur.x + 12)), y = Math.max(bounds.top + 2, cur.y - h - 8);
    g.fillStyle = 'rgba(17,19,24,0.96)'; g.fillRect(x, y, w, h);
    g.strokeStyle = 'rgba(255,255,255,0.16)'; g.strokeRect(x + 0.5, y + 0.5, w - 1, h - 1);
    lines.forEach((s, i) => { g.fillStyle = i === 0 ? hit.level.color : hit.level.zoneColor; g.fillText(s, x + 8, y + 12 + i * 16); });
  }
  g.restore();
  return rects;
}

function keyLevelsLayer() {
  let canvas: HTMLCanvasElement | null = null;
  let ctx: CanvasRenderingContext2D | null = null;
  return {
    mount(c: HTMLCanvasElement) { canvas = c; ctx = c.getContext('2d'); },
    render(args: RendererLayerArgs) {
      if (!canvas || !ctx) return;
      const dpr = args.coords.dpr;
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, canvas.width / dpr, canvas.height / dpr);
      renderKeyLevels(ctx, args, args.data as KlPayload | undefined);
    },
    destroy() { canvas = null; ctx = null; },
  };
}

let registered = false;
export function registerKeyLevels(): void {
  if (registered) return;
  registered = true;
  registerRendererLayer({ id: KEYLEVELS_TYPE, placement: 'above-data', create: keyLevelsLayer });
  const schema = klSchema();
  registerNativeIndicator({
    type: KEYLEVELS_TYPE,
    title: 'Key Levels & Zones',
    shortTitle: 'Key Levels',
    paneHint: 'price',
    overlay: true,
    inputsSchema: () => schema,
    defaultInputs: () => Object.fromEntries(schema.map((r) => [r.key, r.defval])),
    create: keyLevelsIndicator,
  });
}
