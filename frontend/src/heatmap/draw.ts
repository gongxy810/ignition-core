import { fmtUsdK } from '../panel/workbench';
import { fmtPrice } from '../panel/format';
import {
  N_MIN, SRC_LABEL, aggregate, columnScaled, contour, hhmm, vannaMarks, xOf, yOf,
  type Box, type HeatFrame, type HeatOpts, type PressureResp,
} from './model';

/** 热力图页的 2D 图层：行权价柱、刻度 / 蜡烛 / 等高线 / 微标、HIRO 折线。 */
export const GUTTER = 52;      // 价格刻度，夹在两栏之间，两栏共用
export const AXIS_H = 18;      // 时间刻度
const PURPLE = '#A855F7';
const C = { grid: 'rgba(148,163,184,0.12)', fg: '#94A3B8', mute: '#64748B', hi: '#E2E8F0', up: '#10B981', down: '#EF4444', pos: '#12B5CB', neg: '#D93025' };
const FONT = '10px "JetBrains Mono", ui-monospace, Consolas, monospace';
type G = CanvasRenderingContext2D;

export function prep(cv: HTMLCanvasElement | null, w: number, h: number): G | null {
  if (!cv || w <= 0 || h <= 0) return null;
  const dpr = window.devicePixelRatio || 1;
  const pw = Math.round(w * dpr); const ph = Math.round(h * dpr);
  if (cv.width !== pw || cv.height !== ph) { cv.width = pw; cv.height = ph; }
  const g = cv.getContext('2d');
  if (!g) return null;
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, w, h);
  g.font = FONT; g.textBaseline = 'middle'; g.lineWidth = 1;
  return g;
}

function line(g: G, x1: number, y1: number, x2: number, y2: number, style: string, dash: number[] = []): void {
  g.strokeStyle = style; g.setLineDash(dash);
  g.beginPath(); g.moveTo(x1, y1); g.lineTo(x2, y2); g.stroke();
  g.setLineDash([]);
}

export function drawStrikes(g: G, r: PressureResp, rg: [number, number], b: Box): void {
  const s = r.strikes;
  if (!s?.strike.length) return;
  const max = s.values.reduce((m, v) => (Number.isFinite(v) ? Math.max(m, Math.abs(v)) : m), 0);
  if (!(max > 0)) return;
  const mid = Math.round(b.x + b.w / 2); const half = b.w / 2 - 8;
  const bh = Math.max(1, Math.min(14, (b.h * (r.grid?.step ?? 1)) / (rg[1] - rg[0]) - 2));
  s.strike.forEach((k, i) => {
    const v = s.values[i];
    if (!Number.isFinite(v) || !v) return;
    const w = (Math.abs(v) / max) * half;
    g.fillStyle = v > 0 ? C.pos : C.neg;
    g.fillRect(v > 0 ? mid : mid - w, yOf(k, rg, b) - bh / 2, w, bh);
  });
  line(g, mid + 0.5, b.y, mid + 0.5, b.y + b.h, C.mute);
  const sy = yOf(s.spot, rg, b);
  if (sy >= b.y && sy <= b.y + b.h) line(g, b.x, sy, b.x + b.w, sy, 'rgba(226,232,240,0.55)', [2, 3]);
  g.fillStyle = C.fg;
  g.textAlign = 'left'; g.fillText(`-${fmtUsdK(max)}`, b.x + 4, b.y + b.h + AXIS_H / 2);
  g.textAlign = 'right'; g.fillText(`+${fmtUsdK(max)}`, b.x + b.w - 4, b.y + b.h + AXIS_H / 2);
}

function drawContours(g: G, f: HeatFrame, rg: [number, number], b: Box, pxC: number): void {
  const a = columnScaled(f.speed, f.n, f.nc);
  for (const [lv, alpha] of [[0.35, 0.45], [0.7, 0.9], [-0.35, 0.45], [-0.7, 0.9]] as const) {
    g.strokeStyle = `rgba(252,201,52,${alpha})`;
    g.beginPath();
    for (const [x1, y1, x2, y2] of contour(a, f.n, f.nc, lv)) {
      g.moveTo(b.x + (x1 + 0.5) * pxC, yOf(f.lo + y1 * f.step, rg, b));
      g.lineTo(b.x + (x2 + 0.5) * pxC, yOf(f.lo + y2 * f.step, rg, b));
    }
    g.stroke();
  }
}

function drawCandles(g: G, r: PressureResp, rg: [number, number], b: Box, n: 1 | 5): void {
  for (const [m0, m1, op, hi, lo, cl] of aggregate(r.candles ?? [], n)) {
    const x0 = xOf(m0, b); const x1 = xOf(m1, b); const x = (x0 + x1) / 2; const w = Math.max(1, (x1 - x0) * 0.68);
    const top = Math.min(yOf(op, rg, b), yOf(cl, rg, b)); const h = Math.max(1, Math.abs(yOf(op, rg, b) - yOf(cl, rg, b)));
    const col = cl >= op ? C.up : C.down;
    if (w > 3) { g.fillStyle = 'rgba(0,0,0,0.75)'; g.fillRect(x - w / 2 - 1, top - 1, w + 2, h + 2); }   // 深色描边，压在色块上也看得清
    line(g, x, yOf(hi, rg, b), x, yOf(lo, rg, b), col);
    g.fillStyle = col; g.fillRect(x - w / 2, top, w, h);
  }
}

export function drawOverlay(g: G, r: PressureResp, f: HeatFrame, rg: [number, number], b: Box, o: HeatOpts): void {
  const pxC = (b.w * f.colW) / N_MIN; const pxR = b.h / f.n;
  const every = Math.max(1, Math.ceil(16 / pxR));
  g.textAlign = 'right'; g.fillStyle = C.fg;
  for (let i = 0; i < f.n; i += every) g.fillText(fmtPrice(f.lo + i * f.step, f.step % 1 ? 2 : 0), b.x - 6, yOf(f.lo + i * f.step, rg, b));
  g.textAlign = 'center';
  for (let m = 0; m <= 390; m += 30) {
    const x = xOf(m, b);
    line(g, x, b.y, x, b.y + b.h, C.grid);
    g.fillStyle = C.fg; g.fillText(hhmm(m), Math.min(Math.max(x, b.x + 16), b.x + b.w - 16), b.y + b.h + AXIS_H / 2);
  }
  g.save();
  g.beginPath(); g.rect(b.x, b.y, b.w, b.h); g.clip();
  if (o.contour) drawContours(g, f, rg, b, pxC);
  if (o.vanna) for (const [c, row, d] of vannaMarks(f, pxC, pxR)) {
    const x = b.x + (c + 0.5) * pxC; const y = yOf(f.lo + row * f.step, rg, b); const s = 2.6 * d;
    g.fillStyle = d > 0 ? 'rgba(255,255,255,0.85)' : 'rgba(250,144,62,0.95)';
    g.beginPath(); g.moveTo(x, y - s); g.lineTo(x - 2.6, y + s); g.lineTo(x + 2.6, y + s); g.fill();
  }
  if (o.candle) drawCandles(g, r, rg, b, o.candle);
  if (f.now < (r.last_idx ?? 390)) {
    const x = xOf(f.now + 1, b);
    line(g, x, b.y, x, b.y + b.h, C.hi, [4, 3]);
    const w = g.measureText(SRC_LABEL[3]).width + 10;
    if (b.x + b.w - x > w + 10) {
      g.fillStyle = 'rgba(8,11,16,0.75)'; g.fillRect(x + 5, b.y + 5, w, 16);
      g.fillStyle = C.hi; g.textAlign = 'left'; g.fillText(SRC_LABEL[3], x + 10, b.y + 13);
    }
  }
  const sy = r.spot === undefined ? null : yOf(r.spot, rg, b);
  if (sy !== null) line(g, b.x, sy, b.x + b.w, sy, 'rgba(226,232,240,0.55)', [2, 3]);
  g.restore();
  if (sy !== null && sy >= b.y && sy <= b.y + b.h) {
    g.fillStyle = C.hi; g.fillRect(b.x - GUTTER + 1, sy - 7, GUTTER - 3, 14);
    g.fillStyle = '#080B10'; g.textAlign = 'right'; g.fillText(fmtPrice(r.spot), b.x - 6, sy);
  }
}

export function drawHiro(g: G, pts: Array<[number, number]>, b: Box, now: number | null): void {
  for (let m = 0; m <= 390; m += 30) line(g, xOf(m, b), b.y, xOf(m, b), b.y + b.h, C.grid);
  if (pts.length) {
    let lo = 0; let hi = 0;
    for (const [, v] of pts) { if (v < lo) lo = v; if (v > hi) hi = v; }
    const top = hi; const bottom = lo;
    const pad = hi === lo ? 1 : (hi - lo) * 0.08;
    lo -= pad; hi += pad;
    const y = (v: number) => b.y + b.h * (1 - (v - lo) / (hi - lo));
    line(g, b.x, y(0), b.x + b.w, y(0), C.mute, [2, 3]);
    g.strokeStyle = PURPLE; g.lineWidth = 1.5; g.beginPath();
    pts.forEach(([m, v], i) => (i ? g.lineTo(xOf(m, b), y(v)) : g.moveTo(xOf(m, b), y(v))));
    g.stroke(); g.lineWidth = 1;
    g.fillStyle = C.fg; g.textAlign = 'right';
    g.fillText(fmtUsdK(top), b.x - 6, b.y + 8);
    if (bottom < 0) g.fillText(fmtUsdK(bottom), b.x - 6, b.y + b.h - 8);
    if (y(0) > b.y + 20 && (bottom === 0 || y(0) < b.y + b.h - 20)) g.fillText('0', b.x - 6, y(0));
  }
  if (now !== null && now < 390) line(g, xOf(now + 1, b), b.y, xOf(now + 1, b), b.y + b.h, C.hi, [4, 3]);
}
