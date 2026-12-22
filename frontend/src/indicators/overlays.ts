import { loadSync } from '../scanner/premarket/model';
import { registerNativeIndicator, registerRendererLayer, stableSeriesId } from '@luxalgo/vela/plugin';
import type { NativeIndicator, NativeIndicatorContext, RendererLayerArgs } from '@luxalgo/vela/plugin';
import { etWallSecToUtcMs } from '../chart/ignitionProvider';
import { GAP_SEC } from '../chart/gapHeal';
import { tickerOf } from '../chart/marketStore';
import { panelStore } from '../panel/panelStore';
import { chartVisible, onChartVisible } from '../chart/visibility';
import { dedupeEvents, flowDeltas, fmtPrice, fmtUsdM, gexLookupFrom, levelItems, noSignalText, signalBadge, signalDay, spikeIndexes, type Badge } from '../panel/format';
import { workstation } from '../styles/tokens';
import { canvasLayer } from './ema';
import { HIRO_COLOR_DEFAULTS, HIRO_COLOR_LABELS, fmtHiro, hiroColors, hiroOpts, setHiroColors, type HiroColorKey, type HiroOpts, type HiroStyle } from './hiro';
import { structBands, structLines, structOpts, type StructBand, type StructLine } from './structure';
import type { FlowResp, HiroBar } from '../panel/types';
import { timeToLogical } from './indicators';

/**
 * 主面板叠加层（阶段 4，参照 17.jpg）：
 * - ignition_levels（画布层）：关键价位水平虚线 + 贴右侧价轴的高亮徽章（FLIP / MAG / CW / PW / SUP / RES / VT / IM±），
 *   有该行权价净 GEX 时徽章附金额（「PW 700.00 · -$301.25M」）。值缺失的项不画（不编造）。
 *   用画布层而不是 Vela 绘图：远处的墙不会把价轴撑大压扁 K 线；画布之外的价位只在顶栏胶囊里显示数值。
 * - ignition_events（画布层）：/api/signals 当日事件 → K 线上 / 下方的紧凑徽章（中文短名，不露信号 ID）。
 * - ignition_flow（原生副图）：/api/flow 每分钟 HIRO 美元增量柱 + 0DTE 柱。无数据时 VelaChart 自动收起该副图。
 * 数据都来自 panel/panelStore；store 变化时重推。
 */

/** 被 Flow Pulse 取代、主图不再绘制的旧流向事件。 */
export const isLegacyFlowSignal = (s: string) => s.startsWith('FLOW_TURN_') || s.startsWith('FLOW_EXTREME_');
export const LEVELS_TYPE = 'ignition_levels';
export const EVENTS_TYPE = 'ignition_events';
export const FLOW_TYPE = 'ignition_flow';
export const FLOWLINES_TYPE = 'ignition_flowlines';
/** 非 Vela 指标的叠加开关（顶栏「GEX柱」）：关掉后价位层不画右侧 GEX 横柱。 */
export const overlayOpts = { gex: true };

/** 主图三条流向线各自独立开关（顶栏 HIRO / 0DTE / C-P），持久化到 localStorage。 */
export type FlowLineKey = 'hiro' | 'odte' | 'cp';
export const FLOW_LINE_DEFS: Array<{ key: FlowLineKey; label: string; legend: string; color: string; dash: number[]; title: string }> = [
  { key: 'hiro', label: 'HIRO', legend: 'HIRO', color: '#22D3EE', dash: [6, 4], title: 'HIRO 累计（青虚线）' },
  { key: 'odte', label: '0DTE', legend: '0DTE', color: '#A78BFA', dash: [3, 3], title: '0DTE HIRO 累计（紫虚线）' },
  { key: 'cp', label: 'C-P', legend: 'C−P', color: '#FB923C', dash: [], title: 'Call − Put 净权利金累计（橙实线）' },
];
// v2：0DTE / C−P 叠加线改为默认关（HIRO 严格 Total 1 条 / Put·Call 2 条，不串线），需在 Vela 指标设置里手动开
export const FLOW_LINES_KEY = 'ignition-flowlines-v2';
export function loadFlowLineOpts(): Record<FlowLineKey, boolean> {
  const d: Record<FlowLineKey, boolean> = { hiro: true, odte: false, cp: false };
  try {
    const raw = localStorage.getItem(FLOW_LINES_KEY);
    if (raw) { const o = JSON.parse(raw) as Partial<Record<FlowLineKey, boolean>>; for (const k of Object.keys(d) as FlowLineKey[]) if (typeof o[k] === 'boolean') d[k] = o[k] as boolean; }
  } catch { /* 默认全开 */ }
  return d;
}
export const flowLineOpts: Record<FlowLineKey, boolean> = loadFlowLineOpts();
export function setFlowLine(k: FlowLineKey, on: boolean): Record<FlowLineKey, boolean> {
  flowLineOpts[k] = on;
  try { localStorage.setItem(FLOW_LINES_KEY, JSON.stringify(flowLineOpts)); } catch { /* ignore */ }
  return { ...flowLineOpts };
}
export const anyFlowLine = (o: Record<FlowLineKey, boolean> = flowLineOpts) => o.hiro || o.odte || o.cp;
/** 左上角图例：只列当前开启且有数据的线。 */
export const flowLinesTitle = (labels: string[]) => (labels.length ? `流向线 ${labels.join(' / ')}（归一）` : '流向线 · —');

type Out = Parameters<NativeIndicatorContext['emit']>[0];

/** 通用骨架：start / onBars / store 变化都调 build(ctx)；build 自己 emit / pushData。 */
type Inputs = Record<string, unknown>;
function storeDriven(build: (ctx: NativeIndicatorContext, inputs: Inputs) => void): () => NativeIndicator {
  return () => {
    let ctx: NativeIndicatorContext | null = null;
    let running = false;
    let off: (() => void) | null = null;
    let raf = 0;
    let inputs: Inputs = {};
    let dirty = false;
    let offVis: (() => void) | null = null;
    const compute = () => { if (ctx && running && chartVisible()) build(ctx, inputs); };
    const schedule = () => {
      if (!chartVisible()) { dirty = true; return; }   // 主图被切走：不重算，切回时补一次
      if (raf) return;
      raf = requestAnimationFrame(() => { raf = 0; compute(); });
    };
    return {
      start(c, inp) {
        ctx = c; inputs = (inp ?? {}) as Inputs; running = true; off = panelStore.onChange(schedule);
        offVis = onChartVisible((v) => { if (v && dirty) { dirty = false; schedule(); } });
        compute();
      },
      onBars: schedule,
      onViewport: () => {},
      setInputs: (inp) => { inputs = (inp ?? {}) as Inputs; compute(); },
      suspend() { running = false; ctx?.pushData(undefined); },
      resume() { running = true; compute(); },
      stop() {
        running = false; ctx?.pushData(undefined); ctx = null; off?.(); off = null; offVis?.(); offVis = null;
        if (raf) cancelAnimationFrame(raf);
        raf = 0;
      },
    };
  };
}

const MONO = '"JetBrains Mono", "Fira Code", ui-monospace, monospace';

// ------------------------------------------------------------------ 价位

interface LevelTag { key: string; price: number; color: string; text: string }
interface GexBar { strike: number; usd: number }
interface LevelsPayload { tags: LevelTag[]; flip: number | null; gex: GexBar[]; lines: StructLine[]; bands: StructBand[] }

const buildLevels = (ctx: NativeIndicatorContext, inputs: Inputs = {}) => {
  if (typeof inputs.showGexBars === 'boolean') overlayOpts.gex = inputs.showGexBars;
  const p = panelStore.get(tickerOf(ctx.symbol));
  const gex = gexLookupFrom(p.exposures?.by_strike, p.levels?.nodes);
  // SPOT 由 Vela 自带的最新价标签表示，这里不重复画
  const tags: LevelTag[] = levelItems(p.levels, p.em, gex)
    .filter((x) => x.value !== null && x.key !== 'SPOT')
    .map((x) => ({
      key: x.key, price: x.value as number, color: x.color,
      text: x.gexUsd !== null ? `${x.key} ${fmtPrice(x.value)} · ${fmtUsdM(x.gexUsd)}` : `${x.key} ${fmtPrice(x.value)}`,
    }));
  // 盘前计划「同步到主图画线」：当日写入本地的盘前价位（key 带「盘前」前缀，不与实时 FLIP 等混淆）
  tags.push(...loadSync(tickerOf(ctx.symbol), new Date().toLocaleDateString('en-CA', { timeZone: 'America/New_York' })));
  const flip = tags.find((t) => t.key === 'FLIP')?.price ?? null;
  const bs = p.exposures?.by_strike;
  const gexBars: GexBar[] = [];
  (bs?.strike ?? []).forEach((k, i) => {
    const v = bs?.gex_usd_1pct?.[i];
    if (typeof v === 'number' && Number.isFinite(v) && v !== 0) gexBars.push({ strike: k, usd: v });
  });
  // 规格 1.2 结构点位：默认全关；已有 VT 徽章时不重复画
  const lines = structLines(p.structure, structOpts).filter((l) => !(l.key === 'VT' && tags.some((t) => t.key === 'VT')));
  ctx.pushData({ tags, flip, gex: gexBars, lines, bands: structBands(p.structure, structOpts) } satisfies LevelsPayload);
  ctx.emit({ title: tags.length ? '关键价位' : '关键价位 · —' });
};

/** 徽章纵向避让：按 y 排序后，相邻重叠的往下推（最多推出画布前停止）。导出供单测。 */
export function stackTags<T extends { y: number }>(tags: T[], h: number, maxY: number): T[] {
  const s = [...tags].sort((a, b) => a.y - b.y);
  let prev = -Infinity;
  for (const t of s) {
    if (t.y - prev < h) t.y = Math.min(prev + h, maxY);
    prev = t.y;
  }
  return s;
}

/** 右缘每行权价 GEX 横柱（负红正绿），绝对值最大的 5 根标金额。柱长按可见范围内最大值归一。 */
function renderGex(g: CanvasRenderingContext2D, a: RendererLayerArgs, gex: GexBar[], Y: (p: number) => number, w: number, top: number, H: number) {
  const vis = gex.map((b) => ({ ...b, y: Y(b.strike) })).filter((b) => Number.isFinite(b.y) && b.y >= top && b.y <= H);
  if (!vis.length) return;
  const max = Math.max(...vis.map((b) => Math.abs(b.usd)));
  if (!(max > 0)) return;
  const ys = vis.map((b) => b.y).sort((x, y) => x - y);
  let gap = Infinity;
  for (let i = 1; i < ys.length; i++) if (ys[i] - ys[i - 1] > 0.5) gap = Math.min(gap, ys[i] - ys[i - 1]);
  const bh = Math.max(1.5, Math.min(7, Number.isFinite(gap) ? gap * 0.7 : 6));
  const maxLen = Math.min(220, w * 0.18);
  const right = w - 1;
  for (const b of vis) {
    const len = Math.max(1, (Math.abs(b.usd) / max) * maxLen);
    g.fillStyle = b.usd < 0 ? 'rgba(244,63,94,0.42)' : 'rgba(34,197,94,0.42)';
    g.fillRect(right - len, b.y - bh / 2, len, bh);
  }
  g.font = `600 9.5px ${MONO}`;
  g.textBaseline = 'middle';
  const top5 = [...vis].sort((x, y) => Math.abs(y.usd) - Math.abs(x.usd)).slice(0, 5);
  for (const b of top5) {
    const len = (Math.abs(b.usd) / max) * maxLen;
    const txt = fmtUsdM(b.usd);
    const tw = g.measureText(txt).width;
    g.fillStyle = b.usd < 0 ? '#FB7185' : '#4ADE80';
    g.fillText(txt, right - len - tw - 4, b.y + 0.5);
  }
  void a;
}

/** 规格 1.2：VT 双虚线、0DTE 墙阶梯追踪线、Blind Spots ±0.05% 半透明绯红带；其余为细虚线。 */
const BL_COLOR = '#DC143C';
function renderStructure(g: CanvasRenderingContext2D, a: RendererLayerArgs, d: LevelsPayload, Y: (p: number) => number, w: number, top: number, H: number) {
  const hline = (y: number) => { g.beginPath(); g.moveTo(0, y); g.lineTo(w, y); g.stroke(); };
  for (const b of d.bands) {
    const y1 = Y(b.hi), y2 = Y(b.lo);
    if (!Number.isFinite(y1) || !Number.isFinite(y2) || y2 < top || y1 > H) continue;
    g.fillStyle = 'rgba(220,20,60,0.22)';
    g.fillRect(0, y1, w, Math.max(2, y2 - y1));
  }
  g.lineWidth = 1;
  for (const l of d.lines) {
    const y = Math.round(Y(l.price)) + 0.5;
    if (!Number.isFinite(y)) continue;
    g.strokeStyle = `${l.color}B3`;
    g.setLineDash([5, 4]);
    if (l.steps && l.steps.length > 1 && a.bars.length > 1) {
      const times = a.bars.map((b) => b.time);
      const tfMs = times[times.length - 1] - times[times.length - 2] || 60_000;
      g.setLineDash([]);
      g.beginPath();
      let py: number | null = null;
      for (const [t, v] of l.steps) {
        const x = a.coords.logicalToX(timeToLogical(times, t, tfMs));
        if (!Number.isFinite(x) || v === null) { py = null; continue; }
        const yy = Y(v);
        if (py === null) g.moveTo(x, yy); else { g.lineTo(x, py); g.lineTo(x, yy); }
        py = yy;
      }
      g.stroke();
    } else if (l.double) { hline(y - 1.5); hline(y + 1.5); } else hline(y);
  }
  g.setLineDash([]);
}

function renderLevels(g: CanvasRenderingContext2D, a: RendererLayerArgs, d: LevelsPayload | undefined) {
  if (!d) return;
  const w = a.coords.width;
  const top = a.bounds.top;
  const H = a.bounds.top + a.bounds.height;
  const Y = (p: number) => a.coords.priceToY(p, a.scale, a.bounds);
  g.save();
  g.beginPath(); g.rect(0, top, w, a.bounds.height); g.clip();
  // Gamma 区域底色：FLIP 以下负 Gamma（暗红），以上正 Gamma（暗绿），都很淡
  if (d.flip !== null) {
    const fy = Math.max(top, Math.min(H, Y(d.flip)));
    if (Number.isFinite(fy)) {
      g.fillStyle = 'rgba(244,63,94,0.055)';
      g.fillRect(0, fy, w, H - fy);
      g.fillStyle = 'rgba(34,197,94,0.03)';
      g.fillRect(0, top, w, fy - top);
    }
  }
  if (overlayOpts.gex) renderGex(g, a, d.gex, Y, w, top, H);
  renderStructure(g, a, d, Y, w, top, H);
  g.font = `600 10px ${MONO}`;
  g.textBaseline = 'middle';
  const extra: LevelTag[] = [...d.lines.map((l) => ({ key: l.key, price: l.price, color: l.color, text: `${l.key} ${fmtPrice(l.price)}` })),
    ...d.bands.map((b) => ({ key: b.label, price: b.price, color: BL_COLOR, text: `${b.label} ${fmtPrice(b.price)}` }))];
  const own = new Set(extra.map((t) => t.key));
  const rows = [...d.tags, ...extra]
    .map((t) => ({ ...t, y0: Y(t.price), y: Y(t.price) }))
    .filter((t) => Number.isFinite(t.y0) && t.y0 >= top - 2 && t.y0 <= H + 2);
  // 虚线
  for (const t of rows) {
    if (own.has(t.key)) continue;  // 结构点位的线型在 renderStructure 里画
    g.strokeStyle = `${t.color}8C`;
    g.lineWidth = 1;
    g.setLineDash(t.key.startsWith('IM') ? [1.5, 3] : [5, 4]);
    g.beginPath();
    g.moveTo(0, Math.round(t.y0) + 0.5);
    g.lineTo(w, Math.round(t.y0) + 0.5);
    g.stroke();
  }
  g.setLineDash([]);
  // 贴右缘徽章（避让）
  const bh = 15;
  for (const t of stackTags(rows, bh + 1, H - bh / 2)) {
    const tw = Math.ceil(g.measureText(t.text).width) + 10;
    const x = w - tw - 2;
    const y = Math.round(t.y - bh / 2);
    g.fillStyle = t.color;
    g.beginPath();
    g.roundRect(x, y, tw, bh, 3);
    g.fill();
    if (Math.abs(t.y - t.y0) > 1) { // 被推开的徽章：细线连回真实价位
      g.strokeStyle = t.color;
      g.beginPath();
      g.moveTo(x, y + bh / 2);
      g.lineTo(x - 6, t.y0);
      g.stroke();
    }
    g.fillStyle = '#0B0E14';
    g.fillText(t.text, x + 5, y + bh / 2 + 0.5);
  }
  g.restore();
}

// ------------------------------------------------------------------ 事件徽章

interface EventTag { timeMs: number; badge: Badge }
interface EventsPayload { tags: EventTag[] }

const TONE_COLOR = { up: workstation.color.upHi, down: workstation.color.downHi, neutral: workstation.color.amber } as const;

const buildEvents = (ctx: NativeIndicatorContext) => {
  const sig = panelStore.get(tickerOf(ctx.symbol)).signals;
  // 旧「▲流向拐头 / ★流向异动」（FLOW_TURN_* / FLOW_EXTREME_*）已由 Flow Pulse 层取代，主图不再绘制（侧栏 / 流水仍保留）
  const ev = dedupeEvents((sig?.events ?? []).filter((e) => !isLegacyFlowSignal(e.signal)));
  const tags = ev.map((e) => ({ timeMs: e.ts * 1000, badge: signalBadge(e.signal, e.payload) }));
  ctx.pushData({ tags } satisfies EventsPayload);
  ctx.emit({ title: tags.length ? `信号徽章 ${tags.length}${signalDay(sig) ? ` · ${signalDay(sig)!.slice(5)}` : ''}` : `信号徽章 · ${noSignalText(sig)}` });
};

function renderEvents(g: CanvasRenderingContext2D, a: RendererLayerArgs, d: EventsPayload | undefined) {
  const bars = a.bars;
  if (!d?.tags.length || bars.length < 2) return;
  const times = bars.map((b) => b.time);
  const tfMs = times[times.length - 1] - times[times.length - 2] || 60_000;
  const Y = (p: number) => a.coords.priceToY(p, a.scale, a.bounds);
  g.font = `600 9.5px ${MONO}`;
  g.textBaseline = 'middle';
  const used: Array<{ x: number; y: number; w: number }> = [];
  for (const t of d.tags) {
    const li = timeToLogical(times, t.timeMs, tfMs);
    if (!Number.isFinite(li)) continue;
    const i = Math.max(0, Math.min(bars.length - 1, Math.round(li)));
    const b = bars[i];
    if (!Number.isFinite(b.high) || !Number.isFinite(b.low)) continue;
    const x = a.coords.logicalToX(li);
    if (x < -40 || x > a.coords.width + 40) continue;
    const down = t.badge.tone === 'down';
    const tw = Math.ceil(g.measureText(t.badge.text).width) + 8;
    const h = 14;
    let y = down ? Y(b.high) - 8 - h : Y(b.low) + 8;
    // 同一位置已有徽章：继续往外叠，避免糊成一片
    while (used.some((u) => Math.abs(u.x - x) < (u.w + tw) / 2 && Math.abs(u.y - y) < h)) y += down ? -(h + 2) : h + 2;
    used.push({ x, y, w: tw });
    const c = TONE_COLOR[t.badge.tone];
    g.fillStyle = 'rgba(16,21,32,0.88)';
    g.strokeStyle = `${c}B3`;
    g.lineWidth = 1;
    g.beginPath();
    g.roundRect(Math.round(x - tw / 2) + 0.5, Math.round(y) + 0.5, tw, h, 3);
    g.fill();
    g.stroke();
    g.fillStyle = c;
    g.fillText(t.badge.text, Math.round(x - tw / 2) + 4, y + h / 2 + 0.5);
  }
}

// ------------------------------------------------------------------ 主图流向线

/**
 * 每条线：[开盘时刻 ms, 累计值]。画在主图上、按 flowSpan 归一到价格区高度，不参与价轴缩放；零轴（= 09:30 开盘基线）画虚线。
 * 同一 group 的线共用一个归一区间（Call / Put HIRO 同尺度可比）。bars 存在时按 style 画 Candle / OHLC。
 * tag=true：右缘画真实美元读数（如 -4.11B）。
 */
interface FlowLine {
  label: string; color: string; dash: number[]; pts: Array<[number, number]>;
  group?: string; style?: HiroStyle; bars?: Array<[number, HiroBar]>; tag?: boolean; last?: number | null;
}
interface FlowLinesPayload { lines: FlowLine[] }

/** 归一区间的最小跨度 = 全天跨度的这个比例：放大看一小段时，不把小波动拉满整个图高。 */
export const FLOW_MIN_SPAN = 0.35;
/**
 * HIRO 右轴区间（美元）。vis = 可见段、day = 全天的 [最小, 最大]（已含开盘基线 0）。
 * - 开盘在可见范围内 → 区间含 0，曲线从基线出发，三个标的起点一致；
 * - 可见段跨度不足全天的 FLOW_MIN_SPAN → 以可见段为中心放宽到该跨度。
 */
export function flowSpan(vis: [number, number], day: [number, number], openVisible: boolean): [number, number] {
  let [lo, hi] = vis;
  if (!(hi >= lo)) return vis;
  if (openVisible) { lo = Math.min(lo, 0); hi = Math.max(hi, 0); }
  const need = (day[1] - day[0]) * FLOW_MIN_SPAN;
  if (hi - lo < need) { const mid = (hi + lo) / 2; lo = mid - need / 2; hi = mid + need / 2; }
  return [lo, hi];
}

/** SpotGamma 式 HIRO 线：Put/Call → All Trades 显示 Calls/Puts All，Next Expiry 显示 Calls/Puts NextExpiry（可 4 线同显）；
 * Total → All Trades 显示 Total All（Line / Candle / OHLC），Next Expiry 显示 Total NextExpiry（折线）。导出供单测。 */
export function hiroLines(f: FlowResp | null | undefined, o: HiroOpts, toMs: (wallSec: number) => number,
  colors: Record<HiroColorKey, string> = hiroColors, ticker = ''): FlowLine[] {
  const L = f?.hiro_lines ?? {};
  const pre = ticker ? `${ticker} ` : '';
  const mk = (key: string, ck: HiroColorKey, dash: number[] = []): FlowLine | null => {
    const s = L[key]?.series ?? [];
    if (!s.length) return null;
    return { label: `${pre}${HIRO_COLOR_LABELS[ck]}`, color: colors[ck], dash, group: 'hiro', tag: true,
      last: L[key]?.last_usd ?? null,
      pts: s.flatMap((x) => (typeof x.c === 'number' ? [[toMs(x.time - 60), x.c] as [number, number]] : [])) };
  };
  // All Trades / Next Expiry 独立开关：Put/Call 最多 4 条同尺度；Total 的 Line 可叠 2 条（NextExpiry 虚线区分），
  // Candle / OHLC 只按主选口径（All 优先）画一组 K 线，另一口径以虚线叠加，避免多组 K 线重叠
  const out: Array<FlowLine | null> = [];
  if (o.mode === 'put_call') {
    if (o.allTrades) out.push(mk('calls_all', 'callsAll'), mk('puts_all', 'putsAll'));
    if (o.nextExpiry) out.push(mk('calls_next_expiry', 'callsNext', [5, 3]), mk('puts_next_expiry', 'putsNext', [5, 3]));
  } else {
    const v = f?.hiro_view?.series ?? [];
    const primaryNext = !o.allTrades && o.nextExpiry;
    if (o.allTrades) out.push(mk('total_all', 'total'));
    if (o.nextExpiry) out.push(mk('total_next_expiry', 'totalNext', o.allTrades ? [5, 3] : []));
    const main = out[0];
    if (main && o.style !== 'line' && v.length && (primaryNext || o.allTrades)) {
      main.style = o.style;
      main.bars = v.map((x) => [toMs(x.time - 60), { o: x.o, h: x.h, l: x.l, c: x.c }] as [number, HiroBar]);
    }
  }
  return out.filter((x): x is FlowLine => x !== null);
}

/** Vela 指标设置：HIRO 4 色（+ Total / K 线）与 0DTE / C−P 叠加线开关。默认取当前已持久化的颜色。 */
export function flowLinesInputsSchema() {
  return [
    ...(Object.keys(HIRO_COLOR_DEFAULTS) as HiroColorKey[]).map((k) => ({
      key: `c_${k}`, title: HIRO_COLOR_LABELS[k], type: 'color' as const, defval: hiroColors[k], group: 'HIRO 颜色',
    })),
    { key: 'show0dte', title: '额外叠加 0DTE 线（紫虚线，默认关）', type: 'bool' as const, defval: flowLineOpts.odte, group: '叠加线' },
    { key: 'showCp', title: '额外叠加 C−P 线（橙实线，默认关）', type: 'bool' as const, defval: flowLineOpts.cp, group: '叠加线' },
  ];
}

const buildFlowLines = (ctx: NativeIndicatorContext, inputs: Inputs = {}) => {
  const patch: Partial<Record<HiroColorKey, unknown>> = {};
  for (const k of Object.keys(HIRO_COLOR_DEFAULTS) as HiroColorKey[]) patch[k] = inputs[`c_${k}`];
  setHiroColors(patch);  // 设置面板改色 → 实时生效并写 localStorage
  if (typeof inputs.show0dte === 'boolean') setFlowLine('odte', inputs.show0dte);
  if (typeof inputs.showCp === 'boolean') setFlowLine('cp', inputs.showCp);
  const tk = tickerOf(ctx.symbol);
  const f = panelStore.get(tk).flow;
  const s = f?.status === 'ok' ? f.series ?? [] : [];
  const line = (label: string, color: string, dash: number[], v: (x: (typeof s)[number]) => number | undefined): FlowLine => ({
    label, color, dash,
    pts: s.flatMap((x) => { const y = v(x); return typeof y === 'number' && Number.isFinite(y) ? [[etWallSecToUtcMs(x.time - 60), y] as [number, number]] : []; }),
  });
  const lines: FlowLine[] = f?.status === 'ok' ? hiroLines(f, hiroOpts, etWallSecToUtcMs, hiroColors, tk) : [];
  if (s.length && flowLineOpts.odte) lines.push(line('0DTE', '#A78BFA', [3, 3], (x) => x.hiro_0dte_usd));
  if (s.length && flowLineOpts.cp) {
    lines.push(line('C−P', '#FB923C', [], (x) => (typeof x.ncp === 'number' && typeof x.npp === 'number' ? x.ncp - x.npp : undefined)));
  }
  const shown = lines.filter((l) => l.pts.length > 1);
  ctx.pushData({ lines: shown } satisfies FlowLinesPayload);
  // 左上角图例：每条 HIRO 线一项，对应颜色 + 实时美元（如「SPX Calls All: -4.37B」）
  const legend = shown.filter((l) => l.group === 'hiro');
  ctx.emit({
    title: legend.length ? 'HIRO' : flowLinesTitle(shown.map((l) => l.label)),
    series: legend.map((l, i) => ({
      id: `hiro${i}`, title: `${l.label}: ${fmtHiro(l.last ?? l.pts[l.pts.length - 1]?.[1])}`, paneId: '', kind: 'line' as const,
      display: { pane: false, priceScale: false, legend: true, dataWindow: false },
      style: { color: l.color, width: 2, lineStyle: 'solid' as const },
      points: [],
    })),
  });
};

function renderFlowLines(g: CanvasRenderingContext2D, a: RendererLayerArgs, d: FlowLinesPayload | undefined) {
  const bars = a.bars;
  if (!d?.lines.length || bars.length < 2) return;
  const times = bars.map((b) => b.time);
  const tfMs = times[times.length - 1] - times[times.length - 2] || 60_000;
  const w = a.coords.width;
  const top = a.bounds.top + a.bounds.height * 0.12;
  const h = a.bounds.height * 0.76;
  const X = (t: number) => a.coords.logicalToX(timeToLogical(times, t, tfMs));
  const inView = (x: number) => Number.isFinite(x) && x >= -2 && x <= w + 2;
  // 归一区间：同 group 合并（含 K 线高低点）
  const span = new Map<string, [number, number]>();
  const day = new Map<string, [number, number, number]>();
  d.lines.forEach((l, i) => {
    const key = l.group ?? `#${i}`;
    let [lo, hi] = span.get(key) ?? [Infinity, -Infinity];
    for (const [t, v] of l.pts) if (inView(X(t))) { lo = Math.min(lo, v); hi = Math.max(hi, v); }
    for (const [t, b] of l.bars ?? []) if (inView(X(t))) { lo = Math.min(lo, b.l); hi = Math.max(hi, b.h); }
    span.set(key, [lo, hi]);
    let [dlo, dhi, t0] = day.get(key) ?? [0, 0, Infinity];
    for (const [t, v] of l.pts) { dlo = Math.min(dlo, v); dhi = Math.max(dhi, v); t0 = Math.min(t0, t); }
    for (const [, b] of l.bars ?? []) { dlo = Math.min(dlo, b.l); dhi = Math.max(dhi, b.h); }
    day.set(key, [dlo, dhi, t0]);
  });
  for (const [key, s] of span) { const [dlo, dhi, t0] = day.get(key)!; span.set(key, flowSpan(s, [dlo, dhi], inView(X(t0)))); }
  g.save();
  g.beginPath(); g.rect(0, a.bounds.top, w, a.bounds.height); g.clip();
  g.font = `600 9.5px ${MONO}`;
  g.textBaseline = 'middle';
  const tags: Array<{ y: number; text: string; color: string }> = [];
  const hs = span.get('hiro');
  if (hs && hs[0] <= 0 && hs[1] >= 0 && hs[1] > hs[0]) {  // HIRO 零轴
    const y0 = Math.round(top + h - ((0 - hs[0]) / (hs[1] - hs[0])) * h) + 0.5;
    g.strokeStyle = 'rgba(148, 163, 184, 0.35)'; g.lineWidth = 1; g.setLineDash([2, 4]);
    g.beginPath(); g.moveTo(0, y0); g.lineTo(w, y0); g.stroke();
    g.fillStyle = 'rgba(148, 163, 184, 0.7)'; g.fillText('HIRO 0', 4, y0 - 7);
  }
  d.lines.forEach((l, i) => {
    const [lo, hi] = span.get(l.group ?? `#${i}`)!;
    if (!(hi >= lo)) return;
    const rng = hi - lo || 1;
    const Yv = (v: number) => top + h - ((v - lo) / rng) * h;
    if (l.bars && l.style && l.style !== 'line') {
      const vis = l.bars.map(([t, b]) => [X(t), b] as [number, HiroBar]).filter(([x]) => inView(x));
      const step = vis.length > 1 ? Math.abs(vis[1][0] - vis[0][0]) : 6;
      const bw = Math.max(1, Math.min(9, step * 0.6));
      for (const [x, b] of vis) {
        const up = b.c >= b.o;
        g.strokeStyle = up ? hiroColors.candleUp : hiroColors.candleDown;
        g.fillStyle = up ? hiroColors.candleUp : hiroColors.candleDown;
        g.lineWidth = 1;
        g.setLineDash([]);
        g.beginPath(); g.moveTo(x, Yv(b.h)); g.lineTo(x, Yv(b.l)); g.stroke();
        if (l.style === 'candle') {
          const y1 = Yv(Math.max(b.o, b.c)), y2 = Yv(Math.min(b.o, b.c));
          g.fillRect(x - bw / 2, y1, bw, Math.max(1, y2 - y1));
        } else {
          g.beginPath(); g.moveTo(x - bw / 2, Yv(b.o)); g.lineTo(x, Yv(b.o)); g.moveTo(x, Yv(b.c)); g.lineTo(x + bw / 2, Yv(b.c)); g.stroke();
        }
      }
      const last = vis[vis.length - 1];
      if (last && l.tag) tags.push({ y: Yv(last[1].c), text: fmtHiro(last[1].c), color: l.color });
      return;
    }
    // 第三列 = 与上一点的间隔 > 2 分钟（重启 / 断线缺口）：在此抬笔，不画跨缺口的假斜线
    const xy = l.pts.map(([t, v], j) => [X(t), v, j > 0 && t - l.pts[j - 1][0] > GAP_SEC * 1000] as [number, number, boolean])
      .filter(([x]) => inView(x));
    if (xy.length < 2) return;
    g.strokeStyle = `${l.color}CC`;
    g.lineWidth = 1.4;
    g.setLineDash(l.dash);
    g.beginPath();
    xy.forEach(([x, v, gap], j) => (j && !gap ? g.lineTo(x, Yv(v)) : g.moveTo(x, Yv(v))));
    g.stroke();
    const [lx, lv] = xy[xy.length - 1];
    if (l.tag) tags.push({ y: Yv(lv), text: fmtHiro(lv), color: l.color });
    else { g.fillStyle = l.color; g.fillText(l.label, Math.min(lx + 4, w - 40), Yv(lv)); }
  });
  // 右缘真实美元读数（SpotGamma 式色块标签），纵向避让
  g.setLineDash([]);
  g.font = `700 10px ${MONO}`;
  for (const t of stackTags(tags, 16, a.bounds.top + a.bounds.height - 8)) {
    const tw = g.measureText(t.text).width + 10;
    const x = w - tw - 2;
    g.fillStyle = t.color;
    g.fillRect(x, t.y - 8, tw, 16);
    g.fillStyle = '#0B0E14';
    g.fillText(t.text, x + 5, t.y);
  }
  g.restore();
}

// ------------------------------------------------------------------ 流向柱

const buildFlow = (ctx: NativeIndicatorContext) => {
  const f = panelStore.get(tickerOf(ctx.symbol)).flow;
  if (!f || f.status !== 'ok' || !f.series?.length) {
    ctx.emit({ title: f?.status === 'waiting' ? '流向 HIRO · 等待数据' : '流向 HIRO · 无数据源', series: [] });
    return;
  }
  // Vela 原生序列按 K 线下标对齐：每根 K 线一个点，该分钟没有流向 → null（空白，不当 0）
  const byTime = new Map(flowDeltas(f.series).map((x) => [etWallSecToUtcMs(x.time - 60), x])); // 分钟末标注 → 开盘时刻
  const bars = ctx.bars();
  const pts = bars.map((b) => byTime.get(b.time));
  // 稳健 z 极值分钟：HIRO 柱染黄（17.jpg 的「异常柱」）
  const spikes = new Set(spikeIndexes(pts.map((x) => (x ? x.hiro : null))));
  const out: Out = {
    title: spikes.size ? `流向 HIRO（$/分钟）· 黄柱 = 异动 ${spikes.size}` : '流向 HIRO（$/分钟）',
    series: [
      {
        id: stableSeriesId({ instanceId: FLOW_TYPE, kind: 'histogram', title: 'HIRO', ordinal: 0 }),
        title: 'HIRO', paneId: '', kind: 'histogram',
        points: bars.map((b, i) => {
          const x = pts[i];
          if (!x) return { time: b.time, value: null };
          const color = spikes.has(i) ? '#FDE047' : x.hiro >= 0 ? '#22C55ED9' : '#F43F5ED9';
          return { time: b.time, value: x.hiro, color };
        }),
        style: { color: '#22C55E', width: 3, lineStyle: 'solid', base: 0 },
      },
      {
        id: stableSeriesId({ instanceId: FLOW_TYPE, kind: 'histogram', title: '0DTE', ordinal: 1 }),
        title: '0DTE', paneId: '', kind: 'histogram',
        points: bars.map((b, i) => {
          const x = pts[i];
          return x ? { time: b.time, value: x.hiro0, color: x.hiro0 >= 0 ? '#22D3EE99' : '#F59E0B99' } : { time: b.time, value: null };
        }),
        style: { color: '#22D3EE', width: 3, lineStyle: 'solid', base: 0 },
      },
    ],
  };
  ctx.emit(out);
};

let registered = false;
export function registerOverlayIndicators(): void {
  if (registered) return;
  registered = true;
  registerRendererLayer({ id: LEVELS_TYPE, placement: 'above-data', create: canvasLayer((g, a) => renderLevels(g, a, a.data as LevelsPayload | undefined)) });
  registerRendererLayer({ id: FLOWLINES_TYPE, placement: 'above-data', create: canvasLayer((g, a) => renderFlowLines(g, a, a.data as FlowLinesPayload | undefined)) });
  registerRendererLayer({ id: EVENTS_TYPE, placement: 'above-data', create: canvasLayer((g, a) => renderEvents(g, a, a.data as EventsPayload | undefined)) });
  registerNativeIndicator({
    type: LEVELS_TYPE, title: '关键价位（Ignition）', shortTitle: '价位', paneHint: 'price', overlay: true,
    inputsSchema: () => [{ key: 'showGexBars', title: '右侧 GEX 横柱', type: 'bool' as const, defval: true, group: '显示' }],
    defaultInputs: () => ({ showGexBars: true }), create: storeDriven(buildLevels),
  });
  registerNativeIndicator({
    type: EVENTS_TYPE, title: '信号徽章（Ignition）', shortTitle: '信号', paneHint: 'price', overlay: true,
    inputsSchema: () => [], defaultInputs: () => ({}), create: storeDriven(buildEvents),
  });
  registerNativeIndicator({
    type: FLOWLINES_TYPE, title: 'HIRO 流向线（Ignition）', shortTitle: 'HIRO', paneHint: 'price', overlay: true,
    inputsSchema: flowLinesInputsSchema,
    defaultInputs: () => Object.fromEntries(flowLinesInputsSchema().map((r) => [r.key, r.defval])),
    create: storeDriven(buildFlowLines),
  });
  registerNativeIndicator({
    type: FLOW_TYPE, title: '流向 HIRO（Ignition）', shortTitle: '流向', paneHint: 'new', overlay: false,
    inputsSchema: () => [], defaultInputs: () => ({}), create: storeDriven(buildFlow),
  });
}
