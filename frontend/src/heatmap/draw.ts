import { fmtUsdK } from '../panel/workbench';
import { fmtPrice } from '../panel/format';
import {
  CONTOUR_LEVELS, N_MIN, SRC_LABEL, TRACE_BG, aggregate, colorScale, contourSegs, fmtScale, axisTicks, hhmm, paletteColor, vannaMarks, xOf, yOf,
  type Box, type CandleStyle, type HeatFrame, type HeatOpts, type Palette, type PressureResp,
} from './model';

/** 热力图页的 2D 图层：行权价柱、刻度 / 蜡烛 / 等高线 / 微标、HIRO 折线。 */
export const GUTTER = 72;      // Y 轴列：旋转标题 + 价格主刻度，夹在两栏之间，两栏共用
export const AXIS_H = 42;      // 底部时间轴（左栏的 GEX 刻度 / 标题也在这一条内，保证两栏价格轴对齐）
export const strikesWidth = (w: number): number => Math.round(Math.min(280, Math.max(200, w * 0.2)));
/** 热力图右侧：[HIRO 纵轴] + 纵向色标条（条 + 数值刻度 + 旋转单位标题）。 */
export const HIRO_AXIS_W = 62, HIRO_GAP = 10, CBAR_COL_W = 108, CB_GAP = 12, CB_W = 20;
export const railWidth = (hiroOverlay: boolean): number => (hiroOverlay ? HIRO_AXIS_W : 0) + CBAR_COL_W;
const CB_UNIT = { gamma: 'Gamma ($ Notional)', delta_pressure: 'Delta Pressure ($ Notional)', charm: 'Charm ($ / 10min)' } as const;
const PURPLE = '#A855F7';
const HIRO_BLUE = '#637BFF';                              // TRACE 风格 HIRO 线
const TRACE_POS_BAR = '#7C2AE8', TRACE_NEG_BAR = '#E11D5A';   // 左栏柱：电光紫 / 绯红
const PILL_BG = 'rgba(15,17,24,0.94)', PILL_BORDER = 'rgba(255,255,255,0.16)';
const C = { grid: 'rgba(148,163,184,0.12)', fg: '#94A3B8', mute: '#64748B', hi: '#E2E8F0', up: '#10B981', down: '#EF4444', pos: '#12B5CB', neg: '#D93025' };
const FONT = '10px "JetBrains Mono", ui-monospace, Consolas, monospace';
const MONO = '"JetBrains Mono", ui-monospace, Consolas, monospace';
const TICK = `11.5px ${MONO}`, TAG = `bold 11px ${MONO}`;
const TITLE = '500 12px Inter, "Segoe UI", "Microsoft YaHei", sans-serif', TITLE_B = TITLE.replace('500', '600');
const AXIS_FG = '#E2E8F0';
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

/** 紧凑圆角胶囊：深底细边（或实心高亮），文字居中。返回宽度。 */
export function pill(g: G, text: string, x: number, y: number, o: { align?: 'left' | 'right' | 'center'; bg?: string; fg?: string; border?: string; h?: number; r?: number; px?: number } = {}): number {
  const h = o.h ?? 14; const w = Math.ceil(g.measureText(text).width) + 2 * (o.px ?? 5);
  const left = o.align === 'right' ? x - w : o.align === 'center' ? x - w / 2 : x;
  const top = y - h / 2; const rad = Math.min(o.r ?? 5, h / 2);
  g.beginPath();
  g.moveTo(left + rad, top); g.lineTo(left + w - rad, top); g.arcTo(left + w, top, left + w, top + rad, rad);
  g.lineTo(left + w, top + h - rad); g.arcTo(left + w, top + h, left + w - rad, top + h, rad);
  g.lineTo(left + rad, top + h); g.arcTo(left, top + h, left, top + h - rad, rad);
  g.lineTo(left, top + rad); g.arcTo(left, top, left + rad, top, rad); g.closePath();
  g.fillStyle = o.bg ?? PILL_BG; g.fill();
  if (o.border !== '') { g.strokeStyle = o.border ?? PILL_BORDER; g.lineWidth = 1; g.stroke(); }
  g.fillStyle = o.fg ?? C.hi; g.textAlign = 'center'; g.textBaseline = 'middle'; g.fillText(text, left + w / 2, y + 0.5);
  return w;
}

export function drawStrikes(g: G, r: PressureResp, rg: [number, number], b: Box, palette: Palette = 'trace'): void {
  const s = r.strikes;
  if (!s?.strike.length) return;
  const max = s.values.reduce((m, v) => (Number.isFinite(v) ? Math.max(m, Math.abs(v)) : m), 0);
  if (!(max > 0)) return;
  const mid = Math.round(b.x + b.w / 2); const half = b.w / 2 - 8;
  const trace = palette === 'trace';
  // 柱高随可见价格范围自适应：行权价间距 − 2px 缝，上限 12px；行距不足 10px 时宁可变细也不让相邻柱重叠
  const gaps = s.strike.slice(1).map((k, i) => Math.abs(k - s.strike[i])).filter((x) => x > 0);
  const rowPx = (b.h * (gaps.length ? Math.min(...gaps) : r.grid?.step ?? 1)) / (rg[1] - rg[0]);
  const bh = Math.max(1, Math.min(12, rowPx - 2));
  const lastLabel = { pos: -1e9, neg: -1e9 };
  s.strike.forEach((k, i) => {
    const v = s.values[i];
    if (!Number.isFinite(v) || !v) return;
    const w = (Math.abs(v) / max) * half;
    const y = yOf(k, rg, b);
    if (y < b.y || y > b.y + b.h) return;
    g.fillStyle = trace ? (v > 0 ? TRACE_POS_BAR : TRACE_NEG_BAR) : v > 0 ? C.pos : C.neg;
    g.fillRect(v > 0 ? mid : mid - w, y - bh / 2, w, bh);
    // 空间足够的大柱：柱内靠零轴一侧写紧凑数值（同侧上一个标签太近就省略，防重叠）
    if (trace && bh >= 10 && w >= 46) {
      const side = v > 0 ? 'pos' : 'neg';
      if (Math.abs(y - lastLabel[side]) < 12) return;
      lastLabel[side] = y;
      g.fillStyle = 'rgba(255,255,255,0.92)'; g.textAlign = v > 0 ? 'left' : 'right';
      g.fillText(fmtUsdK(v, true), v > 0 ? mid + 4 : mid - 4, y);
    }
  });
  line(g, mid + 0.5, b.y, mid + 0.5, b.y + b.h, C.mute);
  const sy = yOf(s.spot, rg, b);
  if (sy >= b.y && sy <= b.y + b.h) line(g, b.x, sy, b.x + b.w, sy, 'rgba(226,232,240,0.55)', [3, 3]);
  // 底部：-1B / 0 / 1B 与居中标题
  const mag = Math.pow(10, Math.floor(Math.log10(max))); const t = [5, 2, 1].find((m) => m * mag <= max)! * mag;
  g.font = TICK; g.fillStyle = AXIS_FG; g.textAlign = 'center';
  for (const v of [-t, 0, t]) {
    const x = Math.round(mid + (v / max) * half) + 0.5;
    line(g, x, b.y + b.h, x, b.y + b.h + 4, C.fg);
    g.fillText(fmtScale(v), x, b.y + b.h + 13);
  }
  g.font = TITLE.replace('500 12px', '11px'); g.fillStyle = '#CBD5E1';
  g.fillText(`${{ gamma: 'GEX', delta_pressure: 'DEX', charm: 'CHEX' }[r.lens] ?? 'GEX'} by Strike`, b.x + b.w / 2, b.y + b.h + 29);
}

function drawContours(g: G, f: HeatFrame, rg: [number, number], b: Box, pxC: number, palette: Palette): void {
  const all = contourSegs(f);                       // 同一帧上只增量重算变化的列
  g.lineWidth = 1;
  CONTOUR_LEVELS.forEach(([, alpha], li) => {
    // TRACE：1px 半透明银白细线；经典色板保留原来的金色分档
    g.strokeStyle = palette === 'trace' ? 'rgba(255,255,255,0.18)' : `rgba(252,201,52,${alpha})`;
    g.beginPath();
    for (const [x1, y1, x2, y2] of all[li]) {
      g.moveTo(b.x + (x1 + 0.5) * pxC, yOf(f.lo + y1 * f.step, rg, b));
      g.lineTo(b.x + (x2 + 0.5) * pxC, yOf(f.lo + y2 * f.step, rg, b));
    }
    g.stroke();
  });
}

function drawCandles(g: G, r: PressureResp, rg: [number, number], b: Box, n: 1 | 5, style: CandleStyle): void {
  const mono = style === 'mono';
  for (const [m0, m1, op, hi, lo, cl] of aggregate(r.candles ?? [], n)) {
    const x0 = xOf(m0, b); const x1 = xOf(m1, b); const x = (x0 + x1) / 2; const w = Math.max(1, (x1 - x0) * 0.68);
    const top = Math.min(yOf(op, rg, b), yOf(cl, rg, b)); const h = Math.max(1, Math.abs(yOf(op, rg, b) - yOf(cl, rg, b)));
    const up = cl >= op;
    if (mono) {
      // TRACE 单色：阳线 #F8FAFC 实心；阴线深底 + #94A3B8 空心描边
      const col = up ? '#F8FAFC' : '#94A3B8';
      line(g, x, yOf(hi, rg, b), x, yOf(lo, rg, b), col);
      if (up || w <= 3) { g.fillStyle = col; g.fillRect(x - w / 2, top, w, h); }
      else { g.fillStyle = TRACE_BG; g.fillRect(x - w / 2, top, w, h); g.strokeStyle = col; g.lineWidth = 1; g.strokeRect(x - w / 2 + 0.5, top + 0.5, w - 1, Math.max(0, h - 1)); }
      continue;
    }
    const col = up ? C.up : C.down;
    if (w > 3) { g.fillStyle = 'rgba(0,0,0,0.75)'; g.fillRect(x - w / 2 - 1, top - 1, w + 2, h + 2); }   // 深色描边，压在色块上也看得清
    line(g, x, yOf(hi, rg, b), x, yOf(lo, rg, b), col);
    g.fillStyle = col; g.fillRect(x - w / 2, top, w, h);
  }
}

/** 旋转 −90° 的轴标题，以 (x, y) 为中心。 */
function vtext(g: G, s: string, x: number, y: number, font: string, fg: string): void {
  g.save(); g.translate(x, y); g.rotate(-Math.PI / 2);
  g.font = font; g.fillStyle = fg; g.textAlign = 'center'; g.textBaseline = 'middle'; g.fillText(s, 0, 0); g.restore();
}
/** 2026-12-16 → Dec 16, 2026 */
export function longDay(day: string): string {
  const [y, m, d] = day.split('-').map(Number);
  return `${['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][m - 1]} ${d}, ${y}`;
}

export function drawOverlay(g: G, r: PressureResp, f: HeatFrame, rg: [number, number], b: Box, o: HeatOpts, extra: { pts?: Array<[number, number]>; prevClose?: number | null } = {}): void {
  const pxC = (b.w * f.colW) / N_MIN; const pxR = b.h / f.n;
  const spotY = r.spot === undefined ? null : yOf(r.spot, rg, b);
  // Y 轴：6–8 个整主刻度 + 旋转标题；与现价牌相撞的刻度文字让位
  const ys = axisTicks(rg[0], rg[1]); const dec = ys.some((v) => v % 1) ? 2 : 0;
  g.font = TICK; g.textAlign = 'right';
  for (const v of ys) {
    const y = yOf(v, rg, b);
    line(g, b.x - 4, Math.round(y) + 0.5, b.x, Math.round(y) + 0.5, C.fg);
    if (y < b.y + 7 || y > b.y + b.h - 7 || (spotY !== null && Math.abs(y - spotY) < 16)) continue;
    g.fillStyle = AXIS_FG; g.fillText(fmtPrice(v, dec), b.x - 8, y);
  }
  vtext(g, 'Strike / Price ($)', b.x - GUTTER + 10, b.y + b.h / 2, TITLE, AXIS_FG);
  // X 轴：整点刻度；数据从 09:30 起，首个整点为 10:00，其下第二行为日期
  g.textAlign = 'center';
  for (let m = 30; m <= 390; m += 60) {
    const x = Math.round(xOf(m, b)) + 0.5;
    line(g, x, b.y, x, b.y + b.h, C.grid); line(g, x, b.y + b.h, x, b.y + b.h + 4, C.fg);
    g.font = TICK; g.fillStyle = AXIS_FG; g.fillText(hhmm(m), x, b.y + b.h + 13);
    if (m === 30 && r.day) { g.font = `11px ${MONO}`; g.fillStyle = C.fg; g.fillText(longDay(r.day), x, b.y + b.h + 30); }
  }
  g.font = FONT;
  g.save();
  g.beginPath(); g.rect(b.x, b.y, b.w, b.h); g.clip();
  if (o.contour) drawContours(g, f, rg, b, pxC, o.palette);
  if (o.vanna) for (const [c, row, d] of vannaMarks(f, pxC, pxR)) {
    const x = b.x + (c + 0.5) * pxC; const y = yOf(f.lo + row * f.step, rg, b); const s = 2.6 * d;
    g.fillStyle = d > 0 ? 'rgba(255,255,255,0.85)' : 'rgba(250,144,62,0.95)';
    g.beginPath(); g.moveTo(x, y - s); g.lineTo(x - 2.6, y + s); g.lineTo(x + 2.6, y + s); g.fill();
  }
  if (o.candle) drawCandles(g, r, rg, b, o.candle, o.cstyle);
  if (f.now < (r.last_idx ?? 390)) {
    const x = xOf(f.now + 1, b);
    line(g, x, b.y, x, b.y + b.h, C.hi, [4, 3]);
    const w = g.measureText(SRC_LABEL[3]).width + 10;
    if (b.x + b.w - x > w + 10) pill(g, SRC_LABEL[3], x + 5, b.y + 13, { align: 'left', h: 16 });
  }
  const sy = spotY;
  if (sy !== null) line(g, b.x, sy, b.x + b.w, sy, 'rgba(226,232,240,0.7)', [3, 3]);   // 现价：1px 细虚线
  const py = extra.prevClose != null && extra.prevClose > 0 ? yOf(extra.prevClose, rg, b) : null;
  if (py !== null && py >= b.y && py <= b.y + b.h) line(g, b.x, py, b.x + b.w, py, 'rgba(203,213,225,0.45)');   // Last Closing：1px 浅灰实线
  const hiro = !o.hiroSub && extra.pts?.length ? hiroLayout(extra.pts, b) : null;
  if (hiro) {
    g.strokeStyle = HIRO_BLUE; g.lineWidth = 1.75; g.lineJoin = 'round'; g.beginPath();
    extra.pts!.forEach(([m, v], i) => (i ? g.lineTo(xOf(m, b), hiro.y(v)) : g.moveTo(xOf(m, b), hiro.y(v))));
    g.stroke(); g.lineWidth = 1;
  }
  g.restore();
  if (py !== null && py >= b.y && py <= b.y + b.h) {
    g.font = TITLE.replace('500 12px', '11px');
    pill(g, 'Last Closing', b.x + b.w * 0.8, Math.max(b.y + 8, Math.min(b.y + b.h - 8, py)), { align: 'center', bg: '#334155', fg: '#F1F5F9', border: '', h: 16, r: 2, px: 8 });
  }
  if (hiro) drawHiroAxis(g, extra.pts!, hiro, b);
  drawColorbar(g, f, b, o, !o.hiroSub);
  if (sy !== null && sy >= b.y && sy <= b.y + b.h) {
    g.font = TAG;
    pill(g, fmtPrice(r.spot), b.x - 2, sy, { align: 'right', bg: '#94A3B8', fg: '#0F172A', border: '', h: 18, r: 3, px: 4 });   // Y 轴高亮价位牌
  }
}

export function drawHiro(g: G, pts: Array<[number, number]>, b: Box, now: number | null, palette: Palette = 'trace'): void {
  for (let m = 0; m <= 390; m += 30) line(g, xOf(m, b), b.y, xOf(m, b), b.y + b.h, C.grid);
  if (pts.length) {
    let lo = 0; let hi = 0;
    for (const [, v] of pts) { if (v < lo) lo = v; if (v > hi) hi = v; }
    const top = hi; const bottom = lo;
    const pad = hi === lo ? 1 : (hi - lo) * 0.08;
    lo -= pad; hi += pad;
    const y = (v: number) => b.y + b.h * (1 - (v - lo) / (hi - lo));
    line(g, b.x, y(0), b.x + b.w, y(0), C.mute, [2, 3]);
    g.strokeStyle = palette === 'trace' ? HIRO_BLUE : PURPLE; g.lineWidth = 1.5; g.beginPath();
    pts.forEach(([m, v], i) => (i ? g.lineTo(xOf(m, b), y(v)) : g.moveTo(xOf(m, b), y(v))));
    g.stroke(); g.lineWidth = 1;
    if (palette === 'trace') {          // 右侧紧凑数值胶囊：当前 HIRO 值，贴在末点高度
      const [lm, lv] = pts[pts.length - 1];
      g.font = FONT;
      pill(g, fmtUsdK(lv, true), Math.min(b.x + b.w - 2, xOf(lm, b) + 6 + g.measureText(fmtUsdK(lv, true)).width + 10), Math.max(b.y + 8, Math.min(b.y + b.h - 8, y(lv))),
        { align: 'right', bg: HIRO_BLUE, fg: '#FFFFFF', border: '', h: 14 });
    }
    g.fillStyle = C.fg; g.textAlign = 'right';
    g.fillText(fmtUsdK(top), b.x - 6, b.y + 8);
    if (bottom < 0) g.fillText(fmtUsdK(bottom), b.x - 6, b.y + b.h - 8);
    if (y(0) > b.y + 20 && (bottom === 0 || y(0) < b.y + b.h - 20)) g.fillText('0', b.x - 6, y(0));
  }
  if (now !== null && now < 390) line(g, xOf(now + 1, b), b.y, xOf(now + 1, b), b.y + b.h, C.hi, [4, 3]);
}

interface HiroMap { y: (v: number) => number; lo: number; hi: number }
/** HIRO 在主图内的纵向映射：占主图 8%–92% 高度，含 0。 */
function hiroLayout(pts: Array<[number, number]>, b: Box): HiroMap {
  let lo = 0; let hi = 0;
  for (const [, v] of pts) { if (v < lo) lo = v; if (v > hi) hi = v; }
  if (hi === lo) hi = lo + 1;
  const top = b.y + b.h * 0.08; const h = b.h * 0.84;
  return { lo, hi, y: (v) => top + h * (1 - (v - lo) / (hi - lo)) };
}
/** 主图右侧的 HIRO 独立纵轴（62px）：6–8 个整刻度、旋转标题、末点高度的现值胶囊。 */
function drawHiroAxis(g: G, pts: Array<[number, number]>, h: HiroMap, b: Box): void {
  const x0 = b.x + b.w; const lv = pts[pts.length - 1][1]; const py = h.y(lv);
  g.font = TICK; g.textAlign = 'left'; g.textBaseline = 'middle';
  for (const v of axisTicks(h.lo, h.hi)) {
    const y = h.y(v);
    if (y < b.y + 7 || y > b.y + b.h - 7) continue;
    line(g, x0, Math.round(y) + 0.5, x0 + 4, Math.round(y) + 0.5, C.fg);
    if (Math.abs(y - py) < 15) continue;                       // 给现值胶囊让位
    g.fillStyle = AXIS_FG; g.fillText(fmtScale(v), x0 + HIRO_GAP, y);
  }
  vtext(g, 'HIRO', x0 + HIRO_AXIS_W - 7, b.y + b.h / 2, TITLE_B, AXIS_FG);
  g.font = TAG;
  pill(g, fmtScale(lv), x0 + 2, py, { align: 'left', bg: HIRO_BLUE, fg: '#FFFFFF', border: '', h: 17, r: 3, px: 6 });
}
/** 最右侧色标列（108px）：20px 宽、高为主图 92% 的渐变条（上正下负，与着色器同一条曲线）+ 11 条等距刻度的真实量纲 + 旋转单位标题。 */
function drawColorbar(g: G, f: HeatFrame, b: Box, o: HeatOpts, withHiro: boolean): void {
  const x0 = b.x + b.w + (withHiro ? HIRO_AXIS_W : 0) + CB_GAP;
  const h = Math.round(b.h * 0.92); const y0 = Math.round(b.y + (b.h - h) / 2);
  const gr = g.createLinearGradient(0, y0, 0, y0 + h);
  const N = 41;
  for (let i = 0; i < N; i++) gr.addColorStop(i / (N - 1), `rgb(${paletteColor(1 - (2 * i) / (N - 1), o.palette).join(',')})`);
  g.fillStyle = gr; g.fillRect(x0, y0, CB_W, h);
  const sc = colorScale(f); const K = 10; const each = h / K >= 14 ? 1 : 2;   // 高度不足时隔一个标一个，避免文字相叠
  g.font = TICK; g.textAlign = 'left'; g.textBaseline = 'middle';
  for (let k = 0; k <= K; k++) {
    const y = y0 + (k / K) * h;
    line(g, x0, Math.round(y) + 0.5, x0 + CB_W, Math.round(y) + 0.5, 'rgba(255,255,255,0.28)');
    if (sc > 0 && k % each === 0) { g.fillStyle = AXIS_FG; g.fillText(fmtScale((1 - (2 * k) / K) * sc), x0 + CB_W + 8, y); }
  }
  g.strokeStyle = 'rgba(255,255,255,0.16)'; g.lineWidth = 1; g.strokeRect(x0 + 0.5, y0 + 0.5, CB_W - 1, h - 1);
  vtext(g, CB_UNIT[o.lens], x0 - CB_GAP + CBAR_COL_W - 8, b.y + b.h / 2, TITLE, AXIS_FG);
}
